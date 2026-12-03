"""TLS для HMAC-канала узлов слоёв.

Сертификат детерминированно выводится из ``mesh_secret``. Общий секрет уже
является корнем доверия узлов, поэтому обе стороны получают один и тот же
самоподписанный сертификат: клиент проверяет его через локальный trust store,
а отдельный обмен отпечатками не требуется. Шифрование включается поверх
подписей HMAC-SHA256, а не вместо них.
"""
from __future__ import annotations

import hashlib
import ipaddress
import ssl
from datetime import datetime, timezone
from pathlib import Path

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from cryptography.x509.oid import NameOID
except ImportError:  # pragma: no cover - зависимость есть в requirements.txt
    x509 = None

CERT_MAGIC = b"torr-ai-tls-v1:"
CERT_NOT_BEFORE = datetime(2020, 1, 1, tzinfo=timezone.utc)
CERT_NOT_AFTER = datetime(2100, 1, 1, tzinfo=timezone.utc)


def tls_available() -> bool:
    return x509 is not None


def derive_certificate(secret: str) -> tuple[str, str, str]:
    """Вернуть (cert PEM, key PEM, SHA-256 отпечаток) для секрета сети."""
    if x509 is None:
        raise RuntimeError("для TLS нужен пакет cryptography")
    seed = hashlib.sha256(CERT_MAGIC + secret.encode("utf-8")).digest()
    key = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TorrAi Layer Mesh")])
    serial = int.from_bytes(hashlib.sha256(b"serial:" + seed).digest()[:8], "big") or 1
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(serial)
        .not_valid_before(CERT_NOT_BEFORE)
        .not_valid_after(CERT_NOT_AFTER)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.DNSName("torr-ai.local"),
                    x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, None)  # алгоритм хеша не используется с Ed25519
    )
    cert_pem = certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    fingerprint = certificate.fingerprint(hashes.SHA256()).hex()
    return cert_pem, key_pem, fingerprint


def server_context(secret: str, cert_dir: str | Path) -> ssl.SSLContext:
    """Подготовить серверный контекст с детерминированным сертификатом."""
    cert_pem, key_pem, _ = derive_certificate(secret)
    directory = Path(cert_dir)
    directory.mkdir(parents=True, exist_ok=True)
    cert_file = directory / "node-cert.pem"
    key_file = directory / "node-key.pem"
    # ssl.load_cert_chain принимает только пути к файлам; обновляем при смене секрета.
    if not cert_file.exists() or cert_file.read_text(encoding="ascii") != cert_pem:
        cert_file.write_text(cert_pem, encoding="ascii")
    if not key_file.exists() or key_file.read_text(encoding="ascii") != key_pem:
        key_file.write_text(key_pem, encoding="ascii")
        try:
            key_file.chmod(0o600)
        except OSError:
            pass
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(cert_file), str(key_file))
    return context


def client_context(secret: str) -> ssl.SSLContext:
    """Клиент доверяет только сертификату, выведенному из того же секрета."""
    cert_pem, _, _ = derive_certificate(secret)
    context = ssl.create_default_context(cadata=cert_pem)
    context.check_hostname = False  # LAN-адреса меняются; личность закреплена сертификатом.
    context.verify_mode = ssl.CERT_REQUIRED
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context
