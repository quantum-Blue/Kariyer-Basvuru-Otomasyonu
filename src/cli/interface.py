"""Zengin CLI Arayüzü (`argparse` + `rich`) ve Terminal Raporlama Modülü (src/cli/interface.py).

Bu modülün amacı:
1. Kullanıcıya terminal üzerinden esnek ve güvenli komut satırı argümanları sunmak:
   - `--dry-run` (Varsayılan güvenli simülasyon modu) ve `--no-dry-run` (Canlı SMTP gönderim modu)
   - `--limit <N>` (Oturumda gönderilecek maksimum başvuru sayısı)
   - `--keywords <K1> <K2> ...` (Özel arama anahtar kelimeleri)
   - `--location <Konum>` (Hedef şehir veya ülke, varsayılan: Türkiye)
   - `--stats` (SQLite veritabanındaki toplam başvuru ve ATS istatistiklerini tablo olarak gösterir)
   - `--manual-list` (Manuel form doldurulması gereken `MANUAL_ATS` kuyruğunu listeler)
   - `--ingest-pdfs` (`cv/` ve `portfolio/` klasörlerindeki PDF belgelerini ChromaDB'ye indeksler)
   - `--schedule` (Faz 16'daki günlük otonom zamanlayıcıyı başlatır)
2. **Kullanıcı Dostu Argüman Doğrulaması (Faz 15 Kritik Kabul Kriteri):**
   Standart `argparse` geçersiz bir argüman (`--limit -5`, `--limit abc` vb.) aldığında
   kaba bir `SystemExit` veya İngilizce hata mesajı basar. Bu modül `ArgumentParser.error`
   metodunu özelleştirerek tüm hataları anlaşılır Türkçe mesajlarla `CLIArgumentError`
   olarak yakalar ve kullanıcıya temiz bir bilgi paneli gösterir.
3. **`rich` Kütüphanesi ile Renkli Terminal Panelleri ve Özet Tabloları:**
   Orkestratörün çalışması tamamlandığında kaç rehber sitesinin (`clutch.co`, `f6s.com`)
   elendiğini, kaç şirkete mail atıldığını/simüle edildiğini ve her şirketin durumunu
   renkli `rich.table.Table` tablolarıyla ekrana basar.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from src.config.settings import AppSettings, load_settings
from src.database.db_manager import ApplicationRecord, DatabaseManager, ManualATSRecord
from src.mailer.bounce_checker import BounceSyncSummary, sync_gmail_bounces
from src.mailer.email_sender import SMTPConfig
from src.orchestrator.pipeline import PipelineRunSummary, run_pipeline
from src.rag.chunker import chunk_pdf_document
from src.rag.embedder import MultilingualEmbedder
from src.rag.pdf_loader import extract_text_from_pdf
from src.rag.vector_store import VectorStoreManager
from src.reporting.digest_mailer import build_weekly_digest_email, send_digest_email
from src.reporting.report_exporter import DEFAULT_EXPORT_DIR, export_all_reports_to_csv
from src.scraper.domain_filter import DomainFilter
from src.scraper.technopark_harvester import (
    DEFAULT_SEED_POOL_PATH,
    SeedPoolManager,
    TechnoparkHarvester,
    TechnoparkHarvestResult,
)
from src.utils.logger import get_logger, setup_logging

logger = get_logger(__name__)


class CLIArgumentError(Exception):
    """Geçersiz komut satırı argümanı verildiğinde fırlatılan kullanıcı dostu hata."""


@dataclass(frozen=True)
class ParsedCLIArgs:
    """Doğrulanmış komut satırı argümanlarını taşıyan veri modeli."""

    dry_run: bool = True
    limit: int | None = None
    keywords: list[str] = field(default_factory=list)
    location: str = "İstanbul"
    intent: str = "kariyer"
    no_remote: bool = False
    stats: bool = False
    history: bool = False
    check_bounces: bool = False
    manual_list: bool = False
    ingest_pdfs: bool = False
    refresh_seeds: bool = False
    export_csv: bool = False
    send_digest: bool = False
    digest_days: int = 7
    schedule: bool = False
    config_path: str = "config/settings.yaml"
    env_path: str = ".env"


class _FriendlyArgumentParser(argparse.ArgumentParser):
    """`sys.exit` çağırmak yerine Türkçe açıklamalı `CLIArgumentError` fırlatan özel `ArgumentParser`."""

    def error(self, message: str) -> None:
        raise CLIArgumentError(
            f"Geçersiz komut satırı argümanı: {message}. "
            f"Yardım için '--help' parametresini kullanabilirsiniz."
        )


def _positive_int_validator(raw_value: str) -> int:
    """`--limit` parametresinin 1 veya daha büyük pozitif bir tam sayı olduğunu doğrular."""
    try:
        parsed = int(raw_value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"'--limit' değeri bir tam sayı olmalıdır, alınan: '{raw_value}'"
        ) from exc

    if parsed <= 0:
        raise argparse.ArgumentTypeError(
            f"'--limit' değeri pozitif bir tam sayı (>= 1) olmalıdır, alınan: {parsed}"
        )
    return parsed


def parse_cli_args(argv: Sequence[str] | None = None) -> ParsedCLIArgs:
    """Komut satırı argümanlarını ayrıştırır ve sınır değer doğrulamalarından geçirir."""
    parser = _FriendlyArgumentParser(
        prog="career-assistant",
        description="Yapay Zekâ Destekli Otonom Kariyer Asistanı (Muhammed Enes BAL)",
    )

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Sıfır riskli simülasyon modunda çalıştırır (hiçbir gerçek e-posta gönderilmez).",
    )
    mode_group.add_argument(
        "--no-dry-run",
        action="store_true",
        default=False,
        help="Canlı gönderim modunu etkinleştirir (Gmail SMTP üzerinden gerçek e-posta gönderir).",
    )

    parser.add_argument(
        "--limit",
        type=_positive_int_validator,
        default=None,
        help="Bu oturumda gönderilecek maksimum başvuru sayısı (pozitif tam sayı).",
    )
    parser.add_argument(
        "--keywords",
        nargs="+",
        default=None,
        help="Arama yapılacak teknik uzmanlık kelimeleri (Örn: --keywords 'ROS 2' 'SLAM').",
    )
    parser.add_argument(
        "--location",
        type=str,
        default="İstanbul",
        help="Hedef şehir veya ülke (Varsayılan: İstanbul ve Marmara yakın çevresi).",
    )
    parser.add_argument(
        "--intent",
        type=str,
        default="kariyer",
        help="Arama niyeti kelimesi (Varsayılan: kariyer).",
    )
    parser.add_argument(
        "--no-remote",
        action="store_true",
        help="Yabancı şirketlerin EMEA/Türkiye Remote aramalarını devre dışı bırakır.",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="SQLite veritabanındaki genel başvuru istatistiklerini gösterir ve çıkar.",
    )
    parser.add_argument(
        "--history",
        action="store_true",
        help="Son gönderilen/işlenen başvuru geçmişini (şirket, e-posta, durum) tablo olarak gösterir.",
    )
    parser.add_argument(
        "--check-bounces",
        action="store_true",
        help="Gmail gelen kutusundaki teslim edilemeyen (mailer-daemon) iletileri salt-okunur tarar ve kara listeye işler.",
    )
    parser.add_argument(
        "--manual-list",
        action="store_true",
        help="Manuel başvuru yapılması gereken ATS (Greenhouse, Lever vb.) şirket listesini gösterir.",
    )
    parser.add_argument(
        "--ingest-pdfs",
        action="store_true",
        help="cv/ ve portfolio/ klasörlerindeki PDF belgelerini okuyup ChromaDB'ye kaydeder.",
    )
    parser.add_argument(
        "--refresh-seeds",
        action="store_true",
        help="İTÜ ARI, Teknopark İstanbul, Bilişim Vadisi ve YTÜ Teknopark dizinlerinden data/seed_companies.json havuzunu günceller.",
    )
    parser.add_argument(
        "--export-csv",
        action="store_true",
        help="Başvuru geçmişini ve Manuel ATS listesini Excel uyumlu CSV olarak exports/ klasörüne dışa aktarır.",
    )
    parser.add_argument(
        "--send-digest",
        action="store_true",
        help="Son N günün özet raporunu oluşturur (--dry-run ile önizler, --no-dry-run ile kendi Gmail adresinize gönderir).",
    )
    parser.add_argument(
        "--digest-days",
        type=_positive_int_validator,
        default=7,
        help="--send-digest raporu için kaç gün geriye bakılacağı (Varsayılan: 7 gün).",
    )
    parser.add_argument(
        "--schedule",
        action="store_true",
        help="Günlük otonom zamanlayıcı (daemon) modunu başlatır.",
    )
    parser.add_argument(
        "--config",
        type=str,
        default="config/settings.yaml",
        help="YAML konfigürasyon dosyası yolu.",
    )
    parser.add_argument(
        "--env-file",
        type=str,
        default=".env",
        help="Ortam değişkenleri (.env) dosyası yolu.",
    )

    ns = parser.parse_args(list(argv) if argv is not None else None)

    # --no-dry-run açıkça verilmediği sürece her zaman güvenli dry_run=True kullanılır
    effective_dry_run = not bool(ns.no_dry_run)

    cleaned_keywords: list[str] = []
    if ns.keywords is not None:
        cleaned_keywords = [str(k).strip() for k in ns.keywords if str(k).strip()]
        if not cleaned_keywords:
            raise CLIArgumentError(
                "Geçersiz '--keywords' parametresi: En az bir geçerli anahtar kelime girilmelidir."
            )

    return ParsedCLIArgs(
        dry_run=effective_dry_run,
        limit=ns.limit,
        keywords=cleaned_keywords,
        location=(ns.location or "İstanbul").strip(),
        intent=(ns.intent or "kariyer").strip(),
        no_remote=bool(ns.no_remote),
        stats=bool(ns.stats),
        history=bool(ns.history),
        check_bounces=bool(ns.check_bounces),
        manual_list=bool(ns.manual_list),
        ingest_pdfs=bool(ns.ingest_pdfs),
        refresh_seeds=bool(ns.refresh_seeds),
        export_csv=bool(ns.export_csv),
        send_digest=bool(ns.send_digest),
        digest_days=int(ns.digest_days),
        schedule=bool(ns.schedule),
        config_path=str(ns.config),
        env_path=str(ns.env_file),
    )


def render_stats_table(
    stats: dict[str, Any],
    console: Console,
    daily_limit: int = 10,
    seed_pool_count: int | None = None,
) -> None:
    """SQLite veritabanından alınan genel başvuru istatistiklerini `rich` tablosu olarak basar."""
    cooldown_days = int(stats.get("cooldown_days", 60))
    today_sent = int(stats.get("today_sent_count", 0))

    table = Table(title="📊 Otonom Kariyer Asistanı — Veritabanı İstatistikleri", show_lines=True)
    table.add_column("Metrik", style="cyan", no_wrap=True)
    table.add_column("Değer", style="bold green", justify="right")

    table.add_row("Bugünkü Gönderim / Günlük Kota", f"{today_sent} / {daily_limit}")
    table.add_row("Toplam Gerçek Gönderilen E-posta (SENT)", str(stats.get("sent_count", 0)))
    table.add_row("Teslim Edilemeyen / Geri Dönen (BOUNCED)", str(stats.get("bounced_count", 0)))
    table.add_row("Simülasyon Kaydı (DRY_RUN)", str(stats.get("dry_run_count", 0)))
    table.add_row(f"{cooldown_days} Gün Cooldown Nedeniyle Atlanan (SKIPPED)", str(stats.get("skipped_count", 0)))
    table.add_row("Başarısız Gönderim Denemesi (FAILED)", str(stats.get("failed_count", 0)))
    table.add_row("Toplam İşlenen Başvuru Kaydı", str(stats.get("total_applications", 0)))
    table.add_row("Manuel ATS Kuyruğundaki Şirket Sayısı (MANUAL_ATS)", str(stats.get("manual_ats_count", 0)))
    if seed_pool_count is not None:
        table.add_row("Teknopark Tohum Havuzu (seed_companies.json)", str(seed_pool_count))

    console.print(table)


def render_technopark_harvest_report(
    result: TechnoparkHarvestResult,
    total_saved: int,
    seed_file: Path,
    console: Console,
) -> None:
    """4 İstanbul/Gebze teknoparkından yapılan firma hasadının özet tablosunu basar."""
    table = Table(title="🏭 Teknopark Firma Havuzu Hasat Raporu", show_lines=True)
    table.add_column("Teknopark", style="bold cyan")
    table.add_column("İncelenen Kayıt", justify="right", style="dim")
    table.add_column("Hedef Ar-Ge Şirketi", justify="right", style="bold green")
    table.add_column("Durum", style="yellow")

    for park, count in result.counts_by_park.items():
        raw_cnt = result.raw_seen_by_park.get(park, 0)
        err = result.errors_by_park.get(park, "")
        status_txt = f"Hata (İzole): {err[:60]}" if err else "Başarılı"
        table.add_row(park, str(raw_cnt), str(count), status_txt)

    console.print(table)
    console.print(
        Panel(
            f"[bold green]✅ Toplam {total_saved} benzersiz İstanbul/Gebze teknopark Ar-Ge şirketi "
            f"yerel havuza kaydedildi:[/bold green] {seed_file}",
            title="Teknopark Tohum Havuzu Güncellendi",
            border_style="green",
        )
    )


def render_history_table(records: Sequence[ApplicationRecord], console: Console) -> None:
    """Son başvuru geçmişini `rich` tablosu olarak basar."""
    table = Table(title="📜 Son Başvuru Geçmişi", show_lines=True)
    table.add_column("Tarih", style="dim")
    table.add_column("Şirket Adı", style="bold cyan")
    table.add_column("Dil", justify="center")
    table.add_column("Durum", style="bold green")
    table.add_column("Alıcı E-posta", style="yellow")

    if not records:
        console.print(
            Panel("Henüz veritabanında başvuru kaydı bulunmuyor.", title="Bilgi", border_style="yellow")
        )
        return

    for rec in records:
        short_date = rec.sent_at[:16].replace("T", " ")
        table.add_row(short_date, rec.company_name, rec.language, rec.status.value, rec.target_email)

    console.print(table)


def render_bounce_sync_report(summary: BounceSyncSummary, console: Console) -> None:
    """Gmail IMAP bounce senkronizasyon sonucunu terminale basar."""
    if summary.error:
        console.print(Panel(f"[yellow]{summary.error}[/yellow]", title="Bounce Taraması", border_style="yellow"))
        return

    if not summary.detected_bounces:
        console.print(
            Panel(
                f"Toplam {summary.checked_messages} mailer-daemon bildirimi incelendi; yeni teslim edilemeyen adres bulunmadı.",
                title="✅ Bounce Taraması Temiz",
                border_style="green",
            )
        )
        return

    table = Table(
        title=f"🛡️ Tespit Edilen Geri Dönen (Bounce) Adresler (Yeni: {summary.newly_recorded_count})",
        show_lines=True,
    )
    table.add_column("E-posta Adresi", style="bold red")
    table.add_column("Teslimat Hatası Nedeni", style="yellow")
    for item in summary.detected_bounces:
        table.add_row(item.email, item.reason[:100])
    console.print(table)


def render_manual_ats_table(records: Sequence[ManualATSRecord], console: Console) -> None:
    """Manuel form doldurulması gereken ATS şirketlerini `rich` tablosu olarak basar."""
    table = Table(
        title="📝 Manuel Başvuru Kuyruğu (ATS Tespit Edilen Şirketler)",
        show_lines=True,
    )
    table.add_column("#", style="dim", justify="right")
    table.add_column("Şirket Adı", style="bold cyan")
    table.add_column("ATS Sağlayıcısı", style="magenta")
    table.add_column("Dil", justify="center")
    table.add_column("Doğrudan ATS Başvuru Bağlantısı", style="underline blue")

    if not records:
        console.print(
            Panel(
                "Henüz manuel ATS kuyruğunda kayıtlı şirket bulunmuyor.",
                title="Bilgi",
                border_style="yellow",
            )
        )
        return

    for idx, rec in enumerate(records, start=1):
        table.add_row(
            str(idx),
            rec.company_name,
            rec.ats_provider or "-",
            rec.language,
            rec.ats_url,
        )

    console.print(table)


def render_pipeline_summary(summary: PipelineRunSummary, console: Console) -> None:
    """Orkestratör çalışmasının genel özetini ve şirket bazlı sonuçlarını terminale basar."""
    mode_label = (
        "[bold yellow]SİMÜLASYON (DRY-RUN)[/bold yellow]"
        if summary.dry_run
        else "[bold red]CANLI GÖNDERİM (LIVE SMTP)[/bold red]"
    )
    overview = Table(title="🚀 Otonom Çalışma Özeti", show_header=True, show_lines=True)
    overview.add_column("Aşama / Gösterge", style="cyan")
    overview.add_column("Sonuç", style="bold white", justify="right")

    overview.add_row("Çalışma Modu", mode_label)
    if summary.seed_candidates_loaded > 0:
        overview.add_row("Teknopark Havuzundan Yüklenen Aday", str(summary.seed_candidates_loaded))
    overview.add_row("Çalıştırılan Dork Sorgu Sayısı", str(len(summary.queries_executed)))
    overview.add_row("Ham Arama Motoru Sonucu", str(summary.total_search_results))
    overview.add_row("Elenen Rehber/Liste Sitesi (Anti-Aggregator)", str(summary.filtered_aggregator_count))
    overview.add_row("Analiz Edilen Gerçek Şirket Adayı", str(summary.valid_company_candidates))
    overview.add_row("Canlı Gönderilen E-posta (SENT)", str(summary.sent_count))
    overview.add_row("Simüle Edilen E-posta (DRY_RUN)", str(summary.dry_run_count))
    overview.add_row("Manuel ATS Listesine Ayrılan (MANUAL_ATS)", str(summary.manual_ats_count))
    overview.add_row("Cooldown Kuralıyla Atlanan (COOLDOWN)", str(summary.cooldown_skipped_count))
    overview.add_row("Geçersiz MX / Bounce Korumasıyla Engellenen", str(summary.skipped_invalid_mx_count))
    overview.add_row("Sektör Dışı / Perakende Elenen (IRRELEVANT)", str(summary.skipped_irrelevant_count))
    overview.add_row("Geçerli E-postası Olmayan (SKIP)", str(summary.skipped_no_email_count))
    overview.add_row("İzole Edilen Hata Sayısı (Fault Isolation)", str(summary.isolated_errors))
    if summary.csv_exported_path:
        overview.add_row("Güncellenen CSV Raporu", summary.csv_exported_path)
    if summary.digest_email_sent:
        overview.add_row("Kendinize Özet E-posta", "GÖNDERİLDİ")

    console.print(overview)

    if summary.company_reports:
        details = Table(title="🏢 Şirket Bazlı İşlem Raporu", show_lines=True)
        details.add_column("Şirket Adı", style="bold cyan")
        details.add_column("Dil", justify="center")
        details.add_column("Durum", style="bold green")
        details.add_column("Hedef E-posta / ATS URL", style="yellow")
        details.add_column("Açıklama", style="dim")

        for rep in summary.company_reports:
            target_info = rep.target_email or rep.ats_url or rep.company_url
            details.add_row(
                rep.company_name,
                rep.language,
                rep.status,
                target_info,
                rep.detail[:90],
            )
        console.print(details)


def ingest_workspace_pdfs(settings: AppSettings, console: Console) -> int:
    """`cv/` ve `portfolio/` klasörlerindeki tüm PDF belgelerini okuyup ChromaDB'ye kaydeder."""
    pdf_files: list[Path] = []
    for folder_name in ("cv", "portfolio"):
        folder_path = Path(folder_name)
        if folder_path.exists() and folder_path.is_dir():
            pdf_files.extend(sorted(folder_path.glob("*.pdf")))

    if not pdf_files:
        console.print("[yellow]Uyarı: 'cv/' veya 'portfolio/' klasörlerinde PDF dosyası bulunamadı.[/yellow]")
        return 0

    embedder = MultilingualEmbedder.get_instance(model_name=settings.rag.embedding_model)
    store = VectorStoreManager(
        persist_directory=settings.rag.chroma_persist_dir,
        collection_name=settings.rag.collection_name,
        embedder=embedder,
    )

    total_chunks = 0
    for pdf_path in pdf_files:
        doc = extract_text_from_pdf(pdf_path)
        chunks = chunk_pdf_document(
            doc,
            chunk_size=settings.rag.chunk_size,
            chunk_overlap=settings.rag.chunk_overlap,
        )
        store.upsert_chunks(chunks)
        total_chunks += len(chunks)

    console.print(
        f"[bold green]✅ {len(pdf_files)} PDF belgesi ({total_chunks} metin parçası) "
        f"ChromaDB vektör veritabanına başarıyla indekslendi.[/bold green]"
    )
    return total_chunks


