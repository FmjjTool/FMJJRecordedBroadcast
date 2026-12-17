"""Session-scoped Windows facilities for explicit video capture.

The video worker is the only owner of this lease.  Import and construction are
inert.  No application configuration, account data, request, or recovery journal
is read or written.  The reading detector keeps its own narrower certificate;
both features use the existing OS adapter's named mutex to prevent overlap.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import secrets
import ssl
import tempfile

from toolbox.wechat_capture_windows import (
    CaptureCertificate, CaptureNativeError, ProxySettings, WindowsCaptureLease,
    _private_directory, _WindowsAPI,
)


VIDEO_HOST = "channels.weixin.qq.com"
LITEAPP_HOST = "liteapp.weixin.qq.com"


class VideoCertificate(CaptureCertificate):
    """One short-lived, exact-host CA/leaf pair; never serialize the CA key."""

    def prepare(self) -> VideoCertificate:
        if self.context is not None:
            return self
        try:
            from cryptography import x509
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
            from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

            now = datetime.now(timezone.utc)
            root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            root_name = x509.Name([x509.NameAttribute(
                NameOID.COMMON_NAME, "FMJJ Video Capture " + secrets.token_hex(12))])
            root = (
                x509.CertificateBuilder().subject_name(root_name).issuer_name(root_name)
                .public_key(root_key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=2))
                .not_valid_after(now + timedelta(hours=1))
                .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                .add_extension(x509.KeyUsage(
                    False, False, False, False, False, True, True, False, False), critical=True)
                .add_extension(x509.NameConstraints(
                    [x509.DNSName(VIDEO_HOST)], None), critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(
                    root_key.public_key()), critical=False)
                .sign(root_key, hashes.SHA256())
            )
            leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            leaf = (
                x509.CertificateBuilder()
                .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, VIDEO_HOST)]))
                .issuer_name(root_name).public_key(leaf_key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=2))
                .not_valid_after(now + timedelta(hours=1))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.SubjectAlternativeName(
                    [x509.DNSName(VIDEO_HOST)]), critical=False)
                .add_extension(x509.KeyUsage(
                    True, False, True, False, False, False, False, False, False), critical=True)
                .add_extension(x509.ExtendedKeyUsage(
                    [ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    root_key.public_key()), critical=False)
                .sign(root_key, hashes.SHA256())
            )
            self._directory = Path(tempfile.mkdtemp(prefix="fmjj-video-"))
            _private_directory(self._directory)
            cert_path = self._directory / "chain.pem"
            key_path = self._directory / "key.pem"
            password = secrets.token_hex(32).encode("ascii")
            cert_path.write_bytes(leaf.public_bytes(serialization.Encoding.PEM)
                                  + root.public_bytes(serialization.Encoding.PEM))
            key_path.write_bytes(leaf_key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.BestAvailableEncryption(password)))
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.keylog_filename = None
            context.set_alpn_protocols(["http/1.1"])
            context.load_cert_chain(str(cert_path), str(key_path), password=password)
            self._remove_temporary_files()
            self.root_der = root.public_bytes(serialization.Encoding.DER)
            self.context = context
            return self
        except Exception:
            self.close()
            raise CaptureNativeError("certificate_prepare_failed") from None


def _validate_video_root(root_der: bytes) -> None:
    """Refuse a CA that can grant trust outside the exact video page host."""
    try:
        from cryptography import x509

        if not isinstance(root_der, bytes) or not 100 <= len(root_der) <= 16384:
            raise ValueError
        root = x509.load_der_x509_certificate(root_der)
        constraints = root.extensions.get_extension_for_class(x509.BasicConstraints)
        names = root.extensions.get_extension_for_class(x509.NameConstraints)
        if root.subject != root.issuer or not constraints.value.ca or not names.critical:
            raise ValueError
        if (names.value.permitted_subtrees != [x509.DNSName(VIDEO_HOST)]
                or names.value.excluded_subtrees):
            raise ValueError
    except Exception:
        raise CaptureNativeError("invalid_certificate") from None


class WindowsVideoLease(WindowsCaptureLease):
    """Video-specific trust validation with the existing retryable cleanup.

    The inherited ``release`` preserves an external proxy change, retains the
    listener/trust while our endpoint remains selected, and releases the shared
    reading/video mutex only after both proxy and trust have been cleaned.
    """

    def acquire(self, port: int, root_der: bytes) -> WindowsVideoLease:
        if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
            raise CaptureNativeError("invalid_port")
        _validate_video_root(root_der)
        if self._started:
            raise CaptureNativeError("busy")
        self._started = True
        try:
            if self._api is None:
                self._api = _WindowsAPI()
            self._mutex = self._api.acquire_mutex()
            self._original = self._api.read_proxy()
            if self._original.flags & (2 | 4):
                raise CaptureNativeError("existing_proxy")
            self._installed = ProxySettings(
                3, f"https=127.0.0.1:{port}", "<local>;localhost;127.*;[::1]", "")
            self._root_der = root_der
            # Mark before each native call: it can fail after changing the OS.
            self._certificate_pending = True
            self._api.add_certificate(root_der)
            self._proxy_pending = True
            self._api.set_proxy(self._installed)
            if self._api.read_proxy() != self._installed:
                raise CaptureNativeError("proxy_write_failed")
            return self
        except Exception as error:
            code = error.code if isinstance(error, CaptureNativeError) else "native_failed"
            if not self.release()["ok"]:
                code = "cleanup_pending"
            raise CaptureNativeError(code) from None
