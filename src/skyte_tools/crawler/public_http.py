"""Bounded public HTTP transport shared by page reading and media downloads."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPResponse
from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address
import re
import socket
import ssl
from time import monotonic
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from .. import __version__

MAX_URL_LENGTH = 8192
_MAX_REDIRECTS = 5
_REDIRECTS = {301, 302, 303, 307, 308}
_IO_TIMEOUT = 8.0
_CHUNK_SIZE = 64 * 1024
_TRANSLATION_NETWORKS = (IPv6Network("64:ff9b::/96"), IPv6Network("64:ff9b:1::/48"))


class CrawlError(Exception):
    """A public page or media resource could not be read."""


class DestinationBlocked(CrawlError):
    """The URL or its resolved destination falls outside the public HTTP policy."""


class TransferInterrupted(CrawlError):
    """The HTTP exchange ended before the complete response was received."""


class RangeUnavailable(CrawlError):
    """The server returned a full response in place of a requested byte range."""


class HttpStatusError(CrawlError):
    """A public server rejected the resource request."""

    def __init__(self, status: int, message: str, *, mitigation: str | None = None):
        self.browser_challenge = mitigation == "challenge"
        if self.browser_challenge:
            message = f"The site requires Cloudflare browser verification (HTTP {status})."
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class ByteRange:
    start: int
    end: int
    etag: str | None = None


@dataclass(frozen=True)
class _Target:
    url: str
    host: str
    authority: str
    resource: str
    port: int
    tls: bool


def _parse_target(url: str) -> _Target:
    if len(url) > MAX_URL_LENGTH or re.search(r"[\s\x00-\x1f\x7f\\]", url):
        raise DestinationBlocked("Enter a valid public HTTP or HTTPS URL.")
    try:
        parts = urlsplit(url)
        default_port = {"http": 80, "https": 443}.get(parts.scheme)
        if (
            default_port is None
            or not parts.hostname
            or parts.username is not None
            or parts.port not in (None, default_port)
            or "%" in parts.hostname
        ):
            raise DestinationBlocked("Use a public HTTP or HTTPS URL on its default port.")
        host = parts.hostname.encode("idna").decode("ascii").removesuffix(".")
    except (ValueError, UnicodeError):
        raise DestinationBlocked("Enter a valid public HTTP or HTTPS URL.") from None

    host, authority = _normalize_host(host)
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    resource = urlunsplit(("", "", path, query, ""))
    canonical_url = urlunsplit((parts.scheme, authority, path, query, ""))
    return _Target(canonical_url, host, authority, resource, default_port, parts.scheme == "https")


def _normalize_host(host: str) -> tuple[str, str]:
    if ":" in host:
        try:
            host = str(IPv6Address(host))
        except ValueError:
            raise DestinationBlocked("Enter a valid public hostname.") from None
        authority = f"[{host}]"
    else:
        if not re.fullmatch(r"[a-zA-Z0-9._-]+", host):
            raise DestinationBlocked("Enter a valid public hostname.")
        authority = host
    return host, authority


def https_tunnel_host(authority: str) -> str:
    """Validate an explicit HTTPS CONNECT authority using the crawler's URL policy."""
    if not re.fullmatch(r"(?:[a-zA-Z0-9._-]+|\[[a-fA-F0-9:.]+\]):443", authority):
        raise DestinationBlocked("The proxy requires a public HTTPS destination on port 443.")
    return _parse_target("https://" + authority).host


def _is_public(address: IPv4Address | IPv6Address) -> bool:
    if isinstance(address, IPv6Address) and (
        address.ipv4_mapped is not None or address.is_site_local
        or address.sixtofour is not None or address.teredo is not None
        or any(address in network for network in _TRANSLATION_NETWORKS)
    ):
        return False
    return address.is_global and not address.is_multicast and not address.is_reserved


def connect_public(
    host: str, port: int, deadline: float, *,
    dial: Callable[..., socket.socket] | None = None, check_open: Callable[[], None] | None = None,
) -> socket.socket:
    """Resolve once and dial only the checked numeric addresses."""
    remaining(deadline)
    records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = tuple(dict.fromkeys(record[4][0] for record in records))
    if not addresses or any(not _is_public(ip_address(address)) for address in addresses):
        raise DestinationBlocked("The destination resolves to a non-public address.")
    dial = dial or socket.create_connection
    last_error: OSError | None = None
    for address in addresses:
        if check_open is not None:
            check_open()
        timeout = min(_IO_TIMEOUT, remaining(deadline))
        try:
            return dial((address, port), timeout=timeout)
        except OSError as error:
            last_error = error
    raise OSError("Could not connect to a public address.") from last_error


def remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise CrawlError("The request exceeded its time limit.")
    return seconds


