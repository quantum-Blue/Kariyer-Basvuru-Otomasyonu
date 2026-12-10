"""Sektörel Uygunluk, Perakende/E-Ticaret Koruması ve Coğrafi Önceliklendirme Modülü
(src/filter/relevance_filter.py).

Bu modülün amacı:
1. **Perakende / E-Ticaret / Distribütör Tuzağını Engellemek:**
   Çim biçme robotu satan e-ticaret siteleri (`Cimrobotu`), robot süpürge mağazaları veya
   sadece hazır servis robotu distribütörlüğü yapan ticari satış siteleri yerine gerçekten
   **Ar-Ge, yazılım, robotik, otonom sistemler, gömülü sistemler, bilgisayarlı görü veya
   endüstriyel otomasyon mühendisliği** yapan şirketleri hedeflemek.
2. **Sektör Dışı Site / ATS Koruması:**
   `jobs.lever.co/dnb` (kredi derecelendirme kurumu) gibi robotik/yazılım dışı sitelerin
   hem otomatik mail listesine hem de `--manual-list` ATS kuyruğuna girmesini önlemek.
3. **Coğrafi Önceliklendirme (`RegionTier`):**
   Adayın hedef önceliğine göre şirketleri sınıflandırmak:
   - `ISTANBUL_MARMARA`: İstanbul (tüm ilçeler, Teknopark İstanbul, İTÜ ARI, YTÜ Teknopark)
     ve yakın çevre Marmara sanayi/teknoloji koridoru (Kocaeli, Gebze, Bilişim Vadisi, GOSB,
     Bursa, Sakarya, Tekirdağ, Yalova).
   - `GLOBAL_REMOTE`: Türkiye / EMEA / Avrupa'dan uzaktan (remote) mühendis kabul eden
     yabancı robotik, otonom sistemler ve yapay zekâ şirketleri.
   - `TURKEY_OTHER`: Türkiye'deki diğer teknoloji merkezleri (Ankara, İzmir, Eskişehir vb.).
   - `GLOBAL_OTHER`: Diğer yabancı teknoloji şirketleri.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from src.utils.logger import get_logger

logger = get_logger(__name__)


class RegionTier(str, Enum):
    """Şirketin coğrafi öncelik sınıfı."""

    ISTANBUL_MARMARA = "ISTANBUL_MARMARA"  # 1. Öncelik: İstanbul ve Marmara yakın çevresi
    GLOBAL_REMOTE = "GLOBAL_REMOTE"        # 2. Öncelik: Yabancı Remote (EMEA / Avrupa / Türkiye)
    TURKEY_OTHER = "TURKEY_OTHER"          # 3. Öncelik: Türkiye geneli diğer şehirler
    GLOBAL_OTHER = "GLOBAL_OTHER"          # 4. Öncelik: Diğer yabancı teknoloji şirketleri
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class RelevanceAssessment:
    """Bir şirket sitesinin sektörel uygunluk ve coğrafi bölge değerlendirme raporu."""

    is_relevant: bool
    region_tier: RegionTier
    priority_score: int          # Yüksek puan = önce işlenir (İstanbul/Marmara & Remote önde)
    matched_tech_terms: list[str]
    reason: str


# Gerçek mühendislik / Ar-Ge / yazılım / robotik üretimi sinyalleri
_STRONG_RD_ENGINEERING_TERMS: tuple[str, ...] = (
    "ar-ge",
    "arge",
    "r&d",
    "ros 2",
    "ros2",
    "slam",
    "lidar",
    "fast-lio",
    "rtab-map",
    "navigation2",
    "nav2",
    "gömülü",
    "embedded",
    "firmware",
    "bilgisayarlı görü",
    "görüntü işleme",
    "computer vision",
    "yapay zeka",
    "yapay zekâ",
    "artificial intelligence",
    "machine learning",
    "deep learning",
    "derin öğrenme",
    "algoritma",
    "algorithm",
    "sensör füzyonu",
    "sensor fusion",
    "otonom sürüş",
    "otonom mobil robot",
    "autonomous mobile robot",
    "autonomous vehicle",
    "autonomous drone",
    "insansız hava",
    "insansız kara",
    "insansız deniz",
    "insansız su altı",
    "unmanned",
    "uav",
    "auv",
    "ugv",
    "amr",
    "agv",
    "iha",
    "si̇ha",
    "siha",
    "yazılım geliştirme",
    "software engineering",
    "robotics engineer",
    "robotik yazılım",
    "savunma sanayi",
    "savunma teknolojileri",
    "defense systems",
    "defence systems",
    "px4",
    "ardupilot",
    "gazebo",
    "c++",
    "python",
    "jetson",
    "fpga",
    "stm32",
)

# Genel teknoloji / robotik / otomasyon bağlam terimleri
_GENERAL_SECTOR_TERMS: tuple[str, ...] = (
    "robotik",
    "robotics",
    "otonom",
    "autonomous",
    "otomasyon",
    "automation",
    "mühendislik",
    "engineering",
    "yazılım",
    "software",
    "mekatronik",
    "mechatronics",
    "havacılık",
    "aerospace",
    "simülasyon",
    "simulation",
    "savunma",
    "teknoloji",
    "technology",
    "robot",
    "drone",
)

# Tüketici perakende / e-ticaret mağazası (üretici değil, sadece satıcı) sinyalleri
_CONSUMER_RETAIL_SIGNALS: tuple[str, ...] = (
    "sepete ekle",
    "sepetiniz boş",
    "hemen satın al",
    "kargo bedava",
    "ücretsiz kargo",
    "havale fiyatı",
    "taksit seçenekleri",
    "çim biçme robotu",
    "robot çim biçme",
    "robot süpürge",
    "akıllı süpürge",
    "robot mop",
    "add to cart",
    "shopping cart",
    "free shipping",
    "yetkili satıcı",
    "yetkili bayi",
    "türkiye distribütörü",
)

# İstanbul ve Marmara yakın çevre coğrafi belirteçleri
_ISTANBUL_MARMARA_TOKENS: tuple[str, ...] = (
    "istanbul",
    "i̇stanbul",
    "teknopark istanbul",
    "itü ari",
    "itu ari",
    "arı teknokent",
    "ytü teknopark",
    "yıldız teknopark",
    "boğaziçi teknopark",
    "marmara teknokent",
    "kadıköy",
    "pendik",
    "tuzla",
    "ümraniye",
    "ataşehir",
    "maslak",
    "sarıyer",
    "levent",
    "beşiktaş",
    "şişli",
    "başakşehir",
    "kartal",
    "maltepe",
    "kurtköy",
    "ikitelli",
    "kocaeli",
    "gebze",
    "bilişim vadisi",
    "gosb",
    "tosb",
    "çayırova",
    "dilovası",
    "izmit",
    "bursa",
    "nilüfer",
    "ulutek",
    "sakarya",
    "tekirdağ",
    "çorlu",
    "çerkezköy",
    "yalova",
    "+90 212",
    "+90 (212)",
    "0212",
    "0 212",
    "+90 216",
    "+90 (216)",
    "0216",
    "0 216",
    "+90 262",
    "0262",
    "+90 224",
    "0224",
    "+90 264",
    "+90 282",
)

_TURKEY_OTHER_TOKENS: tuple[str, ...] = (
    "ankara",
    "odtü",
    "metu",
    "bilkent",
    "hacettepe",
    "izmir",
    "i̇zmir",
    "eskişehir",
    "denizli",
    "konya",
    "kayseri",
    "antalya",
    "türkiye",
    "turkey",
    "+90 312",
    "+90 232",
)

_REMOTE_GLOBAL_TOKENS: tuple[str, ...] = (
    "remote",
    "work from anywhere",
    "distributed team",
    "remote-first",
    "remote friendly",
    "emea",
    "europe",
    "hybrid",
    "global team",
)


def _normalize_tr(text: str) -> str:
    return (text or "").replace("İ", "i").replace("I", "ı").lower().replace("i\u0307", "i")


def detect_region_tier(
    text: str,
    url: str = "",
    language: str = "TR",
) -> RegionTier:
    """Şirket metni, URL'si ve diline bakarak coğrafi öncelik sınıfını (`RegionTier`) belirler."""
    blob = _normalize_tr(f"{text} {url}")
    url_lower = (url or "").lower()

    if any(tok in blob for tok in _ISTANBUL_MARMARA_TOKENS):
        return RegionTier.ISTANBUL_MARMARA

    is_tr_domain = url_lower.endswith(".tr") or ".tr/" in url_lower
    if language.upper() == "TR" or is_tr_domain or any(tok in blob for tok in _TURKEY_OTHER_TOKENS):
        # Yabancı bir şirket Türkiye remote ilanı açtıysa GLOBAL_REMOTE olarak işaretle
        if language.upper() == "EN" and not is_tr_domain and any(r in blob for r in _REMOTE_GLOBAL_TOKENS):
            return RegionTier.GLOBAL_REMOTE
        return RegionTier.TURKEY_OTHER

    if any(r in blob for r in _REMOTE_GLOBAL_TOKENS):
        return RegionTier.GLOBAL_REMOTE

    return RegionTier.GLOBAL_OTHER if language.upper() == "EN" else RegionTier.UNKNOWN


