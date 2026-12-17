"""Job-owned authenticated HTTPS tunnels for the fallback engines."""

import base64
from collections.abc import Callable, Iterable, Iterator, Mapping
from hmac import compare_digest
import re
import secrets
from select import select
import socket
from threading import Event, Lock, Thread, current_thread
from time import monotonic

from .public_http import CrawlError, DestinationBlocked, connect_public, https_tunnel_host, remaining

_HEADER_BYTES = 8192
_LOOPBACK_HOST = "127.0.0.1"
_CONNECTIONS = 12
_IDLE_SECONDS = 8.0
_REJECTION_DRAIN_SECONDS = 0.25
_BUFFER_BYTES = 16 * 1024
_TOKEN = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_PROXY_ENV = {"http_proxy", "https_proxy", "all_proxy", "no_proxy", "ftp_proxy", "ws_proxy", "wss_proxy"}


def proxy_environment(environment: Mapping[str, str]) -> dict[str, str]:
    return {name: value for name, value in environment.items() if name.lower() not in _PROXY_ENV}


class HttpsProxy:
    _unavailable_error = CrawlError
    _limit_error = CrawlError

    def __init__(
        self, *, deadline: float, max_bytes: int, pace: Callable[[bytes, float, Event], Iterator[bytes]] | None = None,
        dial: Callable[..., socket.socket] | None = None,
    ):
        self._deadline = deadline
        self._inspection_budget: int | None = max_bytes
        self._pace = pace
        self._pace_media = False
        self._dial = dial
        self._stop = Event()
        self._lock = Lock()
        self._workers: dict[Thread, list[socket.socket]] = {}
        self._listener: socket.socket | None = None
        self._thread: Thread | None = None
        self._received = 0
        self._denials = 0
        self._exhausted = False
        self._username = secrets.token_hex(16)
        self._password = secrets.token_hex(24)
        credentials = f"{self._username}:{self._password}".encode("ascii")
        self._authorization = b"Basic " + base64.b64encode(credentials)

    def __enter__(self) -> "HttpsProxy":
        try:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._listener = listener
            listener.bind((_LOOPBACK_HOST, 0))
            listener.listen(_CONNECTIONS)
            listener.settimeout(0.2)
            self._address = listener.getsockname()
            self._thread = Thread(target=self._accept, name="https-proxy", daemon=True)
            self._thread.start()
        except (OSError, RuntimeError):
            self.close()
            raise self._unavailable_error("The protected connection could not be started.") from None
        return self

    def __exit__(self, *_exception) -> None:
        self.close()

    @property
    def address(self) -> tuple[str, int]:
        return self._address

    @property
    def url(self) -> str:
        host, port = self.address
        return f"http://{self._username}:{self._password}@{host}:{port}"

    @property
    def authorization(self) -> str:
        return self._authorization.decode("ascii")

    def browser_settings(self) -> dict[str, str]:
        host, port = self.address
        return {
            "server": f"http://{host}:{port}",
            "username": self._username,
            "password": self._password,
            "bypass": "<-loopback>",
        }

    def begin_media_transfer(self) -> None:
        with self._lock:
            self._inspection_budget = None
            self._pace_media = True
        self.check_budget()

    @property
    def pacing_media(self) -> bool:
        return self._pace_media and self._pace is not None

    @property
    def denials(self) -> int:
        with self._lock:
            return self._denials

    def check_budget(self) -> None:
        with self._lock:
            if self._exhausted:
                raise self._limit_error("The protected connection exceeded its transfer limit.")
        remaining(self._deadline)

    def close(self) -> None:
        self._stop.set()
        if self._listener is not None:
            self._listener.close()
        if self._thread is not None and self._thread.ident is not None:
            self._thread.join()
        with self._lock:
            workers = list(self._workers.items())
            for _, connections in workers:
                for connection in connections:
                    _close(connection)
        # DNS and connect calls may be inside the OS. They cannot take ownership of
        # a socket after shutdown, even if the operating system returns late.
        stop_by = monotonic() + 1
        for thread, _ in workers:
            thread.join(timeout=max(0, stop_by - monotonic()))

    def _accept(self) -> None:
        listener = self._listener
        assert listener is not None
        while not self._stop.is_set() and monotonic() < self._deadline:
            try:
                client, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with self._lock:
                if self._stop.is_set() or len(self._workers) >= _CONNECTIONS:
                    client.close()
                    continue
                connections = [client]
                worker = Thread(target=self._tunnel, args=(connections,), daemon=True)
                self._workers[worker] = connections
                try:
                    worker.start()
                except RuntimeError:
                    del self._workers[worker]
                    client.close()

    def _tunnel(self, connections: list[socket.socket]) -> None:
        client = connections[0]
        try:
            start_by = min(self._deadline, monotonic() + _IDLE_SECONDS)
            request, tail = self._read_header(client, start_by)
            method, authority, headers = _parse_connect(request)
            if not compare_digest(headers.get(b"proxy-authorization", b""), self._authorization):
                _response(
                    client, b"407 Proxy Authentication Required",
                    headers=b'Proxy-Authenticate: Basic realm="Skyte Tools"\r\n',
                )
                return
            if method != b"CONNECT":
                raise DestinationBlocked("Only HTTPS tunnels are allowed.")
            if b"host" in headers and headers[b"host"].lower() != authority.lower():
                raise ValueError("Mismatched proxy authority")
            host = https_tunnel_host(authority.decode("ascii"))
            upstream = connect_public(host, 443, start_by, dial=self._dial, check_open=self._check_open)
            with self._lock:
                if self._stop.is_set():
                    upstream.close()
                    return
                connections.append(upstream)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        except DestinationBlocked:
            with self._lock:
                self._denials += 1
            _response(client, b"403 Forbidden")
        except ValueError:
            _response(client, b"400 Bad Request")
        except (OSError, CrawlError):
            _response(client, b"502 Bad Gateway")
        else:
            try:
                if tail:
                    self._forward(upstream, tail, downstream=False)
                self._relay(client, upstream)
            except (OSError, ValueError, CrawlError, self._limit_error):
                pass
        finally:
            for connection in connections:
                connection.close()
            with self._lock:
                self._workers.pop(current_thread(), None)

    def _check_open(self) -> None:
        if self._stop.is_set():
            raise OSError("The proxy is closed.")

    @staticmethod
    def _read_header(client: socket.socket, deadline: float) -> tuple[bytes, bytes]:
        data = bytearray()
        while len(data) < _HEADER_BYTES:
            client.settimeout(remaining(deadline))
            chunk = client.recv(min(1024, _HEADER_BYTES - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if b"\r\n\r\n" in data:
                header, _, tail = bytes(data).partition(b"\r\n\r\n")
                return header, tail
        raise ValueError("Invalid CONNECT header length")

    def _relay(self, client: socket.socket, upstream: socket.socket) -> None:
        peers = {client: upstream, upstream: client}
        while peers and not self._stop.is_set():
            readable, _, _ = select(list(peers), [], [], min(_IDLE_SECONDS, remaining(self._deadline)))
            if not readable:
                return
            for source in readable:
                target = peers[source]
                data = source.recv(_BUFFER_BYTES)
                if not data:
                    del peers[source]
                    target.shutdown(socket.SHUT_WR)
                    continue
                self._forward(target, data, downstream=source is upstream)

    def _forward(self, target: socket.socket, data: bytes, *, downstream: bool) -> None:
        with self._lock:
            if self._inspection_budget is not None:
                self._received += len(data)
                self._exhausted |= self._received > self._inspection_budget
        self.check_budget()
        chunks: Iterable[bytes] = (data,)
        if downstream and self._pace_media and self._pace is not None:
            chunks = self._pace(data, self._deadline, self._stop)
        for chunk in chunks:
            target.settimeout(min(_IDLE_SECONDS, remaining(self._deadline)))
            target.sendall(chunk)


def _parse_connect(request: bytes) -> tuple[bytes, bytes, dict[bytes, bytes]]:
    first, *lines = request.split(b"\r\n")
    method, authority, version = first.split(b" ")
    if not _TOKEN.fullmatch(method) or not authority or version not in (b"HTTP/1.0", b"HTTP/1.1"):
        raise ValueError("Invalid CONNECT request")
    headers = {}
    for line in lines:
        key, separator, value = line.partition(b":")
        key = key.lower()
        if (
            not separator or not _TOKEN.fullmatch(key) or not re.fullmatch(rb"[\x09\x20-\x7e]*", value)
            or key in headers or key in (b"content-length", b"transfer-encoding", b"forwarded", b"via")
            or key.startswith(b"x-forwarded-")
        ):
            raise ValueError("Invalid CONNECT header")
        headers[key] = value.strip()
    return method, authority, headers


def _response(client: socket.socket, status: bytes, *, headers: bytes = b"") -> None:
    try:
        client.sendall(b"HTTP/1.1 " + status + b"\r\n" + headers + b"Connection: close\r\nContent-Length: 0\r\n\r\n")
        # On Windows, shutting down both directions with unread data can reset the connection.
        client.shutdown(socket.SHUT_WR)
        deadline = monotonic() + _REJECTION_DRAIN_SECONDS
        unread_budget = _HEADER_BYTES
        while unread_budget:
            client.settimeout(remaining(deadline))
            chunk = client.recv(unread_budget)
            if not chunk:
                break
            unread_budget -= len(chunk)
    except (OSError, CrawlError):
        pass


def _close(connection: socket.socket) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    connection.close()
