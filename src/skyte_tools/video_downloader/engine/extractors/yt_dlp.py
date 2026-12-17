"""Use the pinned yt-dlp extractor and native downloaders through the job proxy."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from itertools import islice
from math import isfinite
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPDefaultErrorHandler, HTTPErrorProcessor, OpenerDirector, ProxyHandler
from weakref import WeakSet

import m3u8
from yt_dlp import YoutubeDL
from yt_dlp.downloader import DashSegmentsFD, HlsFD, HttpFD, get_suitable_downloader
from yt_dlp.extractor.generic import GenericIE
from yt_dlp.globals import plugin_dirs
from yt_dlp.networking._urllib import HTTPHandler, HTTPCookieProcessor, RedirectHandler, UrllibRH
from yt_dlp.networking.exceptions import HTTPError, RequestError
from yt_dlp.utils import ExtractorError, YoutubeDLError

from skyte_tools.crawler.public_http import DestinationBlocked, HttpStatusError, remaining

from ... import DownloadError
from ...filename import safe_filename_stem
from ...media.hls import MAX_PLAYLIST_BYTES, MAX_SEGMENTS, validate_media_playlist
from ...media.mux import stage_tracks
from ...media.transfer import Transfer
from ...network.egress import HttpsProxy

INSPECT_NETWORK_BYTES = 32 * 1024 * 1024
_PROTOCOLS = {"https": HttpFD, "m3u8_native": HlsFD, "http_dash_segments": DashSegmentsFD}
_CODECS = {
    ".mp4": ({"avc1", "h264", "hev1", "hvc1", "hevc", "av01", "av1"}, {"mp4a", "aac"}),
    ".webm": ({"vp8", "vp9", "vp09", "av01", "av1"}, {"opus", "vorbis"}),
}
_LIVE_STATES = {"is_live", "is_upcoming", "post_live"}
_MIN_HTTP_CHUNK_SIZE = 1024**2
_MAX_HTTP_CHUNK_SIZE = 16 * 1024**2
_KVS_SCRIPT = re.compile(
    r"""<script\b[^>]*?\ssrc\s*=\s*(["'])(?:[^"'<>?\s]*/)?kt_player\.js\?vr=\d+(?:\.\d+)+\1""",
)


@dataclass(frozen=True)
class Rendition:
    identity: tuple[str, ...]
    extension: str
    title: str
    quality: str
    formats: tuple[dict, ...]
    size: int | None
    estimated: bool

    @property
    def hls(self) -> bool:
        return any(fmt["protocol"] == "m3u8_native" for fmt in self.formats)


class _Logger:
    # Keep upstream diagnostic strings, which can include private paths and signed URLs, out of the protocol.
    def debug(self, _message):
        pass

    warning = debug
    error = debug


def _require_https(url: str) -> None:
    try:
        parts = urlsplit(url)
        if (
            parts.scheme == "https" and parts.hostname and parts.username is None
            and parts.port in (None, 443) and len(url) <= 8192
            and not any(char.isspace() or not char.isprintable() or char == "\\" for char in url)
        ):
            return
    except (TypeError, ValueError):
        pass
    raise DestinationBlocked("The fallback requires public HTTPS destinations on port 443.")


class _RequiredProxy(ProxyHandler):
    def __init__(self, proxy: HttpsProxy):
        self._proxy = proxy
        super().__init__({"https": proxy.url})

    def proxy_open(self, request, _proxy, _scheme):
        _require_https(request.full_url)
        request.remove_header("Proxy-Authorization")
        request.remove_header("Ytdl-socks-proxy")
        # urllib's normal handler consults the process and system bypass lists.
        request.add_unredirected_header("Proxy-Authorization", self._proxy.authorization)
        host, port = self._proxy.address
        request.set_proxy(f"{host}:{port}", "http")


class _HttpsRedirect(RedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            _require_https(newurl)
        except DestinationBlocked:
            fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _ProtectedUrllibRH(UrllibRH):
    _SUPPORTED_URL_SCHEMES = ("https",)

    def __init__(self, proxy: HttpsProxy, *, pausable: bool = False, **kwargs):
        super().__init__(**kwargs)
        self._proxy = proxy
        self._pausable = pausable

    def _calculate_timeout(self, request):
        if self._pausable and self._proxy.pacing_media:
            # The relay bounds upstream I/O. The desktop can hold its loopback response until Resume.
            return None
        timeout = super()._calculate_timeout(request)
        # A TLS record can take over six seconds at 0.01 MB/s shared by four jobs.
        return max(timeout, 12) if self._proxy.pacing_media else timeout

    def _create_instance(self, proxies, cookiejar, legacy_ssl_support=None):
        opener = OpenerDirector()
        opener.addheaders = []
        for handler in (
            _RequiredProxy(self._proxy), HTTPHandler(context=self._make_sslcontext(legacy_ssl_support=False)),
            HTTPCookieProcessor(cookiejar), HTTPDefaultErrorHandler(), HTTPErrorProcessor(), _HttpsRedirect(),
        ):
            opener.add_handler(handler)
        return opener


class _KvsGenericIE(GenericIE):
    @classmethod
    def ie_key(cls):
        return GenericIE.ie_key()

    def _extract_embeds(self, url, webpage, *, urlh=None, info_dict=None):
        info_dict = info_dict or {}
        # yt-dlp 2026.12.06 recognizes KVS scripts with ?v= but misses ?vr=.
        if _KVS_SCRIPT.search(webpage):
            page_url = urlh.url if urlh else url
            try:
                video = self._extract_kvs(page_url, webpage, info_dict.get("id") or self._generic_id(page_url))
            except (AttributeError, ExtractorError, IndexError, KeyError, TypeError, ValueError):
                pass
            else:
                if video["formats"]:
                    return [video]
        return super()._extract_embeds(url, webpage, urlh=urlh, info_dict=info_dict)


class _ProtectedDL(YoutubeDL):
    def __init__(self, proxy: HttpsProxy, deadline: float, *, pausable: bool = False):
        self._proxy = proxy
        self._deadline = deadline
        self._pausable = pausable
        self._responses = WeakSet()
        self.transfer_url: str | None = None
        super().__init__({
            "logger": _Logger(), "quiet": True, "noprogress": True, "cachedir": False,
            "proxy": proxy.url, "nocheckcertificate": True, "socket_timeout": 4,
            "enable_file_urls": False, "js_runtimes": {}, "remote_components": (),
            "postprocessors": (), "external_downloader": "native", "hls_prefer_native": True,
            "noplaylist": True, "lazy_playlist": True, "no_color": True, "fixup": "never",
            "allow_unplayable_formats": False, "retries": 1, "fragment_retries": 2,
            "skip_unavailable_fragments": False, "concurrent_fragment_downloads": 1, "continuedl": True,
            "updatetime": False, "buffersize": 64 * 1024, "noresizebuffer": True,
        }, auto_init="no_verbose_header")
        if GenericIE.ie_key() in self._ies:
            self.add_info_extractor(_KvsGenericIE())

    def close(self):
        # Some extractors only read headers, and native fragment retries retain HTTP errors.
        try:
            for response in list(self._responses):
                response.close()
        finally:
            super().close()

    def build_request_director(self, handlers, preferences=None):
        return super().build_request_director([
            lambda **options: _ProtectedUrllibRH(self._proxy, pausable=self._pausable, **options),
        ])

    def limit_extraction(self) -> None:
        self._deadline = min(self._deadline, monotonic() + 30)

    def end_extraction(self, deadline: float) -> None:
        self._deadline = deadline

    def urlopen(self, req):
        self._proxy.check_budget()
        remaining(self._deadline)
        url = req if isinstance(req, str) else getattr(req, "url", getattr(req, "full_url", None))
        _require_https(url)
        denied_before = self._proxy.denials
        try:
            response = super().urlopen(req)
            self._responses.add(response)
            return response
        except HTTPError as error:
            if error.status in (401, 403, 407) or url == self.transfer_url and error.status in (404, 410):
                mitigation = error.response.headers.get("cf-mitigated")
                error.response.close()
                raise HttpStatusError(
                    error.status, f"The video server returned HTTP {error.status}.", mitigation=mitigation,
                ) from None
            self._responses.add(error.response)
            raise
        except RequestError:
            self._proxy.check_budget()
            if self._proxy.denials != denied_before:
                raise DestinationBlocked("The fallback requested a non-public destination.") from None
            raise


@contextmanager
def _engine(proxy: HttpsProxy, deadline: float, *, pausable: bool = False):
    plugin_dirs.value = []
    with _ProtectedDL(proxy, deadline, pausable=pausable) as engine:
        yield engine


def _one_video(engine: _ProtectedDL, url: str) -> dict | None:
    key = None
    for _ in range(5):
        info = engine.extract_info(url, download=False, ie_key=key, process=False)
        if isinstance(info, dict) and info.get("_type") in ("playlist", "multi_video"):
            entries = list(islice(info.get("entries") or (), 2))
            if len(entries) != 1 or not isinstance(entries[0], dict):
                return None
            info = {"extractor_key": info.get("extractor_key"), **entries[0]}
            if info.get("_type") in ("playlist", "multi_video"):
                return None
        if not isinstance(info, dict) or info.get("is_live") or info.get("live_status") in _LIVE_STATES:
            return None
        if info.get("_type") in ("url", "url_transparent"):
            url, key = info.get("url"), info.get("ie_key")
            if not isinstance(url, str):
                return None
            _require_https(url)
        else:
            return info if info.get("_type") in (None, "video") else None
    return None


def _codec(value: str | None) -> str:
    return value.lower().partition(".")[0] if isinstance(value, str) else ""


def _format(fmt: dict, info: dict) -> dict | None:
    if not isinstance(fmt, dict) or not isinstance(fmt.get("url"), str):
        return None
    try:
        _require_https(fmt["url"])
        protocol = fmt.get("protocol") or urlsplit(fmt["url"]).scheme
        if protocol == "http":
            protocol = "https"
        if protocol not in _PROTOCOLS or fmt.get("has_drm") or fmt.get("is_live") or fmt.get("hls_aes"):
            return None
        if any(fmt.get(field) or info.get(field) for field in ("section_start", "section_end", "request_data")):
            return None
        if protocol == "http_dash_segments":
            fragments = fmt.get("fragments")
            if not isinstance(fragments, list) or not 1 <= len(fragments) <= MAX_SEGMENTS:
                return None
            base = fmt.get("fragment_base_url") or fmt["url"]
            for fragment in fragments:
                if not isinstance(fragment, dict) or set(fragment) - {"url", "path", "duration", "fragment_count"}:
                    return None
                _require_https(fragment.get("url") or urljoin(base, fragment["path"]))
    except (DestinationBlocked, KeyError, TypeError, ValueError):
        return None
    format_id = fmt.get("format_id", "default")
    if not isinstance(format_id, str) or not 1 <= len(format_id) <= 150:
        return None
    fields = (
        "url", "vcodec", "acodec", "ext", "http_headers", "fragments", "fragment_base_url",
        "height", "width", "fps", "language", "abr", "filesize", "filesize_approx", "tbr", "format_index",
        "extra_param_to_segment_url",
    )
    normalized = {field: fmt[field] for field in fields if field in fmt}
    normalized.update(protocol=protocol, format_id=format_id)
    options = fmt.get("downloader_options")
    if protocol == "https" and isinstance(options, dict):
        # Native HttpFD uses this hint for servers that deliver bounded ranges faster.
        chunk_size = options.get("http_chunk_size")
        if type(chunk_size) is int and _MIN_HTTP_CHUNK_SIZE <= chunk_size <= _MAX_HTTP_CHUNK_SIZE:
            normalized["downloader_options"] = {"http_chunk_size": chunk_size}
    return normalized


def _track_kinds(fmt: dict) -> tuple[str, ...]:
    return tuple(kind for kind, field in (("video", "vcodec"), ("audio", "acodec")) if fmt.get(field) != "none")


def _compatible(fmt: dict, extension: str) -> bool:
    if fmt.get("ext") not in (extension[1:], "m4a" if extension == ".mp4" else "weba"):
        return False
    return all(
        codec in ({"none", ""} | allowed)
        for codec, allowed in zip((_codec(fmt.get("vcodec")), _codec(fmt.get("acodec"))), _CODECS[extension])
    )


def _identity(fmt: dict, extractor: str) -> str:
    fields = ("format_id", "protocol", "vcodec", "acodec", "height", "width", "fps", "language", "abr", "ext")
    values = tuple(fmt.get(field) for field in fields)
    if extractor in ("Generic", "HTML5MediaEmbed"):
        values += (fmt["url"],)
    return sha256(repr(values).encode("utf-8")).hexdigest()


def _number(value: object) -> float | int:
    return value if type(value) in (float, int) and 0 < value <= 10**12 and isfinite(value) else 0


def _renditions(info: dict) -> list[Rendition]:
    if info.get("has_drm"):
        return []
    extractor, video_id = info.get("extractor_key"), info.get("id")
    if not all(
        isinstance(value, str) and 1 <= len(value) <= 160 and value.isprintable()
        for value in (extractor, video_id)
    ):
        return []
    title = safe_filename_stem(info.get("title") if isinstance(info.get("title"), str) else None) or "Video"
    formats = [
        item for fmt in islice(info.get("formats") or [info], 250)
        if (item := _format(fmt, info)) is not None
    ]
    formats.sort(key=lambda fmt: (_number(fmt.get("height")), _number(fmt.get("tbr"))), reverse=True)
    duration = _number(info.get("duration"))
    result = {}
    ambiguous = set()
    for extension in _CODECS:
        compatible = [fmt for fmt in formats if _compatible(fmt, extension)]
        audio = next((fmt for fmt in compatible if _track_kinds(fmt) == ("audio",)), None)
        for video in compatible:
            if "video" not in _track_kinds(video):
                continue
            split = _track_kinds(video) == ("video",)
            if split and not audio:
                continue
            pair = (video, audio) if split else (video,)
            identity = (extractor, video_id, *(_identity(fmt, extractor) for fmt in pair))
            size_parts = [
                _number(fmt.get("filesize")) or _number(fmt.get("filesize_approx"))
                or duration * _number(fmt.get("tbr")) * 125
                for fmt in pair
            ]
            size = int(sum(size_parts)) if all(size_parts) else None
            estimated = size is not None and any(not _number(fmt.get("filesize")) for fmt in pair)
            height = int(_number(video.get("height")))
            previous = result.get(identity)
            if previous is not None and previous.formats != pair:
                ambiguous.add(identity)
            result[identity] = Rendition(
                identity, extension, title, f"{height}p" if height else "", pair, size, estimated,
            )
    return [item for key, item in result.items() if key not in ambiguous]


def inspect(url: str, *, proxy: HttpsProxy, deadline: float) -> list[Rendition]:
    try:
        with _engine(proxy, deadline) as engine:
            info = _one_video(engine, url)
            choices = _renditions(info) if info else []
            checked = {}
            for rendition in islice(choices, 25):
                for fmt in rendition.formats:
                    if fmt["protocol"] != "m3u8_native" or fmt["url"] in checked:
                        continue
                    try:
                        _native_hls(engine, fmt.copy())
                    except (DownloadError, RequestError):
                        checked[fmt["url"]] = False
                    else:
                        checked[fmt["url"]] = True
            proxy.check_budget()
            return [item for item in choices[:25] if all(checked.get(fmt["url"], True) for fmt in item.formats)]
    except (YoutubeDLError, RequestError):
        proxy.check_budget()
        return []


def _native_hls(engine: _ProtectedDL, fmt: dict) -> None:
    with engine.urlopen(fmt["url"]) as response:
        data = response.read(MAX_PLAYLIST_BYTES + 1)
        url = response.url
    if len(data) > MAX_PLAYLIST_BYTES:
        raise DownloadError("The HLS playlist exceeds the supported size.")
    try:
        text = data.decode("utf-8-sig")
        if not text.startswith("#EXTM3U"):
            raise ValueError("Invalid HLS header")
        validate_media_playlist(m3u8.loads(text, uri=url))
    except (ValueError, KeyError, TypeError, IndexError):
        raise DownloadError("The extracted HLS playlist is invalid.") from None
    if not HlsFD.can_download(text, fmt) or any(
        marker in text for marker in ("#ANVATO-SEGMENT-INFO", "#UPLYNK-SEGMENT", "#EXT-X-FAXS-CM")
    ):
        raise DownloadError("The extracted HLS playlist needs an unsupported downloader.")
    fmt.update(url=url, hls_media_playlist_data=text)


def save(
    url: str, identity: tuple[str, ...], stage: Path, extension: str, *,
    proxy: HttpsProxy, deadline: float, transfer: Transfer,
) -> None:
    try:
        with (
            _engine(proxy, deadline, pausable=transfer.shared_pacing) as engine,
            TemporaryDirectory(prefix="extract-", dir=stage.parent) as work,
        ):
            engine.limit_extraction()
            info = _one_video(engine, url)
            engine.end_extraction(deadline)
            choices = _renditions(info) if info else ()
            selected = next((item for item in choices if item.identity == identity and item.extension == extension), None)
            if selected is None:
                raise DownloadError("The selected video could not be matched. Find videos again before saving.")
            proxy.begin_media_transfer()
            _download(engine, selected, stage, Path(work), deadline, transfer)
            proxy.check_budget()
    except (YoutubeDLError, RequestError):
        proxy.check_budget()
        raise DownloadError("The extractor could not complete every selected track.") from None


def _download(engine, selected: Rendition, stage: Path, work: Path, deadline: float, transfer: Transfer) -> None:
    inputs = []
    direct = len(selected.formats) == 1 and selected.formats[0]["protocol"] == "https"
    transfer.start_file(selected.size)

    for index, fmt in enumerate(selected.formats):
        engine.transfer_url = fmt["url"]
        fmt = {**fmt, "id": selected.identity[1], "extractor_key": selected.identity[0]}
        protocol = fmt["protocol"]
        downloader = get_suitable_downloader(fmt, engine.params)
        if downloader is not _PROTOCOLS[protocol]:
            raise DownloadError("The extracted format needs an unsupported downloader.")
        if protocol == "m3u8_native":
            _native_hls(engine, fmt)
            engine.transfer_url = fmt["url"]
        track = work / f"track-{index}"
        previous = 0

        def progress(status):
            nonlocal previous
            remaining(deadline)
            current = int(status.get("downloaded_bytes") or status.get("total_bytes") or 0)
            transfer.advance(current - previous)
            previous = current

        native = downloader(engine, engine.params.copy())
        native.add_progress_hook(progress)
        success, _ = native.download(str(track), fmt)
        if not success or not track.is_file() or (size := track.stat().st_size) <= 0:
            raise DownloadError("The extractor could not complete every selected track.")
        transfer.advance(size - previous)
        kinds = _track_kinds(fmt)
        if len(kinds) == 2 and fmt.get("acodec") is None:
            kinds = ("video",)
        inputs.append((track, kinds))

    transfer.processing()
    stage_tracks(inputs, stage, selected.extension, deadline=deadline, direct=direct)
