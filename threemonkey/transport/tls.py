"""Self-signed TLS material for the transport (audit P0: automatic secure
transport setup — the product must not require manual certificate work).

Loopback binds need no TLS (validate_bind enforces this). Remote binds do:
this module generates a self-signed cert+key into the host's app-data dir
so the UI can offer "secure transport" with one click. The client side
pairs via CA-file or SPKI pin (see tests/test_transport.py wss gates).

Pure-python (cryptography) on purpose: no openssl binary dependency, so the
zero-config Windows installer stays self-contained.
"""
from __future__ import annotations

import datetime
import ipaddress
import logging
import os
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

__all__ = ["generate_self_signed", "TlsMaterialError"]


class TlsMaterialError(RuntimeError):
    """Raised when TLS material cannot be produced (missing dependency,
    unwritable directory, ...). Carries a human-readable reason."""


def generate_self_signed(
    cert_path: str | Path,
    key_path: str | Path,
    *,
    host: str = "127.0.0.1",
    common_name: str = "3monkey-vision",
    valid_days: int = 825,
) -> tuple[Path, Path]:
    """Create a self-signed cert+key for `host` (SAN: DNS localhost + IP).

    Returns (cert_path, key_path). Overwrites existing files — callers that
    want reuse should check existence first (see ensure_app_cert).
    """
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError as exc:  # pragma: no cover — installer bundles it
        raise TlsMaterialError(
            "cryptography is not installed; cannot generate TLS material"
        ) from exc

    cert_path, key_path = Path(cert_path), Path(key_path)
    try:
        cert_path.parent.mkdir(parents=True, exist_ok=True)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
        now = datetime.datetime.now(datetime.timezone.utc)
        san: list = [x509.DNSName("localhost")]
        try:
            san.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            pass  # wildcard/hostname bind — localhost SAN still covers it
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(hours=1))
            .not_valid_after(now + datetime.timedelta(days=valid_days))
            .add_extension(
                x509.SubjectAlternativeName(san), critical=False)
            .sign(key, hashes.SHA256())
        )
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ))
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass  # Windows: ACLs inherited from the app-data dir
    except TlsMaterialError:
        raise
    except Exception as exc:
        raise TlsMaterialError(f"TLS material generation failed: {exc}") from exc
    log.info("generated self-signed TLS material at %s", cert_path)
    return cert_path, key_path


def ensure_app_cert(
    data_dir: str | Path,
    *,
    host: str = "127.0.0.1",
    common_name: str = "3monkey-vision",
) -> tuple[Path, Path]:
    """Reuse-or-create cert+key inside the app-data dir (idempotent).

    Regenerates only when the cert is missing or expired.
    """
    data_dir = Path(data_dir)
    cert_path = data_dir / "transport-cert.pem"
    key_path = data_dir / "transport-key.pem"
    if cert_path.exists() and key_path.exists() and _cert_valid(cert_path):
        return cert_path, key_path
    return generate_self_signed(cert_path, key_path, host=host,
                                common_name=common_name)


def _cert_valid(cert_path: Path) -> bool:
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        now = datetime.datetime.now(datetime.timezone.utc)
        return cert.not_valid_before_utc <= now <= cert.not_valid_after_utc
    except Exception:
        return False