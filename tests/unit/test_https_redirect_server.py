"""Tests for the scheme-mismatch guards on the gevent WSGI servers."""

import logging
import socket
from ssl import SSLError
from typing import Any

import pytest
from gevent.pywsgi import WSGIServer

from pikaraoke.lib.https_redirect_server import (
    HttpRedirectingWSGIServer,
    TlsGuardingWSGIServer,
    _redirect_response,
)


def _wsgi_app(environ: Any, start_response: Any) -> list[bytes]:
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b""]


def _make_server() -> HttpRedirectingWSGIServer:
    return HttpRedirectingWSGIServer(
        ("127.0.0.1", 0),
        _wsgi_app,
        https_redirect_url="https://192.168.1.10:5558/",
        keyfile="unused-key",
        certfile="unused-cert",
    )


def _make_plain_server() -> TlsGuardingWSGIServer:
    return TlsGuardingWSGIServer(("127.0.0.1", 0), _wsgi_app)


def _spy_on_wsgi_handler(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Record calls reaching pywsgi's handler; super().handle must resolve to the spy."""
    handled: list[Any] = []
    monkeypatch.setattr(WSGIServer, "handle", lambda self, sock, address: handled.append(address))
    return handled


def _fail_handshake(reason: str) -> Any:
    """Stand in for gevent's wrap_socket with a handshake that fails."""

    def wrap_socket(sock: Any, **kwargs: Any) -> Any:
        error = SSLError(1, f"[SSL: {reason}] simulated handshake failure")
        # The C-level TLS raise sets .reason; Python-level construction does not.
        error.reason = reason
        raise error

    return wrap_socket


class StubSslSocket:
    """The wrapped socket super() hands to the WSGI handler."""

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *args: Any) -> None:
        pass


class StubClientSocket:
    """Records what the server sends and stands in for the raw connection."""

    def __init__(self, first_byte: bytes) -> None:
        self._first_byte = first_byte
        self.sent = b""
        self.shutdown_called = False

    def recv(self, size: int, flags: int = 0) -> bytes:
        if flags & socket.MSG_PEEK:
            return self._first_byte
        return b""

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def shutdown(self, how: int) -> None:
        self.shutdown_called = True

    def settimeout(self, value: float) -> None:
        pass


def test_plain_http_request_gets_redirect(caplog):
    server = _make_server()
    client = StubClientSocket(b"G")

    with caplog.at_level(logging.INFO):
        server.wrap_socket_and_handle(client, ("192.168.1.50", 51000))

    assert client.sent.startswith(b"HTTP/1.1 302 Found\r\n")
    assert b"Location: https://192.168.1.10:5558/\r\n" in client.sent
    assert client.shutdown_called
    assert "redirecting to https://192.168.1.10:5558/" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_tls_connection_still_reaches_the_wsgi_handler():
    server = _make_server()
    client = StubClientSocket(b"\x16")
    handled = []
    server.wrap_socket = lambda sock, **kwargs: StubSslSocket()
    server.handle = lambda sock, address: handled.append(address)

    server.wrap_socket_and_handle(client, ("192.168.1.50", 51000))

    assert handled == [("192.168.1.50", 51000)]
    assert client.sent == b""


def test_handshake_failure_is_info_not_raised(caplog):
    server = _make_server()
    server.wrap_socket = _fail_handshake("HTTP_REQUEST")
    client = StubClientSocket(b"g")

    with caplog.at_level(logging.INFO):
        server.wrap_socket_and_handle(client, ("192.168.1.50", 51000))

    assert "failed (HTTP_REQUEST)" in caplog.text
    assert "running locally" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_other_client_ssl_errors_are_also_ignored(caplog):
    server = _make_server()
    server.wrap_socket = _fail_handshake("WRONG_VERSION_NUMBER")
    client = StubClientSocket(b"\x16")

    with caplog.at_level(logging.INFO):
        server.wrap_socket_and_handle(client, ("192.168.1.50", 51000))

    assert "failed (WRONG_VERSION_NUMBER)" in caplog.text
    assert client.sent == b""


def test_declined_certificate_alert_is_info_not_raised(caplog):
    """A phone declining the self-signed cert mid-handshake must not log a traceback."""
    server = _make_server()
    server.wrap_socket = _fail_handshake("SSLV3_ALERT_CERTIFICATE_UNKNOWN")
    client = StubClientSocket(b"\x16")

    with caplog.at_level(logging.INFO):
        server.wrap_socket_and_handle(client, ("192.168.1.50", 51000))

    assert "failed (SSLV3_ALERT_CERTIFICATE_UNKNOWN)" in caplog.text
    assert "routine when running locally" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_non_ssl_errors_still_propagate():
    server = _make_server()

    def fail(sock: Any, **kwargs: Any) -> Any:
        raise ValueError("not an ssl problem")

    server.wrap_socket = fail

    with pytest.raises(ValueError):
        server.wrap_socket_and_handle(StubClientSocket(b"\x16"), ("192.168.1.50", 51000))


def test_client_disconnect_before_redirect_is_tolerated(caplog):
    server = _make_server()

    class DisconnectedSocket(StubClientSocket):
        def sendall(self, data: bytes) -> None:
            raise OSError("connection reset")

    client = DisconnectedSocket(b"G")

    with caplog.at_level(logging.DEBUG):
        server.wrap_socket_and_handle(client, ("192.168.1.50", 51000))


def test_redirect_response_format():
    assert _redirect_response("https://192.168.1.10:5558/") == (
        b"HTTP/1.1 302 Found\r\n"
        b"Location: https://192.168.1.10:5558/\r\n"
        b"Content-Length: 0\r\n"
        b"Connection: close\r\n"
        b"\r\n"
    )


def test_tls_bytes_on_plain_port_are_declined_quietly(caplog, monkeypatch):
    handled = _spy_on_wsgi_handler(monkeypatch)
    server = _make_plain_server()
    client = StubClientSocket(b"\x16")

    with caplog.at_level(logging.INFO):
        server.handle(client, ("192.168.1.50", 51000))

    assert handled == []
    assert client.shutdown_called
    assert "used https:// against the plain-HTTP server" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_plain_http_still_reaches_the_wsgi_handler(monkeypatch):
    handled = _spy_on_wsgi_handler(monkeypatch)
    server = _make_plain_server()

    server.handle(StubClientSocket(b"G"), ("192.168.1.50", 51000))

    assert handled == [("192.168.1.50", 51000)]


def test_peek_failure_on_plain_port_is_tolerated(monkeypatch):
    handled = _spy_on_wsgi_handler(monkeypatch)
    server = _make_plain_server()

    class PeekFailsSocket(StubClientSocket):
        def recv(self, size: int, flags: int = 0) -> bytes:
            raise OSError("peek failed")

    server.handle(PeekFailsSocket(b"G"), ("192.168.1.50", 51000))

    assert handled == [("192.168.1.50", 51000)]


def test_client_disconnect_during_decline_is_tolerated(caplog):
    server = _make_plain_server()

    class VanishingSocket(StubClientSocket):
        def recv(self, size: int, flags: int = 0) -> bytes:
            if flags & socket.MSG_PEEK:
                return b"\x16"
            raise OSError("connection reset")

    with caplog.at_level(logging.DEBUG):
        server.handle(VanishingSocket(b"\x16"), ("192.168.1.50", 51000))
