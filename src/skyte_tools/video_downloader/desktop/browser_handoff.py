"""Own a short-lived same-user listener for one browser download offer."""

from collections.abc import Callable
from hmac import compare_digest
from secrets import token_hex
from time import monotonic

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from .. import DownloadError
from ..engine.local_import import LocalImport
from .native_messaging import (
    FRAME_HEADER, IO_SECONDS, MAX_FRAME_BYTES, decode_offer, encode_frame, frame_length, pipe_name,
)


_INVITATION_SECONDS = 60 * 60
_MAX_CLIENTS = 4


class BrowserHandoff(QObject):
    invitation_closed = Signal()

    def __init__(self, offer: Callable[[LocalImport, int], bool], parent: QObject) -> None:
        super().__init__(parent)
        self._offer = offer
        self.code: str | None = None
        self._expires_at = 0.0
        self._clients: dict[QLocalSocket, QTimer] = {}
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.setMaxPendingConnections(_MAX_CLIENTS)
        self._server.newConnection.connect(self._accept)
        self._expiry = QTimer(self)
        self._expiry.setSingleShot(True)
        self._expiry.setTimerType(Qt.TimerType.PreciseTimer)
        self._expiry.timeout.connect(self.close)

    def start(self) -> bool:
        self.close()
        code = token_hex(16)
        if not self._server.listen(pipe_name(code)):
            return False
        self.code = code
        self._expires_at = monotonic() + _INVITATION_SECONDS
        self._expiry.start(_INVITATION_SECONDS * 1000)
        return True

    def close(self, *, except_client: QLocalSocket | None = None) -> None:
        was_open = self.code is not None
        self.code = None
        self._expiry.stop()
        self._server.close()
        for socket in tuple(self._clients):
            if socket is not except_client:
                self._disconnect(socket)
        if was_open:
            self.invitation_closed.emit()

    def _accept(self) -> None:
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if self.code is None or len(self._clients) >= _MAX_CLIENTS:
                socket.abort()
                socket.deleteLater()
                continue
            socket.setReadBufferSize(MAX_FRAME_BYTES + FRAME_HEADER.size + 1)
            timer = QTimer(socket)
            timer.setSingleShot(True)
            timer.setTimerType(Qt.TimerType.PreciseTimer)
            timer.timeout.connect(lambda socket=socket: self._disconnect(socket))
            self._clients[socket] = timer
            socket.disconnected.connect(lambda socket=socket: self._disconnect(socket))
            socket.readyRead.connect(lambda socket=socket: self._receive(socket))
            timer.start(IO_SECONDS * 1000)
            self._receive(socket)

    def _disconnect(self, socket: QLocalSocket) -> None:
        if (timer := self._clients.pop(socket, None)) is not None:
            timer.stop()
            socket.abort()
            socket.deleteLater()

    def _receive(self, socket: QLocalSocket) -> None:
        available = socket.bytesAvailable()
        if available < FRAME_HEADER.size:
            return
        try:
            length = frame_length(bytes(socket.peek(FRAME_HEADER.size)))
            if available < FRAME_HEADER.size + length:
                return
            if available != FRAME_HEADER.size + length:
                raise ValueError("Unexpected trailing data")
            socket.read(FRAME_HEADER.size)
            status = self._handle_offer(bytes(socket.read(length)), socket)
        except (ValueError, DownloadError):
            status = "invalid"
        socket.readyRead.disconnect()
        socket.write(encode_frame({"status": status}))
        socket.disconnectFromServer()

    def _handle_offer(self, payload: bytes, socket: QLocalSocket) -> str:
        code, source = decode_offer(payload)
        if self.code is None or monotonic() >= self._expires_at:
            self.close(except_client=socket)
            return "expired"
        if not compare_digest(self.code, code):
            return "invalid"
        size = source.metadata().st_size
        if not self._offer(source, size):
            return "unavailable"
        self.close(except_client=socket)
        return "received"