def score_candidate_snippet_priority(title: str, url: str, snippet: str, query: str = "") -> int:
    """Henüz siteye girmeden (arama sonucu aşamasında) şirket adaylarını önceliklendirir.
    İstanbul / Marmara şirketleri en üste, ardından Yabancı Remote (EMEA/Türkiye) ve
    diğer Türkiye şirketleri sıralanır.
    """
    blob = _normalize_tr(f"{title} {url} {snippet} {query}")
    score = 0

    # 1. İstanbul & yakın çevre (Marmara teknoloji koridoru) en yüksek öncelik
    if any(tok in blob for tok in _ISTANBUL_MARMARA_TOKENS):
        score += 100

    # 2. Yabancı şirketlerin Remote / EMEA / Türkiye fırsatları
    if any(tok in blob for tok in _REMOTE_GLOBAL_TOKENS):
        score += 65

    # 3. Güçlü Ar-Ge / Robotik / SLAM / ROS 2 sinyalleri
    strong_hits = sum(1 for tok in _STRONG_RD_ENGINEERING_TERMS if tok in blob)
    score += min(strong_hits * 15, 45)

    # 4. Türkiye alan adı bonusu
    if ".com.tr" in url.lower() or ".tr/" in url.lower():
        score += 20

    # 5. Perakende / e-ticaret sinyali varsa puan kır
    retail_hits = sum(1 for tok in _CONSUMER_RETAIL_SIGNALS if tok in blob)
    score -= retail_hits * 40

    return score


