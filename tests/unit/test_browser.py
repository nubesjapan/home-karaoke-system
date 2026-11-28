"""Tests for the splash-screen browser launcher."""

from types import SimpleNamespace

import pikaraoke.lib.browser as browser_module
from pikaraoke.lib.browser import Browser


def _fake_karaoke(**overrides) -> SimpleNamespace:
    defaults = {
        "url": "http://192.168.1.50:5555",
        "port": 5555,
        "is_raspberry_pi": False,
        "log_level": 20,
        "enable_https": False,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_splash_url_uses_loopback_not_the_advertised_url():
    browser = Browser(_fake_karaoke())
    assert browser.splash_url == "http://127.0.0.1:5555/splash"


def test_splash_url_ignores_url_override_and_base_path():
    karaoke = _fake_karaoke(url="https://karaoke.example.com/karaoke", port=5555)
    browser = Browser(karaoke)
    assert browser.splash_url == "http://127.0.0.1:5555/splash"


def test_splash_url_follows_the_configured_port():
    browser = Browser(_fake_karaoke(url="http://192.168.1.50:8080", port=8080))
    assert browser.splash_url == "http://127.0.0.1:8080/splash"


def test_splash_url_uses_https_when_enabled():
    browser = Browser(_fake_karaoke(enable_https=True))
    assert browser.splash_url == "https://127.0.0.1:5555/splash"


def _launch_and_capture_cmd(monkeypatch, karaoke) -> list[str]:
    monkeypatch.setattr(browser_module, "is_windows", lambda: False)
    monkeypatch.setattr(browser_module, "is_linux", lambda: True)
    monkeypatch.setattr(browser_module, "is_macos", lambda: False)
    monkeypatch.setattr(browser_module.shutil, "which", lambda name: "/usr/bin/chromium")

    captured: dict[str, list[str]] = {}

    def fake_popen(cmd, stdout=None, stderr=None):
        captured["cmd"] = cmd
        return SimpleNamespace(pid=4321)

    monkeypatch.setattr(browser_module.subprocess, "Popen", fake_popen)
    Browser(karaoke).launch_splash_screen()
    return captured["cmd"]


def test_kiosk_command_ignores_self_signed_cert_errors_under_https(monkeypatch):
    cmd = _launch_and_capture_cmd(monkeypatch, _fake_karaoke(enable_https=True))
    assert "--ignore-certificate-errors" in cmd
    assert cmd[-1] == "https://127.0.0.1:5555/splash"


def test_kiosk_command_has_no_cert_flag_over_http(monkeypatch):
    cmd = _launch_and_capture_cmd(monkeypatch, _fake_karaoke(enable_https=False))
    assert "--ignore-certificate-errors" not in cmd
    assert cmd[-1] == "http://127.0.0.1:5555/splash"
