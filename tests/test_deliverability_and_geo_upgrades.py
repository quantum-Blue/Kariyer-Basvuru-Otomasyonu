"""Gelişmiş Teslim Edilebilirlik (MX & Bounce), 60 Gün Cooldown, Sektörel Uygunluk
ve İstanbul/Marmara + Remote Keşif Birim & Entegrasyon Testleri
(tests/test_deliverability_and_geo_upgrades.py).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from src.cli.interface import parse_cli_args, run_cli
from src.config.settings import load_settings
from src.database.db_manager import ApplicationStatus, DatabaseManager
from src.filter.ats_detector import ATSDetector
from src.filter.decision_tree import DecisionTreeEngine
from src.filter.relevance_filter import (
    RegionTier,
    evaluate_company_relevance,
    score_candidate_snippet_priority,
)
from src.generator.llm_client import GeminiLLMClient
from src.generator.prompt_builder import PromptBuilder
from src.generator.template_manager import CandidateLinks
from src.mailer.bounce_checker import extract_bounce_from_raw_email
from src.mailer.email_sender import EmailSender, SendOutcome, SMTPConfig
from src.mailer.email_verifier import (
    EmailDeliverabilityVerifier,
    select_first_deliverable_email,
)
from src.orchestrator.pipeline import (
    AutonomousPipeline,
    build_rotating_discovery_queries,
)
from src.scraper.domain_filter import DomainFilter
from src.scraper.email_extractor import EmailCandidate, EmailExtractor, EmailTier
from src.scraper.page_fetcher import CompanyScrapeResult, FetchedPage
from src.scraper.search_engine import SearchEngineClient


class _TrackingDummyFetcher:
    """Kazıma öncesi cooldown atlamasını doğrulamak için çağrılan URL'leri kaydeden sahte fetcher."""

    def __init__(self, pages_by_url: dict[str, CompanyScrapeResult]) -> None:
        self.pages_by_url = pages_by_url
        self.fetched_urls: list[str] = []

    async def fetch_company_site(
        self, entry_url: str, browser_context: Any | None = None
    ) -> CompanyScrapeResult:
        _ = browser_context
        clean = entry_url.rstrip("/")
        self.fetched_urls.append(clean)
        return self.pages_by_url[clean]


