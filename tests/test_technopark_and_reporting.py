"""Teknopark Tohum Havuzu (Feature A) ve Excel/CSV + Özet E-posta Raporlama (Feature B)
Birim ve Entegrasyon Testleri (tests/test_technopark_and_reporting.py).

Tüm testler %100 ağ bağımsız (mock HTTP / mock SMTP / geçici SQLite) çalışır.
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from src.cli.interface import parse_cli_args, run_cli
from src.database.db_manager import ApplicationStatus, DatabaseManager
from src.filter.ats_detector import ATSDetector
from src.filter.decision_tree import DecisionTreeEngine
from src.generator.llm_client import GeminiLLMClient
from src.generator.prompt_builder import PromptBuilder
from src.generator.template_manager import CandidateLinks
from src.mailer.email_sender import EmailSender, SMTPConfig
from src.orchestrator.pipeline import (
    AutonomousPipeline,
    CompanyProcessReport,
    PipelineRunSummary,
)
from src.reporting.digest_mailer import (
    build_daily_digest_email,
    build_weekly_digest_email,
    send_digest_email,
)
from src.reporting.report_exporter import (
    export_all_reports_to_csv,
    export_applications_to_csv,
    export_manual_ats_to_csv,
)
from src.scraper.domain_filter import DomainFilter
from src.scraper.email_extractor import EmailExtractor
from src.scraper.page_fetcher import CompanyScrapeResult, FetchedPage
from src.scraper.search_engine import SearchEngineClient
from src.scraper.technopark_harvester import (
    SeedCompany,
    SeedPoolManager,
    TechnoparkHarvester,
    parse_bilisim_vadisi_html,
    parse_itu_ari_detail_json,
    parse_itu_ari_listing_html,
    parse_teknopark_istanbul_html,
    parse_ytu_teknopark_html,
    score_technopark_company,
)


class _RecordingSMTPServer:
    """Gerçek ağ soketi açmadan gönderilen e-postaları kaydeden mock SMTP bağlam yöneticisi."""

    def __init__(self, sent_log: list[dict[str, Any]]) -> None:
        self._sent_log = sent_log

    def __enter__(self) -> _RecordingSMTPServer:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        self._user = user
        self._password = password

    def send_message(self, msg: Any) -> None:
        self._sent_log.append(
            {
                "to": msg["To"],
                "from": msg["From"],
                "subject": str(msg["Subject"]),
                "body": msg.get_payload(decode=True).decode("utf-8"),
            }
        )


class _DummyFetcher:
    """Pipeline entegrasyon testleri için minimal mock sayfa çekici."""

    def __init__(self, pages: dict[str, CompanyScrapeResult]) -> None:
        self.pages = pages
        self.visited: list[str] = []

    async def fetch_company_site(
        self, entry_url: str, browser_context: Any | None = None
    ) -> CompanyScrapeResult:
        _ = browser_context
        clean = entry_url.rstrip("/")
        self.visited.append(clean)
        return self.pages[clean]


# ============================================================================
# BÖLÜM 1: TEKNOPARK SEKTÖR PUANLAMA & HTML/JSON AYRIŞTIRICI TESTLERİ
# ============================================================================


class TestTechnoparkHarvesterAndSeedPool:
    def test_score_technopark_company_distinguishes_target_rd_from_noise(self) -> None:
        # Hedef robotik/otonom/AI/savunma firmaları Tier-S (>= 100) olmalı
        assert score_technopark_company("AIGAP YAPAY ZEKA VE ROBOTİK A.Ş.", url="https://aigap.com") >= 100
        assert score_technopark_company("BLUEPATH ROBOTICS", sector="İleri Mühendislik") >= 100
        assert score_technopark_company("AGENTRON TEKNOLOJİ", url="https://agentron.ai") >= 100
        assert score_technopark_company("ALTAY HAVACILIK VE UZAY", sector="Savunma Sanayi") >= 100

        # Hedef dışı sektörler (OSGB, eğitim, oyun, tekstil, e-ticaret) elenmeli (< 50)
        assert score_technopark_company("Ağahan OSGB", url="https://agahanosgb.com") < 50
        assert score_technopark_company("360 EĞİTİM DANIŞMANLIK", url="https://360egitim.com.tr") < 50
        assert score_technopark_company("Cypher Games", sector="Oyun Teknolojileri") < 50
        assert score_technopark_company("Ahicommerce E-Ticaret", url="https://ahicommerce.com") < 50

        # Kısa kısaltma sınır koruması ('ai' -> 'Ailesi', 'iha' -> 'Cihan' yanlış eşleşmemeli!)
        assert score_technopark_company("Ailesi Turizm Otelcilik", url="https://ailesiturizm.com") < 50
        assert score_technopark_company("Cihan Gıda Tekstil", url="https://cihangida.com") < 50

    def test_parse_bilisim_vadisi_html_filters_and_normalizes(self) -> None:
        html = """
        <div id="content">
            <a href="https://bilisimvadisi.com.tr/hakkimizda/">İç Link</a>
            <a href="https://www.adastec.com/tr/">ADASTEC Otonom Mobilite</a>
            <a href="https://www.aigap.com">AIGAP YAPAY ZEKA VE ROBOTİK A.Ş.</a>
            <a href="http://www.agahanosgb.com">Ağahan OSGB</a>
            <a href="https://www.linkedin.com/company/x">LinkedIn</a>
        </div>
        """
        seeds = parse_bilisim_vadisi_html(html, campus_label="Kocaeli (Gebze)")
        domains = {s.domain for s in seeds}
        assert "adastec.com" in domains
        assert "aigap.com" in domains
        assert "agahanosgb.com" not in domains
        assert "bilisimvadisi.com.tr" not in domains
        assert "linkedin.com" not in domains
        assert all(s.technopark == "Bilişim Vadisi (Kocaeli (Gebze))" for s in seeds)

    def test_parse_ytu_teknopark_html_extracts_companies_and_pagination(self) -> None:
        html = """
        <div class="row">
            <div class="service-block_six">
                <a href="https://yildiztechnogsyf.com.tr/">Yıldız Tekno GSYF</a>
            </div>
            <div class="service-block_six">
                <a href="https://www.robocore-ytu.com.tr/">ROBOCORE ROBOTİK VE OTOMASYON A.Ş.</a>
            </div>
            <div class="service-block_six">
                <a href="https://www.modagiyim.com.tr/">Moda Tekstil Giyim A.Ş.</a>
            </div>
            <a href="https://www.yildizteknopark.com.tr/firmalarimiz?per_page=36">2</a>
            <a href="https://www.yildizteknopark.com.tr/firmalarimiz?per_page=108">Son »</a>
        </div>
        """
        seeds, max_offset = parse_ytu_teknopark_html(html)
        assert max_offset == 108
        assert len(seeds) == 1
        assert seeds[0].domain == "robocore-ytu.com.tr"
        assert seeds[0].technopark == "YTÜ Yıldız Teknopark"

    def test_parse_itu_ari_listing_and_detail_json(self) -> None:
        list_html = """
        <div class="company-card" data-row-id="5057" title="ALTAY HAVACILIK VE UZAY A.Ş.">
            <div class="company-card__sector">Savunma Sanayi, Havacılık</div>
        </div>
        <div class="company-card" data-row-id="9999" title="WEBSİTESİZ FİRMA"></div>
        <ul class="pagination">
            <li><a href="?page=2">2</a></li>
            <li><a href="?page=5">5</a></li>
        </ul>
        """
        cards, max_page = parse_itu_ari_listing_html(list_html)
        assert max_page == 5
        assert len(cards) == 2
        assert cards[0][0] == "5057"

        valid_payload = {
            "company": {
                "id": "5057",
                "title": "ALTAY HAVACILIK VE UZAY TEKNOLOJİLERİ A.Ş.",
                "website_url": "https://altaytechgroup.com",
            },
            "sector": {"title_tr": "Savunma Sanayi, Havacılık"},
        }
        seed = parse_itu_ari_detail_json(valid_payload)
        assert seed is not None
        assert seed.domain == "altaytechgroup.com"
        assert seed.technopark == "İTÜ ARI Teknokent"
        assert seed.relevance_score >= 100

        empty_payload = {"company": {"id": "9999", "title": "Boş", "website_url": None}}
        assert parse_itu_ari_detail_json(empty_payload) is None

    def test_parse_teknopark_istanbul_html_filters_target_sectors(self) -> None:
        html = """
        <div class="element-item sector46" data-category="sector46">
            <div class="item"><div class="text"><span>BLUEPATH ROBOTICS</span><i>İleri Mühendislik Teknolojileri</i></div></div>
            <div class="item"><div class="text"><span>Cobro Robot</span><i>İleri Mühendislik Teknolojileri</i></div></div>
        </div>
        <div class="element-item sector17" data-category="sector17">
            <div class="item"><div class="text"><span>Medikal İlaç Ltd.</span><i>Sağlık Bilimleri Teknolojileri</i></div></div>
        </div>
        """
        ranked = parse_teknopark_istanbul_html(html)
        names = [r[0] for r in ranked]
        assert "BLUEPATH ROBOTICS" in names
        assert "Cobro Robot" in names
        assert "Medikal İlaç Ltd." not in names

    def test_harvester_fault_isolation_continues_when_one_park_fails(self) -> None:
        def fake_http_get(url: str, timeout: float) -> str:
            _ = timeout
            if "bilisimvadisi" in url:
                return '<div id="content"><a href="https://bv-robotics.com.tr">BV Robotik Otonom A.Ş.</a></div>'
            if "yildizteknopark" in url:
                raise TimeoutError("YTÜ portal geçici zaman aşımı")
            if "getCompanyInformations?rowID=101" in url:
                return json.dumps(
                    {
                        "company": {"id": "101", "title": "ARI Vision AI", "website_url": "https://arivision.ai"},
                        "sector": {"title_tr": "Elektronik, Yapay Zekâ"},
                    }
                )
            if "ariteknokent" in url:
                return '<div class="company-card" data-row-id="101" title="ARI Vision AI"></div>'
            if "teknoparkistanbul" in url:
                return (
                    '<div class="element-item" data-category="sector15">'
                    '<div class="item"><div class="text"><span>Savunma Drone A.Ş.</span><i>Savunma</i></div></div>'
                    "</div>"
                )
            return ""

        harvester = TechnoparkHarvester(
            http_get_func=fake_http_get,
            url_resolver_func=lambda name: "https://savunmadrone.com.tr" if "Drone" in name else "",
        )
        res = harvester.harvest_all(resolve_teknopark_istanbul_urls=True, max_ti_resolutions=5)

        assert "YTÜ Yıldız Teknopark" in res.errors_by_park
        domains = {c.domain for c in res.companies}
        assert "bv-robotics.com.tr" in domains
        assert "arivision.ai" in domains
        assert "savunmadrone.com.tr" in domains

    def test_seed_pool_manager_persistence_dedup_and_db_filtering(self, tmp_path: Path) -> None:
        seed_path = tmp_path / "seed_companies.json"
        db = DatabaseManager(sqlite_path=tmp_path / "seed_filter.db", cooldown_days=60)
        pool = SeedPoolManager(seed_path)

        pool.save_seeds(
            [
                SeedCompany("Sent Co", "https://sentco.com.tr", "sentco.com.tr", "İTÜ ARI", "Robotik", 150),
                SeedCompany("ATS Co", "https://atsco.com.tr", "atsco.com.tr", "Bilişim Vadisi", "Otonom", 140),
                SeedCompany("Bounced Co", "https://bouncedco.com", "bouncedco.com", "YTÜ", "AI", 130),
                SeedCompany("Fresh Tier S", "https://freshtiers.com.tr", "freshtiers.com.tr", "İTÜ ARI", "Robotik", 160),
                SeedCompany("Fresh Tier A", "https://freshtiera.com.tr", "freshtiera.com.tr", "YTÜ", "Elektronik", 65),
                # Aynı domain düşük puanla tekrar gelirse yüksek puanlı korunmalı
                SeedCompany("Fresh Tier S Dup", "https://freshtiers.com.tr", "freshtiers.com.tr", "İTÜ ARI", "Genel", 60),
            ],
            merge_existing=False,
        )
        assert pool.count() == 5

        # Veritabanında 1 SENT (60 gün cooldown), 1 MANUAL_ATS ve 1 BOUNCED işle
        db.record_application("Sent Co", "https://sentco.com.tr", "ik@sentco.com.tr", ApplicationStatus.SENT)
        db.record_manual_ats("ATS Co", "https://atsco.com.tr", "https://jobs.lever.co/atsco", "lever.co")
        db.record_bounce("info@bouncedco.com", "No MX record")
        # DRY_RUN kaydı taze şirketi ENGELLEMEMELİ!
        db.record_application("Fresh Tier S", "https://freshtiers.com.tr", "ik@freshtiers.com.tr", ApplicationStatus.DRY_RUN)

        candidates = pool.get_unapplied_candidates(db_manager=db, limit=10, day_seed=1)
        urls = [c.url for c in candidates]
        assert urls == ["https://freshtiers.com.tr", "https://freshtiera.com.tr"]
        assert candidates[0].query == "seed:İTÜ ARI"


# ============================================================================
# BÖLÜM 2: EXCEL UYUMLU CSV EXPORTER & ÖZET E-POSTA RAPORU TESTLERİ
# ============================================================================


class TestCsvExporterAndDigestMailer:
    def test_csv_exporter_writes_utf8_bom_turkish_and_prevents_formula_injection(
        self, tmp_path: Path
    ) -> None:
        db = DatabaseManager(sqlite_path=tmp_path / "export.db", cooldown_days=60)
        db.record_application(
            company_name="=EVIL_FORMULA(1+1)",
            company_url="https://ornek-robotik.com.tr",
            target_email="ik@ornek-robotik.com.tr",
            status=ApplicationStatus.SENT,
            language="TR",
            subject="Görüntü İşleme ve Otonom Sistemler Başvurusu",
        )
        db.record_manual_ats(
            company_name="Şişli Otonom A.Ş.",
            company_url="https://sisliotonom.com.tr",
            ats_url="https://boards.greenhouse.io/sisliotonom",
            ats_provider="greenhouse.io",
            language="TR",
        )

        export_res = export_all_reports_to_csv(db, export_dir=tmp_path / "exports")
        assert export_res.applications_exported == 1
        assert export_res.manual_ats_exported == 1

        # Windows Excel için UTF-8 BOM (\xef\xbb\xbf) kesinlikle dosya başında bulunmalı!
        raw_apps_bytes = export_res.applications_csv_path.read_bytes()
        assert raw_apps_bytes.startswith(b"\xef\xbb\xbf")

        with export_res.applications_csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.reader(fh))
        assert len(rows) == 2
        assert rows[0][2] == "Şirket Adı"
        assert rows[1][2] == "'=EVIL_FORMULA(1+1)"  # Formül enjeksiyonu etkisizleştirildi
        assert "Görüntü İşleme" in rows[1][8]

        with export_res.manual_ats_csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            ats_rows = list(csv.reader(fh))
        assert len(ats_rows) == 2
        assert ats_rows[1][2] == "Şişli Otonom A.Ş."
        assert ats_rows[1][5] == "https://boards.greenhouse.io/sisliotonom"

    def test_daily_and_weekly_digest_content_and_dry_run_safety(self, tmp_path: Path) -> None:
        db = DatabaseManager(sqlite_path=tmp_path / "digest.db", cooldown_days=60)
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        db.record_application(
            company_name="Yeni Robotik A.Ş.",
            company_url="https://yenirobotik.com.tr",
            target_email="kariyer@yenirobotik.com.tr",
            status=ApplicationStatus.SENT,
            sent_at=now - timedelta(days=2),
        )
        # 15 gün önceki kayıt haftalık (7 günlük) raporda listelenmemeli!
        db.record_application(
            company_name="Eski Şirket A.Ş.",
            company_url="https://eskisirket.com.tr",
            target_email="ik@eskisirket.com.tr",
            status=ApplicationStatus.SENT,
            sent_at=now - timedelta(days=15),
        )
        db.record_manual_ats(
            company_name="Global Autonomous Corp",
            company_url="https://globalauto.io",
            ats_url="https://jobs.ashbyhq.com/globalauto",
            ats_provider="ashbyhq.com",
            language="EN",
            discovered_at=now - timedelta(days=1),
        )

        weekly = build_weekly_digest_email(db_manager=db, days=7, reference_time=now)
        assert weekly.has_activity is True
        assert "Yeni Robotik A.Ş." in weekly.body
        assert "Eski Şirket A.Ş." not in weekly.body
        assert "https://jobs.ashbyhq.com/globalauto" in weekly.body

        smtp_log: list[dict[str, Any]] = []
        smtp_cfg = SMTPConfig(
            email="enes@example.com",
            password="app-password",
            sender_name="Muhammed Enes BAL",
        )

        # 1. DRY-RUN: ASLA SMTP soketi açılmamalı!
        dry_res = send_digest_email(
            smtp_config=smtp_cfg,
            content=weekly,
            dry_run=True,
            smtp_factory=lambda h, p, t: _RecordingSMTPServer(smtp_log),
        )
        assert dry_res.simulated is True
        assert dry_res.sent is False
        assert len(smtp_log) == 0

        # 2. LIVE: Kendine (smtp_config.email) UTF-8 özet e-postası gönderilmeli
        live_res = send_digest_email(
            smtp_config=smtp_cfg,
            content=weekly,
            dry_run=False,
            smtp_factory=lambda h, p, t: _RecordingSMTPServer(smtp_log),
        )
        assert live_res.sent is True
        assert len(smtp_log) == 1
        assert smtp_log[0]["to"] == "enes@example.com"
        assert "Yeni Robotik A.Ş." in smtp_log[0]["body"]

        # 3. Boş günlük özet: aktivite yoksa spam göndermeden atlanmalı
        empty_summary = PipelineRunSummary(dry_run=False)
        empty_digest = build_daily_digest_email(empty_summary, db.get_statistics())
        assert empty_digest.has_activity is False
        skip_res = send_digest_email(
            smtp_config=smtp_cfg,
            content=empty_digest,
            dry_run=False,
            smtp_factory=lambda h, p, t: _RecordingSMTPServer(smtp_log),
        )
        assert skip_res.skipped_no_activity is True
        assert len(smtp_log) == 1  # Yeni mail atılmadı!


# ============================================================================
# BÖLÜM 3: PIPELINE & CLI UÇTAN UCA ENTEGRASYON TESTLERİ
# ============================================================================


class TestPipelineAndCLIIntegration:
    def test_pipeline_prioritizes_seed_pool_and_triggers_live_csv_and_digest(
        self, tmp_path: Path
    ) -> None:
        db = DatabaseManager(sqlite_path=tmp_path / "pipe.db", cooldown_days=60)
        seed_pool = SeedPoolManager(tmp_path / "seeds.json")
        seed_pool.save_seeds(
            [
                SeedCompany(
                    name="Teknopark Robotik A.Ş.",
                    url="https://teknopark-robotik.example.tr",
                    domain="teknopark-robotik.example.tr",
                    technopark="İTÜ ARI Teknokent",
                    sector="Robotik, Otonom Sistemler",
                    relevance_score=180,
                )
            ],
            merge_existing=False,
        )

        # Arama motoru da aynı şirketi döndürsün -> tekilleştirilip sadece 1 kez işlenmeli
        search_client = SearchEngineClient(
            search_backend=lambda query, max_r: [
                {
                    "title": "Teknopark Robotik A.Ş.",
                    "href": "https://teknopark-robotik.example.tr/kariyer",
                    "body": "ROS 2 SLAM",
                }
            ]
        )

        fetcher = _DummyFetcher(
            pages={
                "https://teknopark-robotik.example.tr": CompanyScrapeResult(
                    base_url="https://teknopark-robotik.example.tr",
                    company_name="Teknopark Robotik A.Ş.",
                    language="TR",
                    combined_text=(
                        "İTÜ ARI Teknokent Maslak İstanbul bünyesinde ROS 2, SLAM, LiDAR ve "
                        "otonom mobil robot yazılımı geliştiren Ar-Ge şirketiyiz. "
                        "Başvurular için: kariyer@teknopark-robotik.example.tr"
                    ),
                    combined_html='<a href="mailto:kariyer@teknopark-robotik.example.tr">Kariyer</a>',
                    all_links=[],
                    pages=[
                        FetchedPage(
                            url="https://teknopark-robotik.example.tr",
                            title="Teknopark Robotik A.Ş.",
                            raw_html='<a href="mailto:kariyer@teknopark-robotik.example.tr">Kariyer</a>',
                            clean_text="İTÜ ARI Teknokent Maslak İstanbul ROS 2 SLAM otonom robotik.",
                            status_code=200,
                        )
                    ],
                )
            }
        )

        smtp_log: list[dict[str, Any]] = []
        links = CandidateLinks(
            sender_name="Muhammed Enes BAL",
            cv_url_tr="https://example.com/cv-tr",
            cv_url_en="https://example.com/cv-en",
            portfolio_url="https://quantum-blue.github.io/",
        )
        sender = EmailSender(
            smtp_config=SMTPConfig(
                email="enes@example.com",
                password="secret",
                sender_name="Muhammed Enes BAL",
            ),
            db_manager=db,
            dry_run=False,
            daily_limit=10,
            min_delay_sec=0.0,
            max_delay_sec=0.0,
            smtp_factory=lambda h, p, t: _RecordingSMTPServer(smtp_log),
            sleep_func=lambda s: None,
        )

        export_dir = tmp_path / "exports"
        pipeline = AutonomousPipeline(
            db_manager=db,
            search_client=search_client,
            domain_filter=DomainFilter(),
            page_fetcher=fetcher,  # type: ignore[arg-type]
            decision_engine=DecisionTreeEngine(ATSDetector(), EmailExtractor()),
            prompt_builder=PromptBuilder(links=links),
            llm_client=GeminiLLMClient(api_key=""),  # Deterministik fallback şablon
            email_sender=sender,
            seed_pool=seed_pool,
            enable_auto_csv_export=True,
            enable_auto_digest_email=True,
            export_dir=export_dir,
        )

        summary = pipeline.run(keywords=None, max_applications=5)

        assert summary.seed_candidates_loaded == 1
        assert summary.sent_count == 1
        assert len(fetcher.visited) == 1  # Arama motoruyla mükerrer kazıma yapılmadı!
        assert summary.digest_email_sent is True
        assert (export_dir / "basvurular.csv").exists()
        assert (export_dir / "manuel_ats.csv").exists()
        # 1 başvuru e-postası + 1 kendine günlük özet e-postası = 2 SMTP iletimi
        assert len(smtp_log) == 2
        assert smtp_log[0]["to"] == "kariyer@teknopark-robotik.example.tr"
        assert smtp_log[1]["to"] == "enes@example.com"
        assert "Teknopark Robotik A.Ş." in smtp_log[1]["body"]

    def test_pipeline_dry_run_never_writes_csv_or_sends_digest_email(
        self, tmp_path: Path
    ) -> None:
        """DRY-RUN modunda enable_auto_csv_export=True ve enable_auto_digest_email=True
        olsa bile ne CSV dosyaları üzerine yazılmalı ne de SMTP soketi açılmalıdır.
        """
        db = DatabaseManager(sqlite_path=tmp_path / "pipe_dry.db", cooldown_days=60)
        search_client = SearchEngineClient(
            search_backend=lambda query, max_r: [
                {
                    "title": "DryRun Robotik",
                    "href": "https://dryrun-robotik.example.tr",
                    "body": "ROS 2 SLAM",
                }
            ]
        )
        fetcher = _DummyFetcher(
            pages={
                "https://dryrun-robotik.example.tr": CompanyScrapeResult(
                    base_url="https://dryrun-robotik.example.tr",
                    company_name="DryRun Robotik",
                    language="TR",
                    combined_text="İstanbul ROS 2 SLAM otonom robotik Ar-Ge kariyer@dryrun-robotik.example.tr",
                    combined_html='<a href="mailto:kariyer@dryrun-robotik.example.tr">Kariyer</a>',
                    all_links=[],
                    pages=[],
                )
            }
        )
        smtp_log: list[dict[str, Any]] = []
        sender = EmailSender(
            smtp_config=SMTPConfig(email="enes@example.com", password="secret"),
            db_manager=db,
            dry_run=True,
            smtp_factory=lambda h, p, t: _RecordingSMTPServer(smtp_log),
        )
        export_dir = tmp_path / "dry_exports"
        pipeline = AutonomousPipeline(
            db_manager=db,
            search_client=search_client,
            domain_filter=DomainFilter(),
            page_fetcher=fetcher,  # type: ignore[arg-type]
            decision_engine=DecisionTreeEngine(ATSDetector(), EmailExtractor()),
            prompt_builder=PromptBuilder(links=CandidateLinks()),
            llm_client=GeminiLLMClient(api_key=""),
            email_sender=sender,
            enable_auto_csv_export=True,
            enable_auto_digest_email=True,
            export_dir=export_dir,
        )
        summary = pipeline.run(keywords=["ROS 2"], max_applications=2)
        assert summary.dry_run_count == 1
        assert summary.digest_email_sent is False
        assert summary.csv_exported_path == ""
        assert not export_dir.exists()
        assert len(smtp_log) == 0

    def test_cli_new_flags_refresh_seeds_export_csv_and_send_digest(self, tmp_path: Path) -> None:
        parsed = parse_cli_args(["--send-digest", "--digest-days", "14", "--dry-run"])
        assert parsed.send_digest is True
        assert parsed.digest_days == 14
        assert parsed.dry_run is True

        db = DatabaseManager(sqlite_path=tmp_path / "cli_new.db", cooldown_days=60)
        db.record_application("CLI Test Robotik", "https://clirobotik.com.tr", "ik@clirobotik.com.tr", ApplicationStatus.SENT)
        seed_file = tmp_path / "seed_companies.json"
        export_dir = tmp_path / "exports"

        # 1. --refresh-seeds (mock harvester ile)
        mock_harvester = TechnoparkHarvester(
            http_get_func=lambda url, timeout: (
                '<div id="content"><a href="https://itu-drone.com.tr">İTÜ Otonom Drone A.Ş.</a></div>'
                if "bilisimvadisi" in url
                else ""
            ),
            url_resolver_func=lambda name: "",
        )
        buf = StringIO()
        console = Console(file=buf, force_terminal=False, width=120)
        code = run_cli(
            ["--refresh-seeds"],
            console=console,
            db_manager=db,
            seed_pool_path=seed_file,
            harvester=mock_harvester,
        )
        assert code == 0
        assert seed_file.exists()
        assert SeedPoolManager(seed_file).count() == 1

        # 2. --stats tohum havuzu sayısını göstermeli
        buf_stats = StringIO()
        code_stats = run_cli(
            ["--stats"],
            console=Console(file=buf_stats, force_terminal=False, width=120),
            db_manager=db,
            seed_pool_path=seed_file,
        )
        assert code_stats == 0
        assert "seed_companies.json" in buf_stats.getvalue()

        # 3. --export-csv
        buf_csv = StringIO()
        code_csv = run_cli(
            ["--export-csv"],
            console=Console(file=buf_csv, force_terminal=False, width=120),
            db_manager=db,
            export_dir=export_dir,
        )
        assert code_csv == 0
        assert (export_dir / "basvurular.csv").exists()
        assert (export_dir / "manuel_ats.csv").exists()

        # 4. --send-digest --dry-run (SMTP açılmadan önizleme basmalı)
        smtp_log: list[dict[str, Any]] = []
        buf_dig = StringIO()
        code_dig = run_cli(
            ["--send-digest", "--dry-run", "--digest-days", "7"],
            console=Console(file=buf_dig, force_terminal=False, width=120),
            db_manager=db,
            export_dir=export_dir,
            smtp_factory=lambda h, p, t: _RecordingSMTPServer(smtp_log),
        )
        assert code_dig == 0
        assert len(smtp_log) == 0
        assert "CLI Test Robotik" in buf_dig.getvalue()
