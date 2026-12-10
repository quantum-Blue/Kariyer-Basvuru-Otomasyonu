"""İstanbul / Gebze Teknopark Firma Dizini Toplayıcısı ve Tohum Havuzu Modülü
(src/scraper/technopark_harvester.py).

Bu modülün amacı:
1. Arama motorlarının yalnızca ilk sayfalarına bağımlı kalmadan İstanbul ve Gebze
   teknoloji koridorundaki 4 büyük teknoparkın halka açık resmi firma dizinlerinden
   doğrudan Ar-Ge şirketlerini (robotik, otonom sistemler, yapay zekâ, savunma,
   havacılık, gömülü sistemler, bilgisayarlı görü, mekatronik) toplamak:
   - **İTÜ ARI Teknokent** (`ariteknokent.com.tr`) — Sektör filtreli liste + resmi JSON API
   - **Bilişim Vadisi** (`bilisimvadisi.com.tr`) — Kocaeli (Gebze) ve İstanbul kampüs dizinleri
   - **YTÜ Yıldız Teknopark** (`yildizteknopark.com.tr`) — Sayfalı resmi firma dizini
   - **Teknopark İstanbul** (`teknoparkistanbul.com.tr`) — Savunma/Havacılık/İleri Mühendislik
     dizininden yüksek öncelikli firmalar (+ opsiyonel ücretsiz URL çözümleme)
2. Toplanan şirketleri **Anti-Aggregator (`DomainFilter`)** ve **sektörel puanlama**
   katmanından geçirerek yerel `data/seed_companies.json` havuzunda tekilleştirip saklamak.
3. Günlük otonom çalışmalarda (`AutonomousPipeline`), 60 günlük cooldown'da, manuel ATS
   kuyruğunda veya kalıcı bounce listesinde olmayan taze teknopark şirketlerini doğrudan
   `SearchResultItem` adaylarına dönüştürerek günlük 10 başvuru hedefine yüksek kaliteyle
   ulaşmayı sağlamak.
4. %100 ücretsiz, saf HTTP + BeautifulSoup (sıfır ücretli API) ve test edilebilir
   (enjekte edilebilir `http_get_func` ve `url_resolver_func`) mimariyle çalışmak.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote, urljoin, urlparse
import urllib.request

from bs4 import BeautifulSoup

from src.database.db_manager import DatabaseManager
from src.scraper.domain_filter import DomainFilter, extract_clean_hostname, is_blacklisted_url
from src.scraper.search_engine import SearchEngineClient, SearchResultItem
from src.utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_SEED_POOL_PATH = Path("data/seed_companies.json")

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Teknopark portallarının kendi yardımcı alan adları (kiracı şirket değildir!)
_TECHNOPARK_INFRA_DOMAINS: tuple[str, ...] = (
    "ariteknokent.com.tr",
    "teknoparkistanbul.com.tr",
    "bilisimvadisi.com.tr",
    "bilisimvadisi.az",
    "yildizteknopark.com.tr",
    "yildiztto.com.tr",
    "ytustartuphouse.com.tr",
    "yildizteknogsyo.com",
    "yildiztechnogsyf.com.tr",
    "isoetp.com",
    "cubeincubation.com",
    "itu.edu.tr",
    "yildiz.edu.tr",
    "ttr.com.tr",
    "apron5.com",
    "teknofest.app",
    "segmage.com",
)

# İTÜ ARI Teknokent resmi dizininde hedeflenen mühendislik/teknoloji sektör slug'ları
ITU_ARI_TARGET_SECTOR_SLUGS: tuple[str, ...] = (
    "savunma-sanayi",
    "havacilik",
    "uzay",
    "elektronik",
    "otomotiv-tasarimi-ve-muhendislik",
    "makine-ve-techizat-imalati",
    "bilgisayar-ve-iletisim-teknolojileri",
)

# Teknopark İstanbul resmi dizinindeki hedef sektör kategori kodları
TEKNOPARK_ISTANBUL_TARGET_SECTORS: dict[str, str] = {
    "sector15": "Savunma Sanayii Teknolojileri",
    "sector20": "Havacılık ve Uzay Teknolojileri",
    "sector46": "İleri Mühendislik Teknolojileri",
    "sector19": "İleri Elektronik Teknolojileri",
    "sector18": "Denizcilik Teknolojileri",
}

# ============================================================================
# SEKTÖREL PUANLAMA KURAL SETİ (Robotik / Otonom / AI / Savunma / Gömülü)
# ============================================================================

# Tier-S: Doğrudan hedef uzmanlık alanı alt dizgeleri (kelime uzunluğu >= 4, güvenilir)
_TIER_S_SUBSTRINGS: tuple[str, ...] = (
    "robot",
    "otonom",
    "autonom",
    "yapay zeka",
    "yapay zekâ",
    "artificial intelligence",
    "machine learning",
    "deep learning",
    "derin öğrenme",
    "drone",
    "insansız",
    "unmanned",
    "savunma",
    "defense",
    "defence",
    "havacılık",
    "havacilik",
    "aerospace",
    "aviation",
    "uzay",
    "gömülü",
    "gomulu",
    "embedded",
    "mekatronik",
    "mechatron",
    "görüntü işleme",
    "goruntu isleme",
    "bilgisayarlı görü",
    "computer vision",
    "vision",
    "lidar",
    "radar",
    "sonar",
    "aviyonik",
    "avionic",
    "simülasyon",
    "simulasyon",
    "simulation",
    "mobilite",
    "mobility",
    "otomasyon",
    "automation",
    "sensör",
    "sensor",
    "kontrol sistem",
    "akıllı sistem",
    "akilli sistem",
    "algoritma",
    "dynamics",
    "navigasyon",
    "navigation",
    "microelectronics",
    "mikroelektronik",
    "ileri mühendislik",
)

# Tier-S: Kısa kısaltmalar (yanlış eşleşmeyi önlemek için kesin kelime sınırı \b kullanılır!)
_TIER_S_WORD_REGEXES: tuple[re.Pattern[str], ...] = tuple(
    re.compile(rf"\b{tok}\b", re.IGNORECASE)
    for tok in (
        "ai",
        "iha",
        "siha",
        "uav",
        "ugv",
        "auv",
        "usv",
        "amr",
        "agv",
        "ros",
        "ros2",
        "slam",
        "fpga",
        "asic",
        "iot",
        "iiot",
        "aero",
        "space",
    )
)

# Tier-A: Güçlü mühendislik / elektronik / Ar-Ge / ileri sanayi sinyalleri
_TIER_A_SUBSTRINGS: tuple[str, ...] = (
    "elektronik",
    "electronic",
    "mühendislik",
    "muhendislik",
    "engineering",
    "ileri elektronik",
    "makine ve teçhizat",
    "otomotiv tasarımı",
    "ar-ge",
    "arge",
    "sistemleri",
    "system",
    "systems",
    "yazılım ve donanım",
    "donanım",
    "hardware",
    "endüstriyel",
    "industrial",
    "denizcilik teknolojileri",
    "telekomünikasyon",
    "haberleşme",
    "uydu",
    "satellite",
    "lazer",
    "optik",
    "fotonik",
    "elektro",
    "batarya",
    "motor",
)

# Genel yazılım / bilişim terimleri (tek başına düşük puan; ek mühendislik sinyaliyle güçlenir)
_GENERAL_SOFTWARE_SUBSTRINGS: tuple[str, ...] = (
    "yazılım",
    "yazilim",
    "software",
    "bilişim",
    "bilisim",
    "bilgisayar ve iletişim",
    "teknoloji",
    "tech",
    "labs",
)

# Hedef dışı sektörler (OSGB, oyun, tekstil, gıda, reklam, emlak, eğitim, finans/banka vb.)
_EXCLUDED_NON_TARGET_TERMS: tuple[str, ...] = (
    "osgb",
    "iş sağlığı",
    "reklam",
    "ajans",
    "agency",
    "oyun",
    "game",
    "games",
    "gaming",
    "eğitim",
    "egitim",
    "kurs",
    "akademi",
    "gıda",
    "gida",
    "yemek",
    "tekstil",
    "giyim",
    "moda",
    "ayakkabı",
    "turizm",
    "otel",
    "seyahat",
    "emlak",
    "gayrimenkul",
    "sigorta",
    "kozmetik",
    "mobilya",
    "inşaat",
    "insaat",
    "bina hasar",
    "yapı denetim",
    "mimarlık",
    "hukuk",
    "mali müşavir",
    "muhasebe",
    "pazarlama",
    "marketing",
    "e-ticaret",
    "ecommerce",
    "commerce",
    "kuyum",
    "tarım",
    "hayvancılık",
    "medya",
    "prodüksiyon",
    "ilaç",
    "ecza",
    "sağlık",
    "medikal",
    "klinik",
    "hastane",
    "biyoteknoloji",
    "banka",
    "bankacılık",
    "finans",
    "fintech",
    "invest",
    "yatırım",
    "kripto",
    "crypto",
    "ödeme",
    "lojistik",
    "kargo",
    "express",
    "ambalaj",
    "kimya",
    "plastik",
    "kauçuk",
    "kağıt",
    "cam ve cam",
    "çimento",
    "madencilik",
    "orman ürünleri",
    "danışmanlık",
    "danismanlik",
    "consulting",
    "insan kaynakları",
    "ik danışmanlık",
    "call center",
    "çağrı merkezi",
    "spor",
    "fitness",
    "bilet",
)


def _normalize_tr_lower(text: str) -> str:
    """Türkçe büyük 'İ'/'I' karakterlerini güvenli biçimde küçük harfe çevirir."""
    return (
        (text or "")
        .replace("İ", "i")
        .replace("I", "ı")
        .lower()
        .replace("i\u0307", "i")
    )


def _normalize_company_url(raw_url: str) -> str:
    """Teknopark dizininden çıkan ham şirket URL'sini temiz HTTPS/HTTP kök adresine normalize eder."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""
    low = cleaned.lower()
    if low.startswith(("javascript:", "mailto:", "tel:", "#", "data:")):
        return ""
    if "://" not in cleaned:
        cleaned = f"https://{cleaned.lstrip('/')}"
    try:
        parsed = urlparse(cleaned)
    except Exception:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    host = extract_clean_hostname(cleaned)
    if not host or "." not in host:
        return ""
    # Yalnızca kök domain (scheme://netloc) olarak tutmak kırık alt yolları önler
    return f"{parsed.scheme}://{parsed.netloc.lower().rstrip('/')}"


