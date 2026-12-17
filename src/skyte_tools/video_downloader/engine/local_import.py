"""Copy a user-selected finished video into a job's staging directory."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat

from .. import DownloadError
from ..job_policy import TRANSFER_CHUNK_BYTES
from ..media.transfer import Transfer


_MAX_PATH_BYTES = 8192
_EXTENSIONS = (".mp4", ".webm")
_INVALID_PATH = "Choose a finished MP4 or WebM file using its absolute local path."
_NOT_REGULAR = "Choose a regular video file. Links and reparse points cannot be imported."
_CHANGED = "The selected file changed during import. Choose the finished file again."


@dataclass(frozen=True)
class LocalImport:
    path: Path

    @classmethod
    def from_path(cls, value: str) -> "LocalImport":
        if type(value) is not str or re.search(r"[\x00-\x1f\x7f]", value):
            raise DownloadError(_INVALID_PATH)
        try:
            if len(value.encode("utf-8")) > _MAX_PATH_BYTES:
                raise DownloadError(_INVALID_PATH)
        except UnicodeError:
            raise DownloadError(_INVALID_PATH) from None
        path = Path(value)
        if not path.is_absolute() or ".." in path.parts or path.suffix.lower() not in _EXTENSIONS:
            raise DownloadError(_INVALID_PATH)
        if os.name == "nt":
            is_reserved = getattr(os.path, "isreserved", lambda part: Path(part).is_reserved())
            if (
                not re.fullmatch(r"[a-zA-Z]:", path.drive)
                or any(
                    re.search(r'[<>:"|?*]', part) or part.endswith((" ", ".")) or is_reserved(part)
                    for part in path.parts[1:]
                )
                or not _is_local_drive(path.anchor)
            ):
                raise DownloadError(_INVALID_PATH)
        return cls(path)

    @property
    def extension(self) -> str:
        return self.path.suffix.lower()

    def metadata(self) -> os.stat_result:
        try:
            for entry in (*reversed(self.path.parents), self.path):
                info = entry.lstat()
                if stat.S_ISLNK(info.st_mode) or _is_reparse_point(info):
                    raise DownloadError(_NOT_REGULAR)
        except OSError:
            raise DownloadError("Could not access the selected video file.") from None
        if not stat.S_ISREG(info.st_mode):
            raise DownloadError(_NOT_REGULAR)
        if not info.st_size:
            raise DownloadError("The selected video file is empty.")
        return info


def import_video(source: LocalImport, extension: str, stage: Path, transfer: Transfer) -> None:
    if source.extension != extension:
        raise DownloadError("The destination extension must match the selected video file.")
    expected = source.metadata()
    try:
        fd = _open_source(source.path)
    except OSError:
        raise DownloadError("Could not open the selected video file for reading.") from None
    with os.fdopen(fd, "rb", buffering=0) as reader:
        opened = os.fstat(reader.fileno())
        if not stat.S_ISREG(opened.st_mode) or _is_reparse_point(opened):
            raise DownloadError(_NOT_REGULAR)
        if not _same_file_contents(expected, opened):
            raise DownloadError(_CHANGED)
        transfer.start_file(opened.st_size)
        with stage.open("xb") as writer:
            remaining = opened.st_size
            while remaining:
                try:
                    chunk = reader.read(min(remaining, TRANSFER_CHUNK_BYTES))
                except OSError:
                    raise DownloadError("Could not read the selected video file.") from None
                if not chunk:
                    raise DownloadError(_CHANGED)
                writer.write(chunk)
                remaining -= len(chunk)
                transfer.advance(len(chunk))
        if not _same_file_state(opened, os.fstat(reader.fileno())):
            raise DownloadError(_CHANGED)
        try:
            current = source.metadata()
        except DownloadError:
            raise DownloadError(_CHANGED) from None
        if not _same_file_state(expected, current):
            raise DownloadError(_CHANGED)

    from ..media.mux import validate_stage

    transfer.processing()
    validate_stage(stage, extension, float("inf"))


def _is_reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _same_file_state(first: os.stat_result, second: os.stat_result) -> bool:
    # Windows path and handle stats may report creation and change time differently.
    return _same_file_contents(first, second) and first.st_ctime_ns == second.st_ctime_ns


def _same_file_contents(first: os.stat_result, second: os.stat_result) -> bool:
    return os.path.samestat(first, second) and (
        first.st_size, first.st_mtime_ns,
    ) == (second.st_size, second.st_mtime_ns)


def _is_local_drive(root: str) -> bool:
    from ctypes import windll

    return windll.kernel32.GetDriveTypeW(root) in (2, 3, 5, 6)


def _open_source(path: Path) -> int:
    if os.name != "nt":
        return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

    from ctypes import WinDLL, WinError, create_unicode_buffer, get_last_error
    from ctypes.wintypes import DWORD, HANDLE, LPCWSTR, LPVOID, LPWSTR
    import msvcrt

    kernel = WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (LPCWSTR, DWORD, DWORD, LPVOID, DWORD, DWORD, HANDLE)
    kernel.CreateFileW.restype = HANDLE
    kernel.GetFinalPathNameByHandleW.argtypes = (HANDLE, LPWSTR, DWORD, DWORD)
    kernel.GetFinalPathNameByHandleW.restype = DWORD
    kernel.CloseHandle.argtypes = (HANDLE,)
    kernel.CloseHandle.restype = DWORD
    generic_read, share_read, open_existing, open_reparse_point = 0x80000000, 1, 3, 0x00200000
    handle = kernel.CreateFileW(str(path), generic_read, share_read, None, open_existing, open_reparse_point, None)
    if handle == HANDLE(-1).value:
        raise WinError(get_last_error())
    try:
        final = create_unicode_buffer(_MAX_PATH_BYTES + 5)
        length = kernel.GetFinalPathNameByHandleW(handle, final, len(final), 0)
        if not 0 < length < len(final) or Path(final.value.removeprefix("\\\\?\\")) != path:
            raise DownloadError(_NOT_REGULAR)
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    return fd
