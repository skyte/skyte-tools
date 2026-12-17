import json
from importlib.util import find_spec
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from skyte_tools.video_downloader.job_policy import WINDOWS_BROWSER


ORIGIN = "chrome-extension://" + "a" * 32 + "/"
HOST_COMMAND = [sys.executable, "-B", "-m", "skyte_tools.video_downloader", ORIGIN, "--parent-window=0"]


@unittest.skipUnless(WINDOWS_BROWSER and find_spec("PySide6"), "Windows x64 desktop is required")
class NativeMessagingTests(unittest.TestCase):
    def test_native_host_handles_framing_paths_and_invocation(self):
        from skyte_tools.video_downloader.desktop.native_messaging import FRAME_HEADER, MAX_FRAME_BYTES, encode_frame

        with TemporaryDirectory() as directory:
            path = str(Path(directory).resolve() / "Größe.mp4")
            offer = {"version": 1, "code": "a" * 32, "path": path}
            valid = encode_frame(offer)
            for label, payload, arguments, expected in (
                ("valid UTF-8 path", valid, HOST_COMMAND, "unavailable"),
                ("oversized frame", FRAME_HEADER.pack(MAX_FRAME_BYTES + 1), HOST_COMMAND, "invalid"),
                ("truncated frame", valid[:-1], HOST_COMMAND, "invalid"),
                ("truncated prefix", valid[:3], HOST_COMMAND, "invalid"),
                ("wrong version", encode_frame({**offer, "version": True}), HOST_COMMAND, "invalid"),
                ("extra field", encode_frame({**offer, "url": "https://example.test/"}), HOST_COMMAND, "invalid"),
                ("relative path", encode_frame({**offer, "path": "relative.mp4"}), HOST_COMMAND, "invalid"),
                ("invalid origin", valid, [*HOST_COMMAND[:-2], "chrome-extension://invalid/", HOST_COMMAND[-1]], "invalid"),
                ("invalid parent", valid, [*HOST_COMMAND[:-1], "--parent-window=-1"], "invalid"),
                ("missing parent", valid, HOST_COMMAND[:-1], "invalid"),
            ):
                with self.subTest(label=label):
                    process = subprocess.run(arguments, input=payload, capture_output=True, timeout=15, check=True)
                    self.assertEqual(process.stderr, b"")
                    self.assertEqual(process.stdout, encode_frame({"status": expected}))
            self.assertFalse(Path(path).exists())

    def test_native_host_watchdog_covers_stalled_stdin(self):
        from skyte_tools.video_downloader.desktop.native_messaging import HOST_SECONDS

        with subprocess.Popen(HOST_COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as process:
            try:
                self.assertEqual(process.wait(timeout=HOST_SECONDS + 5), 1)
                self.assertEqual(process.stdout.read(), b"")
                self.assertEqual(process.stderr.read(), b"")
            finally:
                if process.poll() is None:
                    process.kill()

    def test_worker_entry_point_keeps_its_line_protocol(self):
        process = subprocess.run(
            [sys.executable, "-B", "-m", "skyte_tools.video_downloader", "--worker"],
            input=b'{"action":"invalid"}\n', capture_output=True, timeout=10, check=True,
        )
        self.assertIn("error", json.loads(process.stdout))
        self.assertEqual(process.stderr, b"")