def _is_valid_tenant_url(url: str, domain_filter: DomainFilter | None = None) -> bool:
    """URL'nin teknoparkın kendi altyapısı veya rehber/sosyal medya sitesi olmadığını doğrular."""
    host = extract_clean_hostname(url)
    if not host:
        return False
    for infra in _TECHNOPARK_INFRA_DOMAINS:
        if host == infra or host.endswith(f".{infra}"):
            return False
    if domain_filter is not None:
        return not is_blacklisted_url(url, blacklisted_domains=domain_filter.blacklisted_domains)
    return not is_blacklisted_url(url)


def score_technopark_company(
    name: str,
    sector: str = "",
    url: str = "",
) -> int:
    """Bir teknopark şirketinin robotik / otonom sistemler / yapay zekâ / savunma /
    gömülü sistemler hedefine uygunluğunu puanlar.

    Puanlama Mantığı:
    - `>= 100` (Tier S): Doğrudan robotik, otonom, yapay zekâ, savunma, havacılık, gömülü,
      bilgisayarlı görü, drone/İHA, mekatronik veya simülasyon şirketi.
    - `50 - 99` (Tier A): Güçlü mühendislik, elektronik, Ar-Ge, sistem veya otomasyon şirketi.
    - `< 50`: Genel/ilgisiz şirket (OSGB, gıda, tekstil, oyun, finans, salt danışmanlık vb.).
    """
    domain = extract_clean_hostname(url)
    # Alan adındaki kelimeleri de ayır (örn. 'adastec.com', 'aigap.com', 'agentron.ai')
    domain_tokens = domain.replace(".", " ").replace("-", " ")
    blob = _normalize_tr_lower(f"{name} {sector} {domain_tokens}")

    tier_s_hits = sum(1 for tok in _TIER_S_SUBSTRINGS if tok in blob)
    tier_s_hits += sum(1 for rx in _TIER_S_WORD_REGEXES if rx.search(blob))
    # `.ai` üst seviye alan adı (örn. agentron.ai) güçlü yapay zekâ sinyali taşır
    if domain.endswith(".ai"):
        tier_s_hits += 1

    tier_a_hits = sum(1 for tok in _TIER_A_SUBSTRINGS if tok in blob)
    general_sw_hits = sum(1 for tok in _GENERAL_SOFTWARE_SUBSTRINGS if tok in blob)
    negative_hits = sum(1 for tok in _EXCLUDED_NON_TARGET_TERMS if tok in blob)

    score = 0
    if tier_s_hits > 0:
        score += 100 + min((tier_s_hits - 1) * 25, 100)
    if tier_a_hits > 0:
        score += 55 + min((tier_a_hits - 1) * 15, 45)
    if general_sw_hits > 0:
        score += min(general_sw_hits * 15, 35)

    # Hedef dışı sektör cezası (ancak 2+ güçlü Tier-S eşleşmesi varsa hafifletilir)
    if negative_hits > 0:
        if tier_s_hits >= 2:
            score -= negative_hits * 30
        else:
            score -= negative_hits * 120

    return score


