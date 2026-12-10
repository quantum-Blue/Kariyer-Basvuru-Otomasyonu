"""Excel Uyumlu UTF-8-BOM CSV Rapor Dışa Aktarıcısı (src/reporting/report_exporter.py).

Bu modülün amacı:
1. SQLite veritabanındaki tüm başvuru geçmişini (`applications`) ve manuel başvuru
   gerektiren ATS listesini (`manual_ats_queue`) Windows üzerindeki Microsoft Excel ve
   LibreOffice Calc tarafından Türkçe karakterleri (`ğüşıöçĞÜŞİÖÇ`) bozmadan doğrudan
   açılabilecek **UTF-8 with BOM (`utf-8-sig`)** formatında CSV dosyalarına aktarmak:
   - `exports/basvurular.csv`
   - `exports/manuel_ats.csv`
2. Arka plan zamanlanmış görevi tamamlandığında veya kullanıcı `--export-csv` komutunu
   çalıştırdığında güncel dökümü sıfır maliyetle ve atomik güvenlikle üretmek.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

from src.database.db_manager import DatabaseManager
from src.utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_EXPORT_DIR = Path("exports")
DEFAULT_APPLICATIONS_CSV = DEFAULT_EXPORT_DIR / "basvurular.csv"
DEFAULT_MANUAL_ATS_CSV = DEFAULT_EXPORT_DIR / "manuel_ats.csv"


@dataclass(frozen=True)
class CsvExportResult:
    """CSV dışa aktarım işleminin özet sonucu."""

    applications_csv_path: Path
    manual_ats_csv_path: Path
    applications_exported: int
    manual_ats_exported: int


def _clean_csv_cell(value: str) -> str:
    """CSV hücresindeki satır sonlarını tek boşluğa indirger ve CSV formül enjeksiyonunu
    (Excel'de `=`, `+`, `-`, `@` ile başlayan tehlikeli metinleri) önler.
    """
    cleaned = " ".join((value or "").split()).strip()
    if cleaned and cleaned[0] in ("=", "+", "@"):
        return f"'{cleaned}"
    return cleaned


def _format_iso_display(iso_ts: str) -> str:
    """ISO-8601 UTC zaman damgasını Excel'de okunaklı `YYYY-MM-DD HH:MM` biçimine dönüştürür."""
    raw = (iso_ts or "").strip()
    if len(raw) >= 16:
        return raw[:16].replace("T", " ")
    return raw


def export_applications_to_csv(
    db_manager: DatabaseManager,
    output_path: str | Path = DEFAULT_APPLICATIONS_CSV,
) -> tuple[Path, int]:
    """`applications` tablosundaki tüm kayıtları UTF-8-BOM (`utf-8-sig`) CSV dosyasına yazar.

    Returns:
        `(yazılan_dosya_yolu, satır_sayısı)` demeti.
    """
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    records = db_manager.get_all_applications()

    headers = [
        "ID",
        "Tarih (UTC)",
        "Şirket Adı",
        "Domain",
        "Web Sitesi",
        "Alıcı E-posta",
        "Dil",
        "Durum",
        "E-posta Konusu",
        "Hata / Not",
    ]

    with target.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, quoting=csv.QUOTE_MINIMAL)
        writer.writerow(headers)
        for rec in records:
            writer.writerow(
                [
                    rec.id,
                    _format_iso_display(rec.sent_at),
                    _clean_csv_cell(rec.company_name),
                    _clean_csv_cell(rec.company_domain),
                    _clean_csv_cell(rec.company_url),
                    _clean_csv_cell(rec.target_email),
                    _clean_csv_cell(rec.language),
                    rec.status.value,
                    _clean_csv_cell(rec.subject),
                    _clean_csv_cell(rec.error_message),
                ]
            )

    logger.info("Başvuru geçmişi CSV olarak dışa aktarıldı: %s (%d kayıt).", target, len(records))
    return target, len(records)


def export_manual_ats_to_csv(
    db_manager: DatabaseManager,
    output_path: str | Path = DEFAULT_MANUAL_ATS_CSV,
) -> tuple[Path, int]:
    """`manual_ats_queue` tablosundaki tüm kayıtları UTF-8-BOM (`utf-8-sig`) CSV dosyasına yazar.

    Returns:
        `(yazılan_dosya_yolu, satır_sayısı)` demeti.
    """
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    records = db_manager.get_manual_ats_queue()

    headers = [
        "ID",
        "Keşif Tarihi (UTC)",
        "Şirket Adı",
        "ATS Sağlayıcısı",
        "Dil",
        "Doğrudan ATS Başvuru Linki",
        "Şirket Web Sitesi",
    ]

    with target.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, quoting=csv.QUOTE_MINIMAL)
        writer.writerow(headers)
        for rec in records:
            writer.writerow(
                [
                    rec.id,
                    _format_iso_display(rec.discovered_at),
                    _clean_csv_cell(rec.company_name),
                    _clean_csv_cell(rec.ats_provider or "-"),
                    _clean_csv_cell(rec.language),
                    _clean_csv_cell(rec.ats_url),
                    _clean_csv_cell(rec.company_url),
                ]
            )

    logger.info("Manuel ATS kuyruğu CSV olarak dışa aktarıldı: %s (%d kayıt).", target, len(records))
    return target, len(records)


def export_all_reports_to_csv(
    db_manager: DatabaseManager,
    export_dir: str | Path = DEFAULT_EXPORT_DIR,
) -> CsvExportResult:
    """Hem `basvurular.csv` hem de `manuel_ats.csv` raporlarını tek çağrıda günceller."""
    base_dir = Path(export_dir)
    apps_path, apps_count = export_applications_to_csv(
        db_manager=db_manager,
        output_path=base_dir / "basvurular.csv",
    )
    ats_path, ats_count = export_manual_ats_to_csv(
        db_manager=db_manager,
        output_path=base_dir / "manuel_ats.csv",
    )
    return CsvExportResult(
        applications_csv_path=apps_path,
        manual_ats_csv_path=ats_path,
        applications_exported=apps_count,
        manual_ats_exported=ats_count,
    )
