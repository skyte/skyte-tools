"""Local TLS server reachable by the downloader through injected public addresses."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
from shutil import which
import socket
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import SkipTest
from unittest.mock import patch

from http_fixture import resolved_ipv4

PUBLIC_IP = "93.184.216.34"
HOSTS = {"video.fixture", "media.fixture"}
_SOCKET_TIMEOUT = 5
LOOPBACK_FIXTURE_HOST = "127.0.0.2" if os.name == "nt" else "127.0.0.1"


@contextmanager
def tls_fixture(handler):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.do_HEAD()

        def do_HEAD(self):
            response = handler(self.path, self.headers)
            status, headers, body = response or (404, {}, b"")
            headers = dict(headers)
            headers.setdefault("Content-Length", str(len(body)))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command == "GET":
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        def log_message(self, *_):
            pass

    class FixtureServer(ThreadingHTTPServer):
        def process_request_thread(self, request, client_address):
            # Keep speculative TLS connections from blocking the accept loop.
            request.settimeout(_SOCKET_TIMEOUT)
            try:
                tls = context.wrap_socket(request, server_side=True)
            except OSError:
                request.close()
                return
            super().process_request_thread(tls, client_address)

        def shutdown_request(self, request):
            # Give the peer time to read the response before closing TCP.
            request.settimeout(_SOCKET_TIMEOUT)
            try:
                request.unwrap().close()
            except OSError:
                request.close()

    context = _test_tls()
    with FixtureServer((LOOPBACK_FIXTURE_HOST, 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            thread.join()


def _test_tls():
    openssl = which("openssl")
    if not openssl:
        raise SkipTest("OpenSSL is required to generate the temporary TLS fixture certificate")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with TemporaryDirectory() as work:
        directory = Path(work)
        key, certificate = directory / "key.pem", directory / "cert.pem"
        subprocess.run(
            [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=video.fixture", "-addext", "subjectAltName=DNS:video.fixture,DNS:media.fixture",
             "-keyout", str(key), "-out", str(certificate)],
            capture_output=True, check=True, timeout=10,
        )
        context.load_cert_chain(certificate, key)
    return context


@contextmanager
def mapped_network(address):
    native_resolve = socket.getaddrinfo
    native_connect = socket.create_connection

    def resolve(host, port, *args, **kwargs):
        if host in HOSTS:
            return [resolved_ipv4(PUBLIC_IP, port)]
        return native_resolve(host, port, *args, **kwargs)

    def dial(destination, *args, **kwargs):
        if destination[0] == PUBLIC_IP:
            destination = address
        return native_connect(destination, *args, **kwargs)

    with patch("socket.getaddrinfo", side_effect=resolve), patch("socket.create_connection", side_effect=dial):
        yield
