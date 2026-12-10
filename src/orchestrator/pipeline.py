"""Hata İzolasyonlu Ana Orkestratör (Pipeline Engine) Modülü (src/orchestrator/pipeline.py).

Bu modülün amacı:
1. Faz 1'den Faz 13'e kadar geliştirilen tüm alt sistemleri (`DorkQueryBuilder` ->
   `SearchEngineClient` -> `DomainFilter` -> `PlaywrightPageFetcher` -> `DecisionTreeEngine` ->
   `DatabaseManager` -> `PromptBuilder` -> `GeminiLLMClient` -> `EmailSender`) gevşek bağlı
   (loosely coupled) ve test edilebilir bir mimariyle tek bir akışta (`AutonomousPipeline`)
   birleştirmek.
2. **Şirket Bazlı Hata İzolasyonu (Fault Isolation — Faz 14 Kritik Kabul Kriteri):**
   Gerçek dünyada web kazıma ve otomasyon sırasında 10 şirketten 3.sünde beklenmeyen bir
   DOM bozukluğu, kodlama (encoding) hatası veya çalışma zamanı istisnası (`Exception`)
   patlayabilir. Bu orkestratör her şirketi bağımsız bir `try...except Exception:` zırhı
   içinde işler; 3. şirkette hata patlarsa bunu loglar, rapora `ISOLATED_ERROR` olarak yazar
   ve **4. şirketten çalışmaya kesintisiz devam eder!**
3. **Maliyet ve Kota Optimizasyonu (Erken Cooldown Kontrolü & Limit Durdurma):**
   - Bir şirket için e-posta gönderim kararı (`SEND_EMAIL` / `SEND_EMAIL_LOW_PRIORITY`)
     çıktığında, **LLM çağrısı yapmadan önce** SQLite üzerinden 30 gün kuralı (`check_cooldown`)
     kontrol edilir. Böylece cooldown içindeki şirketler için gereksiz yere Gemini API kotası
     harcanmaz!
   - Günlük gönderim kotası (`QUOTA_EXCEEDED`) veya kullanıcının belirlediği oturum limiti
     (`max_applications` / `--limit`) dolduğunda döngü erken ve temiz biçimde sonlandırılır.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from src.config.settings import AppSettings, EnvConfig, load_settings
from src.database.db_manager import ApplicationStatus, DatabaseManager
from src.filter.ats_detector import ATSDetector
from src.filter.decision_tree import DecisionTreeEngine, RoutingAction
from src.filter.relevance_filter import (
    evaluate_company_relevance,
    score_candidate_snippet_priority,
)
from src.generator.llm_client import GeminiLLMClient
from src.generator.prompt_builder import PromptBuilder
from src.generator.template_manager import CandidateLinks
from src.mailer.bounce_checker import sync_gmail_bounces
from src.mailer.email_sender import EmailSender, SendOutcome, SMTPConfig
from src.mailer.email_verifier import (
    EmailDeliverabilityVerifier,
    select_first_deliverable_email,
)
from src.rag.vector_store import VectorStoreManager
from src.reporting.digest_mailer import build_daily_digest_email, send_digest_email
from src.reporting.report_exporter import CsvExportResult, export_all_reports_to_csv
from src.scraper.domain_filter import DomainFilter, extract_clean_hostname
from src.scraper.email_extractor import EmailExtractor
from src.scraper.page_fetcher import PlaywrightPageFetcher
from src.scraper.query_builder import DEFAULT_DORK_EXCLUDED_DOMAINS, build_dork_queries
from src.scraper.rate_limiter import RateLimiter
from src.scraper.search_engine import SearchEngineClient
from src.scraper.technopark_harvester import DEFAULT_SEED_POOL_PATH, SeedPoolManager
from src.utils.logger import get_logger

logger = get_logger(__name__)

# Kullanıcı özel anahtar kelime vermezse kullanılacak varsayılan niş uzmanlık kelimeleri
DEFAULT_PIPELINE_KEYWORDS: tuple[str, ...] = (
    "ROS 2",
    "SLAM",
    "Otonom Sistemler",
    "Bilgisayarlı Görü",
)

# Günlük tam otonom modda (keywords=None) rotasyonla taranacak zengin İstanbul & Marmara
# (Kocaeli, Gebze, Bilişim Vadisi, Teknopark İstanbul, İTÜ ARI, Bursa, Sakarya, Tekirdağ) havuzu:
ISTANBUL_MARMARA_DISCOVERY_PROFILES: tuple[tuple[str, str], ...] = (
    ("otonom mobil robot AMR AGV üreticisi", "İstanbul Kocaeli"),
    ("insansız hava aracı otonom yazılım şirketi", "İstanbul"),
    ("ROS 2 otonom robotik yazılım firması", "İstanbul Teknopark"),
    ("SLAM LiDAR navigasyon robotik Ar-Ge", "İstanbul Gebze"),
    ("yapay zeka görüntü işleme savunma yazılım şirketi", "İstanbul"),
    ("gömülü sistemler robotik yazılım Ar-Ge firması", "İstanbul Gebze"),
    ("endüstriyel robot otomasyon görüntü işleme şirketi", "Bursa Kocaeli"),
    ("otonom araç sürüş algoritmaları teknoloji şirketi", "İstanbul Bilişim Vadisi"),
    ("insansız kara deniz su altı aracı Ar-Ge şirketi", "İstanbul Kocaeli"),
    ("mekatronik robotik sistem entegrasyonu firması", "İstanbul Sakarya"),
    ("bilgisayarlı görü derin öğrenme mühendislik firması", "İstanbul Teknopark"),
    ("robotik kol endüstriyel otomasyon şirketi", "Tekirdağ İstanbul Bursa"),
)

# Türkiye'den / EMEA bölgesinden uzaktan (Remote) çalışmaya açık yabancı robotik/otonom şirket havuzu:
FOREIGN_REMOTE_DISCOVERY_PROFILES: tuple[tuple[str, str], ...] = (
    ("robotics software platform ROS 2 company", "Europe remote"),
    ("autonomous mobile robot company LiDAR SLAM", "Europe remote"),
    ("computer vision robotics autonomous startup", "EMEA remote"),
    ("site:jobs.ashbyhq.com robotics autonomous", "remote"),
    ("autonomous drone UAV robotics software company", "Europe remote"),
)


def build_rotating_discovery_queries(
    location: str = "İstanbul",
    intent: str = "kariyer",
    include_remote_global: bool = True,
    excluded_domains: Sequence[str] | None = None,
    day_seed: int | None = None,
    max_local_queries: int = 7,
    max_remote_queries: int = 3,
) -> list[str]:
    """Günlük otonom çalışmalarda her gün aynı 10 şirkete takılmamak için İstanbul/Marmara
    odaklı ve yabancı Remote (EMEA/Avrupa) odaklı geniş bir sorgu planı üretir.

    Güne göre (`day_seed`) başlangıç sırası kaydırılır; böylece 60 günlük cooldown süresi
    boyunca her gün yeni şirketler keşfedilerek günlük 10 başvuru hedefine ulaşılır.
    """
    seed = day_seed if day_seed is not None else date.today().toordinal()
    queries: list[str] = []

    # 1. İstanbul & Marmara yakın çevre havuzundan günlük rotasyonlu seçim
    local_pool = list(ISTANBUL_MARMARA_DISCOVERY_PROFILES)
    offset = seed % len(local_pool)
    rotated_local = local_pool[offset:] + local_pool[:offset]

    custom_loc = (location or "").strip()
    is_custom_non_default_city = bool(
        custom_loc and custom_loc.lower() not in ("istanbul", "i̇stanbul", "türkiye", "turkiye")
    )

    for kw, default_loc in rotated_local[:max_local_queries]:
        target_loc = custom_loc if is_custom_non_default_city else default_loc
        queries.extend(
            build_dork_queries(
                keywords=[kw],
                location=target_loc,
                intent=intent,
                excluded_domains=excluded_domains,
            )
        )

    # 2. Yabancı şirketlerin Türkiye / EMEA Remote robotik fırsatları
    if include_remote_global:
        remote_pool = list(FOREIGN_REMOTE_DISCOVERY_PROFILES)
        r_offset = seed % len(remote_pool)
        rotated_remote = remote_pool[r_offset:] + remote_pool[:r_offset]
        for r_kw, r_loc in rotated_remote[:max_remote_queries]:
            queries.extend(
                build_dork_queries(
                    keywords=[r_kw],
                    location=r_loc,
                    intent="",
                    excluded_domains=excluded_domains,
                )
            )

    return queries


@dataclass(frozen=True)
class CompanyProcessReport:
    """Orkestratörün tek bir şirket için yürüttüğü sürecin özet raporu."""

    company_name: str
    company_url: str
    language: str = "TR"
    routing_action: str = ""
    target_email: str = ""
    ats_url: str = ""
    status: str = ""          # 'SENT', 'DRY_RUN', 'MANUAL_ATS', 'COOLDOWN_SKIPPED', 'SKIP_NO_EMAIL', 'SKIP_INVALID_MX', 'SKIP_IRRELEVANT', 'FAILED', 'ISOLATED_ERROR'
    used_fallback_template: bool = False
    detail: str = ""
    region_tier: str = ""


@dataclass
class PipelineRunSummary:
    """Tüm orkestrasyon çalışmasının CLI'da (`rich` tablosunda) gösterilecek genel özeti."""

    dry_run: bool = True
    queries_executed: list[str] = field(default_factory=list)
    total_search_results: int = 0
    filtered_aggregator_count: int = 0
    valid_company_candidates: int = 0
    sent_count: int = 0
    dry_run_count: int = 0
    manual_ats_count: int = 0
    cooldown_skipped_count: int = 0
    skipped_no_email_count: int = 0
    skipped_invalid_mx_count: int = 0
    skipped_irrelevant_count: int = 0
    bounces_synced_count: int = 0
    failed_send_count: int = 0
    isolated_errors: int = 0
    quota_reached: bool = False
    seed_candidates_loaded: int = 0
    csv_exported_path: str = ""
    digest_email_sent: bool = False
    company_reports: list[CompanyProcessReport] = field(default_factory=list)