@dataclass(frozen=True)
class SeedCompany:
    """Yerel `data/seed_companies.json` havuzunda saklanan tek bir teknopark şirket kaydı."""

    name: str
    url: str
    domain: str
    technopark: str
    sector: str = ""
    relevance_score: int = 0
    harvested_at: str = ""


@dataclass
class TechnoparkHarvestResult:
    """4 teknoparktan yapılan hasat işleminin özet raporu."""

    companies: list[SeedCompany] = field(default_factory=list)
    counts_by_park: dict[str, int] = field(default_factory=dict)
    raw_seen_by_park: dict[str, int] = field(default_factory=dict)
    errors_by_park: dict[str, str] = field(default_factory=dict)


# ============================================================================
# SAF HTML / JSON AYRIŞTIRICILAR (Ağ Çağrısız Birim Test Edilebilir)
# ============================================================================


def parse_bilisim_vadisi_html(
    html: str,
    campus_label: str = "Kocaeli (Gebze)",
    min_score: int = 50,
    domain_filter: DomainFilter | None = None,
    harvested_at: str = "",
) -> list[SeedCompany]:
    """Bilişim Vadisi kampüs firma dizini HTML sayfasından hedef şirketleri çıkarır."""
    if not html or not html.strip():
        return []

    soup = BeautifulSoup(html, "html.parser")
    container = soup.select_one("#content") or soup
    ts = harvested_at or datetime.now(timezone.utc).isoformat()
    park_label = f"Bilişim Vadisi ({campus_label})"

    results: list[SeedCompany] = []
    seen_domains: set[str] = set()

    for anchor in container.select("a[href]"):
        raw_href = str(anchor.get("href") or "").strip()
        norm_url = _normalize_company_url(raw_href)
        if not norm_url or not _is_valid_tenant_url(norm_url, domain_filter=domain_filter):
            continue

        domain = extract_clean_hostname(norm_url)
        if not domain or domain in seen_domains:
            continue

        raw_name = " ".join(anchor.get_text(" ", strip=True).split())
        if not raw_name:
            img = anchor.select_one("img[alt]")
            raw_name = str(img.get("alt") or "").strip() if img else domain
        # Yinelenen kısa + uzun şirket unvanını aşırı uzatmadan temizle
        name = raw_name[:120].strip() or domain

        # Bilişim Vadisi sayfasında firma bazlı sektör etiketi olmadığı için
        # yalnızca şirket adı ve domain üzerinden gerçek mühendislik/robotik/AI sinyali puanlanır
        score = score_technopark_company(name=name, sector="", url=norm_url)
        if score < min_score:
            continue

        seen_domains.add(domain)
        results.append(
            SeedCompany(
                name=name,
                url=norm_url,
                domain=domain,
                technopark=park_label,
                sector="Ar-Ge / Teknoloji",
                relevance_score=score,
                harvested_at=ts,
            )
        )

    return results


