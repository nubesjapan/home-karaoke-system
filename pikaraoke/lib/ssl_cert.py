"""Self-signed certificate provisioning for built-in HTTPS.

Phone microphone capture needs a secure context, so PiKaraoke can serve itself over
TLS. This module ensures a usable self-signed certificate/key pair exists on disk,
reusing one from a previous start. It prefers the ``cryptography`` package and falls
back to the ``openssl`` command-line tool; when neither is available it raises
``SslCertError`` so the caller can report a clear startup failure.

Imported only when ``--enable-https`` is passed, so the cost is paid only by hosts
that serve TLS.
"""

import datetime
import ipaddress
import logging
import os
import shutil
import subprocess

from pikaraoke.lib.get_platform import get_data_directory

CERT_FILENAME = "pikaraoke-cert.pem"
KEY_FILENAME = "pikaraoke-key.pem"

COMMON_NAME = "PiKaraoke"
VALIDITY_DAYS = 3650


class SslCertError(RuntimeError):
    """Raised when no usable certificate can be provisioned for HTTPS."""


def ensure_certificate(
    certfile: str | None = None,
    keyfile: str | None = None,
    data_dir: str | None = None,
) -> tuple[str, str]:
    """Return a usable ``(certfile, keyfile)`` pair, generating it if missing.

    An unset pair is placed in the data directory under stable filenames so later
    starts reuse the same certificate. Explicit paths are honoured as given. A
    pre-existing non-empty pair is returned untouched.
    """
    if (certfile is None) != (keyfile is None):
        raise SslCertError("Provide both --ssl-certfile and --ssl-keyfile, or neither.")

    if certfile is None:
        base = data_dir or get_data_directory()
        os.makedirs(base, exist_ok=True)
        certfile = os.path.join(base, CERT_FILENAME)
        keyfile = os.path.join(base, KEY_FILENAME)

    if _pair_exists(certfile, keyfile):
        logging.info("Reusing existing HTTPS certificate: %s", certfile)
        return certfile, keyfile

    _generate(certfile, keyfile)

    if not _pair_exists(certfile, keyfile):
        raise SslCertError("Certificate generation did not produce a usable key pair.")

    logging.info("Generated self-signed HTTPS certificate: %s", certfile)
    return certfile, keyfile


def _pair_exists(certfile: str, keyfile: str) -> bool:
    """Whether both files exist and are non-empty."""
    return (
        os.path.isfile(certfile)
        and os.path.getsize(certfile) > 0
        and os.path.isfile(keyfile)
        and os.path.getsize(keyfile) > 0
    )


def _generate(certfile: str, keyfile: str) -> None:
    """Write a self-signed pair, preferring ``cryptography`` over ``openssl``."""
    os.makedirs(os.path.dirname(os.path.abspath(certfile)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(keyfile)), exist_ok=True)

    try:
        _generate_with_cryptography(certfile, keyfile)
        return
    except ImportError:
        logging.info("cryptography not available; falling back to the openssl binary")

    _generate_with_openssl(certfile, keyfile)


def _generate_with_cryptography(certfile: str, keyfile: str) -> None:
    """Generate the pair with the ``cryptography`` package.

    Raises ``ImportError`` when the package is absent, letting ``_generate`` fall
    back to ``openssl``.
    """
    from cryptography import x509  # pylint: disable=import-error
    from cryptography.hazmat.primitives import (  # pylint: disable=import-error
        hashes,
        serialization,
    )
    from cryptography.hazmat.primitives.asymmetric import (
        rsa,  # pylint: disable=import-error
    )
    from cryptography.x509.oid import NameOID  # pylint: disable=import-error

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, COMMON_NAME)])
    alternative_names = x509.SubjectAlternativeName(
        [
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        ]
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=VALIDITY_DAYS))
        .add_extension(alternative_names, critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )

    with open(keyfile, "wb") as handle:
        handle.write(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
    with open(certfile, "wb") as handle:
        handle.write(certificate.public_bytes(serialization.Encoding.PEM))


def _generate_with_openssl(certfile: str, keyfile: str) -> None:
    """Generate the pair with the ``openssl`` binary, or raise a clear error."""
    openssl = shutil.which("openssl")
    if openssl is None:
        raise SslCertError(
            "Cannot create a self-signed HTTPS certificate: install the 'cryptography' "
            "Python package or the openssl command-line tool, or pass "
            "--ssl-certfile/--ssl-keyfile."
        )

    command = [
        openssl,
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        keyfile,
        "-out",
        certfile,
        "-days",
        str(VALIDITY_DAYS),
        "-subj",
        f"/CN={COMMON_NAME}",
        "-addext",
        "subjectAltName=DNS:localhost,IP:127.0.0.1",
    ]
    try:
        subprocess.run(command, check=True, capture_output=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise SslCertError(f"openssl failed to create the HTTPS certificate: {error}") from error
