"""Günlük ve Haftalık Otomatik Özet Raporu E-posta Göndericisi (src/reporting/digest_mailer.py).

Bu modülün amacı:
1. Günlük arka plan otonom çalışması bittiğinde, o gün hangi şirketlere başvuru
   gönderildiğini, yeni tespit edilen `MANUAL_ATS` linklerini, MX/bounce korumasıyla
   engellenen adresleri ve güncel veritabanı istatistiklerini tek bir düzenli Türkçe
   özet e-posta olarak **kullanıcının kendi Gmail adresine (`SMTP_EMAIL`)** iletmek.
2. Kullanıcının istediği zaman (`main.py --send-digest --digest-days 7`) son 7 günün
   (veya seçilen gün sayısının) toplu başvuru ve manuel ATS özetini kendi mailine
   gönderebilmesini veya `--dry-run` ile terminalde önizleyebilmesini sağlamak.
3. **Sıfır Riskli `DRY-RUN` Koruması:**
   `dry_run=True` olduğunda ASLA SMTP soketi açılmaz; yalnızca simüle edilir.
4. **Gereksiz Mail Spam Koruması:**
   Hiç yeni başvuru, yeni ATS veya yeni bounce kaydı yoksa (`has_activity=False`)
   kullanıcının gelen kutusunu boş raporlarla kirletmez (açıkça `force_send_if_empty=True`
   istenmedikçe).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any

from src.database.db_manager import ApplicationStatus, DatabaseManager
from src.mailer.email_sender import (
    SMTPConfig,
    _default_smtp_ssl_factory,
    build_utf8_mime_message,
)
from src.reporting.report_exporter import CsvExportResult
from src.utils.logger import get_logger

if TYPE_CHECKING:
    from src.orchestrator.pipeline import PipelineRunSummary

logger = get_logger(__name__)


@dataclass(frozen=True)
class DigestEmailContent:
    """Kullanıcının kendi adresine gönderilecek özet raporun konu ve gövde metni."""

    subject: str
    body: str
    has_activity: bool


@dataclass(frozen=True)
class DigestSendResult:
    """Özet rapor e-postası gönderim işleminin sonucu."""

    sent: bool
    simulated: bool
    skipped_no_activity: bool
    recipient: str
    subject: str
    error_message: str = ""


def build_daily_digest_email(
    summary: PipelineRunSummary,
    db_stats: dict[str, Any],
    daily_limit: int = 10,
    csv_export: CsvExportResult | None = None,
    report_date: date | None = None,
) -> DigestEmailContent:
    """Tek bir otonom pipeline çalışmasının (`PipelineRunSummary`) günlük özet e-postasını oluşturur."""
    day_str = (report_date or date.today()).strftime("%d.%m.%Y")

    sent_items = [r for r in summary.company_reports if r.status == "SENT"]
    ats_items = [r for r in summary.company_reports if r.status == "MANUAL_ATS"]
    failed_items = [
        r for r in summary.company_reports if r.status in ("FAILED", "ISOLATED_ERROR")
    ]
    blocked_mx_items = [
        r for r in summary.company_reports if r.status == "SKIP_INVALID_MX"
    ]

    has_activity = bool(
        summary.sent_count > 0
        or summary.manual_ats_count > 0
        or summary.bounces_synced_count > 0
        or summary.failed_send_count > 0
    )

    subject = (
        f"[Otonom Kariyer Asistanı] Günlük Özet — "
        f"{summary.sent_count} Başvuru, {summary.manual_ats_count} Yeni ATS ({day_str})"
    )

    cooldown_days = int(db_stats.get("cooldown_days", 60))
    today_sent = int(db_stats.get("today_sent_count", summary.sent_count))

    lines: list[str] = [
        f"Merhaba {db_stats.get('sender_name', 'Muhammed Enes BAL')},",
        "",
        f"{day_str} tarihli Otonom Kariyer Asistanı günlük çalışma özeti aşağıdadır:",
        "",
        "=== 1. ÇALIŞMA ÖZETİ ===",
        f"- Bu Oturumda Gönderilen Başvuru (SENT)      : {summary.sent_count}",
        f"- Bugünkü Toplam Kota Kullanımı              : {today_sent} / {daily_limit}",
        f"- Yeni Bulunan Manuel ATS Şirketi            : {summary.manual_ats_count}",
        f"- Teknopark Havuzundan Yüklenen Aday         : {getattr(summary, 'seed_candidates_loaded', 0)}",
        f"- Geçersiz MX / Bounce Korumasıyla Engellenen: {summary.skipped_invalid_mx_count}",
        f"- Sektör Dışı / Perakende Elenen             : {summary.skipped_irrelevant_count}",
        f"- {cooldown_days} Gün Cooldown ile Atlanan           : {summary.cooldown_skipped_count}",
        f"- Gelen Kutusundan Senkronize Edilen Bounce  : {summary.bounces_synced_count}",
        f"- Başarısız / İzole Edilen Hata              : {summary.failed_send_count + summary.isolated_errors}",
        "",
    ]

    if sent_items:
        lines.append("=== 2. BUGÜN BAŞVURU GÖNDERİLEN ŞİRKETLER ===")
        for idx, item in enumerate(sent_items, start=1):
            region_tag = f" | {item.region_tier}" if item.region_tier else ""
            lines.append(
                f"{idx}. {item.company_name} [{item.language}{region_tag}] -> {item.target_email}"
            )
            if item.company_url:
                lines.append(f"   Web: {item.company_url}")
        lines.append("")

    if ats_items:
        lines.append("=== 3. MANUEL BAŞVURU GEREKTİREN YENİ ATS LİNKLERİ ===")
        lines.append("(Bu şirketler doğrudan form kullandığı için otomatik e-posta atılmadı.)")
        for idx, item in enumerate(ats_items, start=1):
            lines.append(f"{idx}. {item.company_name} [{item.language}]")
            lines.append(f"   ATS Linki: {item.ats_url or item.company_url}")
        lines.append("")

    if blocked_mx_items:
        lines.append("=== 4. GEÇERSİZ MX / BOUNCE KORUMASIYLA ENGELLENEN ADRESLER ===")
        for item in blocked_mx_items[:10]:
            lines.append(f"- {item.company_name}: {item.target_email} ({item.detail[:110]})")
        lines.append("")

    if failed_items:
        lines.append("=== 5. HATA ALAN / İZOLE EDİLEN KAYITLAR ===")
        for item in failed_items[:10]:
            lines.append(f"- {item.company_name} ({item.status}): {item.detail[:120]}")
        lines.append("")

    lines.extend(
        [
            "=== GENEL VERİTABANI DURUMU ===",
            f"- Toplam Gönderilen Başvuru (SENT)  : {db_stats.get('sent_count', 0)}",
            f"- Toplam Geri Dönen (BOUNCED)       : {db_stats.get('bounced_count', 0)}",
            f"- Toplam Manuel ATS Kuyruğu         : {db_stats.get('manual_ats_count', 0)}",
        ]
    )

    if csv_export is not None:
        lines.extend(
            [
                "",
                "=== GÜNCELLENEN EXCEL / CSV RAPORLARI ===",
                f"- Başvurular : {csv_export.applications_csv_path} ({csv_export.applications_exported} kayıt)",
                f"- Manuel ATS : {csv_export.manual_ats_csv_path} ({csv_export.manual_ats_exported} kayıt)",
            ]
        )

    lines.extend(["", "İyi çalışmalar,", "Otonom Kariyer Asistanı"])
    return DigestEmailContent(
        subject=subject,
        body="\n".join(lines),
        has_activity=has_activity,
    )


def build_weekly_digest_email(
    db_manager: DatabaseManager,
    days: int = 7,
    daily_limit: int = 10,
    sender_name: str = "Muhammed Enes BAL",
    csv_export: CsvExportResult | None = None,
    reference_time: datetime | None = None,
) -> DigestEmailContent:
    """Son `days` (varsayılan 7) gün içindeki tüm başvuruları ve yeni ATS linklerini özetler."""
    safe_days = max(1, int(days))
    now_utc = reference_time or datetime.now(timezone.utc)
    day_str = now_utc.strftime("%d.%m.%Y")

    recent_apps = db_manager.get_applications_since(days=safe_days, reference_time=now_utc)
    recent_ats = db_manager.get_manual_ats_since(days=safe_days, reference_time=now_utc)
    stats = db_manager.get_statistics()

    sent_apps = [a for a in recent_apps if a.status == ApplicationStatus.SENT]
    bounced_apps = [a for a in recent_apps if a.status == ApplicationStatus.BOUNCED]
    failed_apps = [a for a in recent_apps if a.status == ApplicationStatus.FAILED]

    has_activity = bool(sent_apps or recent_ats or bounced_apps or failed_apps)
    period_label = "Haftalık" if safe_days == 7 else f"Son {safe_days} Günlük"

    subject = (
        f"[Otonom Kariyer Asistanı] {period_label} Özet — "
        f"{len(sent_apps)} Başvuru, {len(recent_ats)} Manuel ATS ({day_str})"
    )

    lines: list[str] = [
        f"Merhaba {sender_name},",
        "",
        f"Son {safe_days} güne ait ({day_str} itibarıyla) Otonom Kariyer Asistanı özet raporunuz:",
        "",
        f"=== 1. SON {safe_days} GÜN ÖZETİ ===",
        f"- Gönderilen Başvuru (SENT)          : {len(sent_apps)}",
        f"- Geri Dönen / Bounce (BOUNCED)      : {len(bounced_apps)}",
        f"- Başarısız Gönderim (FAILED)        : {len(failed_apps)}",
        f"- Yeni Keşfedilen Manuel ATS Linki   : {len(recent_ats)}",
        f"- Bugünkü Kota Kullanımı             : {stats.get('today_sent_count', 0)} / {daily_limit}",
        "",
    ]

    if sent_apps:
        lines.append(f"=== 2. SON {safe_days} GÜNDE BAŞVURULAN ŞİRKETLER ({len(sent_apps)}) ===")
        for idx, rec in enumerate(sent_apps, start=1):
            short_dt = rec.sent_at[:10]
            lines.append(
                f"{idx}. [{short_dt}] {rec.company_name} ({rec.language}) -> {rec.target_email}"
            )
            if rec.company_url:
                lines.append(f"   Web: {rec.company_url}")
        lines.append("")

    if recent_ats:
        lines.append(f"=== 3. MANUEL BAŞVURU BEKLEYEN ATS LİNKLERİ ({len(recent_ats)}) ===")
        for idx, rec in enumerate(recent_ats, start=1):
            provider = f" ({rec.ats_provider})" if rec.ats_provider else ""
            lines.append(f"{idx}. {rec.company_name}{provider} [{rec.language}]")
            lines.append(f"   ATS Linki: {rec.ats_url}")
        lines.append("")

    if bounced_apps:
        lines.append("=== 4. GERİ DÖNEN (BOUNCED) ADRESLER ===")
        for rec in bounced_apps:
            lines.append(f"- {rec.company_name}: {rec.target_email} ({rec.error_message[:100]})")
        lines.append("")

    lines.extend(
        [
            "=== GENEL VERİTABANI TOPLAMI ===",
            f"- Toplam Gönderilen (SENT)     : {stats.get('sent_count', 0)}",
            f"- Toplam Geri Dönen (BOUNCED)  : {stats.get('bounced_count', 0)}",
            f"- Toplam Manuel ATS Kuyruğu    : {stats.get('manual_ats_count', 0)}",
            f"- Aktif Cooldown Süresi        : {stats.get('cooldown_days', 60)} gün",
        ]
    )

    if csv_export is not None:
        lines.extend(
            [
                "",
                "=== GÜNCEL CSV DOSYALARI ===",
                f"- Başvurular : {csv_export.applications_csv_path} ({csv_export.applications_exported} kayıt)",
                f"- Manuel ATS : {csv_export.manual_ats_csv_path} ({csv_export.manual_ats_exported} kayıt)",
            ]
        )

    lines.extend(["", "İyi çalışmalar,", "Otonom Kariyer Asistanı"])
    return DigestEmailContent(
        subject=subject,
        body="\n".join(lines),
        has_activity=has_activity,
    )


def send_digest_email(
    smtp_config: SMTPConfig,
    content: DigestEmailContent,
    dry_run: bool = True,
    force_send_if_empty: bool = False,
    smtp_factory: Callable[[str, int, float], Any] | None = None,
) -> DigestSendResult:
    """Oluşturulan günlük/haftalık özet e-postasını kullanıcının kendi adresine (`smtp_config.email`)
    gönderir. `dry_run=True` iken ASLA SMTP bağlantısı açmaz!
    """
    recipient = (smtp_config.email or "").strip()

    if not content.has_activity and not force_send_if_empty:
        logger.info("Özet rapor için yeni aktivite bulunmadığından kendinize e-posta gönderimi atlandı.")
        return DigestSendResult(
            sent=False,
            simulated=False,
            skipped_no_activity=True,
            recipient=recipient,
            subject=content.subject,
        )

    if dry_run:
        logger.info(
            "[DRY-RUN] Özet rapor e-postası simüle edildi (SMTP soketi açılmadı): alıcı='%s', konu='%s'",
            recipient or "(tanımsız)",
            content.subject,
        )
        return DigestSendResult(
            sent=False,
            simulated=True,
            skipped_no_activity=False,
            recipient=recipient,
            subject=content.subject,
        )

    if not recipient or not (smtp_config.password or "").strip():
        err = "Özet rapor gönderilemedi: SMTP_EMAIL veya SMTP_PASSWORD tanımlanmamış."
        logger.warning(err)
        return DigestSendResult(
            sent=False,
            simulated=False,
            skipped_no_activity=False,
            recipient=recipient,
            subject=content.subject,
            error_message=err,
        )

    mime_msg = build_utf8_mime_message(
        sender_name=smtp_config.sender_name,
        sender_email=recipient,
        recipient_email=recipient,
        subject=content.subject,
        body=content.body,
    )
    factory = smtp_factory or _default_smtp_ssl_factory

    try:
        with factory(smtp_config.host, smtp_config.port, smtp_config.timeout_sec) as server:
            server.login(recipient, smtp_config.password)
            server.send_message(mime_msg)
        logger.info("[ÖZET RAPOR GÖNDERİLDİ] Kendinize özet e-posta iletildi: %s", recipient)
        return DigestSendResult(
            sent=True,
            simulated=False,
            skipped_no_activity=False,
            recipient=recipient,
            subject=content.subject,
        )
    except Exception as exc:
        err = f"Özet rapor SMTP hatası ({type(exc).__name__}): {exc}"
        logger.warning(err)
        return DigestSendResult(
            sent=False,
            simulated=False,
            skipped_no_activity=False,
            recipient=recipient,
            subject=content.subject,
            error_message=err,
        )