class _PinnedConnection(HTTPConnection):
    def __init__(
        self, target: _Target, deadline: float,
        ca_file: str | None, *, verify_tls: bool = True,
    ):
        super().__init__(target.host, target.port, timeout=_IO_TIMEOUT)
        self._target = target
        self._deadline = deadline
        self._ca_file = ca_file
        self._verify_tls = verify_tls

    def connect(self) -> None:
        sock = connect_public(self.host, self.port, self._deadline)
        try:
            if self._target.tls:
                if self._verify_tls:
                    context = ssl.create_default_context(cafile=self._ca_file)
                else:
                    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                sock = context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise
        self.sock = sock


@contextmanager
def open_public_url(
    url: str, *, deadline: float, ca_file: str | None = None, byte_range: ByteRange | None = None,
    head: bool = False, verify_tls: bool = True, referer: str | None = None,
) -> Iterator[tuple[str, HTTPResponse]]:
    initial = _parse_target(url) if ca_file is not None or byte_range is not None or referer is not None else None
    initial_host = initial.host if initial is not None else None
    if referer is not None:
        referrer = _parse_target(referer)
        if not referrer.tls or referrer.resource != "/":
            raise DestinationBlocked("The video referrer must be an HTTPS origin.")
        referer = referrer.url
    for hop in range(_MAX_REDIRECTS + 1):
        remaining(deadline)
        target = _parse_target(url)
        connection: _PinnedConnection | None = None
        response: HTTPResponse | None = None
        try:
            try:
                scoped_ca_file = ca_file if target.host == initial_host else None
                connection = _PinnedConnection(
                    target, deadline, scoped_ca_file, verify_tls=verify_tls,
                )
                headers = {
                    "Host": target.authority,
                    "Accept-Encoding": "identity",
                    "User-Agent": f"Skyte-Tools/{__version__}",
                }
                if referer is not None and target.tls and target.host == initial_host:
                    headers["Referer"] = referer
                if byte_range is not None:
                    headers["Range"] = f"bytes={byte_range.start}-{byte_range.end}"
                    if byte_range.etag is not None and target.host == initial_host:
                        headers["If-Match"] = byte_range.etag
                connection.request("HEAD" if head else "GET", target.resource, headers=headers)
                response = connection.getresponse()
            except ssl.SSLCertVerificationError as error:
                raise CrawlError(f"TLS certificate verification failed for {target.host}: {error.verify_message}.") from None
            except (OSError, HTTPException):
                raise TransferInterrupted("The server could not be reached or its response was invalid.") from None
            remaining(deadline)
            if response.status in _REDIRECTS:
                location = response.headers.get("Location")
                if not location or hop == _MAX_REDIRECTS:
                    raise CrawlError("The server returned an invalid redirect or too many redirects.")
                try:
                    url = urljoin(target.url, location)
                    scheme = urlsplit(url).scheme
                except ValueError:
                    raise DestinationBlocked("The server returned an invalid redirect URL.") from None
                if target.tls and scheme != "https":
                    raise DestinationBlocked("The server redirected from HTTPS to an insecure URL.")
                continue
            if byte_range is not None and response.status != 206:
                message = f"The server did not honor the requested byte range (HTTP {response.status})."
                if response.status == 200:
                    raise RangeUnavailable(message)
                raise HttpStatusError(response.status, message, mitigation=response.headers.get("cf-mitigated"))
            if byte_range is None and response.status != 200:
                raise HttpStatusError(
                    response.status, f"The server returned HTTP {response.status}.",
                    mitigation=response.headers.get("cf-mitigated"),
                )
            yield target.url, response
            return
        finally:
            if response is not None:
                response.close()
            if connection is not None:
                connection.close()


def content_length(response: HTTPResponse) -> int | None:
    lengths = response.headers.get_all("Content-Length", [])
    if not lengths:
        return None
    if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,18}", lengths[0]):
        raise CrawlError("The server returned an invalid content length.")
    return int(lengths[0])


def read_chunks(
    response: HTTPResponse, *, max_bytes: int | None, deadline: float, chunk_size: int = _CHUNK_SIZE,
) -> Iterator[bytes]:
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise CrawlError("The server returned an unsupported content encoding.")
    expected_size = content_length(response)
    transfers = response.headers.get_all("Transfer-Encoding", [])
    if transfers and (expected_size is not None or [value.lower() for value in transfers] != ["chunked"]):
        raise CrawlError("The server returned unsupported response framing.")
    if max_bytes is not None and expected_size is not None and expected_size > max_bytes:
        raise CrawlError("The response exceeds the size limit.")
    size = 0
    while True:
        remaining(deadline)
        try:
            amount = chunk_size if max_bytes is None else min(chunk_size, max_bytes - size + 1)
            chunk = response.read1(amount)
        except (OSError, HTTPException):
            raise TransferInterrupted("The connection was interrupted while reading the response.") from None
        remaining(deadline)
        if not chunk:
            break
        size += len(chunk)
        if max_bytes is not None and size > max_bytes:
            raise CrawlError("The response exceeds the size limit.")
        yield chunk
    if expected_size is not None and size != expected_size:
        raise TransferInterrupted("The server closed the connection before sending the full response.")