def run_cli(
    argv: Sequence[str] | None = None,
    console: Console | None = None,
    db_manager: DatabaseManager | None = None,
    pipeline_runner: Callable[..., PipelineRunSummary] | None = None,
    seed_pool_path: str | Path = DEFAULT_SEED_POOL_PATH,
    export_dir: str | Path = DEFAULT_EXPORT_DIR,
    harvester: TechnoparkHarvester | None = None,
    smtp_factory: Callable[[str, int, float], Any] | None = None,
) -> int:
    """CLI argümanlarını ayrıştırır ve ilgili komutu (`--stats`, `--manual-list`, pipeline vb.) çalıştırır.

    Returns:
        İşletim sistemi çıkış kodu (`0`: başarılı, `2`: argüman hatası, `1`: çalışma hatası).
    """
    out_console = console or Console()

    try:
        parsed = parse_cli_args(argv)
    except CLIArgumentError as exc:
        out_console.print(
            Panel(
                f"[bold red][HATA] {exc}[/bold red]",
                title="Komut Satırı Hatası",
                border_style="red",
            )
        )
        return 2

    try:
        settings = load_settings(yaml_path=parsed.config_path, env_path=parsed.env_path)
        setup_logging(
            log_file=settings.logging.log_file,
            level=settings.logging.level,
            max_bytes=settings.logging.max_bytes,
            backup_count=settings.logging.backup_count,
        )
    except Exception as exc:
        out_console.print(f"[bold red][HATA] Konfigürasyon yüklenemedi: {exc}[/bold red]")
        return 1

    resolved_db = db_manager or DatabaseManager(
        sqlite_path=settings.database.sqlite_path,
        cooldown_days=settings.mailer.cooldown_days,
    )

    # 1. Yalnızca İstatistik Görüntüleme (--stats)
    if parsed.stats:
        seed_mgr = SeedPoolManager(seed_pool_path)
        seed_cnt = seed_mgr.count() if seed_mgr.exists() else None
        render_stats_table(
            resolved_db.get_statistics(),
            out_console,
            daily_limit=settings.mailer.daily_limit,
            seed_pool_count=seed_cnt,
        )
        return 0

    # 1.5. Son Başvuru Geçmişini Görüntüleme (--history)
    if parsed.history:
        render_history_table(resolved_db.get_recent_applications(limit=25), out_console)
        return 0

    # 1.6. Gmail Gelen Kutusu Bounce Taraması (--check-bounces)
    if parsed.check_bounces:
        sync_res = sync_gmail_bounces(settings.env, resolved_db)
        render_bounce_sync_report(sync_res, out_console)
        return 0

    # 1.7. İstanbul/Gebze Teknopark Tohum Havuzunu Güncelleme (--refresh-seeds)
    if parsed.refresh_seeds:
        domain_filter = DomainFilter(
            blacklisted_domains=settings.scraper.blacklisted_domains,
            blacklisted_title_patterns=settings.scraper.blacklisted_title_patterns,
        )
        active_harvester = harvester or TechnoparkHarvester(domain_filter=domain_filter)
        harvest_res = active_harvester.harvest_all()
        seed_mgr = SeedPoolManager(seed_pool_path)
        saved_seeds = seed_mgr.save_seeds(harvest_res.companies, merge_existing=True)
        render_technopark_harvest_report(
            result=harvest_res,
            total_saved=len(saved_seeds),
            seed_file=seed_mgr.seed_file,
            console=out_console,
        )
        return 0

    # 1.8. Excel Uyumlu CSV Dışa Aktarımı (--export-csv)
    if parsed.export_csv:
        csv_res = export_all_reports_to_csv(resolved_db, export_dir=export_dir)
        out_console.print(
            Panel(
                f"[bold green]✅ Excel uyumlu (UTF-8-BOM) CSV raporları güncellendi:[/bold green]\n"
                f"• Başvuru Geçmişi : [cyan]{csv_res.applications_csv_path}[/cyan] ({csv_res.applications_exported} kayıt)\n"
                f"• Manuel ATS Listesi: [cyan]{csv_res.manual_ats_csv_path}[/cyan] ({csv_res.manual_ats_exported} kayıt)",
                title="📊 CSV Dışa Aktarım Tamamlandı",
                border_style="green",
            )
        )
        return 0

    # 1.9. Haftalık / Son N Günlük Özet Raporu (--send-digest)
    if parsed.send_digest:
        csv_res = export_all_reports_to_csv(resolved_db, export_dir=export_dir)
        digest = build_weekly_digest_email(
            db_manager=resolved_db,
            days=parsed.digest_days,
            daily_limit=settings.mailer.daily_limit,
            sender_name=settings.env.sender_name,
            csv_export=csv_res,
        )
        send_res = send_digest_email(
            smtp_config=SMTPConfig.from_env_config(settings.env),
            content=digest,
            dry_run=parsed.dry_run,
            force_send_if_empty=True,
            smtp_factory=smtp_factory,
        )
        if parsed.dry_run:
            out_console.print(
                Panel(
                    f"[bold yellow]Konu:[/bold yellow] {digest.subject}\n\n{digest.body}",
                    title="📧 Özet Rapor Önizleme (DRY-RUN — E-posta Gönderilmedi)",
                    border_style="yellow",
                )
            )
        elif send_res.sent:
            out_console.print(
                Panel(
                    f"[bold green]✅ Özet rapor e-postası başarıyla gönderildi:[/bold green] {send_res.recipient}\n"
                    f"Konu: {send_res.subject}",
                    title="📧 Özet Rapor Gönderildi",
                    border_style="green",
                )
            )
        else:
            out_console.print(
                Panel(
                    f"[bold red]⚠️ Özet rapor gönderilemedi:[/bold red] {send_res.error_message}",
                    title="Özet Rapor Hatası",
                    border_style="red",
                )
            )
            return 1
        return 0

    # 2. Yalnızca Manuel ATS Listesi Görüntüleme (--manual-list)
    if parsed.manual_list:
        render_manual_ats_table(resolved_db.get_manual_ats_queue(), out_console)
        return 0

    # 3. PDF Belgelerini ChromaDB'ye İndeksleme (--ingest-pdfs)
    if parsed.ingest_pdfs:
        ingest_workspace_pdfs(settings, out_console)
        return 0

    # 4. Zamanlayıcı (Scheduler) Modu (--schedule -> Faz 16)
    if parsed.schedule:
        from src.orchestrator.scheduler import AutonomousScheduler

        scheduler = AutonomousScheduler(
            schedule_time=settings.app.schedule_time,
            job_func=lambda: (pipeline_runner or run_pipeline)(
                keywords=parsed.keywords or None,
                location=parsed.location,
                intent=parsed.intent,
                max_applications=parsed.limit,
                dry_run=parsed.dry_run,
                settings=settings,
            ),
        )
        out_console.print(
            f"[bold cyan]⏰ Günlük zamanlayıcı başlatıldı (Her gün saat {settings.app.schedule_time}).[/bold cyan]"
        )
        scheduler.run_forever()
        return 0

    # 5. Standart Otonom Başvuru Pipeline Çalıştırması
    runner = pipeline_runner or run_pipeline
    run_kwargs: dict[str, Any] = {
        "keywords": parsed.keywords or None,
        "location": parsed.location,
        "intent": parsed.intent,
        "max_applications": parsed.limit,
        "dry_run": parsed.dry_run,
        "settings": settings,
    }
    if parsed.no_remote:
        run_kwargs["include_remote_global"] = False
    summary = runner(**run_kwargs)
    render_pipeline_summary(summary, out_console)
    return 0