class AutonomousPipeline:
    """Tüm keşif, filtreleme, karar ağacı, RAG+LLM üretim ve güvenli gönderim katmanlarını
    şirket bazlı hata izolasyonuyla yöneten ana orkestratör sınıfı.
    """

    def __init__(
        self,
        db_manager: DatabaseManager,
        search_client: SearchEngineClient,
        domain_filter: DomainFilter,
        page_fetcher: PlaywrightPageFetcher,
        decision_engine: DecisionTreeEngine,
        prompt_builder: PromptBuilder,
        llm_client: GeminiLLMClient,
        email_sender: EmailSender,
        excluded_dork_domains: Sequence[str] | None = None,
        email_verifier: EmailDeliverabilityVerifier | None = None,
        env_config: EnvConfig | None = None,
        enable_relevance_filter: bool = True,
        prioritize_by_region: bool = False,
        include_remote_global: bool = False,
        seed_pool: SeedPoolManager | None = None,
        enable_auto_csv_export: bool = False,
        enable_auto_digest_email: bool = False,
        export_dir: str | Path = "exports",
    ) -> None:
        self.db_manager = db_manager
        self.search_client = search_client
        self.domain_filter = domain_filter
        self.page_fetcher = page_fetcher
        self.decision_engine = decision_engine
        self.prompt_builder = prompt_builder
        self.llm_client = llm_client
        self.email_sender = email_sender
        self.excluded_dork_domains = excluded_dork_domains
        self.email_verifier = email_verifier
        self.env_config = env_config
        self.enable_relevance_filter = bool(enable_relevance_filter)
        self.prioritize_by_region = bool(prioritize_by_region)
        self.include_remote_global = bool(include_remote_global)
        self.seed_pool = seed_pool
        self.enable_auto_csv_export = bool(enable_auto_csv_export)
        self.enable_auto_digest_email = bool(enable_auto_digest_email)
        self.export_dir = Path(export_dir)

    @classmethod
    def from_settings(
        cls,
        settings: AppSettings,
        vector_store: VectorStoreManager | None = None,
        dry_run_override: bool | None = None,
    ) -> AutonomousPipeline:
        """Doğrulanmış `AppSettings` konfigürasyon nesnesinden tüm alt bileşenleri inşa eder."""
        effective_dry_run = (
            dry_run_override if dry_run_override is not None else settings.app.dry_run
        )

        db_manager = DatabaseManager(
            sqlite_path=settings.database.sqlite_path,
            cooldown_days=settings.mailer.cooldown_days,
        )
        search_client = SearchEngineClient(
            max_results=settings.scraper.max_results_per_query,
        )
        domain_filter = DomainFilter(
            blacklisted_domains=settings.scraper.blacklisted_domains,
            blacklisted_title_patterns=settings.scraper.blacklisted_title_patterns,
        )
        rate_limiter = RateLimiter(
            min_sec=settings.scraper.rate_limit_min_sec,
            max_sec=settings.scraper.rate_limit_max_sec,
        )
        page_fetcher = PlaywrightPageFetcher(
            timeout_ms=settings.scraper.timeout_ms,
            rate_limiter=rate_limiter,
            target_subpages=settings.scraper.target_subpages,
            user_agent=settings.scraper.user_agent,
            fast_fail_on_network_error=True,
            discover_internal_links=True,
        )
        ats_detector = ATSDetector(ats_domains=settings.filter.ats_domains)
        email_extractor = EmailExtractor(
            blacklisted_prefixes=settings.scraper.blacklisted_email_prefixes,
            high_priority_prefixes=settings.scraper.high_priority_email_prefixes,
            low_priority_prefixes=settings.scraper.low_priority_email_prefixes,
            blacklisted_domains=settings.scraper.blacklisted_domains,
        )
        decision_engine = DecisionTreeEngine(
            ats_detector=ats_detector,
            email_extractor=email_extractor,
        )
        candidate_links = CandidateLinks.from_env_config(settings.env)

        # Eğer dışarıdan vector_store verilmemişse ve diskte daha önce '--ingest-pdfs' ile
        # oluşturulmuş ChromaDB dizini mevcutsa, otomatik olarak bağla:
        resolved_vector_store = vector_store
        if resolved_vector_store is None:
            from pathlib import Path

            chroma_dir = Path(settings.rag.chroma_persist_dir)
            if chroma_dir.exists() and any(chroma_dir.iterdir()):
                try:
                    from src.rag.embedder import MultilingualEmbedder

                    embedder = MultilingualEmbedder.get_instance(
                        model_name=settings.rag.embedding_model
                    )
                    store_candidate = VectorStoreManager(
                        persist_directory=settings.rag.chroma_persist_dir,
                        collection_name=settings.rag.collection_name,
                        embedder=embedder,
                    )
                    if store_candidate.count() > 0:
                        resolved_vector_store = store_candidate
                        logger.info(
                            "Diskteki mevcut ChromaDB koleksiyonu yüklendi (%d metin parçası).",
                            store_candidate.count(),
                        )
                except Exception as exc:
                    logger.warning(
                        "Diskteki ChromaDB koleksiyonu yüklenemedi, statik özetle devam edilecek: %s",
                        exc,
                    )

        prompt_builder = PromptBuilder(
            links=candidate_links,
            vector_store=resolved_vector_store,
            top_k=settings.rag.top_k,
            min_word_count=settings.generator.min_word_count,
            max_word_count=settings.generator.max_word_count,
        )
        llm_client = GeminiLLMClient(
            api_key=settings.env.gemini_api_key,
            model_name=settings.generator.gemini_model,
            temperature=settings.generator.temperature,
            min_word_count=settings.generator.min_word_count,
            max_word_count=settings.generator.max_word_count,
        )
        email_verifier = EmailDeliverabilityVerifier(timeout_sec=5.0)
        email_sender = EmailSender(
            smtp_config=SMTPConfig.from_env_config(settings.env),
            db_manager=db_manager,
            dry_run=effective_dry_run,
            daily_limit=settings.mailer.daily_limit,
            min_delay_sec=settings.mailer.min_delay_sec,
            max_delay_sec=settings.mailer.max_delay_sec,
            email_verifier=email_verifier,
        )

        # Dork sorgusunda arama motorunun URL/token limitini aşmamak için en kritik
        # 8 rehber sitesi kullanılır; geri kalan 80+ domain DomainFilter katmanında elenir.
        dork_exclusions = list(DEFAULT_DORK_EXCLUDED_DOMAINS)

        # Yerel Teknopark Tohum Havuzu (data/seed_companies.json) varsa otomatik bağla
        resolved_seed_pool: SeedPoolManager | None = None
        default_seed_mgr = SeedPoolManager(DEFAULT_SEED_POOL_PATH)
        if default_seed_mgr.exists():
            resolved_seed_pool = default_seed_mgr
            logger.info(
                "Yerel Teknopark Tohum Havuzu bağlandı (%d şirket): %s",
                default_seed_mgr.count(),
                DEFAULT_SEED_POOL_PATH,
            )

        return cls(
            db_manager=db_manager,
            search_client=search_client,
            domain_filter=domain_filter,
            page_fetcher=page_fetcher,
            decision_engine=decision_engine,
            prompt_builder=prompt_builder,
            llm_client=llm_client,
            email_sender=email_sender,
            excluded_dork_domains=dork_exclusions,
            email_verifier=email_verifier,
            env_config=settings.env,
            enable_relevance_filter=True,
            prioritize_by_region=True,
            include_remote_global=True,
            seed_pool=resolved_seed_pool,
            enable_auto_csv_export=True,
            enable_auto_digest_email=True,
        )

    async def _process_candidates_loop(
        self,
        valid_candidates: Sequence[Any],
        summary: PipelineRunSummary,
        max_applications: int | None,
        active_browser_context: Any | None,
    ) -> None:
        """Şirket adaylarını hata izolasyonu, kazıma öncesi cooldown, sektörel uygunluk
        ve DNS MX doğrulaması ile işleyen iç döngü.
        """
        processed_applications = 0

        for candidate in valid_candidates:
            # Kullanıcı oturum limiti (--limit) dolduysa erken çık
            if max_applications is not None and max_applications > 0:
                if processed_applications >= max_applications:
                    logger.info(
                        "Oturum başvuru limiti (%d) tamamlandı, kalan şirketler atlanıyor.",
                        max_applications,
                    )
                    break

            try:
                # 3.0. KAZIMA ÖNCESİ 60 GÜN DOMAIN COOLDOWN ÖN KONTROLÜ (10x Hız Optimizasyonu!)
                #      Daha önce son 60 gün içinde gerçek mail gönderilmiş bir şirketin sitesini
                #      Playwright ile boşu boşuna 35 saniye kazımadan anında atla!
                pre_cooldown = self.db_manager.check_cooldown(company_url=candidate.url)
                if pre_cooldown.in_cooldown:
                    comp_label = candidate.title or candidate.url
                    self.db_manager.record_application(
                        company_name=comp_label,
                        company_url=candidate.url,
                        target_email=pre_cooldown.matched_email or "",
                        status=ApplicationStatus.SKIPPED,
                        language="TR",
                        error_message=pre_cooldown.reason,
                    )
                    summary.cooldown_skipped_count += 1
                    summary.company_reports.append(
                        CompanyProcessReport(
                            company_name=comp_label,
                            company_url=candidate.url,
                            target_email=pre_cooldown.matched_email,
                            status="COOLDOWN_SKIPPED",
                            detail=pre_cooldown.reason,
                        )
                    )
                    logger.info(
                        "Kazıma öncesi cooldown filtresiyle atlandı (Playwright tasarrufu): %s",
                        candidate.url,
                    )
                    continue

                # 3.1. Sayfayı Çek (Paylaşımlı Playwright / Mock Fetcher)
                scrape_result = await self.page_fetcher.fetch_company_site(
                    candidate.url,
                    browser_context=active_browser_context,
                )
                comp_name = scrape_result.company_name or candidate.title or candidate.url

                # 3.1.5. Sektörel Uygunluk, Perakende/E-Ticaret Koruması ve Coğrafi Bölge Analizi
                region_label = ""
                if self.enable_relevance_filter:
                    relevance = evaluate_company_relevance(
                        company_name=comp_name,
                        company_url=scrape_result.base_url,
                        combined_text=scrape_result.combined_text,
                        language=scrape_result.language,
                    )
                    region_label = relevance.region_tier.value
                    if not relevance.is_relevant:
                        summary.skipped_irrelevant_count += 1
                        summary.company_reports.append(
                            CompanyProcessReport(
                                company_name=comp_name,
                                company_url=scrape_result.base_url,
                                language=scrape_result.language,
                                status="SKIP_IRRELEVANT",
                                detail=relevance.reason,
                                region_tier=region_label,
                            )
                        )
                        continue

                # 3.2. Yönlendirme Karar Ağacı (ATS Override / High Priority / Low Priority / Skip)
                decision = self.decision_engine.evaluate_scrape_result(scrape_result)

                # Durum A: Şirket ATS kullanıyor -> Manuel ATS kuyruğuna kaydet
                if decision.action == RoutingAction.MANUAL_ATS:
                    self.db_manager.record_manual_ats(
                        company_name=comp_name,
                        company_url=scrape_result.base_url,
                        ats_url=decision.ats_url or candidate.url,
                        ats_provider=decision.ats_provider or "",
                        language=scrape_result.language,
                    )
                    summary.manual_ats_count += 1
                    summary.company_reports.append(
                        CompanyProcessReport(
                            company_name=comp_name,
                            company_url=scrape_result.base_url,
                            language=scrape_result.language,
                            routing_action=decision.action.value,
                            ats_url=decision.ats_url or "",
                            status="MANUAL_ATS",
                            detail=decision.reason,
                            region_tier=region_label,
                        )
                    )
                    continue

                # Durum B: Geçerli e-posta bulunamadı (veya sadece support@ vardı) -> SKIP
                if decision.action == RoutingAction.SKIP or not decision.target_email:
                    summary.skipped_no_email_count += 1
                    summary.company_reports.append(
                        CompanyProcessReport(
                            company_name=comp_name,
                            company_url=scrape_result.base_url,
                            language=scrape_result.language,
                            routing_action=decision.action.value,
                            status="SKIP_NO_EMAIL",
                            detail=decision.reason,
                            region_tier=region_label,
                        )
                    )
                    continue

                # Durum B.5: BOUNCE VE ÜCRETSİZ DNS MX TESLİM EDİLEBİLİRLİK DENETİMİ
                #            (Sayfada birden fazla aday mail varsa ilk çalışan MX'li adresi seç!)
                non_bounced_candidates = [
                    c for c in decision.candidate_emails if not self.db_manager.is_bounced(c.email)
                ]
                selected_email = ""
                mx_rejection_reason = ""

                if not non_bounced_candidates:
                    mx_rejection_reason = (
                        f"Bulunan e-posta adresi daha önce geri döndüğü (BOUNCED) için atlandı: "
                        f"{decision.target_email}"
                    )
                elif self.email_verifier is not None:
                    deliverable_cand, checked_results = select_first_deliverable_email(
                        non_bounced_candidates,
                        self.email_verifier,
                    )
                    if deliverable_cand is not None:
                        selected_email = deliverable_cand.email
                    else:
                        first_fail = checked_results[0] if checked_results else None
                        mx_rejection_reason = (
                            first_fail.reason
                            if first_fail is not None
                            else "Geçerli DNS MX kaydı doğrulanamadı."
                        )
                        # Kalıcı DNS MX hatası (ağ arızası değilse) bounce tablosuna işlenir
                        for chk in checked_results:
                            if not chk.is_deliverable and not chk.skipped_network_error and chk.email:
                                self.db_manager.record_bounce(email=chk.email, reason=chk.reason)
                else:
                    selected_email = non_bounced_candidates[0].email

                if not selected_email:
                    summary.skipped_invalid_mx_count += 1
                    summary.company_reports.append(
                        CompanyProcessReport(
                            company_name=comp_name,
                            company_url=scrape_result.base_url,
                            language=scrape_result.language,
                            routing_action=decision.action.value,
                            target_email=decision.target_email,
                            status="SKIP_INVALID_MX",
                            detail=mx_rejection_reason,
                            region_tier=region_label,
                        )
                    )
                    logger.warning(
                        "E-posta teslim edilebilirlik/MX kontrolünden geçemedi (%s -> %s): %s",
                        comp_name,
                        decision.target_email,
                        mx_rejection_reason,
                    )
                    continue

                # Durum C: LLM Çağrısı Öncesi 60 Gün Cooldown Kontrolü (E-posta domain'i farklıysa da yakalar!)
                cooldown_check = self.db_manager.check_cooldown(
                    target_email=selected_email,
                    company_url=scrape_result.base_url,
                )
                if cooldown_check.in_cooldown:
                    self.db_manager.record_application(
                        company_name=comp_name,
                        company_url=scrape_result.base_url,
                        target_email=selected_email,
                        status=ApplicationStatus.SKIPPED,
                        language=scrape_result.language,
                        error_message=cooldown_check.reason,
                    )
                    summary.cooldown_skipped_count += 1
                    summary.company_reports.append(
                        CompanyProcessReport(
                            company_name=comp_name,
                            company_url=scrape_result.base_url,
                            language=scrape_result.language,
                            routing_action=decision.action.value,
                            target_email=selected_email,
                            status="COOLDOWN_SKIPPED",
                            detail=cooldown_check.reason,
                            region_tier=region_label,
                        )
                    )
                    continue

                # Durum D: RAG + Dinamik Prompt İnşası ve Gemini LLM (veya Fallback) E-posta Üretimi
                built_prompt = self.prompt_builder.build_for_company(
                    company_name=comp_name,
                    company_context=scrape_result.combined_text,
                    language=scrape_result.language,
                )
                generated_email = self.llm_client.generate_email(
                    built_prompt,
                    links=self.prompt_builder.links,
                )

                # Durum E: Güvenli SMTP Gönderimi veya DRY-RUN Simülasyonu
                send_res = self.email_sender.send_application_email(
                    company_name=comp_name,
                    company_url=scrape_result.base_url,
                    recipient_email=selected_email,
                    subject=generated_email.subject,
                    body=generated_email.body,
                    language=generated_email.language,
                )

                if send_res.outcome == SendOutcome.SENT:
                    summary.sent_count += 1
                    processed_applications += 1
                elif send_res.outcome == SendOutcome.DRY_RUN:
                    summary.dry_run_count += 1
                    processed_applications += 1
                elif send_res.outcome == SendOutcome.COOLDOWN_SKIPPED:
                    summary.cooldown_skipped_count += 1
                elif send_res.outcome == SendOutcome.QUOTA_EXCEEDED:
                    summary.quota_reached = True
                    summary.company_reports.append(
                        CompanyProcessReport(
                            company_name=comp_name,
                            company_url=scrape_result.base_url,
                            language=scrape_result.language,
                            routing_action=decision.action.value,
                            target_email=selected_email,
                            status="QUOTA_EXCEEDED",
                            detail=send_res.error_message,
                            region_tier=region_label,
                        )
                    )
                    logger.warning("Günlük gönderim kotasına ulaşıldı, pipeline durduruluyor.")
                    break
                else:
                    summary.failed_send_count += 1

                detail_note = (
                    send_res.error_message
                    or (
                        f"İlk aday MX kontrolünden geçemediği için doğrulanmış yedek adres ({selected_email}) seçildi."
                        if selected_email != decision.target_email
                        else decision.reason
                    )
                )
                summary.company_reports.append(
                    CompanyProcessReport(
                        company_name=comp_name,
                        company_url=scrape_result.base_url,
                        language=generated_email.language,
                        routing_action=decision.action.value,
                        target_email=selected_email,
                        status=send_res.outcome.value,
                        used_fallback_template=generated_email.used_fallback,
                        detail=detail_note,
                        region_tier=region_label,
                    )
                )

            except Exception as exc:
                # HATA İZOLASYONU (FAULT ISOLATION):
                # Tek bir şirkette beklenmeyen hata patlarsa sistemi çökertme; logla ve sıradakine geç!
                summary.isolated_errors += 1
                err_msg = f"Şirket işlenirken izole edilen beklenmeyen hata ({candidate.url}): {exc}"
                logger.error(err_msg)
                summary.company_reports.append(
                    CompanyProcessReport(
                        company_name=candidate.title or candidate.url,
                        company_url=candidate.url,
                        status="ISOLATED_ERROR",
                        detail=str(exc),
                    )
                )

    async def run_async(
        self,
        keywords: Sequence[str] | None = None,
        location: str = "İstanbul",
        intent: str = "kariyer",
        max_applications: int | None = None,
        browser_context: Any | None = None,
        include_remote_global: bool | None = None,
    ) -> PipelineRunSummary:
        """Uçtan uca asenkron keşif, analiz, üretim ve gönderim hattını çalıştırır."""
        summary = PipelineRunSummary(dry_run=self.email_sender.dry_run)

        # 0. Canlı moddaysak gelen kutusundaki yeni mailer-daemon bounce bildirimlerini
        #    salt-okunur (readonly=True) olarak veritabanına işle
        if not self.email_sender.dry_run and self.env_config is not None:
            try:
                bounce_sync = sync_gmail_bounces(self.env_config, self.db_manager)
                summary.bounces_synced_count = bounce_sync.newly_recorded_count
            except Exception as exc:
                logger.debug("Başlangıç IMAP bounce senkronizasyonu atlandı: %s", exc)

        # 0.5. Yerel İstanbul/Gebze Teknopark Tohum Havuzundan Taze Şirket Adaylarını Yükle
        #      (Kullanıcı özel --keywords vermediyse otonom keşfin en önüne yüksek öncelikli
        #      teknopark Ar-Ge şirketleri yerleştirilir.)
        seed_candidates: list[Any] = []
        if self.seed_pool is not None and not keywords:
            try:
                seed_quota = max((max_applications or self.email_sender.daily_limit) * 3, 30)
                raw_seeds = self.seed_pool.get_unapplied_candidates(
                    db_manager=self.db_manager,
                    limit=seed_quota,
                )
                seed_candidates = self.domain_filter.filter_results(
                    raw_seeds,
                    deduplicate_domains=True,
                )
                summary.seed_candidates_loaded = len(seed_candidates)
                if seed_candidates:
                    logger.info(
                        "Teknopark tohum havuzundan %d taze İstanbul/Gebze Ar-Ge adayı öne alındı.",
                        len(seed_candidates),
                    )
            except Exception as exc:
                logger.warning("Teknopark tohum havuzu okunurken hata oluştu, aramayla devam edilecek: %s", exc)

        # 1. Dork Arama Sorgularını Üret
        effective_remote = (
            include_remote_global
            if include_remote_global is not None
            else self.include_remote_global
        )
        if keywords:
            dork_queries = build_dork_queries(
                keywords=list(keywords),
                location=location,
                intent=intent,
                excluded_domains=self.excluded_dork_domains,
            )
        elif self.prioritize_by_region:
            # Tohum havuzu zaten 20+ taze İstanbul/Gebze şirketi sağladıysa arama motorunu
            # daha hafif (hızlı ve ban dostu) tut, yabancı Remote keşfini koru
            local_q = 3 if len(seed_candidates) >= 20 else 7
            dork_queries = build_rotating_discovery_queries(
                location=location,
                intent=intent,
                include_remote_global=effective_remote,
                excluded_domains=self.excluded_dork_domains,
                max_local_queries=local_q,
                max_remote_queries=3,
            )
        else:
            dork_queries = build_dork_queries(
                keywords=list(DEFAULT_PIPELINE_KEYWORDS),
                location=location,
                intent=intent,
                excluded_domains=self.excluded_dork_domains,
            )
        summary.queries_executed = dork_queries

        # 2. Arama Motorunda Çalıştır ve Anti-Aggregator Filtresinden Geçir
        raw_results = self.search_client.search_batch(dork_queries)
        summary.total_search_results = len(raw_results)

        search_valid_candidates = self.domain_filter.filter_results(
            raw_results,
            deduplicate_domains=True,
        )

        # İstanbul/Marmara ve Remote adaylarını en üste taşı (üretim modunda)
        if self.prioritize_by_region and search_valid_candidates:
            search_valid_candidates = sorted(
                search_valid_candidates,
                key=lambda item: score_candidate_snippet_priority(
                    item.title, item.url, item.snippet, item.query
                ),
                reverse=True,
            )

        summary.filtered_aggregator_count = max(
            0, summary.total_search_results - len(search_valid_candidates)
        )

        # Teknopark tohum şirketlerini ve arama motoru adaylarını domain bazında tekilleştirerek birleştir
        if seed_candidates:
            seen_hosts: set[str] = {
                extract_clean_hostname(item.url) for item in seed_candidates if extract_clean_hostname(item.url)
            }
            valid_candidates = list(seed_candidates)
            for item in search_valid_candidates:
                host = extract_clean_hostname(item.url)
                if host and host in seen_hosts:
                    continue
                if host:
                    seen_hosts.add(host)
                valid_candidates.append(item)
        else:
            valid_candidates = search_valid_candidates

        summary.valid_company_candidates = len(valid_candidates)

        # 3. Tekil Paylaşımlı Playwright Tarayıcı Oturumu (Hız & RAM Optimizasyonu + Zombie Koruması)
        if (
            browser_context is None
            and valid_candidates
            and isinstance(self.page_fetcher, PlaywrightPageFetcher)
        ):
            from playwright.async_api import async_playwright

            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True)
                shared_ctx = await browser.new_context(
                    user_agent=self.page_fetcher.user_agent,
                    ignore_https_errors=False,
                )
                try:
                    await self._process_candidates_loop(
                        valid_candidates=valid_candidates,
                        summary=summary,
                        max_applications=max_applications,
                        active_browser_context=shared_ctx,
                    )
                finally:
                    try:
                        await shared_ctx.close()
                    finally:
                        await browser.close()
        else:
            await self._process_candidates_loop(
                valid_candidates=valid_candidates,
                summary=summary,
                max_applications=max_applications,
                active_browser_context=browser_context,
            )

        # 4. Canlı Çalışma Sonu Otomatik Raporlama (CSV Dışa Aktarım + Kendinize Özet E-posta)
        #    Not: DRY-RUN simülasyonlarında ne CSV üzerine yazılır ne de SMTP soketi açılır!
        csv_result: CsvExportResult | None = None
        if self.enable_auto_csv_export and not self.email_sender.dry_run:
            try:
                csv_result = export_all_reports_to_csv(
                    db_manager=self.db_manager,
                    export_dir=self.export_dir,
                )
                summary.csv_exported_path = str(csv_result.applications_csv_path)
            except Exception as exc:
                logger.warning("Otomatik CSV dışa aktarımı hata izolasyonuyla atlandı: %s", exc)

        if self.enable_auto_digest_email and not self.email_sender.dry_run:
            try:
                db_stats = self.db_manager.get_statistics()
                db_stats["sender_name"] = self.email_sender.smtp_config.sender_name
                digest_content = build_daily_digest_email(
                    summary=summary,
                    db_stats=db_stats,
                    daily_limit=self.email_sender.daily_limit,
                    csv_export=csv_result,
                )
                digest_res = send_digest_email(
                    smtp_config=self.email_sender.smtp_config,
                    content=digest_content,
                    dry_run=False,
                    smtp_factory=self.email_sender._smtp_factory,
                )
                summary.digest_email_sent = digest_res.sent
            except Exception as exc:
                logger.warning("Otomatik günlük özet e-posta gönderimi atlandı: %s", exc)

        return summary

    def run(
        self,
        keywords: Sequence[str] | None = None,
        location: str = "İstanbul",
        intent: str = "kariyer",
        max_applications: int | None = None,
        browser_context: Any | None = None,
        include_remote_global: bool | None = None,
    ) -> PipelineRunSummary:
        """Senkron çağrılar (CLI ve Scheduler) için `run_async` sarmalayıcısı."""
        return asyncio.run(
            self.run_async(
                keywords=keywords,
                location=location,
                intent=intent,
                max_applications=max_applications,
                browser_context=browser_context,
                include_remote_global=include_remote_global,
            )
        )


