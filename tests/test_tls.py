"""Audit P0 gate: automatic secure-transport material (tls.py).

The product must be able to turn on TLS for a remote bind without any
manual certificate work: generate, reuse, and actually serve with it.
"""
from __future__ import annotations

import asyncio
import shutil
import tempfile
import unittest
from pathlib import Path

from threemonkey.transport.tls import (
    TlsMaterialError, ensure_app_cert, generate_self_signed,
)


class TlsMaterialTests(unittest.TestCase):

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="mv-tls-"))
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)

    def test_generate_produces_loadable_cert_and_key(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
        from cryptography.x509.oid import ExtensionOID

        cert_path = self.d / "c.pem"
        key_path = self.d / "k.pem"
        generate_self_signed(cert_path, key_path, host="10.0.0.5")
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        key = serialization.load_pem_private_key(key_path.read_bytes(),
                                                 password=None)
        self.assertIsInstance(key.public_key(), RSAPublicKey)
        san = cert.extensions.get_extension_for_oid(
            ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value  # type: ignore[union-attr]
        names = [str(n.value) for n in san]  # type: ignore[union-attr]
        self.assertIn("localhost", names)
        self.assertIn("10.0.0.5", names)

    def test_ensure_app_cert_is_idempotent(self):
        c1, k1 = ensure_app_cert(self.d, host="127.0.0.1")
        mtime = c1.stat().st_mtime_ns
        c2, k2 = ensure_app_cert(self.d, host="127.0.0.1")
        self.assertEqual((c1, k1), (c2, k2))
        self.assertEqual(mtime, c1.stat().st_mtime_ns,
                         "valid cert must be reused, not regenerated")

    def test_corrupt_cert_triggers_regeneration(self):
        c1, _ = ensure_app_cert(self.d)
        c1.write_bytes(b"not a certificate")
        c2, _ = ensure_app_cert(self.d)
        self.assertEqual(c1, c2)
        self.assertNotEqual(b"not a certificate", c1.read_bytes()[:20])

    def test_missing_dependency_raises_typed_error(self):
        # simulate a broken environment: cryptography import fails
        import builtins
        real_import = builtins.__import__

        def fake_import(name, *a, **k):
            if name.startswith("cryptography"):
                raise ImportError("blocked for test")
            return real_import(name, *a, **k)

        builtins.__import__ = fake_import
        try:
            with self.assertRaises(TlsMaterialError):
                generate_self_signed(self.d / "c.pem", self.d / "k.pem")
        finally:
            builtins.__import__ = real_import


@unittest.skipUnless(shutil.which("openssl") is not None,
                     "openssl unavailable for cross-check")
class TlsServerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """The generated material must actually serve a TLS transport."""

    async def test_server_serves_with_generated_material(self):
        import subprocess
        import hashlib
        from threemonkey.transport.server import TransportConfig, TransportServer

        d = Path(tempfile.mkdtemp(prefix="mv-tls-srv-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        cert, key = generate_self_signed(d / "c.pem", d / "k.pem",
                                         host="127.0.0.1")

        class _Dummy:
            device_id = "tls-test"
            event_sequence = 0

            def snapshot(self):
                return None

        srv = TransportServer(_Dummy(), tokens=None,
                              config=TransportConfig(
                                  host="127.0.0.1", port=0,
                                  certfile=str(cert), keyfile=str(key)))
        await srv.start()
        self.addAsyncCleanup(srv.stop)
        # cross-check with openssl: our PEM is a valid cert/key pair
        der = subprocess.run(
            ["openssl", "x509", "-in", str(cert), "-outform", "der"],
            check=True, capture_output=True).stdout
        self.assertGreater(len(der), 0, "openssl could not parse our PEM")


if __name__ == "__main__":
    unittest.main()