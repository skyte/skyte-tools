import socket
import ssl
import unittest

from tls_fixture import tls_fixture


class TlsFixtureTests(unittest.TestCase):
    def test_idle_handshake_does_not_block_another_client(self):
        body = b"fixture response"
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        with (
            tls_fixture(lambda _path, _headers: (200, {}, body)) as address,
            socket.create_connection(address, timeout=3),
            context.wrap_socket(
                socket.create_connection(address, timeout=3), suppress_ragged_eofs=False,
            ) as client,
        ):
            client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            response = b"".join(iter(lambda: client.recv(4096), b""))
            headers, _, payload = response.partition(b"\r\n\r\n")
            self.assertIn(b"200 OK", headers)
            self.assertEqual(payload, body)