def parse_ytu_teknopark_html(
    html: str,
    min_score: int = 50,
    domain_filter: DomainFilter | None = None,
    harvested_at: str = "",
) -> tuple[list[SeedCompany], int]:
    """YTÜ Yıldız Teknopark `/firmalarimiz` HTML sayfasından şirketleri ve en büyük `per_page`
    sayfalama ofsetini çıkarır.
    """
    if not html or not html.strip():
        return [], 0

    soup = BeautifulSoup(html, "html.parser")
    ts = harvested_at or datetime.now(timezone.utc).isoformat()

    # Sayfalama ofsetini tespit et (?per_page=36, 72, ..., 648)
    max_offset = 0
    for pag_a in soup.select('a[href*="per_page="]'):
        href = str(pag_a.get("href") or "")
        m = re.search(r"per_page=(\d+)", href)
        if m:
            max_offset = max(max_offset, int(m.group(1)))

    results: list[SeedCompany] = []
    seen_domains: set[str] = set()

    cards = soup.select(".service-block_six")
    anchors = [c.select_one("a[href]") for c in cards] if cards else soup.select("a[href]")

    for anchor in anchors:
        if anchor is None:
            continue
        raw_href = str(anchor.get("href") or "").strip()
        norm_url = _normalize_company_url(raw_href)
        if not norm_url or not _is_valid_tenant_url(norm_url, domain_filter=domain_filter):
            continue

        domain = extract_clean_hostname(norm_url)
        if not domain or domain in seen_domains:
            continue

        name = " ".join(anchor.get_text(" ", strip=True).split())[:120].strip()
        if not name:
            img = anchor.select_one("img[alt]")
            name = str(img.get("alt") or "").strip()[:120] if img else domain

        score = score_technopark_company(name=name, sector="YTÜ Yıldız Teknopark", url=norm_url)
        if score < min_score:
            continue

        seen_domains.add(domain)
        results.append(
            SeedCompany(
                name=name or domain,
                url=norm_url,
                domain=domain,
                technopark="YTÜ Yıldız Teknopark",
                sector="Ar-Ge / Teknoloji",
                relevance_score=score,
                harvested_at=ts,
            )
        )

    return results, max_offset


def parse_itu_ari_listing_html(html: str) -> tuple[list[tuple[str, str, str]], int]:
    """İTÜ ARI Teknokent listeleme sayfasından `(row_id, company_title, sector_preview)`
    üçlülerini ve toplam sayfa sayısını çıkarır.
    """
    if not html or not html.strip():
        return [], 1

    soup = BeautifulSoup(html, "html.parser")
    entries: list[tuple[str, str, str]] = []
    seen_ids: set[str] = set()

    for card in soup.select(".company-card[data-row-id]"):
        row_id = str(card.get("data-row-id") or "").strip()
        if not row_id or row_id in seen_ids:
            continue
        seen_ids.add(row_id)

        title = str(card.get("title") or "").strip()
        if not title:
            title_el = card.select_one(".company-card__title")
            title = " ".join(title_el.get_text(" ", strip=True).split()) if title_el else ""
        sector_el = card.select_one(".company-card__sector, .company-card__sectors, .card-body")
        sector_text = " ".join(sector_el.get_text(" ", strip=True).split()) if sector_el else ""
        entries.append((row_id, title[:120], sector_text[:200]))

    max_page = 1
    for pag_a in soup.select(".pagination a[href]"):
        href = str(pag_a.get("href") or "")
        m = re.search(r"[?&]page=(\d+)", href)
        if m:
            max_page = max(max_page, int(m.group(1)))

    return entries, max_page


