"""Gevent WSGI servers that handle clients using the wrong scheme against the port."""

import logging
import socket
from ssl import SSLError
from typing import Any

from gevent.pywsgi import WSGIServer

_DRAIN_TIMEOUT_SECONDS = 5.0


class HttpRedirectingWSGIServer(WSGIServer):
    """WSGIServer that redirects plain-HTTP requests on its TLS port to the HTTPS URL.

    Phones regularly arrive over plain http:// (typed IP address, stale bookmark or QR
    code) even when the server serves TLS. Without this, the TLS handshake fails with
    SSLError [SSL: HTTP_REQUEST], the connection is reset, and gevent dumps a raw
    greenlet traceback into the error log. Handshake failures are logged at INFO:
    they are client-side (plain http://, aborted probe, declined certificate) and
    routine when running the server locally.
    """

    def __init__(self, *args: Any, https_redirect_url: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.https_redirect_url = https_redirect_url

    def wrap_socket_and_handle(self, client_socket: Any, address: Any) -> Any:
        # TLS records start with a non-letter byte; HTTP methods start with an
        # uppercase one. Peeking does not consume, so TLS handshakes are unaffected.
        if _peek_first_byte(client_socket).isupper():
            _redirect_to_https(client_socket, address, self.https_redirect_url)
            return None
        try:
            return super().wrap_socket_and_handle(client_socket, address)
        except SSLError as error:
            logging.info(
                "TLS handshake with %s failed (%s); routine when running locally - "
                "a plain http:// client, an aborted probe, or a browser declining "
                "the self-signed certificate",
                address,
                getattr(error, "reason", None) or error,
            )


class TlsGuardingWSGIServer(WSGIServer):
    """WSGIServer that quietly declines TLS bytes sent to a plain-HTTP port.

    A stale https:// bookmark sends a TLS ClientHello to the plain port; pywsgi
    would parse it as a request line and dump an "Invalid HTTP method" ERROR into
    the log. A TLS client cannot read a plaintext redirect, so the connection is
    just closed.
    """

    def handle(self, client_socket: Any, address: Any) -> Any:
        # 0x16 is the TLS record type for a handshake; peeking does not consume.
        # gevent routes non-SSL servers through handle(), not wrap_socket_and_handle.
        if _peek_first_byte(client_socket) == b"\x16":
            logging.info(
                "Client %s used https:// against the plain-HTTP server; "
                "open http://<host>:<port> instead",
                address,
            )
            try:
                _finish_write_and_drain(client_socket)
            except OSError:
                logging.debug("Client %s disconnected before the close completed", address)
            return None
        return super().handle(client_socket, address)


def _peek_first_byte(client_socket: Any) -> bytes:
    """Look at one byte without consuming it, leaving the request stream intact."""
    try:
        return client_socket.recv(1, socket.MSG_PEEK)
    except OSError:
        return b""


def _finish_write_and_drain(client_socket: Any) -> None:
    """Finish the write side and drain, so closing never kills the peer with an RST."""
    client_socket.shutdown(socket.SHUT_WR)
    client_socket.settimeout(_DRAIN_TIMEOUT_SECONDS)
    while client_socket.recv(4096):
        pass


def _redirect_to_https(client_socket: Any, address: Any, https_url: str) -> None:
    """Answer the plain-HTTP request with a 302, then close without an RST."""
    logging.info(
        "Plain HTTP request to the HTTPS port from %s; redirecting to %s", address, https_url
    )
    try:
        client_socket.sendall(_redirect_response(https_url))
        _finish_write_and_drain(client_socket)
    except OSError:
        logging.debug("Client %s disconnected before the redirect completed", address)


def _redirect_response(https_url: str) -> bytes:
    """A minimal, empty-bodied 302 so browsers land on the HTTPS URL."""
    return (
        "HTTP/1.1 302 Found\r\n"
        f"Location: {https_url}\r\n"
        "Content-Length: 0\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii")
