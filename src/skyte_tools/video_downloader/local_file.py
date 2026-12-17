"""Path and metadata checks shared by the desktop and local import worker."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat

from . import DownloadError


MAX_LOCAL_PATH_BYTES = 8192
_EXTENSIONS = (".mp4", ".webm")
_INVALID_PATH = "Choose a finished MP4 or WebM file using its absolute local path."
_NOT_REGULAR = "Choose a regular video file. Links and reparse points cannot be imported."


@dataclass(frozen=True)
class LocalImport:
    path: Path

    @classmethod
    def from_path(cls, value: str) -> "LocalImport":
        if type(value) is not str or re.search(r"[\x00-\x1f\x7f]", value):
            raise DownloadError(_INVALID_PATH)
        try:
            if len(value.encode("utf-8")) > MAX_LOCAL_PATH_BYTES:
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
            for entry in reversed(self.path.parents):
                info = entry.lstat()
                if not stat.S_ISDIR(info.st_mode) or _is_reparse_point(info):
                    raise DownloadError(_NOT_REGULAR)
            info = self.path.lstat()
        except OSError:
            raise DownloadError("Could not access the selected video file.") from None
        require_regular_file(info)
        if not info.st_size:
            raise DownloadError("The selected video file is empty.")
        return info


def require_regular_file(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
        raise DownloadError(_NOT_REGULAR)


def _is_reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _is_local_drive(root: str) -> bool:
    from ctypes import windll

    return windll.kernel32.GetDriveTypeW(root) in (2, 3, 5, 6)
