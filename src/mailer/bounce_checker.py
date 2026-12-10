"""Ücretsiz Gmail IMAP Geri Dönüş (Bounce) Denetleyici Modülü (src/mailer/bounce_checker.py).

Bu modülün amacı:
1. Gmail gelen kutusuna (`INBOX`) düşen `mailer-daemon@googlemail.com` / *"Mail Delivery Subsystem"*
   / *"İleti teslim edilemedi"* bildirimlerini **salt okunur (`readonly=True`)** IMAP SSL
   (`imap.gmail.com:993`) bağlantısıyla denetlemek.
   - `readonly=True` sayesinde gelen kutunuzdaki hiçbir e-postanın "okundu/okunmadı" durumu
     değiştirilmez ve hiçbir mesaj silinmez!
2. Geri dönen hedef e-posta adreslerini (`Final-Recipient: rfc822; ...`, `X-Failed-Recipients:`,
   gövde içi adresler) ayıklayıp yerel SQLite veritabanındaki `bounced_emails` tablosuna
   kaydetmek (`DatabaseManager.record_bounce`).
3. Böylece bir şirket adresi geri döndüğünde (`info@cimrobotu.com` gibi), sistem bu geri
   dönüşü kendi kendine öğrenir, veritabanındaki istatistikleri (`BOUNCED`) günceller ve aynı
   bozuk adrese bir daha asla başvuru göndermez!
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import email
from email.header import decode_header
import imaplib
import re
from typing import Any

from src.config.settings import EnvConfig
from src.database.db_manager import DatabaseManager
from src.scraper.email_extractor import clean_raw_email_string
from src.utils.logger import get_logger

logger = get_logger(__name__)

# Bounce bildirimlerinden hedef alıcı adresini yakalayan düzenli ifadeler
_BOUNCE_HEADER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"Final-Recipient:\s*rfc822;\s*([^\s<>\"']+)", re.IGNORECASE),
    re.compile(r"Original-Recipient:\s*rfc822;\s*([^\s<>\"']+)", re.IGNORECASE),
    re.compile(r"X-Failed-Recipients:\s*([^\s,<>\"']+)", re.IGNORECASE),
)

_BOUNCE_BODY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:İletiniz|Your message to)\s+([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,24})", re.IGNORECASE),
    re.compile(r"Address not found.*?([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,24})", re.IGNORECASE | re.DOTALL),
    re.compile(r"wasn't delivered to\s+([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,24})", re.IGNORECASE),
    re.compile(r"teslim edilirken.*?([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,24})", re.IGNORECASE | re.DOTALL),
)

_REASON_SNIPPET_REGEX = re.compile(
    r"(The recipient server did not accept[^\n\r]*|550\s+5\.1\.1[^\n\r]*|timed out[^\n\r]*|Address not found[^\n\r]*)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DetectedBounce:
    """Gmail IMAP üzerinden tespit edilen tekil geri dönüş (bounce) kaydı."""

    email: str
    reason: str = "Mail Delivery Subsystem: İleti teslim edilemedi"


@dataclass
class BounceSyncSummary:
    """IMAP bounce senkronizasyonunun genel özeti."""

    checked_messages: int = 0
    detected_bounces: list[DetectedBounce] = field(default_factory=list)
    newly_recorded_count: int = 0
    error: str = ""


def _decode_mime_header_value(raw_val: str) -> str:
    """MIME kodlu (`=?UTF-8?B?...?=`) başlık dizgesini düz metne çözer."""
    if not raw_val:
        return ""
    decoded_parts: list[str] = []
    for chunk, charset in decode_header(raw_val):
        if isinstance(chunk, bytes):
            decoded_parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            decoded_parts.append(str(chunk))
    return "".join(decoded_parts)


def extract_bounce_from_raw_email(
    raw_bytes: bytes,
    own_email: str = "",
) -> DetectedBounce | None:
    """Ham RFC-822 bounce bildirim e-postasından geri dönen alıcı adresini ve teknik nedenini çıkarır."""
    if not raw_bytes:
        return None

    own_clean = clean_raw_email_string(own_email)
    msg = email.message_from_bytes(raw_bytes)

    # Gönderenin gerçekten Mailer-Daemon / Postmaster olduğunu doğrula
    sender_hdr = _decode_mime_header_value(str(msg.get("From") or "")).lower()
    if not any(tag in sender_hdr for tag in ("mailer-daemon", "postmaster", "mail delivery")):
        return None

    # 1. Önce standart DSN başlıklarını (X-Failed-Recipients, Final-Recipient) kontrol et
    candidate_emails: list[str] = []
    x_failed = str(msg.get("X-Failed-Recipients") or "")
    if x_failed:
        for part in x_failed.split(","):
            cleaned = clean_raw_email_string(part)
            if cleaned and "@" in cleaned:
                candidate_emails.append(cleaned)

    # Tüm MIME parçalarındaki düz metin ve delivery-status içeriklerini topla
    text_blobs: list[str] = []
    for part in msg.walk():
        ctype = (part.get_content_type() or "").lower()
        if ctype in ("text/plain", "message/delivery-status", "text/rfc822-headers"):
            payload = part.get_payload(decode=True)
            if isinstance(payload, bytes):
                text_blobs.append(payload.decode("utf-8", errors="replace"))
            elif isinstance(payload, str):
                text_blobs.append(payload)

    combined_text = "\n".join(text_blobs)

    for pattern in _BOUNCE_HEADER_PATTERNS:
        for match in pattern.findall(combined_text):
            cleaned = clean_raw_email_string(match)
            if cleaned and "@" in cleaned:
                candidate_emails.append(cleaned)

    for pattern in _BOUNCE_BODY_PATTERNS:
        for match in pattern.findall(combined_text):
            cleaned = clean_raw_email_string(match)
            if cleaned and "@" in cleaned:
                candidate_emails.append(cleaned)

    # Kendi Gmail adresimizi ve googlemail/mailer-daemon adreslerini hariç tut
    target_bounced = ""
    for addr in candidate_emails:
        if addr == own_clean:
            continue
        if any(skip in addr for skip in ("mailer-daemon", "googlemail.com", "postmaster@")):
            continue
        target_bounced = addr
        break

    if not target_bounced:
        return None

    reason_match = _REASON_SNIPPET_REGEX.search(combined_text)
    reason_str = (
        reason_match.group(1).strip()
        if reason_match
        else "Mail Delivery Subsystem: İleti teslim edilemedi"
    )
    return DetectedBounce(email=target_bounced, reason=reason_str)


def _default_imap_ssl_factory(host: str, port: int) -> Any:
    return imaplib.IMAP4_SSL(host=host, port=port)


def sync_gmail_bounces(
    env_cfg: EnvConfig,
    db_manager: DatabaseManager,
    imap_host: str = "imap.gmail.com",
    imap_port: int = 993,
    max_messages: int = 40,
    imap_factory: Callable[[str, int], Any] | None = None,
) -> BounceSyncSummary:
    """Gmail gelen kutusundaki son `mailer-daemon` teslimat hatalarını salt okunur (`readonly=True`)
    olarak tarar ve tespit edilen bozuk adresleri SQLite `bounced_emails` tablosuna işler.
    """
    summary = BounceSyncSummary()
    user_email = (env_cfg.smtp_email or "").strip()
    user_password = (env_cfg.smtp_password or "").strip()

    if not user_email or not user_password:
        summary.error = "IMAP bounce taraması atlandı: SMTP_EMAIL veya SMTP_PASSWORD eksik."
        return summary

    factory = imap_factory or _default_imap_ssl_factory
    conn = None
    try:
        conn = factory(imap_host, imap_port)
        conn.login(user_email, user_password)
        # readonly=True -> Gelen kutusundaki hiçbir mailin okundu/okunmadı durumu değişmez!
        status, _ = conn.select("INBOX", readonly=True)
        if status != "OK":
            summary.error = "Gmail INBOX seçilemedi."
            return summary

        search_status, data = conn.search(None, '(FROM "mailer-daemon")')
        if search_status != "OK" or not data or not data[0]:
            return summary

        msg_ids = data[0].split()
        # En yeni `max_messages` adet bounce bildirimini incele
        recent_ids = msg_ids[-max(1, max_messages):]
        summary.checked_messages = len(recent_ids)

        seen_emails: set[str] = set()
        for msg_id in reversed(recent_ids):
            fetch_status, msg_data = conn.fetch(msg_id, "(RFC822)")
            if fetch_status != "OK" or not msg_data:
                continue
            raw_bytes = b""
            for item in msg_data:
                if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                    raw_bytes = item[1]
                    break
            if not raw_bytes:
                continue

            detected = extract_bounce_from_raw_email(raw_bytes, own_email=user_email)
            if detected and detected.email not in seen_emails:
                seen_emails.add(detected.email)
                summary.detected_bounces.append(detected)
                is_new = db_manager.record_bounce(
                    email=detected.email,
                    reason=detected.reason,
                )
                if is_new:
                    summary.newly_recorded_count += 1
                    logger.info(
                        "Gmail bounce tespit edildi ve kara listeye alındı: %s (%s)",
                        detected.email,
                        detected.reason,
                    )
    except Exception as exc:
        summary.error = f"Gmail IMAP bounce taraması sırasında hata (yoksayıldı): {exc}"
        logger.warning(summary.error)
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass

    return summary