def evaluate_company_relevance(
    company_name: str,
    company_url: str,
    combined_text: str,
    language: str = "TR",
) -> RelevanceAssessment:
    """Kazınan bir şirket sitesinin gerçekten mühendislik/robotik/otonom sistemler sektöründe
    olup olmadığını (perakende e-ticaret mağazası veya alakasız sektör olmadığını) denetler.
    """
    blob = _normalize_tr(f"{company_name} {company_url} {combined_text}")
    region = detect_region_tier(combined_text, url=company_url, language=language)

    region_bonus = {
        RegionTier.ISTANBUL_MARMARA: 100,
        RegionTier.GLOBAL_REMOTE: 70,
        RegionTier.TURKEY_OTHER: 40,
        RegionTier.GLOBAL_OTHER: 25,
        RegionTier.UNKNOWN: 10,
    }[region]

    strong_matches = [tok for tok in _STRONG_RD_ENGINEERING_TERMS if tok in blob]
    general_matches = [tok for tok in _GENERAL_SECTOR_TERMS if tok in blob]
    retail_matches = [tok for tok in _CONSUMER_RETAIL_SIGNALS if tok in blob]

    # 1. Tüketici Perakende / E-Ticaret Mağazası Koruması (Örn: Cimrobotu, robot süpürge mağazası)
    #    Eğer sayfada 2+ e-ticaret/perakende kalıbı ('sepete ekle', 'çim biçme robotu', 'kargo bedava' vb.)
    #    varsa ve güçlü Ar-Ge/yazılım sinyali (ROS, SLAM, Ar-Ge, gömülü, yazılım geliştirme vb.) YOKSA ele!
    if len(retail_matches) >= 2 and len(strong_matches) == 0:
        reason = (
            f"Perakende/e-ticaret veya distribütör sitesi tespit edildi "
            f"(sinyaller: {retail_matches[:3]}, Ar-Ge sinyali yok) -> SKIP_IRRELEVANT."
        )
        logger.info("Şirket uygunluk filtresine takıldı (%s): %s", company_name, reason)
        return RelevanceAssessment(
            is_relevant=False,
            region_tier=region,
            priority_score=0,
            matched_tech_terms=[],
            reason=reason,
        )

    # 2. Yeterli içerik kazınmışsa (en az 250 karakter) ve HİÇBİR teknik/robotik/mühendislik
    #    terimi geçmiyorsa (örn. finans/kredi sitesi, haber, genel kurumsal site) -> Ele!
    text_len = len((combined_text or "").strip())
    if text_len >= 250 and not strong_matches and not general_matches:
        reason = (
            "Sayfa içeriğinde robotik, otonom sistemler, yapay zekâ veya yazılım mühendisliği "
            "ile ilgili hiçbir teknik sinyal bulunamadı -> SKIP_IRRELEVANT."
        )
        logger.info("Şirket sektör dışı olarak elendi (%s): %s", company_name, reason)
        return RelevanceAssessment(
            is_relevant=False,
            region_tier=region,
            priority_score=0,
            matched_tech_terms=[],
            reason=reason,
        )

    all_matched = strong_matches[:5] or general_matches[:5]
    score = region_bonus + len(strong_matches) * 10 + len(general_matches) * 2
    return RelevanceAssessment(
        is_relevant=True,
        region_tier=region,
        priority_score=score,
        matched_tech_terms=all_matched,
        reason=f"Uygun teknoloji/mühendislik şirketi (Bölge: {region.value}).",
    )
