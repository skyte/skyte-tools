import unittest
from unittest.mock import patch
import socket
import ssl

from skyte_tools.crawler import CrawlError, DestinationBlocked, MediaCandidate, read_page
from skyte_tools.crawler.public_http import HttpStatusError

from http_fixture import FixtureSocket, resolved_ipv4, response_bytes


class CrawlerTests(unittest.TestCase):
    def test_retains_exact_challenge_marker_on_http_errors(self):
        for headers, expected in (({"cf-mitigated": "challenge"}, True), ({}, False),
                                  ({"cf-mitigated": "Challenge"}, False)):
            with (
                self.subTest(headers=headers),
                patch("socket.getaddrinfo", return_value=[resolved_ipv4("93.184.216.34")]),
                patch("socket.create_connection", return_value=FixtureSocket(
                    response_bytes(headers, status="403 Forbidden"),
                )),
                self.assertRaises(HttpStatusError) as error,
            ):
                read_page("http://fixture.example/")
            self.assertEqual(error.exception.status, 403)
            self.assertIs(error.exception.browser_challenge, expected)

    def test_reads_page_and_uses_checked_ip_with_original_host(self):
        body = (
            b"<title>Fixture &amp; text</title><p>Visible content</p><script>hidden</script>"
            b'<meta property="og:video" content="/assets/a.mp4">'
            b'<video><source src="/assets/a.mp4" type="video/mp4">'
            b'<source src="https://media.example/b.webm"></video>'
        )
        transport = FixtureSocket(response_bytes({"Content-Type": "text/html"}, body))
        with (
            patch("socket.getaddrinfo", return_value=[resolved_ipv4("93.184.216.34")]) as resolve,
            patch("socket.create_connection", return_value=transport) as connect,
        ):
            page = read_page("http://fixture.example/page?token=sample#fragment")
        self.assertEqual(page.title, "Fixture & text")
        self.assertEqual(page.text, "Visible content")
        self.assertEqual(page.media, (
            MediaCandidate("http://fixture.example/assets/a.mp4", "video/mp4"),
            MediaCandidate("https://media.example/b.webm"),
        ))
        self.assertIn(b"GET /page?token=sample HTTP/1.1", transport.request)
        self.assertIn(b"Host: fixture.example", transport.request)
        self.assertEqual(resolve.call_count, 1)
        self.assertEqual(connect.call_args.args[0], ("93.184.216.34", 80))
        self.assertTrue(transport.closed)
        self.assertTrue(transport.response.closed)

    def test_reads_structured_video_metadata_without_running_page_scripts(self):
        body = b"""
        <script type="application/ld+json">
        {"@graph": [
          {"@type": "VideoObject", "embedUrl": "https://cdn.example/stream.m3u8?token=sample"},
          {"@type": "VideoObject", "contentUrl": "/movie.mp4", "embedUrl": "/player.html"},
          {"@type": "Article", "contentUrl": "/unrelated.mp4"}
        ]}
        </script>
        """
        transport = FixtureSocket(response_bytes({"Content-Type": "text/html"}, body))
        with (
            patch("socket.getaddrinfo", return_value=[resolved_ipv4("93.184.216.34")]),
            patch("socket.create_connection", return_value=transport),
        ):
            page = read_page("http://fixture.example/")
        self.assertEqual(page.media, (
            MediaCandidate("https://cdn.example/stream.m3u8?token=sample"),
            MediaCandidate("http://fixture.example/movie.mp4"),
        ))
        self.assertTrue(page.media[0].is_hls)

    def test_preserves_tls_hostname_when_pinning_destination(self):
        transport = FixtureSocket(response_bytes({"Content-Type": "video/mp4"}))
        with (
            patch("socket.getaddrinfo", return_value=[resolved_ipv4("93.184.216.34", 443)]),
            patch("socket.create_connection", return_value=transport) as connect,
            patch("ssl.create_default_context") as context,
        ):
            context.return_value.wrap_socket.return_value = transport
            page = read_page("https://fixture.example/video.mp4")
        self.assertEqual(page.media, (MediaCandidate("https://fixture.example/video.mp4", "video/mp4"),))
        self.assertEqual(connect.call_args.args[0], ("93.184.216.34", 443))
        context.return_value.wrap_socket.assert_called_once_with(transport, server_hostname="fixture.example")

    def test_cleans_up_and_surfaces_certificate_verification_failure(self):
        transport = FixtureSocket(b"")
        error = ssl.SSLCertVerificationError()
        error.verify_message = "certificate has expired"
        with (
            patch("socket.getaddrinfo", return_value=[resolved_ipv4("93.184.216.34", 443)]),
            patch("socket.create_connection", return_value=transport) as connect,
            patch("ssl.create_default_context") as context,
        ):
            context.return_value.wrap_socket.side_effect = error
            with self.assertRaisesRegex(CrawlError, "certificate has expired"):
                read_page("https://fixture.example/")
        self.assertTrue(transport.closed)
        connect.assert_called_once()

    def test_rejects_mixed_public_and_private_dns_answers(self):
        records = [resolved_ipv4("93.184.216.34"), resolved_ipv4("127.0.0.1")]
        with (
            patch("socket.getaddrinfo", return_value=records),
            patch("socket.create_connection") as connect,
        ):
            with self.assertRaises(DestinationBlocked):
                read_page("http://fixture.example/")
        connect.assert_not_called()

    def test_revalidates_redirect_before_connecting(self):
        transport = FixtureSocket(response_bytes({"Location": "http://private.example/"}, status="302 Found"))
        with (
            patch("socket.getaddrinfo", side_effect=[
                [resolved_ipv4("93.184.216.34")], [resolved_ipv4("169.254.169.254")],
            ]),
            patch("socket.create_connection", return_value=transport) as connect,
        ):
            with self.assertRaises(DestinationBlocked):
                read_page("http://fixture.example/")
        self.assertEqual(connect.call_count, 1)
        self.assertTrue(transport.closed)

    def test_blocks_local_and_ipv4_mapped_ipv6_destinations(self):
        for address in ("::1", "::ffff:127.0.0.1", "fe80::1"):
            record = (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 80, 0, 0))
            with (
                self.subTest(address=address),
                patch("socket.getaddrinfo", return_value=[record]),
                patch("socket.create_connection") as connect,
            ):
                with self.assertRaises(DestinationBlocked):
                    read_page("http://fixture.example/")
                connect.assert_not_called()

    def test_rejects_oversized_and_truncated_bodies(self):
        for size in (2**22, 12):
            with self.subTest(size=size):
                transport = FixtureSocket(response_bytes(
                    {"Content-Type": "text/html", "Content-Length": str(size)}, b"abc",
                ))
                with (
                    patch("socket.getaddrinfo", return_value=[resolved_ipv4("93.184.216.34")]),
                    patch("socket.create_connection", return_value=transport),
                ):
                    with self.assertRaises(CrawlError):
                        read_page("http://fixture.example/")
                self.assertTrue(transport.closed)