def run_pipeline(
    keywords: Sequence[str] | None = None,
    location: str = "İstanbul",
    intent: str = "kariyer",
    max_applications: int | None = None,
    dry_run: bool | None = None,
    include_remote_global: bool | None = None,
    settings: AppSettings | None = None,
    vector_store: VectorStoreManager | None = None,
    db_manager: DatabaseManager | None = None,
    search_client: SearchEngineClient | None = None,
    domain_filter: DomainFilter | None = None,
    page_fetcher: PlaywrightPageFetcher | None = None,
    decision_engine: DecisionTreeEngine | None = None,
    prompt_builder: PromptBuilder | None = None,
    llm_client: GeminiLLMClient | None = None,
    email_sender: EmailSender | None = None,
) -> PipelineRunSummary:
    """Tek fonksiyon çağrısıyla tüm otonom kariyer asistanı hattını çalıştıran üst düzey yardımcı."""
    if all(
        comp is not None
        for comp in (
            db_manager,
            search_client,
            domain_filter,
            page_fetcher,
            decision_engine,
            prompt_builder,
            llm_client,
            email_sender,
        )
    ):
        pipeline = AutonomousPipeline(
            db_manager=db_manager,          # type: ignore[arg-type]
            search_client=search_client,    # type: ignore[arg-type]
            domain_filter=domain_filter,    # type: ignore[arg-type]
            page_fetcher=page_fetcher,      # type: ignore[arg-type]
            decision_engine=decision_engine,# type: ignore[arg-type]
            prompt_builder=prompt_builder,  # type: ignore[arg-type]
            llm_client=llm_client,          # type: ignore[arg-type]
            email_sender=email_sender,      # type: ignore[arg-type]
        )
    else:
        resolved_settings = settings or load_settings()
        pipeline = AutonomousPipeline.from_settings(
            settings=resolved_settings,
            vector_store=vector_store,
            dry_run_override=dry_run,
        )

    return pipeline.run(
        keywords=keywords,
        location=location,
        intent=intent,
        max_applications=max_applications,
        include_remote_global=include_remote_global,
    )