class TestEmailDeliverabilityAndBounceProtection:
    """Ücretsiz DNS MX doğrulama, akıllı aday seçimi ve Gmail bounce ayrıştırma testleri."""

    def test_mx_verifier_rejects_empty_mx_nxdomain_null_mx_and_private_ip_and_caches_valid_mx(
        self,
    ) -> None:
        """MX kaydı olmayan (`cimrobotu.com` gibi), NXDOMAIN, Null MX (`0 .`) veya
        yerel IP (`127.0.0.1`) döndüren domainler kesinlikle reddedilmeli; geçerli MX önbelleklenmeli.
        """
        mx_table: dict[str, tuple[int, list[tuple[int, str]]]] = {
            "cimrobotu.com": (0, []),                                    # MX kaydı yok -> BOUNCE!
            "nonexistent-xyz.tr": (3, []),                               # NXDOMAIN
            "nullmx-company.com": (0, [(0, ".")]),                       # RFC 7505 Null MX
            "local-mx.com": (0, [(10, "mx.local-mx.com.")]),             # Loopback IP'ye çözülüyor
            "milvusrobotics.com": (0, [(1, "smtp.google.com.")]),        # Sağlıklı kurumsal MX
        }
        ip_table: dict[str, list[str]] = {
            "mx.local-mx.com": ["127.0.0.1"],
            "smtp.google.com": ["142.250.102.27"],
        }
        lookup_calls: list[str] = []

        def fake_mx(dom: str, _timeout: float) -> tuple[int, list[tuple[int, str]]]:
            lookup_calls.append(dom)
            return mx_table[dom]

        verifier = EmailDeliverabilityVerifier(
            mx_lookup_func=fake_mx,
            host_resolve_func=lambda h: ip_table.get(h, []),
        )

        assert verifier.verify_email("info@cimrobotu.com").is_deliverable is False
        assert verifier.verify_email("hr@nonexistent-xyz.tr").is_deliverable is False
        assert verifier.verify_email("info@nullmx-company.com").is_deliverable is False
        assert verifier.verify_email("info@local-mx.com").is_deliverable is False

        ok_first = verifier.verify_email("info@milvusrobotics.com")
        ok_second = verifier.verify_email("kariyer@milvusrobotics.com")
        assert ok_first.is_deliverable is True
        assert ok_second.is_deliverable is True
        assert ok_first.mx_hosts == ["smtp.google.com"]
        # Aynı domain için 2. sorguda önbellek kullanılmış olmalı!
        assert lookup_calls.count("milvusrobotics.com") == 1

    def test_select_first_deliverable_email_falls_back_to_working_candidate(self) -> None:
        """İlk aday adresin MX kaydı yoksa sıradaki sağlıklı MX'li aday otomatik seçilmeli."""
        verifier = EmailDeliverabilityVerifier(
            mx_lookup_func=lambda dom, _t: (0, [(1, "mx.ok.com.")]) if dom == "ok.com.tr" else (0, []),
            host_resolve_func=lambda _h: ["195.87.10.20"],
        )
        candidates = [
            EmailCandidate("info@broken-no-mx.com", EmailTier.LOW_PRIORITY, "broken-no-mx.com", "info"),
            EmailCandidate("iletisim@ok.com.tr", EmailTier.LOW_PRIORITY, "ok.com.tr", "iletisim"),
        ]

        chosen, checked = select_first_deliverable_email(candidates, verifier)
        assert chosen is not None
        assert chosen.email == "iletisim@ok.com.tr"
        assert len(checked) == 2

    def test_extract_bounce_parses_turkish_gmail_mailer_daemon_notice_and_blocks_future_sends(
        self, tmp_path: Path
    ) -> None:
        """Gmail'in `Mail Delivery Subsystem` Türkçe geri dönüş mesajından alıcı ayıklanmalı,
        veritabanındaki `SENT` kaydı `BOUNCED` olarak güncellenmeli ve gelecek gönderimler engellenmeli.
        """
        raw_bounce = (
            b"From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\n"
            b"To: enes.project.mail@gmail.com\r\n"
            b"Subject: Delivery Status Notification (Failure)\r\n"
            b"X-Failed-Recipients: info@cimrobotu.com\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
            b"\xc4\xb0letiniz info@cimrobotu.com adresine teslim edilirken bir sorun olu\xc5\x9ftu.\r\n"
            b"The recipient server did not accept our requests to connect. [cimrobotu.com 85.159.66.93: timed out]\r\n"
        )
        detected = extract_bounce_from_raw_email(raw_bounce, own_email="enes.project.mail@gmail.com")
        assert detected is not None
        assert detected.email == "info@cimrobotu.com"
        assert "did not accept" in detected.reason.lower()

        db = DatabaseManager(sqlite_path=tmp_path / "bounce.db", cooldown_days=60)
        db.record_application(
            company_name="Cimrobotu",
            company_url="http://cimrobotu.com.tr",
            target_email="info@cimrobotu.com",
            status=ApplicationStatus.SENT,
        )
        assert db.record_bounce(detected.email, reason=detected.reason) is True
        assert db.is_bounced("info@cimrobotu.com") is True
        assert db.get_statistics()["bounced_count"] == 1

        sender = EmailSender(
            smtp_config=SMTPConfig(email="enes@gmail.com", password="secret"),
            db_manager=db,
            dry_run=False,
        )
        res = sender.send_application_email(
            company_name="Cimrobotu",
            company_url="http://cimrobotu.com.tr",
            recipient_email="info@cimrobotu.com",
            subject="Test",
            body="Body",
        )
        assert res.outcome == SendOutcome.INVALID_RECIPIENT


