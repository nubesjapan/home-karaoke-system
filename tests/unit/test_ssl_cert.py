"""Tests for self-signed certificate provisioning.

Every case runs against tmp paths; no key material is written to the repository.
Real generation paths are exercised only when the backing tool is present, so the
suite stays green on hosts that have neither ``cryptography`` nor ``openssl``.
"""

import shutil
from types import SimpleNamespace

import pytest

import pikaraoke.lib.ssl_cert as ssl_cert
from pikaraoke.lib.ssl_cert import (
    CERT_FILENAME,
    KEY_FILENAME,
    SslCertError,
    ensure_certificate,
)

DUMMY_CERT = "-----BEGIN CERTIFICATE-----\nnot-a-real-cert\n-----END CERTIFICATE-----\n"
DUMMY_KEY = "-----BEGIN PRIVATE KEY-----\nnot-a-real-key\n-----END PRIVATE KEY-----\n"


def _write(path, text):
    path.write_text(text, encoding="utf-8")


def _fake_generate(monkeypatch, cert_body=DUMMY_CERT, key_body=DUMMY_KEY):
    """Replace the cryptography generator with one that writes fixed PEM bodies."""

    def fake(certfile, keyfile):
        _write(__import__("pathlib").Path(certfile), cert_body)
        _write(__import__("pathlib").Path(keyfile), key_body)

    monkeypatch.setattr(ssl_cert, "_generate_with_cryptography", fake)


class TestGeneration:
    def test_generates_a_pair_when_missing(self, tmp_path, monkeypatch):
        _fake_generate(monkeypatch)
        certfile = tmp_path / "cert.pem"
        keyfile = tmp_path / "key.pem"

        result = ensure_certificate(str(certfile), str(keyfile))

        assert result == (str(certfile), str(keyfile))
        assert certfile.read_text(encoding="utf-8") == DUMMY_CERT
        assert keyfile.read_text(encoding="utf-8") == DUMMY_KEY

    def test_defaults_into_the_data_directory(self, tmp_path, monkeypatch):
        _fake_generate(monkeypatch)

        certfile, keyfile = ensure_certificate(data_dir=str(tmp_path))

        assert certfile == str(tmp_path / CERT_FILENAME)
        assert keyfile == str(tmp_path / KEY_FILENAME)
        assert (tmp_path / CERT_FILENAME).is_file()
        assert (tmp_path / KEY_FILENAME).is_file()

    def test_regenerates_when_only_one_half_exists(self, tmp_path, monkeypatch):
        _fake_generate(monkeypatch)
        certfile = tmp_path / "cert.pem"
        keyfile = tmp_path / "key.pem"
        _write(certfile, "stale")

        ensure_certificate(str(certfile), str(keyfile))

        assert certfile.read_text(encoding="utf-8") == DUMMY_CERT
        assert keyfile.read_text(encoding="utf-8") == DUMMY_KEY

    def test_a_single_explicit_path_is_a_configuration_error(self, tmp_path):
        with pytest.raises(SslCertError):
            ensure_certificate(str(tmp_path / "cert.pem"), None)


class TestReuse:
    def test_existing_pair_is_reused_untouched(self, tmp_path, monkeypatch):
        certfile = tmp_path / "cert.pem"
        keyfile = tmp_path / "key.pem"
        _write(certfile, "existing cert")
        _write(keyfile, "existing key")

        def boom(*_args, **_kwargs):
            raise AssertionError("generation must not run for an existing pair")

        monkeypatch.setattr(ssl_cert, "_generate", boom)

        result = ensure_certificate(str(certfile), str(keyfile))

        assert result == (str(certfile), str(keyfile))
        assert certfile.read_text(encoding="utf-8") == "existing cert"
        assert keyfile.read_text(encoding="utf-8") == "existing key"


class TestOpensslFallback:
    def test_falls_back_to_openssl_when_cryptography_is_absent(self, tmp_path, monkeypatch):
        certfile = tmp_path / "cert.pem"
        keyfile = tmp_path / "key.pem"

        def no_cryptography(_cert, _key):
            raise ImportError("cryptography not installed")

        def fake_run(command, check, capture_output):
            key_out = command[command.index("-keyout") + 1]
            cert_out = command[command.index("-out") + 1]
            _write(__import__("pathlib").Path(key_out), DUMMY_KEY)
            _write(__import__("pathlib").Path(cert_out), DUMMY_CERT)
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(ssl_cert, "_generate_with_cryptography", no_cryptography)
        monkeypatch.setattr(ssl_cert.shutil, "which", lambda _name: "/usr/bin/openssl")
        monkeypatch.setattr(ssl_cert.subprocess, "run", fake_run)

        result = ensure_certificate(str(certfile), str(keyfile))

        assert result == (str(certfile), str(keyfile))
        assert certfile.is_file() and keyfile.is_file()

    def test_unavailable_reports_cleanly(self, tmp_path, monkeypatch):
        certfile = tmp_path / "cert.pem"
        keyfile = tmp_path / "key.pem"

        def no_cryptography(_cert, _key):
            raise ImportError("cryptography not installed")

        monkeypatch.setattr(ssl_cert, "_generate_with_cryptography", no_cryptography)
        monkeypatch.setattr(ssl_cert.shutil, "which", lambda _name: None)

        with pytest.raises(SslCertError) as excinfo:
            ensure_certificate(str(certfile), str(keyfile))

        assert "openssl" in str(excinfo.value)
        assert not certfile.exists() and not keyfile.exists()


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl binary not available")
class TestRealOpenssl:
    def test_generates_a_real_pair(self, tmp_path, monkeypatch):
        certfile = tmp_path / "cert.pem"
        keyfile = tmp_path / "key.pem"

        def no_cryptography(_cert, _key):
            raise ImportError("force the openssl path")

        monkeypatch.setattr(ssl_cert, "_generate_with_cryptography", no_cryptography)

        ensure_certificate(str(certfile), str(keyfile))

        assert "BEGIN CERTIFICATE" in certfile.read_text(encoding="utf-8")
        assert "PRIVATE KEY" in keyfile.read_text(encoding="utf-8")
