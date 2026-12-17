"""Run one cancellable desktop job without importing Qt."""

import json
from math import isfinite
from pathlib import Path
import sys
from threading import Lock
from time import monotonic

from skyte_tools.crawler import CrawlError

from .. import DownloadError
from ..job_policy import INSPECT_SECONDS
from ..local_file import LocalImport
from .discovery import inspect_sources
from .local_import import import_video
from .save import save_source
from .source import Source, validate_url
from ..media.transfer import Transfer

_MAX_COMMAND_BYTES = 64 * 1024
_EVENT_LOCK = Lock()


def run_worker() -> int:
    started = monotonic()
    try:
        payload = sys.stdin.buffer.readline(_MAX_COMMAND_BYTES + 2).removesuffix(b"\n")
        if len(payload) > _MAX_COMMAND_BYTES:
            raise ValueError("Worker command too large")
        command = json.loads(payload)
        if not isinstance(command, dict):
            raise ValueError("Invalid worker command")
        browser = command.get("browser", False)
        if type(browser) is not bool:
            raise ValueError("Invalid browser capability")
        if command["action"] == "inspect":
            url = command["url"]
            validate_url(url)
            result = inspect_sources(url, started + INSPECT_SECONDS, browser=browser)
        elif command["action"] == "import":
            source = LocalImport.from_path(command["path"])
            import_video(source, command["extension"], _staging_path(command), Transfer(report=_report_progress))
            result = {"downloaded": True}
        elif command["action"] == "download":
            shared_pacing = command.get("shared_pacing", False)
            if type(shared_pacing) is not bool:
                raise ValueError("Invalid shared download pacing")
            transfer = Transfer(
                command.get("rate_limit", 0), _report_progress,
                reserve=_reserve_bandwidth if shared_pacing else None,
            )
            source = Source.from_command(command["source"])
            stage = _staging_path(command)
            # The desktop supervises inactivity while transport calls retain their I/O timeouts.
            deadline = float("inf")
            save_source(
                source, stage, command["extension"], transfer=transfer,
                deadline=deadline, browser=browser,
            )
            if source.strategy != "yt-dlp":
                from ..media.mux import validate_stage

                transfer.processing()
                validate_stage(stage, source.extension, deadline)
            result = {"downloaded": True}
        else:
            raise ValueError("Invalid worker command")
    except (CrawlError, DownloadError) as error:
        result = {"error": str(error)}
    except OSError:
        result = {"error": "The staged download could not be written."}
    except (KeyError, TypeError, ValueError):
        result = {"error": "The desktop job could not be started."}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8") + b"\n")
    return 0


def _staging_path(command: dict) -> Path:
    stage = Path(command["stage"])
    if not stage.is_absolute() or stage.name != "media":
        raise ValueError("Invalid job staging path")
    return stage


def _report_progress(progress: dict) -> None:
    _emit_event("progress " + json.dumps(progress))


def _reserve_bandwidth(size: int) -> tuple[int, float, float]:
    _emit_event(f"pace {size}")
    reply = sys.stdin.buffer.readline(64)
    try:
        count, timestamp, *pause = reply.split()
        paused_for, = pause or (b"0",)
        granted, ready_at, paused_seconds = int(count), float(timestamp), float(paused_for)
        if (
            reply.endswith(b"\n") and 0 < granted <= size and isfinite(ready_at)
            and isfinite(paused_seconds) and paused_seconds >= 0
        ):
            return granted, ready_at, paused_seconds
    except ValueError:
        pass
    raise OSError("Could not read the download bandwidth allowance.")


def _emit_event(event: str) -> None:
    with _EVENT_LOCK:
        sys.stderr.write(event + "\n")
        sys.stderr.flush()