class TestSixtyDayCooldownRelevanceAndGeoDiscovery:
    """60 günlük cooldown, günlük 10 limit, perakende filtresi, İstanbul/Marmara & Remote keşif testleri."""

    def test_production_settings_use_daily_limit_10_and_60_day_cooldown(self, tmp_path: Path) -> None:
        """`config/settings.yaml` dosyasının günlük 10 başvuru ve 60 gün cooldown ile yüklendiğini doğrular."""
        project_root = Path(__file__).resolve().parent.parent
        settings = load_settings(
            yaml_path=project_root / "config" / "settings.yaml",
            env_path=tmp_path / "missing.env",
        )
        assert settings.mailer.daily_limit == 10
        assert settings.mailer.cooldown_days == 60

        db = DatabaseManager(sqlite_path=tmp_path / "cd60.db", cooldown_days=settings.mailer.cooldown_days)
        sent_at = datetime(2026, 10, 1, 9, 0, 0, tzinfo=timezone.utc)
        db.record_application(
            company_name="Milvus Robotics",
            company_url="https://milvusrobotics.com",
            target_email="info@milvusrobotics.com",
            status=ApplicationStatus.SENT,
            sent_at=sent_at,
        )

        # 45 gün sonra hâlâ 60 gün kuralı içinde olmalı!
        res_45 = db.check_cooldown(
            company_url="https://milvusrobotics.com",
            reference_time=sent_at + timedelta(days=45),
        )
        assert res_45.in_cooldown is True
        assert "60 Gün Kuralı" in res_45.reason

        # 61 gün sonra cooldown sona ermiş olmalı
        res_61 = db.check_cooldown(
            company_url="https://milvusrobotics.com",
            reference_time=sent_at + timedelta(days=61),
        )
        assert res_61.in_cooldown is False

    def test_relevance_filter_blocks_consumer_retail_and_scores_istanbul_and_remote_highest(
        self,
    ) -> None:
        """Çim biçme robotu/süpürge e-ticaret siteleri elenmeli; İstanbul/Marmara ve Yabancı Remote
        robotik Ar-Ge şirketleri yüksek puanla kabul edilmeli.
        """
        retail_res = evaluate_company_relevance(
            company_name="Cimrobotu",
            company_url="https://cimrobotu.com.tr",
            combined_text="Çim biçme robotu modelleri, hemen satın al, sepete ekle, ücretsiz kargo, havale fiyatı, yetkili satıcı.",
            language="TR",
        )
        assert retail_res.is_relevant is False

        ist_res = evaluate_company_relevance(
            company_name="Milvus Robotics",
            company_url="https://milvusrobotics.com",
            combined_text="Teknopark İstanbul ve Gebze Bilişim Vadisi merkezli otonom mobil robot (AMR), ROS 2 ve LiDAR SLAM Ar-Ge ekibi.",
            language="TR",
        )
        assert ist_res.is_relevant is True
        assert ist_res.region_tier == RegionTier.ISTANBUL_MARMARA

        remote_res = evaluate_company_relevance(
            company_name="Robotec AI",
            company_url="https://robotec.ai",
            combined_text="We build ROS 2 autonomous robotics simulation and 3D SLAM stacks with a distributed remote-first EMEA engineering team.",
            language="EN",
        )
        assert remote_res.is_relevant is True
        assert remote_res.region_tier == RegionTier.GLOBAL_REMOTE

        # Coğrafi öncelik: İstanbul/Marmara > Yabancı Remote > Diğer
        s_ist = score_candidate_snippet_priority("Milvus Robotics", "https://milvusrobotics.com", "Teknopark İstanbul AMR ROS 2")
        s_rem = score_candidate_snippet_priority("Robotec AI", "https://robotec.ai", "Remote EMEA ROS 2 robotics")
        s_oth = score_candidate_snippet_priority("Other Corp", "https://other.com", "General engineering")
        assert s_ist > s_rem > s_oth

    def test_pre_scrape_cooldown_skips_playwright_fetch_and_mx_verifier_skips_broken_domain(
        self, tmp_path: Path
    ) -> None:
        """1. 60 gün cooldown içindeki şirketler Playwright kazımasına GİRMEDEN atlanmalı (hız optimizasyonu).
        2. MX kaydı olmayan şirket `SKIP_INVALID_MX` olarak elenip LLM çağrılmamalı.
        """
        db = DatabaseManager(sqlite_path=tmp_path / "opt.db", cooldown_days=60)
        db.record_application(
            company_name="Already Sent Corp",
            company_url="https://already-sent.example.tr",
            target_email="info@already-sent.example.tr",
            status=ApplicationStatus.SENT,
            sent_at=datetime.now(timezone.utc) - timedelta(days=5),
        )

        raw_items = [
            {"title": "Already Sent Corp", "href": "https://already-sent.example.tr", "body": "İstanbul ROS 2"},
            {"title": "Dead MX Robotics", "href": "https://dead-mx.example.tr", "body": "İstanbul SLAM"},
        ]
        pages_map = {
            "https://already-sent.example.tr": CompanyScrapeResult(
                base_url="https://already-sent.example.tr",
                company_name="Already Sent Corp",
                language="TR",
                combined_text="İstanbul ROS 2 robotik Ar-Ge.",
                combined_html="info@already-sent.example.tr",
                all_links=[],
                pages=[],
            ),
            "https://dead-mx.example.tr": CompanyScrapeResult(
                base_url="https://dead-mx.example.tr",
                company_name="Dead MX Robotics",
                language="TR",
                combined_text="İstanbul SLAM ve otonom mobil robot Ar-Ge.",
                combined_html='<a href="mailto:info@dead-mx.example.tr">info@dead-mx.example.tr</a>',
                all_links=["mailto:info@dead-mx.example.tr"],
                pages=[FetchedPage("https://dead-mx.example.tr", 200, "Dead MX", "", "SLAM", [])],
            ),
        }

        fetcher = _TrackingDummyFetcher(pages_map)
        verifier = EmailDeliverabilityVerifier(
            mx_lookup_func=lambda _d, _t: (0, []),  # Boş MX simülasyonu
            host_resolve_func=lambda _h: [],
        )
        links = CandidateLinks(
            sender_name="Muhammed Enes BAL",
            cv_url_tr="https://drive.google.com/cv-tr",
            portfolio_url="https://quantum-blue.github.io/",
        )
        pipeline = AutonomousPipeline(
            db_manager=db,
            search_client=SearchEngineClient(max_results=10, search_backend=lambda q, m: raw_items),
            domain_filter=DomainFilter(),
            page_fetcher=fetcher,  # type: ignore[arg-type]
            decision_engine=DecisionTreeEngine(ats_detector=ATSDetector(), email_extractor=EmailExtractor()),
            prompt_builder=PromptBuilder(links=links),
            llm_client=GeminiLLMClient(api_key=""),
            email_sender=EmailSender(
                smtp_config=SMTPConfig(email="enes@gmail.com", password="pass"),
                db_manager=db,
                dry_run=True,
                email_verifier=verifier,
            ),
            email_verifier=verifier,
        )

        summary = pipeline.run(keywords=["ROS 2"], location="İstanbul")

        # 1. already-sent.example.tr HİÇ Playwright ile kazınmamış olmalı!
        assert "https://already-sent.example.tr" not in fetcher.fetched_urls
        assert "https://dead-mx.example.tr" in fetcher.fetched_urls
        assert summary.cooldown_skipped_count == 1
        assert summary.skipped_invalid_mx_count == 1
        assert summary.dry_run_count == 0
        assert db.is_bounced("info@dead-mx.example.tr") is True

    def test_rotating_discovery_queries_and_cli_history_flag(self, tmp_path: Path) -> None:
        """Günlük rotasyonlu sorgu üretici hem İstanbul/Marmara hem Remote sorguları üretmeli
        ve `--history` / `--no-remote` CLI bayrakları sorunsuz çalışmalı.
        """
        day1 = build_rotating_discovery_queries(day_seed=1, include_remote_global=True)
        day2 = build_rotating_discovery_queries(day_seed=2, include_remote_global=True)
        tr_only = build_rotating_discovery_queries(day_seed=1, include_remote_global=False)

        assert len(day1) == 10
        assert day1[0] != day2[0]
        assert any("remote" in q.lower() for q in day1)
        assert not any("remote" in q.lower() for q in tr_only)

        parsed = parse_cli_args(["--history", "--no-remote"])
        assert parsed.history is True
        assert parsed.no_remote is True
        assert parsed.location == "İstanbul"

        db = DatabaseManager(sqlite_path=tmp_path / "hist.db", cooldown_days=60)
        db.record_application(
            company_name="Milvus Robotics",
            company_url="https://milvusrobotics.com",
            target_email="info@milvusrobotics.com",
            status=ApplicationStatus.SENT,
        )
        buf = StringIO()
        code = run_cli(["--history"], console=Console(file=buf, force_terminal=False, width=120), db_manager=db)
        assert code == 0
        assert "Milvus Robotics" in buf.getvalue()
