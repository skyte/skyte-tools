import json
from importlib.util import find_spec
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from skyte_tools.video_downloader import DownloadError
from skyte_tools.video_downloader.engine.local_import import import_video
from skyte_tools.video_downloader.local_file import LocalImport
from skyte_tools.video_downloader.media.transfer import Transfer

from ..media_fixture import make_video


@unittest.skipUnless(find_spec("av"), "video-downloader extra is required")
class LocalImportTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.folder = Path(area.name).resolve()
        self.stage = self.folder / "media"

    def test_worker_copies_and_decodes_both_formats(self):
        import av

        for extension in (".mp4", ".webm"):
            with self.subTest(extension=extension):
                source = self.folder / ("Video Größe" + extension.upper())
                original = make_video(extension[1:])
                source.write_bytes(original)
                result, events = self._run_worker(source, extension)
                self.assertEqual(result, {"downloaded": True})
                self.assertEqual(self.stage.read_bytes(), original)
                self.assertEqual(source.read_bytes(), original)
                with av.open(self.stage) as video:
                    self.assertGreater(len(list(video.decode(video=0))), 0)
                self.assertTrue(events[-1]["processing"])
                self.assertEqual(events[-1]["received"], len(original))
                self.stage.unlink()

    def test_worker_rejects_bad_inputs_and_preserves_existing_stage(self):
        valid = self.folder / "valid.mp4"
        valid.write_bytes(make_video("mp4"))
        wrong = self.folder / "video.mp4.crdownload"
        wrong.write_bytes(valid.read_bytes())
        empty = self.folder / "empty.mp4"
        empty.touch()
        truncated = self.folder / "short.mp4"
        truncated.write_bytes(valid.read_bytes()[:64])
        directory = self.folder / "directory.mp4"
        directory.mkdir()
        for source, extension, message in (
            (valid, ".webm", "extension must match"),
            (wrong, ".mp4", "finished MP4 or WebM"),
            (empty, ".mp4", "empty"),
            (truncated, ".mp4", "playable video"),
            (directory, ".mp4", "regular video file"),
        ):
            with self.subTest(source=source.name):
                result, _ = self._run_worker(source, extension)
                self.assertIn(message, result["error"])
                if self.stage.exists():
                    self.stage.unlink()
        self.stage.write_bytes(b"existing")
        result, _ = self._run_worker(valid, ".mp4")
        self.assertIn("could not be written", result["error"])
        self.assertEqual(self.stage.read_bytes(), b"existing")

    def test_copy_detects_source_truncation_or_growth(self):
        source = self.folder / "changing.mp4"
        original = make_video("mp4")
        for length in (0, len(original) + 1):
            with self.subTest(length=length):
                source.write_bytes(original)

                def change_file(progress):
                    if progress["received"] == 0:
                        with source.open("r+b") as output:
                            output.truncate(length)

                # Permit a competing writer for the duration of this fixture on Windows.
                with (
                    patch("skyte_tools.video_downloader.engine.local_import._open_source",
                          side_effect=lambda path: os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))),
                    self.assertRaisesRegex(DownloadError, "changed during import"),
                ):
                    import_video(LocalImport.from_path(str(source)), ".mp4", self.stage, Transfer(report=change_file))
                self.assertLessEqual(self.stage.stat().st_size, len(original))
                self.stage.unlink()

    def test_rejects_relative_paths_and_linked_inputs(self):
        for path in ("relative.mp4", str(self.folder / ".." / "video.mp4"), str(self.folder / "bad\x00.mp4")):
            with self.subTest(path=path), self.assertRaises(DownloadError):
                LocalImport.from_path(path)
        source = self.folder / "video.mp4"
        source.write_bytes(make_video("mp4"))
        if os.name == "nt":
            junction = self.folder / "linked-directory"
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command",
                 "New-Item -ItemType Junction -Path $env:SKYTE_TEST_LINK -Target $env:SKYTE_TEST_TARGET | Out-Null"],
                env={**os.environ, "SKYTE_TEST_LINK": str(junction), "SKYTE_TEST_TARGET": str(self.folder)},
                check=True, capture_output=True, timeout=10,
            )
            self.addCleanup(junction.rmdir)
            link = junction / source.name
        else:
            link = self.folder / "link.mp4"
            link.symlink_to(source)
        result, _ = self._run_worker(link, ".mp4")
        self.assertIn("Links and reparse points", result["error"])
        self.assertFalse(self.stage.exists())

    @unittest.skipUnless(os.name == "nt", "Windows path policy")
    def test_rejects_windows_device_unc_stream_and_reserved_paths(self):
        for path in (
            r"\\.\C:\movie.mp4", r"\\?\C:\movie.mp4", r"\\server\share\movie.mp4",
            r"C:\movie.mp4:other.mp4", r"C:\AUX.mp4", r"C:\dir.\movie.mp4",
        ):
            with self.subTest(path=path), self.assertRaises(DownloadError):
                LocalImport.from_path(path)

    def _run_worker(self, source, extension):
        command = {"action": "import", "path": str(source), "stage": str(self.stage), "extension": extension}
        result = subprocess.run(
            [sys.executable, "-B", "-m", "skyte_tools.video_downloader", "--worker"],
            input=(json.dumps(command) + "\n").encode(), capture_output=True, check=True, timeout=10,
        )
        events = result.stderr.splitlines()
        self.assertTrue(all(event.startswith(b"progress ") for event in events), events)
        return json.loads(result.stdout), [json.loads(event.removeprefix(b"progress ")) for event in events]