def parse_itu_ari_detail_json(
    payload: dict[str, Any],
    min_score: int = 50,
    domain_filter: DomainFilter | None = None,
    harvested_at: str = "",
) -> SeedCompany | None:
    """İTÜ ARI `getCompanyInformations?rowID=<id>` JSON yanıtından `SeedCompany` üretir."""
    if not isinstance(payload, dict):
        return None
    company = payload.get("company")
    if not isinstance(company, dict):
        return None

    raw_url = str(company.get("website_url") or company.get("website") or "").strip()
    norm_url = _normalize_company_url(raw_url)
    if not norm_url or not _is_valid_tenant_url(norm_url, domain_filter=domain_filter):
        return None

    domain = extract_clean_hostname(norm_url)
    if not domain:
        return None

    title = str(company.get("title") or "").strip()[:120] or domain
    sector_obj = payload.get("sector")
    sector_tr = ""
    if isinstance(sector_obj, dict):
        sector_tr = str(sector_obj.get("title_tr") or sector_obj.get("title_en") or "").strip()

    score = score_technopark_company(name=title, sector=sector_tr, url=norm_url)
    if score < min_score:
        return None

    return SeedCompany(
        name=title,
        url=norm_url,
        domain=domain,
        technopark="İTÜ ARI Teknokent",
        sector=sector_tr[:150] or "Ar-Ge / Teknoloji",
        relevance_score=score,
        harvested_at=harvested_at or datetime.now(timezone.utc).isoformat(),
    )


def parse_teknopark_istanbul_html(
    html: str,
    target_sectors: dict[str, str] | None = None,
) -> list[tuple[str, str, int]]:
    """Teknopark İstanbul `/firmalar` sayfasından hedef sektörlerdeki şirketlerin
    `(company_name, sector_name, relevance_score)` listesini yüksek puandan düşüğe döndürür.
    """
    if not html or not html.strip():
        return []

    soup = BeautifulSoup(html, "html.parser")
    allowed = target_sectors or TEKNOPARK_ISTANBUL_TARGET_SECTORS

    seen_names: set[str] = set()
    candidates: list[tuple[str, str, int]] = []

    for section in soup.select(".element-item"):
        cat = str(section.get("data-category") or "").strip()
        if cat not in allowed:
            continue
        default_sector = allowed[cat]

        for item in section.select(".item"):
            name_el = item.select_one(".text span")
            sec_el = item.select_one(".text i")
            name = " ".join(name_el.get_text(" ", strip=True).split()) if name_el else ""
            sector = " ".join(sec_el.get_text(" ", strip=True).split()) if sec_el else default_sector
            if not name:
                continue

            norm_key = _normalize_tr_lower(name)
            if norm_key in seen_names:
                continue
            seen_names.add(norm_key)

            # Teknopark İstanbul'da öncelikle şirket adında robotik/otonom/savunma/AI/mühendislik
            # geçen en güçlü firmaları öne çıkarıyoruz.
            name_score = score_technopark_company(name=name, sector=sector, url="")
            if name_score >= 50:
                candidates.append((name[:120], sector[:100], name_score))

    candidates.sort(key=lambda row: row[2], reverse=True)
    return candidates


# ============================================================================
# CANLI HTTP HASAT MOTORU (`TechnoparkHarvester`)
# ============================================================================


