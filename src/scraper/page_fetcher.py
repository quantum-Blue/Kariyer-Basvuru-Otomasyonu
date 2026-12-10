"""Playwright Headless Sayfa Çekici, HTML Temizleyici ve Dil Tespit Modülü (src/scraper/page_fetcher.py).

Bu modülün amacı:
1. Faz 6'daki Anti-Aggregator filtresinden başarıyla geçen gerçek şirket sitelerinin
   ana sayfasını ve önemli alt sayfalarını (`/kariyer`, `/careers`, `/hakkimizda`,
   `/about`, `/iletisim`, `/contact`) JavaScript render desteğiyle çekmek.
2. **Zombie Process (Hayalet Süreç) Önleme Garantisi (Faz 7 Kritik Kabul Kriteri):**
   Gerçek dünyada bazı şirket siteleri zaman aşımına (`TimeoutError`) uğrayabilir, bozuk SSL
   sertifikası barındırabilir, `HTTP 404 / 500` döndürebilir veya sonsuz yönlendirme döngüsüne
   (`ERR_TOO_MANY_REDIRECTS`) girebilir. Bu modülde açılan her sekme (`page`) ve her tarayıcı
   bağlamı (`context` / `browser`) `try...finally` blokları içinde yönetilir; böylece ne tür bir
   ağ hatası patlarsa patlasın RAM'de asılı kalan (zombie) Chromium süreci oluşmaz!
3. Çekilen ham HTML'den `<script>`, `<style>`, `<noscript>` gürültülerini temizleyip
   görünür şirket metnini, `mailto:` linklerini ve ATS yönlendirme linklerini çıkarmak.
4. Şirketin web sitesi dilini (`TR` veya `EN`) tespit ederek Faz 10'daki çift dilli şablon
   seçimine girdi sağlamaktır.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import re
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from src.rag.chunker import detect_language
from src.scraper.rate_limiter import RateLimiter
from src.utils.logger import get_logger

logger = get_logger(__name__)

# Şirket ana sayfasına girildiğinde taranacak varsayılan alt sayfa yolları
DEFAULT_TARGET_SUBPAGES: tuple[str, ...] = (
    "/kariyer",
    "/careers",
    "/career",
    "/hakkimizda",
    "/about",
    "/about-us",
    "/iletisim",
    "/contact",
)


@dataclass(frozen=True)
class FetchedPage:
    """Tek bir URL'den çekilen sayfanın sonucunu temsil eden veri modeli."""

    url: str
    status_code: int
    title: str
    raw_html: str
    clean_text: str
    links: list[str] = field(default_factory=list)
    ok: bool = True
    error: str = ""


@dataclass(frozen=True)
class CompanyScrapeResult:
    """Bir şirketin ana sayfası ve alt sayfalarının birleştirilmiş kazıma sonucu."""

    base_url: str
    company_name: str
    language: str                                    # 'TR' veya 'EN'
    combined_text: str                               # Hakkımızda + Kariyer + Ana sayfa temiz metni
    combined_html: str                               # E-posta kazıyıcı (Faz 8) için birleşik HTML
    all_links: list[str] = field(default_factory=list)  # ATS tespiti (Faz 9) ve mailto: için tüm linkler
    pages: list[FetchedPage] = field(default_factory=list)


