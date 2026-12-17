from io import BytesIO
import json
from importlib.util import find_spec
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

if not (find_spec("yt_dlp") and find_spec("av") and find_spec("m3u8")):
    raise unittest.SkipTest("The video-downloader extra is required")

from skyte_tools.crawler import DestinationBlocked, MediaCandidate, Page
from skyte_tools.crawler.public_http import HttpStatusError
from skyte_tools.video_downloader import DownloadError
from skyte_tools.video_downloader.network.egress import EngineUnavailable, HttpsProxy
from skyte_tools.video_downloader.engine.discovery import inspect_sources
from skyte_tools.video_downloader.engine.save import save_source
from skyte_tools.video_downloader.engine.source import Source
from skyte_tools.video_downloader.media.transfer import Transfer
from yt_dlp.extractor.common import InfoExtractor

from http_fixture import FixtureSocket, resolved_ipv4, response_bytes
from tls_fixture import LOOPBACK_FIXTURE_HOST, mapped_network, tls_fixture
from ...media_fixture import make_track, make_video

PAGE = "https://video.fixture/watch"
MEDIA = "https://media.fixture"


class FixtureIE(InfoExtractor):
    _VALID_URL = r"https://video\.fixture/watch"

    def _real_extract(self, url):
        return self._download_json(url, "fixture")