def _default_http_get(url: str, timeout_sec: float = 15.0) -> str:
    """Güvenli standart `urllib` HTTP GET istemcisi."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _DEFAULT_USER_AGENT,
            "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw = resp.read()
        return raw.decode("utf-8", errors="ignore")


class TechnoparkHarvester:
    """4 büyük İstanbul/Gebze teknoparkının halka açık firma dizinlerinden hedef
    Ar-Ge / robotik / otonom / yapay zekâ / savunma şirketlerini toplayan motor.
    """

    def __init__(
        self,
        domain_filter: DomainFilter | None = None,
        http_get_func: Callable[[str, float], str] | None = None,
        url_resolver_func: Callable[[str], str] | None = None,
        timeout_sec: float = 15.0,
        min_relevance_score: int = 50,
    ) -> None:
        self.domain_filter = domain_filter or DomainFilter()
        self._http_get = http_get_func or _default_http_get
        self._url_resolver = url_resolver_func
        self.timeout_sec = float(timeout_sec)
        self.min_relevance_score = int(min_relevance_score)

    def _resolve_company_url_via_search(self, company_name: str) -> str:
        """Teknopark İstanbul gibi yalnızca şirket adı yayınlayan dizinler için
        ücretsiz arama motoru üzerinden şirketin resmi kurumsal web sitesini çözümler.
        """
        if self._url_resolver is not None:
            resolved = self._url_resolver(company_name)
            norm = _normalize_company_url(resolved)
            return norm if _is_valid_tenant_url(norm, self.domain_filter) else ""

        try:
            client = SearchEngineClient(max_results=5)
            results = client.search(f"{company_name} resmi web sitesi")
            filtered = self.domain_filter.filter_results(results, deduplicate_domains=True)
            for item in filtered:
                norm = _normalize_company_url(item.url)
                if norm and _is_valid_tenant_url(norm, self.domain_filter):
                    return norm
        except Exception as exc:
            logger.debug("Teknopark İstanbul URL çözümleme atlandı (%s): %s", company_name, exc)
        return ""

    def harvest_bilisim_vadisi(self) -> tuple[list[SeedCompany], int]:
        """Bilişim Vadisi Kocaeli (Gebze) ve İstanbul kampüs dizinlerini toplar."""
        ts = datetime.now(timezone.utc).isoformat()
        campuses = (
            ("Kocaeli (Gebze)", "https://bilisimvadisi.com.tr/hakkimizda/firmalar/kocaeli/"),
            ("İstanbul", "https://bilisimvadisi.com.tr/hakkimizda/firmalar/istanbul/"),
        )
        all_found: list[SeedCompany] = []
        raw_links_count = 0

        for label, url in campuses:
            html = self._http_get(url, self.timeout_sec)
            soup = BeautifulSoup(html, "html.parser")
            content = soup.select_one("#content") or soup
            raw_links_count += len(content.select("a[href]"))
            all_found.extend(
                parse_bilisim_vadisi_html(
                    html=html,
                    campus_label=label,
                    min_score=self.min_relevance_score,
                    domain_filter=self.domain_filter,
                    harvested_at=ts,
                )
            )
        return _deduplicate_seeds(all_found), raw_links_count

    def harvest_ytu_teknopark(self, max_pages: int = 25) -> tuple[list[SeedCompany], int]:
        """YTÜ Yıldız Teknopark'ın sayfalı `/firmalarimiz` dizinini toplar."""
        ts = datetime.now(timezone.utc).isoformat()
        base_url = "https://www.yildizteknopark.com.tr/firmalarimiz"

        first_html = self._http_get(base_url, self.timeout_sec)
        first_batch, max_offset = parse_ytu_teknopark_html(
            html=first_html,
            min_score=self.min_relevance_score,
            domain_filter=self.domain_filter,
            harvested_at=ts,
        )
        all_found: list[SeedCompany] = list(first_batch)
        pages_scanned = 1

        step = 36
        offsets = list(range(step, max_offset + 1, step))[: max(0, max_pages - 1)]

        def _fetch_offset(off: int) -> list[SeedCompany]:
            try:
                page_html = self._http_get(f"{base_url}?per_page={off}", self.timeout_sec)
                items, _ = parse_ytu_teknopark_html(
                    html=page_html,
                    min_score=self.min_relevance_score,
                    domain_filter=self.domain_filter,
                    harvested_at=ts,
                )
                return items
            except Exception as exc:
                logger.debug("YTÜ Teknopark sayfa atlandı (per_page=%d): %s", off, exc)
                return []

        if offsets:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(_fetch_offset, off) for off in offsets]
                for fut in as_completed(futures):
                    pages_scanned += 1
                    all_found.extend(fut.result())

        return _deduplicate_seeds(all_found), pages_scanned * 36

    def harvest_itu_ari(
        self,
        max_pages: int = 12,
        max_detail_fetches: int = 160,
    ) -> tuple[list[SeedCompany], int]:
        """İTÜ ARI Teknokent'in sektör filtreli firma dizinini ve JSON detay API'sini toplar."""
        ts = datetime.now(timezone.utc).isoformat()
        sector_param = quote(json.dumps(list(ITU_ARI_TARGET_SECTOR_SLUGS)), safe="")
        base_url = (
            f"https://www.ariteknokent.com.tr/tr/teknoloji-firmalari/teknokentli-firmalar"
            f"?sector={sector_param}"
        )

        first_html = self._http_get(base_url, self.timeout_sec)
        raw_cards, max_page = parse_itu_ari_listing_html(first_html)

        effective_max_page = min(max_page, max_pages)
        for p_idx in range(2, effective_max_page + 1):
            try:
                p_html = self._http_get(f"{base_url}&page={p_idx}", self.timeout_sec)
                more_cards, _ = parse_itu_ari_listing_html(p_html)
                raw_cards.extend(more_cards)
            except Exception as exc:
                logger.debug("İTÜ ARI sayfa %d atlandı: %s", p_idx, exc)

        # Row ID bazında tekilleştir ve yüksek potansiyelli şirketleri öne al
        unique_cards: dict[str, tuple[str, str]] = {}
        for row_id, title, sec_preview in raw_cards:
            if row_id not in unique_cards:
                unique_cards[row_id] = (title, sec_preview)

        ranked_ids = sorted(
            unique_cards.items(),
            key=lambda kv: score_technopark_company(kv[1][0], kv[1][1]),
            reverse=True,
        )[:max_detail_fetches]

        def _fetch_detail(row_id: str) -> SeedCompany | None:
            api_url = f"https://www.ariteknokent.com.tr/tr/getCompanyInformations?rowID={row_id}"
            try:
                raw_json = self._http_get(api_url, self.timeout_sec)
                data = json.loads(raw_json)
                return parse_itu_ari_detail_json(
                    payload=data,
                    min_score=self.min_relevance_score,
                    domain_filter=self.domain_filter,
                    harvested_at=ts,
                )
            except Exception as exc:
                logger.debug("İTÜ ARI detay API atlandı (rowID=%s): %s", row_id, exc)
                return None

        found: list[SeedCompany] = []
        if ranked_ids:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(_fetch_detail, rid) for rid, _ in ranked_ids]
                for fut in as_completed(futures):
                    item = fut.result()
                    if item is not None:
                        found.append(item)

        return _deduplicate_seeds(found), len(unique_cards)

    def harvest_teknopark_istanbul(
        self,
        resolve_urls: bool = True,
        max_url_resolutions: int = 20,
    ) -> tuple[list[SeedCompany], int]:
        """Teknopark İstanbul'un resmi `/firmalar` dizinindeki Savunma, Havacılık,
        İleri Mühendislik ve İleri Elektronik firmalarını tarar ve en yüksek puanlı
        robotik/otonom/savunma şirketlerinin resmi web sitelerini çözümler.
        """
        ts = datetime.now(timezone.utc).isoformat()
        html = self._http_get("https://www.teknoparkistanbul.com.tr/firmalar", self.timeout_sec)
        ranked = parse_teknopark_istanbul_html(html)
        if not resolve_urls or max_url_resolutions <= 0:
            return [], len(ranked)

        found: list[SeedCompany] = []
        seen_domains: set[str] = set()

        for company_name, sector_name, pre_score in ranked[:max_url_resolutions]:
            resolved_url = self._resolve_company_url_via_search(company_name)
            if not resolved_url:
                continue
            domain = extract_clean_hostname(resolved_url)
            if not domain or domain in seen_domains:
                continue
            seen_domains.add(domain)
            final_score = max(
                pre_score,
                score_technopark_company(company_name, sector_name, resolved_url),
            )
            found.append(
                SeedCompany(
                    name=company_name,
                    url=resolved_url,
                    domain=domain,
                    technopark="Teknopark İstanbul",
                    sector=sector_name,
                    relevance_score=final_score,
                    harvested_at=ts,
                )
            )

        return _deduplicate_seeds(found), len(ranked)

    def harvest_all(
        self,
        resolve_teknopark_istanbul_urls: bool = True,
        max_ti_resolutions: int = 25,
        max_itu_ari_details: int = 160,
    ) -> TechnoparkHarvestResult:
        """Tüm 4 İstanbul/Gebze teknoparkını hata izolasyonuyla hasat eder."""
        result = TechnoparkHarvestResult()
        all_companies: list[SeedCompany] = []

        tasks: list[tuple[str, Callable[[], tuple[list[SeedCompany], int]]]] = [
            ("Bilişim Vadisi", self.harvest_bilisim_vadisi),
            ("YTÜ Yıldız Teknopark", self.harvest_ytu_teknopark),
            ("İTÜ ARI Teknokent", lambda: self.harvest_itu_ari(max_detail_fetches=max_itu_ari_details)),
            (
                "Teknopark İstanbul",
                lambda: self.harvest_teknopark_istanbul(
                    resolve_urls=resolve_teknopark_istanbul_urls,
                    max_url_resolutions=max_ti_resolutions,
                ),
            ),
        ]

        for park_name, fn in tasks:
            try:
                logger.info("Teknopark dizini taranıyor: %s...", park_name)
                park_companies, raw_cnt = fn()
                result.counts_by_park[park_name] = len(park_companies)
                result.raw_seen_by_park[park_name] = raw_cnt
                all_companies.extend(park_companies)
                logger.info(
                    "Teknopark hasadı tamamlandı: %s -> %d hedef Ar-Ge şirketi (incelenen: %d).",
                    park_name,
                    len(park_companies),
                    raw_cnt,
                )
            except Exception as exc:
                result.counts_by_park[park_name] = 0
                result.errors_by_park[park_name] = str(exc)
                logger.warning("Teknopark taraması hata izolasyonuyla atlandı (%s): %s", park_name, exc)

        result.companies = _deduplicate_seeds(all_companies)
        return result


