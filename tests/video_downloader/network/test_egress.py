import base64
from queue import Queue
import socket
from time import monotonic
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from skyte_tools.video_downloader import DownloadError
from skyte_tools.video_downloader.network.egress import HttpsProxy, proxy_environment

from http_fixture import resolved_ipv4
from tls_fixture import LOOPBACK_FIXTURE_HOST


class ProxyTests(unittest.TestCase):
    def setUp(self):
        # Isolate test connections from resets seen on the primary Windows loopback address.
        self.enterContext(patch("skyte_tools.crawler.egress._LOOPBACK_HOST", LOOPBACK_FIXTURE_HOST))
        self.upstreams = Queue()
        self.dialed = []
        resolve = patch("socket.getaddrinfo", return_value=[resolved_ipv4("93.184.216.34", 443)])
        self.resolve = resolve.start()
        self.addCleanup(resolve.stop)

    def test_partial_connect_and_bidirectional_relay_to_the_pinned_address(self):
        with self._proxy() as proxy, self._client(proxy) as client:
            request = self._request(proxy)
            client.sendall(request[:22])
            client.sendall(request[22:] + b"initial")
            self.assertTrue(self._reply(client).startswith(b"HTTP/1.1 200"))
            upstream = self.upstreams.get(timeout=2)
            self.assertEqual(self.dialed, [("93.184.216.34", 443)])
            self.resolve.assert_called_once_with("video.example", 443, type=socket.SOCK_STREAM)
            self.assertEqual(self._read(upstream, 7), b"initial")
            upstream.sendall(b"response")
            self.assertEqual(self._read(client, 8), b"response")

    def test_media_outgrows_the_inspection_budget_and_paces_only_downstream(self):
        calls = []
        deadline = monotonic() + 10
        def pace(data, deadline, stopped):
            calls.append((data, deadline, stopped))
            yield data[:1]
            yield data[1:]

        with HttpsProxy(deadline=deadline, max_bytes=6, pace=pace, dial=self._dial) as proxy:
            with self._client(proxy) as client:
                client.sendall(self._request(proxy))
                self.assertIn(b"200 Connection Established", self._reply(client))
                upstream = self.upstreams.get(timeout=2)
                upstream.sendall(b"before")
                self.assertEqual(self._read(client, 6), b"before")
                proxy.begin_media_transfer()
                client.sendall(b"request")
                self.assertEqual(self._read(upstream, 7), b"request")
                upstream.sendall(b"response")
                self.assertEqual(self._read(client, 8), b"response")
                self.assertEqual(calls, [(b"response", deadline, proxy._stop)])
                self.assertFalse(proxy._stop.is_set())
        self.assertTrue(proxy._stop.is_set())

    def test_bad_auth_and_malformed_connect_never_dial(self):
        with self._proxy() as proxy:
            valid = self._request(proxy)
            for request, status in (
                (valid.replace(b"Basic ", b"Bogus "), b"407"),
                (valid.replace(b"CONNECT video.example:443", b"GET http://video.example/"), b"403"),
                (valid.replace(b"\r\n\r\n", b"\r\nVia: other\r\n\r\n"), b"400"),
                (valid.replace(b"\r\n\r\n", b"\r\nHost: other:443\r\n\r\n"), b"400"),
                (self._request(proxy, "user@video.example:443"), b"403"),
                (self._request(proxy, "video.example:8443"), b"403"),
            ):
                with self.subTest(status=status), self._client(proxy) as client:
                    client.sendall(request)
                    self.assertTrue(self._reply(client).startswith(b"HTTP/1.1 " + status))
            self.resolve.assert_not_called()
            self.assertEqual(self.dialed, [])

    def test_oversized_connect_returns_bad_request_without_dialing(self):
        with self._proxy() as proxy, self._client(proxy) as client:
            request = self._request(proxy).replace(b"\r\n\r\n", b"\r\nX-Fill: " + b"x" * 8192 + b"\r\n\r\n")
            client.sendall(request)
            self.assertTrue(self._reply(client).startswith(b"HTTP/1.1 400"))
            self._assert_disconnected(client)
            self.resolve.assert_not_called()
            self.assertEqual(self.dialed, [])

    def test_authentication_rejection_delivers_challenge_before_closing(self):
        with self._proxy() as proxy, self._client(proxy) as client:
            request = b"CONNECT video.example:443 HTTP/1.1\r\n\r\n"
            client.sendall(request + b"x" * 8192)
            reply = self._reply(client)
            self.assertTrue(reply.startswith(b"HTTP/1.1 407 Proxy Authentication Required\r\n"))
            self.assertIn(b'Proxy-Authenticate: Basic realm="Skyte Tools"\r\n', reply)
            self._assert_disconnected(client)
            self.resolve.assert_not_called()
            self.assertEqual(self.dialed, [])

    def test_loopback_and_mixed_answers_are_denied(self):
        cases = [
            ("127.0.0.1:443", [resolved_ipv4("127.0.0.1", 443)]),
            ("[::1]:443", [(socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::1", 443, 0, 0))]),
            ("[64:ff9b::7f00:1]:443", [
                (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("64:ff9b::7f00:1", 443, 0, 0)),
            ]),
            ("video.example:443", [resolved_ipv4("93.184.216.34", 443), resolved_ipv4("10.0.0.1", 443)]),
        ]
        with self._proxy() as proxy:
            for authority, answer in cases:
                with self.subTest(authority=authority), self._client(proxy) as client:
                    self.resolve.return_value = answer
                    client.sendall(self._request(proxy, authority))
                    self.assertIn(b"403 Forbidden", self._reply(client))
            self.assertEqual(proxy.denials, len(cases))
            self.assertEqual(self.dialed, [])

    def test_each_tunnel_resolves_again_and_denies_rebinding(self):
        with self._proxy() as proxy, self._client(proxy) as initial:
            initial.sendall(self._request(proxy))
            self.assertIn(b"200 Connection Established", self._reply(initial))
            self.resolve.return_value = [resolved_ipv4("127.0.0.1", 443)]
            with self._client(proxy) as rebound:
                rebound.sendall(self._request(proxy))
                self.assertIn(b"403 Forbidden", self._reply(rebound))
            self.assertEqual(self.dialed, [("93.184.216.34", 443)])

    def test_byte_budget_stops_relay_and_shutdown_closes_concurrent_tunnels(self):
        with self._proxy(max_bytes=8) as proxy, self._client(proxy) as first, self._client(proxy) as second:
            for client in (first, second):
                client.sendall(self._request(proxy))
                self.assertIn(b"200 Connection Established", self._reply(client))
            upstream = self.upstreams.get(timeout=2)
            other = self.upstreams.get(timeout=2)
            upstream.sendall(b"too many bytes")
            self._assert_disconnected(first)
            with self.assertRaisesRegex(DownloadError, "transfer limit"):
                proxy.check_budget()
            proxy.close()
            self._assert_disconnected(second)
            self._assert_disconnected(other)

    def _assert_disconnected(self, connection):
        try:
            self.assertEqual(connection.recv(1), b"")
        except ConnectionResetError:
            # An aborted tunnel can terminate with a TCP reset on Windows.
            pass

    def test_removes_inherited_proxy_and_bypass_settings(self):
        self.assertEqual(proxy_environment({"HTTP_PROXY": "value", "no_proxy": "*", "PATH": "fixture"}), {
            "PATH": "fixture",
        })

    def _proxy(self, max_bytes=1024):
        return HttpsProxy(deadline=monotonic() + 10, max_bytes=max_bytes, dial=self._dial)

    def _dial(self, address, *, timeout):
        self.dialed.append(address)
        client, upstream = socket.socketpair()
        client.settimeout(timeout)
        upstream.settimeout(2)
        self.addCleanup(upstream.close)
        self.upstreams.put(upstream)
        return client

    @staticmethod
    def _client(proxy):
        client = socket.socket()
        client.settimeout(2)
        client.connect(proxy.address)
        return client

    @staticmethod
    def _request(proxy, authority="video.example:443"):
        parts = urlsplit(proxy.url)
        credentials = base64.b64encode(f"{parts.username}:{parts.password}".encode()).decode()
        return f"CONNECT {authority} HTTP/1.1\r\nProxy-Authorization: Basic {credentials}\r\n\r\n".encode()

    @staticmethod
    def _reply(client):
        response = bytearray()
        while b"\r\n\r\n" not in response:
            chunk = client.recv(4096)
            if not chunk:
                break
            response.extend(chunk)
        return bytes(response)

    @staticmethod
    def _read(sock, size):
        data = bytearray()
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                break
            data.extend(chunk)
        return bytes(data)
