"""V7 S1: the egress allowlisting proxy, tested with real sockets on localhost."""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from aicorp.workspace.egress import EgressProxy, host_allowed

ALLOW = ["pypi.org", "github.com", "files.example.org:8443"]


@pytest.mark.parametrize("host,port,ok", [
    ("pypi.org", 443, True),
    ("files.pythonhosted.org", 443, False),
    ("files.pypi.org", 443, True),  # subdomain of an allowed host
    ("notpypi.org", 443, False),  # a suffix match is not a subdomain
    ("pypi.org.evil.com", 443, False),
    ("PyPI.org.", 80, True),
    ("pypi.org", 22, False),  # non-80/443 port not listed
    ("pypi.org", 8443, False),
    ("files.example.org", 8443, True),  # a listed port
    ("files.example.org", 443, False),  # a listed port replaces the defaults
    ("1.2.3.4", 443, False),  # raw IP
    ("[::1]", 443, False),
    ("", 443, False),
    ("evil.com", 443, False),
])
def test_host_allowed(host: str, port: int, ok: bool) -> None:
    assert host_allowed(host, port, ALLOW)[0] is ok


def test_a_listed_raw_ip_is_allowed() -> None:
    assert host_allowed("10.1.2.3", 443, ["10.1.2.3"])[0]
    assert not host_allowed("10.1.2.4", 443, ["10.1.2.3"])[0]


class _Origin(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = b"hello from origin"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a: object) -> None:
        return None


@pytest.fixture
def origin() -> Iterator[int]:
    srv = HTTPServer(("127.0.0.1", 0), _Origin)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def _ask(proxy: EgressProxy, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as s:
        s.sendall(request)
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return data
            data += chunk


def test_forwards_http_to_an_allowed_host(origin: int) -> None:
    proxy = EgressProxy([f"localhost:{origin}"], block_private=False).start()
    try:
        out = _ask(proxy, (f"GET http://localhost:{origin}/x HTTP/1.1\r\n"
                           f"Host: localhost:{origin}\r\n\r\n").encode())
        assert b"200" in out.split(b"\r\n")[0] and out.endswith(b"hello from origin")
        assert proxy.denied == []
    finally:
        proxy.stop()


def test_connect_tunnel_to_an_allowed_host(origin: int) -> None:
    proxy = EgressProxy([f"localhost:{origin}"], block_private=False).start()
    try:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as s:
            s.sendall(f"CONNECT localhost:{origin} HTTP/1.1\r\n\r\n".encode())
            first = s.recv(4096)
            assert first.startswith(b"HTTP/1.1 200")
            s.sendall("GET /y HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode())
            data = b""
            while chunk := s.recv(65536):
                data += chunk
            assert data.endswith(b"hello from origin")
    finally:
        proxy.stop()


def test_denies_and_logs_everything_else(origin: int) -> None:
    seen: list[tuple[str, int, str]] = []
    proxy = EgressProxy(["pypi.org"], block_private=False,
                        on_deny=lambda h, p, w: seen.append((h, p, w))).start()
    try:
        out = _ask(proxy, b"CONNECT evil.com:443 HTTP/1.1\r\n\r\n")
        assert out.startswith(b"HTTP/1.1 403")
        out = _ask(proxy, b"CONNECT 8.8.8.8:443 HTTP/1.1\r\n\r\n")
        assert out.startswith(b"HTTP/1.1 403") and b"raw IP" in out
        out = _ask(proxy, b"CONNECT pypi.org:22 HTTP/1.1\r\n\r\n")
        assert out.startswith(b"HTTP/1.1 403")
        out = _ask(proxy, (f"GET http://localhost:{origin}/ HTTP/1.1\r\n\r\n").encode())
        assert out.startswith(b"HTTP/1.1 403")
        assert [h for h, _, _ in seen] == ["evil.com", "8.8.8.8", "pypi.org", "localhost"]
        assert len(proxy.denied) == 4
    finally:
        proxy.stop()


def test_allowed_name_resolving_to_a_private_address_is_denied(origin: int) -> None:
    proxy = EgressProxy([f"localhost:{origin}"], block_private=True).start()
    try:
        out = _ask(proxy, f"CONNECT localhost:{origin} HTTP/1.1\r\n\r\n".encode())
        assert out.startswith(b"HTTP/1.1 403") and b"private" in out
    finally:
        proxy.stop()


def test_garbage_request_is_rejected() -> None:
    proxy = EgressProxy(["pypi.org"]).start()
    try:
        assert _ask(proxy, b"nonsense\r\n\r\n").startswith(b"HTTP/1.1 400")
        assert _ask(proxy, b"GET /relative HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 400")
    finally:
        proxy.stop()
