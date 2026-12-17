"""Copy a user-selected finished video into a job's staging directory."""

import os
from pathlib import Path

from .. import DownloadError
from ..job_policy import TRANSFER_CHUNK_BYTES
from ..local_file import LocalImport, MAX_LOCAL_PATH_BYTES, require_regular_file
from ..media.transfer import Transfer


_CHANGED = "The selected file changed during import. Choose the finished file again."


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
        require_regular_file(opened)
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


def _same_file_state(first: os.stat_result, second: os.stat_result) -> bool:
    # Windows path and handle stats may report creation and change time differently.
    return _same_file_contents(first, second) and first.st_ctime_ns == second.st_ctime_ns


def _same_file_contents(first: os.stat_result, second: os.stat_result) -> bool:
    return os.path.samestat(first, second) and (
        first.st_size, first.st_mtime_ns,
    ) == (second.st_size, second.st_mtime_ns)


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
        final = create_unicode_buffer(MAX_LOCAL_PATH_BYTES + 5)
        length = kernel.GetFinalPathNameByHandleW(handle, final, len(final), 0)
        if not 0 < length < len(final) or Path(final.value.removeprefix("\\\\?\\")) != path:
            raise DownloadError("The opened video file resolves to a different path.")
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    return fd
