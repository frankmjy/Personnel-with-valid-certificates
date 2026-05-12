import ipaddress
import os
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, List


FALSE_VALUES = {"0", "false", "no", "off"}


@dataclass
class HttpsSettings:
    enabled: bool
    cert_file: Path
    key_file: Path
    hosts: List[str]
    days: int
    force_regenerate: bool

    @property
    def scheme(self) -> str:
        return "https" if self.enabled else "http"


def env_truthy(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in FALSE_VALUES


def _split_hosts(raw: str) -> List[str]:
    if not raw:
        return []
    parts = raw.replace(";", ",").split(",")
    return [part.strip() for part in parts if part.strip()]


def _add_host(hosts: List[str], value: str) -> None:
    value = (value or "").strip()
    if value and value not in hosts:
        hosts.append(value)


def collect_certificate_hosts(base_dir: str = "") -> List[str]:
    hosts: List[str] = []
    for item in ("localhost", "127.0.0.1", "::1"):
        _add_host(hosts, item)

    hosts_file = Path(base_dir) / "https_hosts.txt" if base_dir else None
    if hosts_file and hosts_file.exists():
        for line in hosts_file.read_text(encoding="utf-8").splitlines():
            value = line.split("#", 1)[0].strip()
            _add_host(hosts, value)

    for env_name in ("HTTPS_PUBLIC_HOST", "CERT_PUBLIC_HOST", "HTTPS_HOSTS"):
        for item in _split_hosts(os.environ.get(env_name, "")):
            _add_host(hosts, item)

    try:
        hostname = socket.gethostname()
        _add_host(hosts, hostname)
        _add_host(hosts, socket.getfqdn())
        for family, _, _, _, sockaddr in socket.getaddrinfo(hostname, None):
            if family in (socket.AF_INET, socket.AF_INET6) and sockaddr:
                _add_host(hosts, sockaddr[0])
    except Exception:
        pass

    return hosts


def resolve_https_settings(base_dir: str) -> HttpsSettings:
    cert_dir = Path(base_dir) / "certs"
    cert_file = Path(os.environ.get("HTTPS_CERT_PATH") or cert_dir / "server-cert.pem")
    key_file = Path(os.environ.get("HTTPS_KEY_PATH") or cert_dir / "server-key.pem")
    days = _safe_int(os.environ.get("HTTPS_CERT_DAYS"), 825)
    return HttpsSettings(
        enabled=env_truthy("CERT_ENABLE_HTTPS", True),
        cert_file=cert_file,
        key_file=key_file,
        hosts=collect_certificate_hosts(base_dir),
        days=days,
        force_regenerate=env_truthy("HTTPS_FORCE_REGENERATE_CERT", False),
    )


def _safe_int(raw: str, default: int) -> int:
    try:
        value = int(raw)
        return value if value > 0 else default
    except Exception:
        return default


def ensure_https_certificate(settings: HttpsSettings) -> None:
    if not settings.enabled:
        return
    if (
        not settings.force_regenerate
        and settings.cert_file.exists()
        and settings.key_file.exists()
        and _certificate_matches(settings.cert_file, settings.hosts)
    ):
        return
    _generate_self_signed_certificate(
        cert_file=settings.cert_file,
        key_file=settings.key_file,
        hosts=settings.hosts,
        days=settings.days,
    )


def _certificate_matches(cert_file: Path, hosts: Iterable[str]) -> bool:
    try:
        from cryptography import x509

        cert = x509.load_pem_x509_certificate(cert_file.read_bytes())
        if cert.not_valid_after < datetime.utcnow() + timedelta(days=7):
            return False
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        dns_names = {name.lower() for name in san.get_values_for_type(x509.DNSName)}
        ip_names = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
        for host in hosts:
            try:
                if str(ipaddress.ip_address(host)) not in ip_names:
                    return False
            except ValueError:
                if host.lower() not in dns_names:
                    return False
        return True
    except Exception:
        return False


def _generate_self_signed_certificate(
    cert_file: Path, key_file: Path, hosts: Iterable[str], days: int
) -> None:
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError as exc:
        raise RuntimeError(
            "HTTPS is enabled but cryptography is not installed. "
            "Run install dependencies again or set CERT_ENABLE_HTTPS=0 to start HTTP."
        ) from exc

    cert_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.parent.mkdir(parents=True, exist_ok=True)

    host_list = list(dict.fromkeys(hosts)) or ["localhost", "127.0.0.1"]
    alt_names = []
    for host in host_list:
        try:
            alt_names.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            alt_names.append(x509.DNSName(host))

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "CN"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Certificate Query System"),
            x509.NameAttribute(NameOID.COMMON_NAME, host_list[0]),
        ]
    )
    now = datetime.utcnow()
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName(alt_names), critical=False)
        .add_extension(
            x509.BasicConstraints(ca=False, path_length=None),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )

    key_file.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
