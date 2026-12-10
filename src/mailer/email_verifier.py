"""Ücretsiz DNS MX Teslim Edilebilirlik Doğrulayıcısı (src/mailer/email_verifier.py).

Bu modülün amacı:
1. **Sıfır Maliyetli Teslim Edilebilirlik (Deliverability) Kalkanı:**
   Gmail üzerinden gönderilen başvurularda sık karşılaşılan *"İleti teslim edilemedi:
   The recipient server did not accept our requests to connect [timed out]"* (örneğin
   `info@cimrobotu.com` veya `info@alsutech.com`) geri dönüşlerini (bounce) **gönderimden
   önce** %100 ücretsiz DNS-over-HTTPS (Google DNS + Cloudflare DNS yedekli) denetimiyle
   yakalayıp engellemektir.
2. **Neden Sadece MX Kaydı Değil, MX Host Çözümlemesi de Yapılır?**
   - Bir domain'in hiç MX kaydı yoksa (`Answer == []`), SMTP sunucusu A kaydına (web
     sunucusuna) düşer ve web sunucusunda port 25 kapalı olduğu için Gmail 48 saat deneyip
     `timed out` bounce hatası verir. Bu modül **MX kaydı olmayan domainleri KESİN OLARAK reddeder.**
   - RFC 7505 "Null MX" (`0 .`) veya yerel/sahte/park edilmiş MX hedefleri (`localhost`,
     `127.0.0.1`, `nullmx.*`, `*.sedoparking.com`) anında elenir.
   - En öncelikli MX sunucusunun gerçekten genel (public) bir IPv4/IPv6 adresine çözümlendiği
     doğrulanır; çözümlenemeyen (ölü) MX kayıtları reddedilir.
3. **Aynı Şirket İçinde Akıllı Yedek Aday Seçimi (`select_first_deliverable_email`):**
   Bir şirketin sayfasında birden fazla e-posta varsa (örn. bozuk `info@sirket.com` ve
   çalışan `kariyer@sirket.com.tr`), ilk teslim edilebilir MX doğrulamalı adresi otomatik seçer.
4. **Bellek İçi Önbellek (Cache) & Çevrimdışı Test Güvenliği:**
   Aynı çalışma içinde aynı domain tekrar tekrar sorgulanmaz. Birim testlerde dış ağ
   bağımlılığı olmadan çalışabilmesi için `mx_lookup_func` ve `host_resolve_func` enjekte edilebilir.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import ipaddress
import json
import socket
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from src.scraper.email_extractor import EmailCandidate, clean_raw_email_string
from src.utils.logger import get_logger

logger = get_logger(__name__)

# E-posta kabul etmeyen bilinen park / sahte / sinkhole MX ana bilgisayar kalıpları
_INVALID_MX_HOST_PATTERNS: tuple[str, ...] = (
    "localhost",
    "localhost.localdomain",
    "invalid",
    "example.com",
    "nullmx",
    "blackhole",
    "sinkhole",
    "sedoparking.com",
    "parklogic.com",
    "bodis.com",
    "parkingcrew.net",
    "above.com",
    "dan.com",
)


@dataclass(frozen=True)
class EmailVerificationResult:
    """Tek bir e-posta adresinin DNS/MX teslim edilebilirlik doğrulama raporu."""

    email: str
    domain: str
    is_deliverable: bool
    reason: str
    mx_hosts: list[str] = field(default_factory=list)
    skipped_network_error: bool = False  # DNS sağlayıcılarına geçici olarak ulaşılamadıysa True


def _query_doh_records(domain: str, record_type: str = "MX", timeout_sec: float = 5.0) -> dict:
    """Google Public DNS (`dns.google`) ve yedek Cloudflare DNS (`cloudflare-dns.com`)
    üzerinden tamamen ücretsiz DNS-over-HTTPS (DoH) sorgusu yapar.
    """
    encoded_dom = urllib_parse.quote(domain.strip().lower().rstrip("."))
    endpoints = (
        f"https://dns.google/resolve?name={encoded_dom}&type={record_type}",
        f"https://cloudflare-dns.com/dns-query?name={encoded_dom}&type={record_type}",
    )
    last_exc: Exception | None = None
    for url in endpoints:
        try:
            req = urllib_request.Request(
                url,
                headers={
                    "Accept": "application/dns-json",
                    "User-Agent": "OtonomKariyerAsistani/1.0",
                },
            )
            with urllib_request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except Exception as exc:
            last_exc = exc
            logger.debug("DoH sorgusu başarısız (%s): %s", url, exc)

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("DNS-over-HTTPS uç noktalarından yanıt alınamadı.")


def _default_mx_lookup(domain: str, timeout_sec: float = 5.0) -> tuple[int, list[tuple[int, str]]]:
    """Verilen domain için `(dns_status_code, [(priority, mx_host), ...])` ikilisini döndürür.

    DNS Status Kodları:
    - `0` (NOERROR): Sorgu başarılı (ancak MX listesi boş olabilir!)
    - `3` (NXDOMAIN): Alan adı hiç mevcut değil!
    - `2` (SERVFAIL): Alan adının DNS sunucusu yanıt vermiyor!
    """
    payload = _query_doh_records(domain, record_type="MX", timeout_sec=timeout_sec)
    status = int(payload.get("Status", -1))
    answers = payload.get("Answer") or []

    records: list[tuple[int, str]] = []
    for entry in answers:
        if not isinstance(entry, dict):
            continue
        # DNS MX kayıt tipi = 15
        if int(entry.get("type", 0)) != 15:
            continue
        raw_data = str(entry.get("data") or "").strip()
        if not raw_data:
            continue
        parts = raw_data.split()
        if len(parts) >= 2:
            try:
                prio = int(parts[0])
            except ValueError:
                prio = 10
            host = parts[1].strip().lower()
        else:
            prio = 10
            host = parts[0].strip().lower()
        records.append((prio, host))

    records.sort(key=lambda item: item[0])
    return status, records


def _default_host_resolve(hostname: str) -> list[str]:
    """MX sunucu adının gerçek IPv4/IPv6 adres(ler)ine çözümlenip çözümlenemediğini kontrol eder."""
    clean_host = hostname.strip().rstrip(".")
    if not clean_host:
        return []
    ips: list[str] = []
    try:
        infos = socket.getaddrinfo(clean_host, None)
        for info in infos:
            addr = info[4][0]
            if addr and addr not in ips:
                ips.append(addr)
        if ips:
            return ips
    except OSError:
        pass

    # Yerel DNS başarısızsa son çare olarak DoH A kaydını dene
    try:
        a_payload = _query_doh_records(clean_host, record_type="A", timeout_sec=4.0)
        for entry in a_payload.get("Answer") or []:
            if isinstance(entry, dict) and int(entry.get("type", 0)) == 1:
                ip_val = str(entry.get("data") or "").strip()
                if ip_val and ip_val not in ips:
                    ips.append(ip_val)
    except Exception:
        pass

    return ips


def _is_public_routable_ip(ip_str: str) -> bool:
    """IP adresinin `127.0.0.1`, `0.0.0.0`, `10.x.x.x` veya `192.168.x.x` gibi geçersiz/yerel
    bir adres olmadığını, genel internet üzerinden ulaşılabilir bir IP olduğunu doğrular.
    """
    try:
        ip_obj = ipaddress.ip_address(ip_str)
        return not (
            ip_obj.is_loopback
            or ip_obj.is_private
            or ip_obj.is_unspecified
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_link_local
        )
    except ValueError:
        return False


def _is_invalid_mx_hostname(mx_host: str) -> bool:
    """MX hedefinin RFC 7505 Null MX (`.`) veya park/sinkhole sunucusu olup olmadığını kontrol eder."""
    raw = (mx_host or "").strip().lower()
    if not raw or raw == ".":
        return True
    clean = raw.rstrip(".")
    if not clean or "." not in clean:
        return True
    for bad in _INVALID_MX_HOST_PATTERNS:
        if clean == bad or clean.endswith(f".{bad}") or bad in clean.split("."):
            return True
    return False


class EmailDeliverabilityVerifier:
    """Sıfır maliyetli, önbellekli ve test edilebilir DNS MX teslim edilebilirlik doğrulayıcısı."""

    def __init__(
        self,
        timeout_sec: float = 5.0,
        mx_lookup_func: Callable[[str, float], tuple[int, list[tuple[int, str]]]] | None = None,
        host_resolve_func: Callable[[str], list[str]] | None = None,
        fail_open_on_dns_outage: bool = True,
    ) -> None:
        """Doğrulayıcıyı başlatır.

        Args:
            timeout_sec: DoH DNS sorgusu zaman aşımı süresi (saniye).
            mx_lookup_func: Birim testlerde DNS sorgusunu mocklamak için enjekte edilebilir fonksiyon.
            host_resolve_func: Birim testlerde MX A/AAAA IP çözümlemesini mocklamak için fonksiyon.
            fail_open_on_dns_outage: Hem Google hem Cloudflare DoH sunucularına geçici ağ arızası
                nedeniyle ulaşılamazsa yanlışlıkla tüm geçerli mailleri bloklamamak için `True`
                bırakılır; gerçek NXDOMAIN / boş MX / geçersiz MX durumlarında her zaman reddeder!
        """
        self.timeout_sec = float(timeout_sec)
        self._mx_lookup = mx_lookup_func or _default_mx_lookup
        self._host_resolve = host_resolve_func or _default_host_resolve
        self.fail_open_on_dns_outage = bool(fail_open_on_dns_outage)
        self._domain_cache: dict[str, EmailVerificationResult] = {}

    def verify_domain(self, domain: str) -> EmailVerificationResult:
        """Verilen alan adının (`domain`) aktif ve çözümlenebilir MX mail sunucularına sahip
        olduğunu doğrular. Sonuçları bellek içi önbellekte saklar.
        """
        clean_dom = (domain or "").strip().lower().rstrip(".")
        if not clean_dom or "." not in clean_dom:
            return EmailVerificationResult(
                email="",
                domain=clean_dom,
                is_deliverable=False,
                reason="Geçersiz veya eksik e-posta alan adı.",
            )

        if clean_dom in self._domain_cache:
            return self._domain_cache[clean_dom]

        try:
            dns_status, mx_records = self._mx_lookup(clean_dom, self.timeout_sec)
        except Exception as exc:
            logger.warning(
                "DNS MX sorgusu sırasında geçici ağ hatası oluştu (%s): %s",
                clean_dom,
                exc,
            )
            return EmailVerificationResult(
                email="",
                domain=clean_dom,
                is_deliverable=self.fail_open_on_dns_outage,
                reason=f"DNS MX sorgusu geçici ağ hatası nedeniyle doğrulanamadı: {exc}",
                skipped_network_error=True,
            )

        # 1. Domain hiç mevcut değil (NXDOMAIN = 3) veya DNS sunucusu çökmüş (SERVFAIL = 2)
        if dns_status == 3:
            res = EmailVerificationResult(
                email="",
                domain=clean_dom,
                is_deliverable=False,
                reason=f"Alan adı mevcut değil (DNS NXDOMAIN): '{clean_dom}'",
            )
            self._domain_cache[clean_dom] = res
            return res

        if dns_status != 0:
            res = EmailVerificationResult(
                email="",
                domain=clean_dom,
                is_deliverable=False,
                reason=f"Alan adı DNS hatası döndürdü (Status={dns_status}): '{clean_dom}'",
            )
            self._domain_cache[clean_dom] = res
            return res

        # 2. Hiç MX kaydı yok (örn. cimrobotu.com, alsutech.com -> web sunucusu port 25 timeout!)
        if not mx_records:
            res = EmailVerificationResult(
                email="",
                domain=clean_dom,
                is_deliverable=False,
                reason=(
                    f"Alan adında MX (Mail Exchange) kaydı bulunamadı ('{clean_dom}') -> "
                    f"E-posta geri döneceği (bounce) için engellendi."
                ),
            )
            self._domain_cache[clean_dom] = res
            return res

        # 3. MX kayıtlarının geçerli (Null MX olmayan) ve genel IP'ye çözümlenebilir olduğunu doğrula
        valid_mx_hosts: list[str] = []
        for _prio, raw_mx_host in mx_records:
            if _is_invalid_mx_hostname(raw_mx_host):
                continue
            clean_mx = raw_mx_host.rstrip(".")
            resolved_ips = self._host_resolve(clean_mx)
            if any(_is_public_routable_ip(ip) for ip in resolved_ips):
                valid_mx_hosts.append(clean_mx)
                # En az bir sağlıklı public MX bulduğumuzda doğrulama yeterlidir (hız optimizasyonu)
                break

        if not valid_mx_hosts:
            raw_list = [h for _, h in mx_records[:3]]
            res = EmailVerificationResult(
                email="",
                domain=clean_dom,
                is_deliverable=False,
                reason=(
                    f"MX kayıtları geçersiz, Null MX veya erişilebilir genel IP'ye çözümlenemedi "
                    f"('{clean_dom}', MX={raw_list})."
                ),
            )
            self._domain_cache[clean_dom] = res
            return res

        res = EmailVerificationResult(
            email="",
            domain=clean_dom,
            is_deliverable=True,
            reason=f"MX doğrulaması başarılı ('{clean_dom}' -> {valid_mx_hosts[0]}).",
            mx_hosts=valid_mx_hosts,
        )
        self._domain_cache[clean_dom] = res
        return res

    def verify_email(self, email: str) -> EmailVerificationResult:
        """Verilen e-posta adresinin sözdizimini ve alan adının MX teslim edilebilirliğini doğrular."""
        clean_email = clean_raw_email_string(email)
        if not clean_email or "@" not in clean_email:
            return EmailVerificationResult(
                email=clean_email,
                domain="",
                is_deliverable=False,
                reason=f"Geçersiz e-posta formatı: '{email}'",
            )
        _, domain = clean_email.rsplit("@", 1)
        dom_res = self.verify_domain(domain)
        return EmailVerificationResult(
            email=clean_email,
            domain=dom_res.domain,
            is_deliverable=dom_res.is_deliverable,
            reason=dom_res.reason,
            mx_hosts=list(dom_res.mx_hosts),
            skipped_network_error=dom_res.skipped_network_error,
        )


def select_first_deliverable_email(
    candidates: Sequence[EmailCandidate],
    verifier: EmailDeliverabilityVerifier,
) -> tuple[EmailCandidate | None, list[EmailVerificationResult]]:
    """Öncelik sırasına (`HIGH_PRIORITY` -> `LOW_PRIORITY`) dizilmiş aday e-postalar arasından
    DNS MX doğrulamasını geçen **ilk teslim edilebilir** adresi seçer.

    Returns:
        `(secilen_aday_veya_None, denenen_tum_dogrulama_sonuclari)` ikilisi.
    """
    checked: list[EmailVerificationResult] = []
    for candidate in candidates:
        res = verifier.verify_email(candidate.email)
        checked.append(res)
        if res.is_deliverable:
            return candidate, checked
        logger.info(
            "E-posta adayı MX doğrulamasından geçemedi, sıradaki adaya bakılıyor (%s): %s",
            candidate.email,
            res.reason,
        )
    return None, checked
