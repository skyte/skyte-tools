import json
from importlib.util import find_spec
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from skyte_tools.video_downloader.job_policy import WINDOWS_BROWSER

from .test_native_messaging import HOST_COMMAND


@unittest.skipUnless(WINDOWS_BROWSER and find_spec("PySide6"), "Windows x64 desktop is required")
class BrowserHandoffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        with patch.dict(os.environ, {"QT_QPA_PLATFORM": os.environ.get("QT_QPA_PLATFORM", "offscreen")}):
            cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from skyte_tools.video_downloader.desktop.browser_handoff import BrowserHandoff

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name).resolve() / "Größe.mp4"
        self.path.write_bytes(b"fixture video")
        self.offers = []
        self.handoff = BrowserHandoff(self._offer, self.app)
        self.addCleanup(self.handoff.deleteLater)
        self.addCleanup(self.handoff.close)
        self.assertTrue(self.handoff.start())
        self.code = self.handoff.code

    def _offer(self, source, size):
        self.offers.append((source.path, size))
        return True

    def _pump(self, predicate, timeout=8):
        end = monotonic() + timeout
        while monotonic() < end:
            self.app.processEvents()
            if predicate():
                return
            sleep(0.01)
        self.fail("Timed out waiting for the local pipe")

    def _frame(self, code=None, path=None):
        from skyte_tools.video_downloader.desktop.native_messaging import encode_frame

        return encode_frame({"version": 1, "code": code or self.code, "path": str(path or self.path)})

    def _connect(self):
        from PySide6.QtNetwork import QLocalSocket
        from skyte_tools.video_downloader.desktop.native_messaging import pipe_name

        socket = QLocalSocket()
        socket.connectToServer(pipe_name(self.code))
        self.addCleanup(socket.abort)
        return socket

    def _start_host(self, payload):
        process = subprocess.Popen(HOST_COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self._close_host, process)
        process.stdin.write(payload)
        process.stdin.close()
        process.stdin = None
        return process

    @staticmethod
    def _close_host(process):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        process.stdout.close()
        process.stderr.close()

    def _reply(self, process):
        from skyte_tools.video_downloader.desktop.native_messaging import FRAME_HEADER, frame_length

        output, error = process.communicate(timeout=2)
        self.assertEqual(process.returncode, 0, error)
        self.assertEqual(error, b"")
        size = frame_length(output[:FRAME_HEADER.size])
        payload = output[FRAME_HEADER.size:]
        self.assertEqual(len(payload), size)
        return json.loads(payload)["status"]

    def test_two_host_processes_can_deliver_only_one_offer(self):
        one = self._start_host(self._frame())
        two = self._start_host(self._frame())
        self._pump(lambda: one.poll() is not None and two.poll() is not None)
        self.assertCountEqual([self._reply(one), self._reply(two)], ["received", "unavailable"])
        self.assertEqual(self.offers, [(self.path, len(b"fixture video"))])
        self.assertIsNone(self.handoff.code)
        duplicate = self._start_host(self._frame())
        self._pump(lambda: duplicate.poll() is not None)
        self.assertEqual(self._reply(duplicate), "unavailable")

    def test_partial_and_invalid_frames_leave_the_invitation_available(self):
        from skyte_tools.video_downloader.desktop.native_messaging import FRAME_HEADER, MAX_FRAME_BYTES, encode_frame

        for data in (
            self._frame(code="0" * 32), self._frame(path=self.path.with_name("missing.mp4")),
            FRAME_HEADER.pack(MAX_FRAME_BYTES + 1),
        ):
            socket = self._connect()
            socket.write(data[:2])
            socket.flush()
            self._pump(lambda: len(self.handoff._clients) == 1)
            self.assertEqual(socket.bytesAvailable(), 0)
            socket.write(data[2:])
            socket.flush()
            expected = encode_frame({"status": "invalid"})
            self._pump(lambda: socket.bytesAvailable() == len(expected))
            self.assertEqual(bytes(socket.readAll()), expected)
            self.assertEqual(self.handoff.code, self.code)
        self.assertFalse(self.offers)
        process = self._start_host(self._frame())
        self._pump(lambda: process.poll() is not None)
        self.assertEqual(self._reply(process), "received")

    def test_expired_invitation_rejects_connected_client(self):
        from skyte_tools.video_downloader.desktop.native_messaging import encode_frame

        self.handoff._expires_at = monotonic() - 1
        client = self._connect()
        client.write(self._frame())
        client.flush()
        expected = encode_frame({"status": "expired"})
        self._pump(lambda: client.bytesAvailable() == len(expected))
        self.assertEqual(bytes(client.readAll()), expected)
        self.assertFalse(self.offers)
        self.assertIsNone(self.handoff.code)

    def test_idle_client_limit_and_deadline_keep_listener_available(self):
        from PySide6.QtNetwork import QLocalSocket
        from skyte_tools.video_downloader.desktop.browser_handoff import _MAX_CLIENTS

        for count in range(1, _MAX_CLIENTS + 1):
            self._connect()
            self._pump(lambda: len(self.handoff._clients) == count)
        excess = self._connect()
        self._pump(lambda: excess.state() == QLocalSocket.LocalSocketState.UnconnectedState)
        self.assertEqual(len(self.handoff._clients), _MAX_CLIENTS)
        self._pump(lambda: not self.handoff._clients, timeout=7)
        self.assertEqual(self.handoff.code, self.code)

    def test_replacing_and_closing_listener_invalidates_codes(self):
        self.assertTrue(self.handoff.start())
        self.assertNotEqual(self.handoff.code, self.code)
        retired = self._start_host(self._frame())
        self._pump(lambda: retired.poll() is not None)
        self.assertEqual(self._reply(retired), "unavailable")
        self.code = self.handoff.code
        self.handoff.close()
        closed = self._start_host(self._frame())
        self._pump(lambda: closed.poll() is not None)
        self.assertEqual(self._reply(closed), "unavailable")