def clean_html_to_text_and_links(raw_html: str, base_url: str = "") -> tuple[str, list[str]]:
    """Ham HTML içerisinden görünmeyen kodları (`<script>`, `<style>` vb.) siler;
    temiz metni ve sayfadaki tüm bağlantıları (`href`) çıkarır.

    Args:
        raw_html: Sayfadan alınan ham HTML kaynak kodu.
        base_url: Göreli linkleri (`/kariyer`) tam URL'ye (`https://sirket.com/kariyer`)
            dönüştürmek için kullanılan kök adres.

    Returns:
        `(temiz_metin, benzersiz_link_listesi)` ikilisi (tuple).
    """
    if not raw_html or not raw_html.strip():
        return "", []

    soup = BeautifulSoup(raw_html, "html.parser")

    # 1. Önce sayfadaki tüm <a href="..."> bağlantılarını topla
    extracted_links: list[str] = []
    seen_links: set[str] = set()

    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue

        # Eğer 'mailto:' ise olduğu gibi koru; göreli yol ise ('/kariyer') base_url ile birleştir
        if href.lower().startswith("mailto:"):
            resolved = href
        elif base_url:
            resolved = urljoin(base_url.rstrip("/") + "/", href)
        else:
            resolved = href

        if resolved not in seen_links:
            seen_links.add(resolved)
            extracted_links.append(resolved)

    # 2. Görünür metni kirleten <script>, <style>, <noscript>, <svg> etiketlerini DOM'dan sök
    for noisy_tag in soup(["script", "style", "noscript", "svg", "iframe", "meta", "link"]):
        noisy_tag.decompose()

    # 3. Kalan görünür metni çıkar ve fazla boşlukları standartlaştır
    raw_text = soup.get_text(separator="\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw_text.splitlines()]
    non_empty_lines = [line for line in lines if line]
    clean_text = "\n".join(non_empty_lines)

    return clean_text, extracted_links


def _normalize_base_origin(url: str) -> str:
    """Verilen bir URL'den kök şema + domain adresini (`https://sirket.com`) döndürür."""
    target = url.strip()
    if "://" not in target:
        target = "https://" + target
    parsed = urlparse(target)
    return f"{parsed.scheme}://{parsed.netloc}"


_GENERIC_TITLE_SEGMENTS: frozenset[str] = frozenset(
    {
        "home",
        "home page",
        "homepage",
        "anasayfa",
        "ana sayfa",
        "kariyer",
        "careers",
        "career",
        "hakkımızda",
        "hakkimizda",
        "about",
        "about us",
        "iletişim",
        "iletisim",
        "contact",
        "contact us",
        "welcome",
        "hoşgeldiniz",
        "hosgeldiniz",
        "teknoloji",
        "technology",
        "ürünler",
        "products",
        "ar-ge",
        "arge",
        "r&d",
        "gömülü sistemler",
        "embedded systems",
        "otonom sistemler",
        "autonomous systems",
    }
)


def _extract_clean_company_name(raw_title: str, origin: str) -> str:
    """Sayfa başlığından ('AR-GE - Gömülü Sistemler - A-Group' veya 'Autonomous Mobile Robots | Rovion Robotics')
    kelime içi tireleri ('AR-GE', 'A-Group') bölmeden jenerik sekme kelimelerini atlayıp
    alan adı köküyle örtüşen gerçek şirket adını çıkarır.
    """
    fallback_host = urlparse(origin).netloc.removeprefix("www.")
    if not raw_title or not raw_title.strip():
        return fallback_host

    # Kelime içi tireleri ('AR-GE', 'A-Group') bölmemek için yalnızca boşluklu ayırıcılardan veya | / – / — karakterlerinden böl
    parts = [p.strip() for p in re.split(r"\s*[|–—•]\s*|\s+[\-:]\s+", raw_title) if p.strip()]
    if not parts:
        return fallback_host

    # 1. Öncelik: Alan adı köküyle (örn. 'a-group' -> 'agroup', 'rovionrobotics' -> 'rovion')
    #    örtüşen başlık parçasını seç
    domain_stem = fallback_host.split(".")[0].lower()
    for remove_suffix in ("robotics", "robotik", "teknoloji", "tech", "otomasyon"):
        if domain_stem.endswith(remove_suffix) and len(domain_stem) > len(remove_suffix) + 2:
            domain_stem = domain_stem[: -len(remove_suffix)]
            break

    compact_stem = re.sub(r"[^a-z0-9]", "", domain_stem)
    if len(compact_stem) >= 3:
        for part in parts:
            if part.lower() in _GENERIC_TITLE_SEGMENTS:
                continue
            compact_part = re.sub(r"[^a-z0-9]", "", part.lower())
            if compact_stem in compact_part:
                return part

    # 2. Öncelik: Jenerik olmayan ilk anlamlı başlık parçasını seç
    for part in parts:
        if part.lower() not in _GENERIC_TITLE_SEGMENTS and len(part) >= 2:
            return part

    return fallback_host


# Ana sayfadan otomatik keşfedilecek iç link yolları için anahtar kelimeler
_INTERNAL_DISCOVERY_KEYWORDS: tuple[str, ...] = (
    "kariyer",
    "career",
    "insan-kaynak",
    "insankaynak",
    "jobs",
    "join",
    "iletisim",
    "iletişim",
    "contact",
    "bize-ulas",
    "hakkimizda",
    "hakkımızda",
    "about",
    "kurumsal",
)


def _discover_priority_internal_links(
    links: Sequence[str],
    origin: str,
    max_links: int = 4,
) -> list[str]:
    """Ana sayfada gerçekten var olan `/tr/kariyer`, `/tr/iletisim`, `/insan-kaynaklari`
    gibi kurumsal iç linkleri tespit ederek kör 404 denemelerini azaltır.
    """
    origin_host = urlparse(origin).netloc.lower().removeprefix("www.")
    if not origin_host:
        return []

    scored: list[tuple[int, str]] = []
    seen: set[str] = set()
    for raw_link in links:
        if not isinstance(raw_link, str) or not raw_link.startswith(("http://", "https://")):
            continue
        parsed = urlparse(raw_link)
        link_host = (parsed.netloc or "").lower().removeprefix("www.")
        if link_host != origin_host:
            continue
        path_lower = (parsed.path or "").lower().rstrip("/")
        if not path_lower or path_lower.endswith((".pdf", ".jpg", ".png", ".zip", ".svg")):
            continue
        clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
        norm = clean_url.lower()
        if norm in seen:
            continue

        # Kariyer/İK linklerine en yüksek, iletişim ve hakkımızda linklerine ikinci öncelik ver
        priority = 0
        if any(k in path_lower for k in ("kariyer", "career", "jobs", "join", "insan-kaynak")):
            priority = 3
        elif any(k in path_lower for k in ("iletisim", "iletişim", "contact", "bize-ulas")):
            priority = 2
        elif any(k in path_lower for k in ("hakkimizda", "hakkımızda", "about", "kurumsal")):
            priority = 1

        if priority > 0:
            seen.add(norm)
            scored.append((priority, clean_url))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [url for _, url in scored[:max_links]]


class PlaywrightPageFetcher:
    """Playwright tabanlı, hız sınırlayıcılı ve zombie process korumalı asenkron sayfa çekici."""

    def __init__(
        self,
        timeout_ms: int = 20000,
        rate_limiter: RateLimiter | None = None,
        target_subpages: Sequence[str] | None = None,
        user_agent: str | None = None,
        fast_fail_on_network_error: bool = False,
        discover_internal_links: bool = False,
    ) -> None:
        if timeout_ms <= 0:
            raise ValueError(f"timeout_ms pozitif olmalıdır, alınan: {timeout_ms}")

        self.timeout_ms = timeout_ms
        self.rate_limiter = rate_limiter or RateLimiter()
        self.target_subpages = list(
            target_subpages if target_subpages is not None else DEFAULT_TARGET_SUBPAGES
        )
        self.user_agent = user_agent or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
        self.fast_fail_on_network_error = bool(fast_fail_on_network_error)
        self.discover_internal_links = bool(discover_internal_links)

    async def fetch_single_page(
        self,
        url: str,
        browser_context: Any,
    ) -> FetchedPage:
        """Verilen tarayıcı bağlamı (`browser_context`) üzerinde yeni bir sekme açar,
        sayfayı çeker ve hata oluşsa dahi sekmeyi `finally` bloğunda KESİN OLARAK kapatır.

        Args:
            url: Çekilecek sayfa URL'si.
            browser_context: Playwright `BrowserContext` (veya testlerdeki mock context) nesnesi.

        Returns:
            Başarı veya hata bilgisini taşıyan `FetchedPage` nesnesi.
        """
        await self.rate_limiter.wait()

        page = None
        try:
            page = await browser_context.new_page()
            response = await page.goto(
                url,
                timeout=self.timeout_ms,
                wait_until="domcontentloaded",
            )

            status_code = int(getattr(response, "status", 200)) if response is not None else 200
            if status_code >= 400:
                logger.debug("Sayfa HTTP %d döndürdü, atlanıyor: %s", status_code, url)
                return FetchedPage(
                    url=url,
                    status_code=status_code,
                    title="",
                    raw_html="",
                    clean_text="",
                    links=[],
                    ok=False,
                    error=f"HTTP {status_code}",
                )

            raw_html = await page.content()
            title = (await page.title()).strip() if hasattr(page, "title") else ""
            clean_text, links = clean_html_to_text_and_links(raw_html, base_url=url)

            return FetchedPage(
                url=url,
                status_code=status_code,
                title=title,
                raw_html=raw_html,
                clean_text=clean_text,
                links=links,
                ok=True,
            )
        except Exception as exc:
            # Timeout, SSL hatası (ERR_CERT_*) veya sonsuz yönlendirme (ERR_TOO_MANY_REDIRECTS)
            # durumlarında sistemi çökertme; hatayı kaydet ve ok=False döndür
            logger.warning("Sayfa çekilirken hata oluştu (%s): %s", url, exc)
            return FetchedPage(
                url=url,
                status_code=0,
                title="",
                raw_html="",
                clean_text="",
                links=[],
                ok=False,
                error=str(exc),
            )
        finally:
            # ZOMBIE PROCESS KORUMASI: Sekme (page) ne olursa olsun kapatılır!
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass

    async def fetch_company_site(
        self,
        entry_url: str,
        browser_context: Any | None = None,
    ) -> CompanyScrapeResult:
        """Bir şirketin giriş URL'sini ve sayfa içinde keşfedilen `/kariyer`, `/hakkimizda`,
        `/iletisim` alt sayfalarını çekerek tek bir `CompanyScrapeResult` altında birleştirir.

        Nasıl Çalışır?
        1. Eğer dışarıdan bir `browser_context` verilmemişse gerçek Playwright Chromium headless
           tarayıcısını açar ve fonksiyon bittiğinde `finally` bloğunda tarayıcıyı tamamen kapatır.
        2. Önce giriş sayfasını (`entry_url`) çeker.
        3. Sayfa içindeki linklerden veya standart `target_subpages` listesinden şirketin
           kariyer/hakkımızda/iletişim alt sayfalarını ziyaret eder.
        4. Toplanan tüm görünür metinlerden şirketin dilini (`TR` veya `EN`) tespit eder.
        """
        if browser_context is not None:
            return await self._scrape_with_context(entry_url, browser_context)

        # Gerçek Playwright tarayıcısını güvenli bağlam (context manager + finally) içinde çalıştır
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent=self.user_agent,
                ignore_https_errors=False,
            )
            try:
                return await self._scrape_with_context(entry_url, context)
            finally:
                try:
                    await context.close()
                finally:
                    await browser.close()

    async def _scrape_with_context(
        self,
        entry_url: str,
        context: Any,
    ) -> CompanyScrapeResult:
        """Verilen tarayıcı bağlamını kullanarak ana sayfa ve alt sayfaları gezer."""
        origin = _normalize_base_origin(entry_url)
        visited_urls: set[str] = set()
        successful_pages: list[FetchedPage] = []

        # 1. Giriş sayfasını çek
        clean_entry = entry_url.rstrip("/")
        visited_urls.add(clean_entry.lower())
        main_page = await self.fetch_single_page(clean_entry, context)
        if main_page.ok:
            successful_pages.append(main_page)
        elif self.fast_fail_on_network_error and main_page.status_code == 0:
            # Sunucu DNS/bağlantı/timeout hatası verdiyse 8 alt sayfada boşuna 160 sn harcama!
            logger.debug(
                "Ana sayfa ağ hatası nedeniyle hızlı atlandı (fast-fail): %s (%s)",
                clean_entry,
                main_page.error,
            )
            return CompanyScrapeResult(
                base_url=origin,
                company_name=urlparse(origin).netloc.removeprefix("www."),
                language="EN",
                combined_text="",
                combined_html="",
                all_links=[],
                pages=[],
            )

        # 2. Alt sayfaları oluştur: Gerçek iç link keşfi etkinse önce ana sayfadaki gerçek
        #    kariyer/iletişim/hakkımızda linklerini gez, ardından standart alt sayfaları dene
        candidate_sub_urls: list[str] = []
        if self.discover_internal_links and main_page.ok:
            candidate_sub_urls.extend(
                _discover_priority_internal_links(main_page.links, origin, max_links=4)
            )
            # İç linklerden zaten kariyer/iletişim bulunduysa sadece en kritik fallback yollarını ekle
            fallback_paths = (
                self.target_subpages[:4] if len(candidate_sub_urls) >= 2 else self.target_subpages
            )
            for sub_path in fallback_paths:
                candidate_sub_urls.append(f"{origin.rstrip('/')}/{sub_path.lstrip('/')}".rstrip("/"))
            # Hız optimizasyonu: Şirket başına maksimum 6 alt sayfa ziyareti
            candidate_sub_urls = candidate_sub_urls[:6]
        else:
            for sub_path in self.target_subpages:
                candidate_sub_urls.append(f"{origin.rstrip('/')}/{sub_path.lstrip('/')}".rstrip("/"))

        for sub_url in candidate_sub_urls:
            if sub_url.lower() in visited_urls:
                continue
            visited_urls.add(sub_url.lower())

            sub_page = await self.fetch_single_page(sub_url, context)
            if sub_page.ok and sub_page.clean_text:
                successful_pages.append(sub_page)

        # 3. Çekilen tüm sayfaların metinlerini, HTML'lerini ve linklerini birleştir
        combined_text = "\n\n".join(p.clean_text for p in successful_pages if p.clean_text).strip()
        combined_html = "\n".join(p.raw_html for p in successful_pages if p.raw_html)

        all_links: list[str] = []
        seen_links: set[str] = set()
        for p in successful_pages:
            for link in p.links:
                if link not in seen_links:
                    seen_links.add(link)
                    all_links.append(link)

        # Şirket adını ilk başarılı sayfanın başlığından veya alan adından çıkar
        company_name = (
            _extract_clean_company_name(successful_pages[0].title, origin)
            if successful_pages and successful_pages[0].title
            else urlparse(origin).netloc.removeprefix("www.")
        )

        # Şirketin dilini ('TR' veya 'EN') birleşik metin üzerinden tespit et
        detected_lang = detect_language(combined_text) if combined_text else "EN"

        return CompanyScrapeResult(
            base_url=origin,
            company_name=company_name,
            language=detected_lang,
            combined_text=combined_text,
            combined_html=combined_html,
            all_links=all_links,
            pages=successful_pages,
        )