class ExtractorTests(unittest.TestCase):
    def setUp(self):
        from skyte_tools.video_downloader.engine.extractors.yt_dlp import _ProtectedDL

        self.add_default_info_extractors = _ProtectedDL.add_default_info_extractors

        def extractors(engine):
            engine.add_info_extractor(FixtureIE())

        patcher = patch.object(_ProtectedDL, "add_default_info_extractors", extractors)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.stage = Path(self.directory.name) / "media"
        self.requests = []
        self.routes = {}
        self.video = make_video("mp4")
        self._page([self._direct("/clip.mp4")])
        self.routes["/clip.mp4"] = (200, {"Content-Type": "video/mp4"}, self.video)

    def test_combined_video_uses_real_native_downloader_through_proxy(self):
        with self._network(), patch.dict(os.environ, {"NO_PROXY": "*", "HTTPS_PROXY": "http://127.0.0.1:1"}):
            source = self._inspect()
            self._save(source)
        self.assertIn("/clip.mp4", self.requests)
        self.assertEqual(self.stage.read_bytes(), self.video)

    def test_native_https_downloader_preserves_extractor_chunk_size(self):
        chunk_size = 1024**2
        padding_size = 2 * chunk_size
        video = self.video + padding_size.to_bytes(4, "big") + b"free" + bytes(padding_size - 8)
        self._page([dict(self._direct("/clip.mp4"), downloader_options={"http_chunk_size": chunk_size})])
        ranges = []

        def serve_range(headers):
            requested = headers.get("Range", "")
            if not requested.startswith("bytes="):
                return 400, {}, b""
            start, end = map(int, requested.removeprefix("bytes=").split("-"))
            end = min(end + 1, len(video))
            ranges.append((start, end))
            return 206, {"Content-Range": f"bytes {start}-{end - 1}/{len(video)}"}, video[start:end]

        self.routes["/clip.mp4"] = serve_range
        with self._network():
            self._save(self._inspect())
        self.assertEqual(self.stage.read_bytes(), video)
        self.assertEqual(len(ranges), 3)
        self.assertEqual([start for start, _ in ranges], [0, ranges[0][1], ranges[1][1]])
        self.assertTrue(all(0 < end - start <= chunk_size for start, end in ranges))

    def test_generic_engine_extracts_one_html5_embed(self):
        from skyte_tools.video_downloader.engine.discovery import _extract_with_proxy
        from skyte_tools.video_downloader.engine.extractors.yt_dlp import _ProtectedDL
        from yt_dlp.extractor.generic import GenericIE
        from yt_dlp.extractor.genericembeds import HTML5MediaEmbedIE

        def add_generic(engine):
            engine.add_info_extractor(HTML5MediaEmbedIE())
            engine.add_info_extractor(GenericIE())

        self.routes["/watch"] = (200, {"Content-Type": "text/html"}, b'<video src="/clip.mp4"></video>')
        with (
            self._network(),
            patch.object(_ProtectedDL, "add_default_info_extractors", add_generic),
            HttpsProxy(deadline=self.deadline, max_bytes=1024**2) as proxy,
        ):
            rows = _extract_with_proxy(PAGE, PAGE, self.deadline, proxy)
            self.assertEqual(len(rows), 1)
            self._save(Source.from_command(rows[0]["recipe"]))
        self.assertEqual(self.stage.read_bytes(), self.video)

    def test_generic_engine_finds_kvs_vr_renditions_and_saves_the_selection(self):
        from skyte_tools.video_downloader.engine.extractors.yt_dlp import _ProtectedDL
        from yt_dlp import YoutubeDL
        from yt_dlp.networking import Response

        markup = b"""
            <title>Fixture clip</title>
            <script src="https://video.fixture/player/kt_player.js?vr=11.2.2"></script>
            <script>
                var flashvars = {
                    video_id: '123', license_code: 'fixture',
                    preview_url: '/poster.jpg',
                    video_url: 'https://media.fixture/get_file/1/clip-720p.mp4/?token=sample',
                    video_url_text: '720p',
                    video_alt_url: 'https://media.fixture/get_file/1/clip-1080p.mp4/?token=sample',
                    video_alt_url_text: '1080p'
                };
            </script>
        """
        media_url = MEDIA + "/get_file/1/clip-1080p.mp4/?token=sample"

        def serve(request):
            if request.url == PAGE:
                return Response(BytesIO(markup), PAGE, {"Content-Type": "text/html"})
            self.assertEqual(request.url, media_url)
            self.assertEqual(request.headers.get("Referer"), PAGE)
            return Response(BytesIO(self.video), media_url, {
                "Content-Type": "video/mp4", "Content-Length": str(len(self.video)),
            })

        self.deadline = monotonic() + 10
        with (
            patch("skyte_tools.video_downloader.engine.discovery.read_page", return_value=Page(PAGE, "", "", ())),
            patch.object(_ProtectedDL, "add_default_info_extractors", self.add_default_info_extractors),
            patch.object(YoutubeDL, "urlopen", side_effect=serve),
        ):
            rows = inspect_sources(PAGE, self.deadline)["media"]
            self.assertEqual([row["name"] for row in rows], ["Fixture clip (1080p)", "Fixture clip (720p)"])
            self._save(Source.from_command(rows[0]["recipe"]))
        self.assertEqual(self.stage.read_bytes(), self.video)

    def test_page_challenge_reports_blocked_access_without_launching_fallbacks(self):
        transport = FixtureSocket(response_bytes({"cf-mitigated": "challenge"}, status="403 Forbidden"))
        with (
            patch("socket.getaddrinfo", return_value=[resolved_ipv4("93.184.216.34", 443)]),
            patch("socket.create_connection", return_value=transport),
            patch("ssl.SSLContext") as tls,
            patch.object(HttpsProxy, "__enter__") as fallback,
        ):
            tls.return_value.wrap_socket.return_value = transport
            result = inspect_sources(PAGE, monotonic() + 10, browser=True)
        self.assertEqual(result, {
            "media": [],
            "discovered": False,
            "fallback_error": "The site requires Cloudflare browser verification (HTTP 403).",
            "browser_verification_required": True,
        })
        fallback.assert_not_called()

    def test_only_initial_page_challenge_produces_the_browser_outcome(self):
        discovery = "skyte_tools.video_downloader.engine.discovery"
        challenge = HttpStatusError(403, "Denied", mitigation="challenge")
        page = Page(PAGE, "", "", (MediaCandidate(MEDIA + "/clip.mp4"),))
        for target, error in (
            ("read_page", HttpStatusError(403, "Denied")),
            ("find_player_source", challenge),
            ("describe_media", challenge),
        ):
            with (
                self.subTest(target=target),
                patch(discovery + ".read_page", return_value=page) as read,
                patch(discovery + ".find_player_source", return_value=None) as player,
                patch(discovery + ".describe_media", return_value=[{"probe_error": DownloadError("Probe failed")}]) as probe,
                patch.object(HttpsProxy, "__enter__") as fallback,
            ):
                if target == "describe_media":
                    probe.return_value = [{"probe_error": error}]
                else:
                    {"read_page": read, "find_player_source": player}[target].side_effect = error
                with self.assertRaises(HttpStatusError) as raised:
                    inspect_sources(PAGE, monotonic() + 10)
                self.assertIs(raised.exception, error)
                fallback.assert_not_called()
        with patch(discovery + ".read_page", return_value=Page("http://fixture.test/", "", "", ())):
            self.assertNotIn("browser_verification_required", inspect_sources("http://fixture.test/", monotonic() + 10))

    def test_rendition_above_the_old_limit_remains_selectable(self):
        size = 12 * 1024**3
        self._page([dict(self._direct("/clip.mp4"), filesize=size)])
        with self._network():
            rows = inspect_sources(PAGE, self.deadline)["media"]
        self.assertEqual([row["size"] for row in rows], [size])

    def test_dash_fragments_download_and_mux_every_track(self):
        formats = self._split_tracks()
        self._page(formats)
        events = []
        with self._network():
            source = self._inspect()
            self._save(source, Transfer(report=events.append))
        import av

        with av.open(self.stage) as video:
            self.assertEqual(len(video.streams.video), 1)
            self.assertEqual(len(video.streams.audio), 1)
            self.assertGreater(len(list(video.decode(video=0))), 0)
        self.assertEqual(events[-1]["received"], sum(len(entry[2]) for name, entry in self.routes.items() if name.endswith(".m4s")))
        self.assertTrue(events[-1]["processing"])

    def test_expired_delivery_url_is_resolved_once_with_the_same_id(self):
        with self._network():
            source = self._inspect()
            self.routes["/clip.mp4"] = self._expire
            self.routes["/fresh.mp4"] = (200, {"Content-Type": "video/mp4"}, self.video)
            self._save(source)
        self.assertEqual(self.requests.count("/clip.mp4"), 1)
        self.assertEqual(self.requests.count("/fresh.mp4"), 1)
        self.assertEqual(self.stage.read_bytes(), self.video)

    def test_missing_dash_fragment_cannot_stage_a_file(self):
        self._page(self._split_tracks())
        del self.routes["/a-data.m4s"]
        with self._network(), self.assertRaisesRegex(DownloadError, "every selected track"):
            self._save(self._inspect())
        self.assertFalse(self.stage.exists())
        self.assertEqual(list(self.stage.parent.iterdir()), [])

    def test_unsupported_protocol_cannot_invoke_external_downloader(self):
        self._page([dict(self._direct("/clip.mp4"), protocol="m3u8")])
        with self._network(), patch("yt_dlp.downloader.external.FFmpegFD.real_download") as external:
            self.assertEqual(inspect_sources(PAGE, self.deadline)["media"], [])
        external.assert_not_called()
        self.assertNotIn("/clip.mp4", self.requests)

    def test_hls_uses_preflighted_native_playlist_and_rejects_encryption(self):
        playlist = b"#EXTM3U\n#EXTINF:0.12,\npart.ts\n#EXT-X-ENDLIST\n"
        self._page([dict(self._direct("/hls"), protocol="m3u8_native")])
        self.routes["/hls"] = (200, {}, playlist)
        self.routes["/part.ts"] = (200, {}, make_video("mpegts"))
        with self._network(), patch("yt_dlp.downloader.external.FFmpegFD.real_download") as external:
            source = self._inspect()
            self._save(source)
            self.stage.unlink()
            self.routes["/hls"] = (200, {}, playlist.replace(
                b"#EXTINF", b'#EXT-X-KEY:METHOD=AES-128,URI="key"\n#EXTINF',
            ))
            with self.assertRaisesRegex(DownloadError, "Encrypted"):
                self._save(source)
        external.assert_not_called()
        self.assertNotIn("/key", self.requests)
        self.assertFalse(self.stage.exists())

    def test_private_redirect_is_terminal(self):
        self.routes["/clip.mp4"] = (302, {"Location": "https://127.0.0.1/private"}, b"")
        with self._network(), self.assertRaises(DestinationBlocked):
            self._save(self._inspect())
        self.assertFalse(self.stage.exists())
        self.assertNotIn("/private", self.requests)
        self.assertEqual(self.requests.count("/clip.mp4"), 1)

    def test_reports_unavailable_proxy_when_fallback_is_required(self):
        with self._network(), patch.object(HttpsProxy, "__enter__", side_effect=EngineUnavailable("Unavailable")):
            result = inspect_sources(PAGE, self.deadline)
        self.assertIn("Unavailable", result["fallback_error"])

    def _inspect(self):
        result = inspect_sources(PAGE, self.deadline)
        self.assertEqual(len(result["media"]), 1, result)
        return Source.from_command(result["media"][0]["recipe"])

    def _save(self, source, transfer=None):
        save_source(source, self.stage, ".mp4", deadline=self.deadline, transfer=transfer or Transfer())

    def _expire(self, _headers):
        self._page([self._direct("/fresh.mp4")])
        return (410, {}, b"")

    def _page(self, formats):
        self.routes["/watch"] = (200, {"Content-Type": "application/json"}, json.dumps({
            "id": "stable-id", "title": "Fixture clip", "formats": formats,
        }).encode())

    @staticmethod
    def _direct(path):
        return {"format_id": "main", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a", "url": MEDIA + path}

    def _split_tracks(self):
        result = []
        for kind, token in (("video", "v"), ("audio", "a")):
            track = make_track(kind, fragmented=True)
            offset = track.index(b"moof") - 4
            fragments = [(f"/{token}-init.m4s", track[:offset]), (f"/{token}-data.m4s", track[offset:])]
            self.routes.update({path: (200, {}, data) for path, data in fragments})
            result.append({
                "format_id": token, "ext": "mp4" if token == "v" else "m4a",
                "vcodec": "avc1" if token == "v" else "none", "acodec": "mp4a" if token == "a" else "none",
                "protocol": "http_dash_segments", "url": MEDIA + fragments[0][0],
                "fragments": [{"url": MEDIA + path} for path, _ in fragments],
            })
        return result

    def _network(self):
        from contextlib import ExitStack

        def handler(path, headers):
            self.requests.append(path)
            route = self.routes.get(path)
            return route(headers) if callable(route) else route

        stack = ExitStack()
        self.addCleanup(stack.close)
        address = stack.enter_context(tls_fixture(handler))
        stack.enter_context(mapped_network(address))
        stack.enter_context(patch("skyte_tools.crawler.egress._LOOPBACK_HOST", LOOPBACK_FIXTURE_HOST))
        self.deadline = monotonic() + 35
        return stack
