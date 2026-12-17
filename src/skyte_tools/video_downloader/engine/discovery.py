"""Resolve supported video sources and refresh a selected rendition."""

from dataclasses import replace
from time import monotonic

from skyte_tools.crawler import CrawlError, DestinationBlocked, MediaCandidate, Page, read_page
from skyte_tools.crawler.public_http import HttpStatusError

from .. import DownloadError
from ..job_policy import WINDOWS_BROWSER
from ..media.formats import suggested_extension
from ..network.egress import EngineUnavailable, HttpsProxy
from .extractors import load_browser, load_yt_dlp
from .extractors.player import find_player_source
from .metadata import describe_media
from .source import STATIC_INSPECT_SECONDS, Source, revalidate_original_page, validate_url

_EXTRACTOR_SECONDS = 30
_BROWSER_SECONDS = 20
_INSPECTION_BYTES = 64 * 1024 * 1024
_MAX_SOURCES = 25


def inspect_sources(url: str, deadline: float, *, browser: bool = False) -> dict:
    work_deadline = min(deadline, monotonic() + STATIC_INSPECT_SECONDS)
    fallback_url = url
    discovered = False
    failure = None
    title = ""
    try:
        try:
            page, candidates, player_error = _read_candidates(url, work_deadline)
        except HttpStatusError as error:
            if error.status == 403 and error.browser_challenge:
                return {**_result([], False, error), "browser_verification_required": True}
            raise
        fallback_url = page.url
        title = page.title
        discovered = bool(candidates)
        supported = _supported_candidates(url, candidates)
        media = describe_media([candidate for _, candidate in supported], page.title, deadline=work_deadline)
        errors = []
        for (source, _), row in zip(supported, media, strict=True):
            errors.append(row.pop("probe_error"))
            row["recipe"] = source.to_command()
        if any(error is None for error in errors):
            return _result(
                [row for row, error in zip(media, errors) if not _terminal(error)], discovered, player_error,
            )
        for error in [player_error, *errors]:
            if _terminal(error):
                raise error
        failure = next((error for error in errors if isinstance(error, CrawlError)), player_error)
    except CrawlError as error:
        if _terminal(error):
            raise
        failure = error

    if fallback_url.startswith("https://"):
        try:
            with HttpsProxy(deadline=deadline, max_bytes=_INSPECTION_BYTES) as proxy:
                try:
                    media = _extract_with_proxy(url, fallback_url, min(deadline, monotonic() + _EXTRACTOR_SECONDS), proxy)
                except (CrawlError, DownloadError) as error:
                    if _terminal(error):
                        raise
                    failure = error
                else:
                    if media:
                        return _result(media, True)

                if browser and WINDOWS_BROWSER:
                    browser_deadline = min(deadline, monotonic() + _BROWSER_SECONDS)
                    media, browser_discovered = _browser_media(url, fallback_url, title, browser_deadline, proxy)
                    discovered |= browser_discovered
                    if media:
                        return _result(media, True)
        except EngineUnavailable as error:
            failure = error
    return _result([], discovered, failure)


def _result(media: list[dict], discovered: bool, failure: Exception | None = None) -> dict:
    return {"media": media, "discovered": discovered, "fallback_error": str(failure) if failure else None}


def _terminal(error: Exception | None) -> bool:
    return isinstance(error, DestinationBlocked) or isinstance(error, HttpStatusError) and error.status in (401, 403, 407)


def _extract_with_proxy(page_url: str, verified_url: str, deadline: float, proxy: HttpsProxy) -> list[dict]:
    choices = load_yt_dlp().inspect(verified_url, proxy=proxy, deadline=deadline)
    media = []
    for choice in choices[:_MAX_SOURCES]:
        source = Source(page_url, verified_url, "yt-dlp", choice.extension[1:], choice.identity)
        name = f"{choice.title} ({choice.quality})" if choice.quality else choice.title
        media.append({
            "url": verified_url, "extension": choice.extension, "hls": choice.hls,
            "name": name, "filename": choice.title + choice.extension,
            "size": choice.size, "estimated_size": choice.estimated, "recipe": source.to_command(),
        })
    return media


def _browser_media(
    page_url: str, verified_url: str, title: str, deadline: float, proxy: HttpsProxy,
) -> tuple[list[dict], bool]:
    observed = load_browser().inspect(verified_url, proxy=proxy, deadline=deadline - 4)
    if not observed.candidates:
        return [], observed.discovered
    supported = _supported_candidates(page_url, [("browser", candidate) for candidate in observed.candidates])
    referers = {url: origin for url, origin in observed.referers.items() if len(origin) <= 1024}
    media = describe_media(
        [candidate for _, candidate in supported], title, deadline=deadline, referers=referers,
    )
    rows = []
    blocked = None
    for (source, _), row in zip(supported, media, strict=True):
        error = row.pop("probe_error")
        if isinstance(error, DestinationBlocked):
            blocked = error
        if error is not None:
            continue
        row["recipe"] = replace(source, referer=referers.get(source.url)).to_command()
        rows.append(row)
    if not rows and blocked is not None:
        raise blocked
    return rows, observed.discovered


def refresh_source(source: Source, deadline: float, *, browser: bool = False) -> Source | None:
    if source.strategy == "browser":
        if not browser or not WINDOWS_BROWSER:
            return None
        url = revalidate_original_page(source.page_url, source.page_url, deadline)
        browser_deadline = min(deadline, monotonic() + _BROWSER_SECONDS)
        with HttpsProxy(deadline=browser_deadline, max_bytes=_INSPECTION_BYTES) as proxy:
            rows, _ = _browser_media(source.page_url, url, "", browser_deadline, proxy)
        candidates = (Source.from_command(row["recipe"]) for row in rows)
        return next((candidate for candidate in candidates if source.matches(candidate)), None)
    _, candidates, player_error = _read_candidates(source.page_url, deadline)
    if source.strategy == "player" and _terminal(player_error):
        raise player_error
    refreshed = [candidate for candidate, _ in _supported_candidates(source.page_url, candidates)]
    refreshed.sort(key=lambda candidate: candidate.strategy != source.strategy)
    return next((candidate for candidate in refreshed if source.matches(candidate)), None)


def _read_candidates(url: str, deadline: float) -> tuple[Page, list[tuple[str, MediaCandidate]], CrawlError | None]:
    page = read_page(url, verify_tls=False, deadline=deadline)
    candidates = [("static", candidate) for candidate in page.media]
    try:
        preferred = find_player_source(page, deadline=deadline)
    except CrawlError as error:
        return page, candidates, error
    if preferred is not None:
        title = next((candidate.title for candidate in page.media if candidate.title), None)
        candidates = [(strategy, candidate) for strategy, candidate in candidates if candidate.url != preferred.url]
        candidates.insert(0, ("player", replace(preferred, title=title)))
    return page, candidates, None


def _supported_candidates(
    url: str, candidates: list[tuple[str, MediaCandidate]],
) -> list[tuple[Source, MediaCandidate]]:
    supported = []
    for strategy, candidate in candidates:
        try:
            validate_url(candidate.url)
        except (DestinationBlocked, UnicodeError):
            continue
        extension = suggested_extension(candidate)
        if extension:
            rendition = "hls" if candidate.is_hls else extension[1:]
            supported.append((Source(url, candidate.url, strategy, rendition), candidate))
    return supported[:_MAX_SOURCES]