def _deduplicate_seeds(companies: Sequence[SeedCompany]) -> list[SeedCompany]:
    """Aynı domain'e sahip şirketleri tekilleştirir (en yüksek puanlı kaydı tutar) ve
    puanı yüksekten düşüğe sıralar.
    """
    best_by_domain: dict[str, SeedCompany] = {}
    for comp in companies:
        dom = (comp.domain or extract_clean_hostname(comp.url)).strip().lower()
        if not dom:
            continue
        existing = best_by_domain.get(dom)
        if existing is None or comp.relevance_score > existing.relevance_score:
            best_by_domain[dom] = comp

    return sorted(
        best_by_domain.values(),
        key=lambda c: (-c.relevance_score, c.name.lower()),
    )


# ============================================================================
# KALICI YEREL TOHUM HAVUZU YÖNETİCİSİ (`SeedPoolManager`)
# ============================================================================


class SeedPoolManager:
    """`data/seed_companies.json` dosyasını okuyan, birleştiren ve günlük otonom
    pipeline için henüz başvurulmamış taze İstanbul/Gebze teknopark şirketlerini sunan yönetici.
    """

    def __init__(self, seed_file: str | Path = DEFAULT_SEED_POOL_PATH) -> None:
        self.seed_file = Path(seed_file)

    def exists(self) -> bool:
        """Tohum havuzu dosyasının diskte mevcut olup olmadığını döndürür."""
        return self.seed_file.exists() and self.seed_file.is_file()

    def load_seeds(self) -> list[SeedCompany]:
        """`data/seed_companies.json` dosyasındaki tüm geçerli `SeedCompany` kayıtlarını okur."""
        if not self.exists():
            return []
        try:
            raw_data = json.loads(self.seed_file.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Tohum havuzu okunamadı (%s): %s", self.seed_file, exc)
            return []

        raw_list = raw_data.get("companies", []) if isinstance(raw_data, dict) else raw_data
        if not isinstance(raw_list, list):
            return []

        loaded: list[SeedCompany] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            url = _normalize_company_url(str(item.get("url") or ""))
            dom = str(item.get("domain") or extract_clean_hostname(url)).strip().lower()
            if not url or not dom:
                continue
            loaded.append(
                SeedCompany(
                    name=str(item.get("name") or dom).strip(),
                    url=url,
                    domain=dom,
                    technopark=str(item.get("technopark") or "Teknopark").strip(),
                    sector=str(item.get("sector") or "").strip(),
                    relevance_score=int(item.get("relevance_score") or 0),
                    harvested_at=str(item.get("harvested_at") or "").strip(),
                )
            )
        return _deduplicate_seeds(loaded)

    def save_seeds(
        self,
        companies: Sequence[SeedCompany],
        merge_existing: bool = True,
    ) -> list[SeedCompany]:
        """Şirket listesini tekilleştirip `data/seed_companies.json` dosyasına yazar."""
        combined: list[SeedCompany] = list(self.load_seeds()) if merge_existing else []
        combined.extend(companies)
        deduped = _deduplicate_seeds(combined)

        counts_by_park: dict[str, int] = {}
        for comp in deduped:
            counts_by_park[comp.technopark] = counts_by_park.get(comp.technopark, 0) + 1

        payload = {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "total_companies": len(deduped),
            "counts_by_technopark": counts_by_park,
            "companies": [asdict(c) for c in deduped],
        }

        self.seed_file.parent.mkdir(parents=True, exist_ok=True)
        self.seed_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        logger.info(
            "Teknopark tohum havuzu güncellendi: %d benzersiz Ar-Ge şirketi (%s).",
            len(deduped),
            self.seed_file,
        )
        return deduped

    def count(self) -> int:
        """Havuzdaki toplam benzersiz teknopark şirketi sayısını döndürür."""
        return len(self.load_seeds())

    def get_counts_by_technopark(self) -> dict[str, int]:
        """Teknopark bazlı şirket dağılımını döndürür."""
        counts: dict[str, int] = {}
        for comp in self.load_seeds():
            counts[comp.technopark] = counts.get(comp.technopark, 0) + 1
        return counts

    def get_unapplied_candidates(
        self,
        db_manager: DatabaseManager,
        limit: int = 30,
        day_seed: int | None = None,
    ) -> list[SearchResultItem]:
        """60 günlük cooldown'da, manuel ATS kuyruğunda veya bounce listesinde olmayan
        en yüksek öncelikli teknopark şirketlerini `SearchResultItem` olarak döndürür.

        Tier-S (robotik/otonom/AI/savunma/gömülü) şirketler her zaman Tier-A şirketlerin
        önünde tutulur; aynı puan bandı içinde gün bazlı rotasyon uygulanarak her gün
        taze firmalar denenir.
        """
        seeds = self.load_seeds()
        if not seeds or limit <= 0:
            return []

        known_ats_domains = db_manager.get_known_manual_ats_domains()
        bounced_domains = db_manager.get_bounced_domains()

        fresh_tier_s: list[SeedCompany] = []
        fresh_tier_a: list[SeedCompany] = []

        for seed in seeds:
            dom = seed.domain.lower()
            if dom in known_ats_domains or dom in bounced_domains:
                continue
            if db_manager.check_cooldown(company_url=seed.url).in_cooldown:
                continue

            if seed.relevance_score >= 100:
                fresh_tier_s.append(seed)
            else:
                fresh_tier_a.append(seed)

        # Aynı öncelik bandı içinde günlük rotasyon (aynı e-postasız sitelere her gün takılmamak için)
        ordinal = day_seed if day_seed is not None else date.today().toordinal()
        if len(fresh_tier_s) > 1:
            off_s = (ordinal * 5) % len(fresh_tier_s)
            fresh_tier_s = fresh_tier_s[off_s:] + fresh_tier_s[:off_s]
        if len(fresh_tier_a) > 1:
            off_a = (ordinal * 5) % len(fresh_tier_a)
            fresh_tier_a = fresh_tier_a[off_a:] + fresh_tier_a[:off_a]

        ordered = (fresh_tier_s + fresh_tier_a)[:limit]
        return [
            SearchResultItem(
                title=comp.name,
                url=comp.url,
                snippet=(
                    f"{comp.technopark} | {comp.sector} | İstanbul Marmara Ar-Ge Teknoloji"
                ),
                query=f"seed:{comp.technopark}",
            )
            for comp in ordered
        ]
