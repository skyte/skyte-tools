"""Own the GUI-thread FIFO and running download slots."""

from collections import deque
from dataclasses import dataclass
from os.path import normcase
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QObject, QTimer, Signal

from ..engine.local_import import LocalImport
from ..job_policy import DOWNLOAD_IDLE_SECONDS
from .desktop_job import DesktopJob, JobResult, PauseState


@dataclass(frozen=True)
class DownloadRequest:
    row_id: int
    source: dict | LocalImport
    selected_path: Path
    destination: Path

    @property
    def reservation(self) -> str:
        return normcase(str(self.destination))


class DownloadQueue(QObject):
    changed = Signal()
    started = Signal(int)
    cancelling = Signal(int)
    pause_changed = Signal(int, object)
    progress = Signal(int, dict)
    completed = Signal(object, object)

    def __init__(self, limit: int, parent: QObject) -> None:
        super().__init__(parent)
        self._limit = limit
        self._speed_limit = 0
        self._next_transfer = 0.0
        self._closing = False
        self._pending: deque[DownloadRequest] = deque()
        self._active: dict[int, DesktopJob] = {}
        self._reservations: set[str] = set()
        self._dispatch_timer = QTimer(self)
        self._dispatch_timer.setSingleShot(True)
        self._dispatch_timer.timeout.connect(self._dispatch)

    @property
    def counts(self) -> tuple[int, int]:
        return len(self._active), len(self._pending)

    @property
    def paused_count(self) -> int:
        return sum(job.can_pause and job.pause_state == PauseState.PAUSED for job in self._active.values())

    def set_limit(self, limit: int) -> None:
        self._limit = limit
        self._schedule_dispatch()

    def set_speed_limit(self, bytes_per_second: int) -> None:
        self._speed_limit = bytes_per_second
        if not bytes_per_second:
            self._next_transfer = 0.0

    def _reserve_bandwidth(self, size: int) -> tuple[int, float]:
        if not self._speed_limit:
            return size, 0.0
        # Each worker holds at most one short reservation, even when it reads several streams.
        granted = min(size, self._speed_limit // 4)
        self._next_transfer = max(self._next_transfer, monotonic()) + granted / self._speed_limit
        return granted, self._next_transfer

    def enqueue(self, request: DownloadRequest) -> bool:
        if self._closing or request.reservation in self._reservations:
            return False
        self._reservations.add(request.reservation)
        self._pending.append(request)
        self.changed.emit()
        self._schedule_dispatch()
        return True

    def _schedule_dispatch(self) -> None:
        if not self._closing and not self._dispatch_timer.isActive():
            self._dispatch_timer.start(0)

    def _dispatch(self) -> None:
        while not self._closing and self._pending and len(self._active) < self._limit:
            request = self._pending.popleft()
            error = self._destination_error(request)
            if error:
                self._finish(request, JobResult(error))
                continue
            extension = request.destination.suffix.lower()
            if isinstance(request.source, LocalImport):
                command = {"action": "import", "path": str(request.source.path), "extension": extension}
                reserve = None
            else:
                command = {"action": "download", "source": request.source, "extension": extension}
                reserve = self._reserve_bandwidth
            job = DesktopJob(
                command, DOWNLOAD_IDLE_SECONDS, self, destination=request.destination, reserve=reserve,
            )
            self._active[request.row_id] = job
            job.pause_changed.connect(lambda state, row_id=request.row_id: self.pause_changed.emit(row_id, state))
            job.progress.connect(lambda progress, row_id=request.row_id: self.progress.emit(row_id, progress))
            job.completed.connect(lambda result, request=request: self._finish(request, result))
            self.started.emit(request.row_id)
            job.start()
        self.changed.emit()

    @staticmethod
    def _destination_error(request: DownloadRequest) -> str:
        try:
            if request.selected_path.parent.resolve(strict=True) != request.destination.parent:
                return "The selected destination folder changed."
            if request.destination.exists() or request.destination.is_symlink():
                return "A file already exists at that destination."
        except (OSError, RuntimeError):
            return "Could not access the selected destination."
        return ""

    def pause_state(self, row_id: int | None) -> PauseState | None:
        job = self._active.get(row_id)
        if not self._closing and job is not None and job.can_pause:
            return job.pause_state
        return None

    def toggle_pause(self, row_id: int | None) -> None:
        job = self._active.get(row_id)
        if not self._closing and job is not None:
            job.toggle_pause()

    def can_cancel(self, row_id: int | None) -> bool:
        if self._closing or row_id is None:
            return False
        job = self._active.get(row_id)
        if job is not None:
            return job.stopped_message is None
        return any(request.row_id == row_id for request in self._pending)

    def cancel(self, row_id: int | None) -> None:
        if self._closing:
            return
        job = self._active.get(row_id)
        if job is not None:
            if job.stopped_message is None:
                self._cancel_running(row_id, job)
            return
        for request in self._pending:
            if request.row_id == row_id:
                self._pending.remove(request)
                self._finish(request, JobResult("Cancelled."))
                break

    def _cancel_running(self, row_id: int, job: DesktopJob) -> None:
        self.cancelling.emit(row_id)
        job.stop("Cancelled.")
        self.changed.emit()

    def _finish(self, request: DownloadRequest, result: JobResult) -> None:
        self._active.pop(request.row_id, None)
        self._reservations.remove(request.reservation)
        self.completed.emit(request, result)
        if self._closing:
            self.changed.emit()
        self._schedule_dispatch()

    def close(self) -> None:
        self._closing = True
        self._dispatch_timer.stop()
        while self._pending:
            self._finish(self._pending.popleft(), JobResult("Cancelled."))
        for row_id, job in self._active.items():
            self._cancel_running(row_id, job)
