"""Exchange a single browser download offer over native messaging and local IPC."""

from hashlib import sha256
import json
import os
import re
import struct
import sys
from threading import Timer
from time import monotonic

from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QLocalSocket

from .. import DownloadError
from ..engine.local_import import LocalImport


HOST_NAME = "tools.skyte.video_downloader"
FRAME_HEADER = struct.Struct("=I")
MAX_FRAME_BYTES = 16 * 1024
IO_SECONDS = 5
HOST_SECONDS = 10
_STATUSES = ("received", "expired", "invalid", "unavailable")


def pipe_name(code: str) -> str:
    return "skyte-video-download-" + sha256(code.encode("ascii")).hexdigest()


def encode_frame(value: dict) -> bytes:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if not 0 < len(payload) <= MAX_FRAME_BYTES:
        raise ValueError("Invalid message length")
    return FRAME_HEADER.pack(len(payload)) + payload


def frame_length(header: bytes) -> int:
    if len(header) != FRAME_HEADER.size:
        raise ValueError("Incomplete message header")
    length, = FRAME_HEADER.unpack(header)
    if not 0 < length <= MAX_FRAME_BYTES:
        raise ValueError("Invalid message length")
    return length


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate message fields")
    return fields


def decode_offer(payload: bytes) -> tuple[str, LocalImport]:
    try:
        fields = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_fields)
    except RecursionError:
        raise ValueError("Invalid message") from None
    if (
        type(fields) is not dict or set(fields) != {"version", "code", "path"}
        or type(fields["version"]) is not int or fields["version"] != 1
        or type(fields["code"]) is not str or re.fullmatch(r"[a-f0-9]{32}", fields["code"]) is None
    ):
        raise ValueError("Invalid download offer")
    return fields["code"], LocalImport.from_path(fields["path"])


def _valid_arguments(arguments: list[str]) -> bool:
    if len(arguments) != 2 or not re.fullmatch(r"chrome-extension://[a-p]{32}/", arguments[0]):
        return False
    parent = re.fullmatch(r"--parent-window=([0-9]{1,20})", arguments[1])
    return parent is not None and int(parent[1]) < 2**64


def _read_socket(socket: QLocalSocket, size: int, deadline: float) -> bytes:
    data = bytearray()
    while len(data) < size:
        if not socket.bytesAvailable() and not socket.waitForReadyRead(_milliseconds_left(deadline)):
            raise OSError("The desktop did not respond")
        chunk = socket.read(size - len(data))
        if not chunk:
            raise OSError("Incomplete desktop response")
        data.extend(chunk)
    return bytes(data)


def _milliseconds_left(deadline: float) -> int:
    return max(0, round((deadline - monotonic()) * 1000))


def _relay(code: str, frame: bytes) -> str:
    deadline = monotonic() + IO_SECONDS
    socket = QLocalSocket()
    socket.setReadBufferSize(MAX_FRAME_BYTES + FRAME_HEADER.size)
    try:
        socket.connectToServer(pipe_name(code))
        if (
            socket.state() != QLocalSocket.LocalSocketState.ConnectedState
            and not socket.waitForConnected(_milliseconds_left(deadline))
        ):
            return "unavailable"
        if socket.write(frame) != len(frame):
            return "unavailable"
        while socket.bytesToWrite():
            if not socket.waitForBytesWritten(_milliseconds_left(deadline)):
                return "unavailable"
        length = frame_length(_read_socket(socket, FRAME_HEADER.size, deadline))
        result = json.loads(_read_socket(socket, length, deadline).decode("utf-8"), object_pairs_hook=_unique_fields)
        if type(result) is dict and set(result) == {"status"} and result["status"] in _STATUSES:
            return result["status"]
    except (OSError, ValueError, RecursionError):
        pass
    finally:
        socket.abort()
    return "unavailable"


def run_native_host(arguments: list[str]) -> int:
    import msvcrt

    watchdog = Timer(HOST_SECONDS, os._exit, args=(1,))
    watchdog.daemon = True
    watchdog.start()
    try:
        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
        status = "invalid"
        if _valid_arguments(arguments):
            try:
                header = sys.stdin.buffer.read(FRAME_HEADER.size)
                length = frame_length(header)
                payload = sys.stdin.buffer.read(length)
                if len(payload) != length:
                    raise ValueError("Incomplete message")
                code, _ = decode_offer(payload)
            except (ValueError, DownloadError):
                pass
            else:
                app = QCoreApplication(["skyte-native-host"])
                status = _relay(code, header + payload)
                app.quit()
        sys.stdout.buffer.write(encode_frame({"status": status}))
        sys.stdout.buffer.flush()
    except OSError:
        return 1
    finally:
        watchdog.cancel()
    return 0
