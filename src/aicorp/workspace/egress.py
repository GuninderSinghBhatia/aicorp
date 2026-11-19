"""Egress allowlist for sandboxes (V7 S1, docs/sandbox-and-github.md: network deny by default
with an allowlist of package registries and GitHub).

A small in-process HTTP / HTTPS-CONNECT forward proxy, pure Python. Sandboxes get
HTTP_PROXY / HTTPS_PROXY pointing at it and sit on an internal docker network with no other
route out, so the proxy is the only way off the box.

Rules (host_allowed):
- An allow entry is `host` (ports 80 and 443) or `host:port` (that port only).
- A host is allowed when it equals an entry or is a subdomain of one (pypi.org allows
  files.pypi.org; notpypi.org is not a subdomain).
- Raw IP addresses are denied unless listed exactly as an entry. Any other port is denied
  unless listed.
- Everything else is denied, and every denial is logged and reported through `on_deny`.
- With `auth` ("user:password") every request must carry a matching Proxy-Authorization
  (Basic); otherwise 407, logged as a denial. The sandbox manager generates a random
  credential per process and embeds it in the HTTP(S)_PROXY URL it hands to containers, so
  another local process or container on the host cannot use the proxy.
- Plain-HTTP requests get their Host header rewritten to the request URL's authority.
  (HTTPS goes through CONNECT: the tunnel is opaque, so only host and port are checked.)
- After DNS, a name that resolves to a loopback / private / link-local address is denied
  (so an allowed name cannot be pointed at the host's own network) unless block_private
  is switched off (unit tests with real sockets on localhost).
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import logging
import select
import socket
import socketserver
import threading
from collections.abc import Callable, Iterable
from urllib.parse import urlsplit

_log = logging.getLogger("aicorp.egress")

DEFAULT_PORTS = (80, 443)
_MAX_HEADER = 65536
_IDLE_S = 60.0


def _parse_entry(entry: str) -> tuple[str, int | None]:
    e = entry.strip().lower().rstrip(".")
    if e.startswith("*."):
        e = e[2:]
    host, port = e, None
    if e.count(":") == 1:  # host:port (a bare IPv6 literal has several colons)
        h, _, p = e.partition(":")
        if p.isdigit():
            host, port = h, int(p)
    return host, port


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def host_allowed(host: str, port: int, allow: Iterable[str]) -> tuple[bool, str]:
    """(allowed, reason). `reason` explains a denial."""
    h = host.strip().lower().rstrip(".").strip("[]")
    if not h:
        return False, "empty host"
    ip = _is_ip(h)
    for entry in allow:
        eh, eport = _parse_entry(entry)
        if not eh:
            continue
        ports = (eport,) if eport is not None else DEFAULT_PORTS
        if port not in ports:
            continue
        if h == eh or (not ip and h.endswith("." + eh)):
            return True, ""
    if ip:
        return False, "raw IP addresses are not allowed"
    return False, "host or port is not on the allowlist"


def _private(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return True
    return (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
            or ip.is_multicast or ip.is_unspecified)


class _Handler(socketserver.BaseRequestHandler):
    server: _Server  # type: ignore[assignment]

    def handle(self) -> None:
        sock: socket.socket = self.request
        sock.settimeout(_IDLE_S)
        try:
            head = self._read_head(sock)
            if head is None:
                return
            lines = head[0].split(b"\r\n")
            parts = lines[0].decode("latin-1").split()
            if len(parts) != 3:
                self._reply(sock, 400, "bad request")
                return
            method, target, version = parts
            if not self._authorized(lines[1:]):
                self.server.deny(target, 0, "proxy authentication required")
                body = b"proxy authentication required\n"
                sock.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                             b'Proxy-Authenticate: Basic realm="aicorp-egress"\r\n'
                             b"Content-Type: text/plain\r\nConnection: close\r\n"
                             + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
                return
            if method.upper() == "CONNECT":
                host, _, p = target.rpartition(":")
                if not p.isdigit():
                    self._reply(sock, 400, "bad CONNECT target")
                    return
                self._connect(sock, host.strip("[]"), int(p), head[1])
            else:
                self._forward(sock, method, target, version, lines[1:], head[1])
        except (OSError, ValueError):
            pass

    def _authorized(self, header_lines: list[bytes]) -> bool:
        want = self.server.auth
        if want is None:
            return True
        for ln in header_lines:
            name, _, value = ln.partition(b":")
            if name.strip().lower() == b"proxy-authorization":
                scheme, _, cred = value.strip().partition(b" ")
                if scheme.lower() != b"basic":
                    return False
                try:
                    got = base64.b64decode(cred.strip(), validate=True)
                except ValueError:
                    return False
                return hmac.compare_digest(got, want.encode())
        return False

    @staticmethod
    def _read_head(sock: socket.socket) -> tuple[bytes, bytes] | None:
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk or len(buf) > _MAX_HEADER:
                return None
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        return head, rest

    @staticmethod
    def _reply(sock: socket.socket, code: int, text: str) -> None:
        body = f"{text}\n".encode()
        sock.sendall(f"HTTP/1.1 {code} {text}\r\nContent-Type: text/plain\r\n"
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)

    def _open(self, sock: socket.socket, host: str, port: int) -> socket.socket | None:
        srv = self.server
        ok, why = host_allowed(host, port, srv.allow)
        if not ok:
            srv.deny(host, port, why)
            self._reply(sock, 403, f"egress denied: {host}:{port} ({why})")
            return None
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            self._reply(sock, 502, f"cannot resolve {host}")
            return None
        if srv.block_private:
            for info in infos:
                if _private(info[4][0]):
                    srv.deny(host, port, f"resolves to a private address {info[4][0]}")
                    self._reply(sock, 403, f"egress denied: {host} resolves to a private address")
                    return None
        up = None
        for info in infos:  # try every resolved address (IPv6 first is common)
            try:
                up = socket.create_connection(info[4][:2], timeout=15)
                break
            except OSError:
                continue
        if up is None:
            self._reply(sock, 502, f"cannot connect to {host}:{port}")
            return None
        srv.allowed_count += 1
        return up

    def _connect(self, sock: socket.socket, host: str, port: int, early: bytes) -> None:
        up = self._open(sock, host, port)
        if up is None:
            return
        with up:
            sock.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            if early:
                up.sendall(early)
            _relay(sock, up)

    def _forward(self, sock: socket.socket, method: str, target: str, version: str,
                 header_lines: list[bytes], body_start: bytes) -> None:
        url = urlsplit(target)
        if url.scheme != "http" or not url.hostname:
            self._reply(sock, 400, "proxy requests need an absolute http:// URL")
            return
        port = url.port or 80
        up = self._open(sock, url.hostname, port)
        if up is None:
            return
        path = (url.path or "/") + (f"?{url.query}" if url.query else "")
        # Host is rewritten to the URL's authority: a client cannot name an allowlisted
        # host in the request line and front another domain through a Host header.
        authority = url.hostname if ":" not in url.hostname else f"[{url.hostname}]"
        if url.port:
            authority += f":{url.port}"
        keep = [ln for ln in header_lines
                if not ln.lower().startswith((b"proxy-", b"connection:", b"host:"))]
        keep.append(f"Host: {authority}".encode("latin-1"))
        out = (f"{method} {path} {version}\r\n".encode("latin-1") + b"\r\n".join(keep)
               + b"\r\nConnection: close\r\n\r\n" + body_start)
        with up:
            up.sendall(out)
            _relay(sock, up)


def _relay(a: socket.socket, b: socket.socket) -> None:
    socks = [a, b]
    try:
        while True:
            ready, _, _ = select.select(socks, [], [], _IDLE_S)
            if not ready:
                return
            for s in ready:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except OSError:
        return


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr: tuple[str, int], allow: list[str], block_private: bool,
                 on_deny: Callable[[str, int, str], None] | None,
                 auth: str | None = None) -> None:
        super().__init__(addr, _Handler)
        self.auth = auth  # "user:password" required in Proxy-Authorization (Basic), or None
        self.allow = allow
        self.block_private = block_private
        self._on_deny = on_deny
        self.denied: list[tuple[str, int, str]] = []
        self.allowed_count = 0

    def deny(self, host: str, port: int, why: str) -> None:
        self.denied.append((host, port, why))
        _log.warning("egress denied %s:%s (%s)", host, port, why)
        if self._on_deny is not None:
            try:
                self._on_deny(host, port, why)
            except Exception:  # noqa: BLE001 - logging must never break the proxy
                _log.warning("on_deny hook failed", exc_info=True)


class EgressProxy:
    """Allowlisting forward proxy. start() binds `host:port` (port 0 = ephemeral) and
    serves in a daemon thread; `.port` is the bound port."""

    def __init__(self, allow: Iterable[str], *, host: str = "127.0.0.1", port: int = 0,
                 block_private: bool = True,
                 on_deny: Callable[[str, int, str], None] | None = None,
                 auth: str | None = None) -> None:
        self.auth = auth
        self.allow = [a for a in allow if a and a.strip()]
        self.host, self._port = host, port
        self.block_private = block_private
        self.on_deny = on_deny
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self._server.server_address[1] if self._server else self._port

    @property
    def denied(self) -> list[tuple[str, int, str]]:
        return list(self._server.denied) if self._server else []

    def start(self) -> EgressProxy:
        if self._server is not None:
            return self
        self._server = _Server((self.host, self._port), self.allow, self.block_private,
                               self.on_deny, self.auth)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True,
                                        name="aicorp-egress")
        self._thread.start()
        return self

    def stop(self) -> None:
        srv, self._server = self._server, None
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
