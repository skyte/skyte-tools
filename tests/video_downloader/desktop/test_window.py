import base64
from importlib.util import find_spec
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from skyte_tools.video_downloader.job_policy import INSPECT_SECONDS, WINDOWS_BROWSER

from ..media_fixture import make_video


@unittest.skipUnless(find_spec("PySide6"), "video-downloader extra is required")
class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        from skyte_tools.video_downloader.desktop.appearance import DownloaderStyle

        with patch.dict(os.environ, {"QT_QPA_PLATFORM": os.environ.get("QT_QPA_PLATFORM", "offscreen")}):
            cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyle(DownloaderStyle())

    def setUp(self):
        from PySide6.QtCore import QSettings
        from skyte_tools.video_downloader.desktop.window import DownloaderWindow

        config = TemporaryDirectory()
        self.addCleanup(config.cleanup)
        self.settings_path = str(Path(config.name) / "settings.ini")
        self.settings = QSettings(self.settings_path, QSettings.Format.IniFormat)
        from skyte_tools.video_downloader.desktop.desktop_job import DesktopJob

        start = DesktopJob._start_process
        self._worker_environment = None
        self._on_worker_start = None

        def start_worker(job):
            if self._worker_environment is not None:
                job.process.setProcessEnvironment(self._worker_environment)
            if self._on_worker_start is not None:
                job.process.started.connect(self._on_worker_start)
            start(job)

        fixture_patch = patch.object(DesktopJob, "_start_process", start_worker)
        fixture_patch.start()
        self.addCleanup(fixture_patch.stop)
        self.window = DownloaderWindow(settings=self.settings)
        self.window.show()
        self.addCleanup(self.window.close)

    def test_desktop_starts_worker_in_source_and_frozen_modes(self):
        from skyte_tools.video_downloader.desktop.desktop_job import DesktopJob

        job = DesktopJob({"action": "inspect"}, INSPECT_SECONDS, self.window)
        for frozen, arguments in (
            (False, ["-m", "skyte_tools.video_downloader", "--worker"]),
            (True, ["--worker"]),
        ):
            with (
                self.subTest(frozen=frozen),
                patch.object(sys, "frozen", frozen, create=True),
                patch.object(job.process, "start") as start,
            ):
                job._start_process()
                start.assert_called_once_with(sys.executable, arguments)

    def test_module_entry_point_opens_the_downloader(self):
        smoke = """
import runpy
from PySide6 import QtWidgets
from PySide6.QtCore import QTimer

class SmokeApplication(QtWidgets.QApplication):
    def exec(self):
        windows = [window for window in self.topLevelWidgets() if window.isVisible()]
        assert [window.windowTitle() for window in windows] == ["Skyte Video Downloader"]
        assert all(label.text() != self.applicationDisplayName() for label in windows[0].findChildren(QtWidgets.QLabel))
        assert self.applicationDisplayName() == "Skyte Video Downloader"
        QTimer.singleShot(0, self.quit)
        return super().exec()

QtWidgets.QApplication = SmokeApplication
runpy.run_module("skyte_tools.video_downloader", run_name="__main__", alter_sys=True)
"""
        result = subprocess.run(
            [sys.executable, "-c", smoke],
            env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_challenged_page_opens_by_keyboard_and_public_link_uses_normal_inspection(self):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QInputDialog

        page = "https://page.example/check?clip=1"
        link = "http://page.example/clip.mp4"
        challenged = ("403 Forbidden", {"cf-mitigated": "challenge"})
        with TemporaryDirectory() as directory:
            self._configure_worker(Path(directory), {
                "/check?clip=1": ("text/html", b"<a href='https://untrusted.example/'>Continue</a>"),
                "/clip.mp4": ("video/mp4", make_video("mp4")),
            }, responses={"/check?clip=1": challenged})
            with patch.object(QDesktopServices, "openUrl", side_effect=[False, True]) as open_url:
                self._inspect_page(page, has_media=False)
                self.assertTrue(self.window._open_browser.isVisible())
                self.assertFalse(self.window._use_public_link.isVisible())
                self.assertEqual(self.window._status.textFormat(), Qt.TextFormat.PlainText)
                open_url.assert_not_called()
                self.window._open_browser.setFocus()
                self.assertTrue(self.window._open_browser.hasFocus())
                QTest.keyClick(self.window._open_browser, Qt.Key.Key_Space)
                self.assertEqual(self.window._status.text(), "Could not open the default browser.")
                self.assertFalse(self.window._use_public_link.isVisible())
                QTest.keyClick(self.window._open_browser, Qt.Key.Key_Space)
                self.assertEqual([call.args[0].toString() for call in open_url.call_args_list], [page, page])
                with patch.object(QInputDialog, "getText", side_effect=[("", False), (link, True)]):
                    self.window._use_public_link.click()
                    self.assertIsNone(self.window._job)
                    self.window._use_public_link.click()
                    self.assertEqual(self.window._job.command["url"], link)
                    self._wait_until_idle()
                self.assertEqual(self.window._media.count(), 1)
                self.assertFalse(self.window._open_browser.isVisible())
                self.assertFalse(self.window._use_public_link.isVisible())

    def test_browser_action_ignores_stale_and_ineligible_inspections(self):
        from PySide6.QtGui import QDesktopServices

        page = "https://page.example/challenge"
        with TemporaryDirectory() as directory, patch.object(QDesktopServices, "openUrl") as open_url:
            self._configure_worker(Path(directory), {
                "/challenge": ("text/html", b""), "/forbidden": ("text/html", b""), "/empty": ("text/html", b""),
            }, responses={
                "/challenge": ("403 Forbidden", {"cf-mitigated": "challenge"}),
                "/forbidden": ("403 Forbidden", {}),
            })
            for url in (
                "https://page.example/forbidden", "http://page.example/challenge",
                "https://user:pass@page.example/challenge", "http://page.example/empty",
            ):
                with self.subTest(url=url):
                    self._inspect_page(url, has_media=False)
                    self.assertFalse(self.window._open_browser.isVisible())
            self._inspect_page(page, has_media=False)
            self.window._url.setText("https://other.example/")
            self.window._open_challenged_page()
            self.assertFalse(self.window._open_browser.isVisible())
            self.window._url.setText(page)
            self.window._inspect.click()
            self.window._url.setText("https://other.example/")
            self.window._url.setText(page)
            self._wait_until_idle()
            self.assertFalse(self.window._open_browser.isVisible())
            open_url.assert_not_called()

    def test_import_confirmation_uses_filename_queue_and_local_copy(self):
        from PySide6.QtWidgets import QFileDialog

        with TemporaryDirectory() as directory:
            fixture = Path(directory).resolve()
            source = fixture / "browser.WEBM"
            original = make_video("webm")
            source.write_bytes(original)
            output = fixture / "output"
            output.mkdir()
            self.window._folder.setText(str(output))
            self._open_fixture_challenge(fixture)
            before = self.window._status.text()
            with patch.object(QFileDialog, "getOpenFileName", side_effect=[("", ""), (str(source), "")]) as dialog:
                self.window._import_file.click()
                self.assertEqual(self.window._status.text(), before)
                self.assertEqual(self.window._table.rowCount(), 0)
                self.window._import_file.click()
                self.assertIn("*.mp4 *.webm", dialog.call_args.args[-1])

            self.assertEqual(self.window._filename.text(), "browser")
            self.assertEqual(self.window._extension.text(), ".webm")
            self.assertIn(source.name, self.window._source_details.text())
            self.assertFalse(self.window._media.isVisible())
            self.assertEqual(self.window._table.rowCount(), 0)
            self.window._filename.setText("../outside")
            self.window._download.click()
            self.assertIn("invalid characters", self.window._status.text())
            self.assertEqual(self.window._table.rowCount(), 0)
            self.window._filename.setText("saved")
            self.window._speed_limit_enabled.setChecked(True)
            with patch.object(self.window._queue, "_reserve_bandwidth") as pace:
                self.window._download.click()
                self.assertEqual(self.window._table.item(0, 0).text(), "saved.webm")
                self._wait_until_idle()
                pace.assert_not_called()
            self.assertEqual((output / "saved.webm").read_bytes(), original)
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(list(output.iterdir()), [output / "saved.webm"])

    def test_local_import_preserves_source_and_target_on_race_cancel_and_close(self):
        from PySide6.QtWidgets import QFileDialog

        with TemporaryDirectory() as directory:
            fixture = Path(directory).resolve()
            source = fixture / "download.mp4"
            original = make_video("mp4")
            source.write_bytes(original)
            output = fixture / "output"
            output.mkdir()
            destination = output / source.name
            self.window._folder.setText(str(output))
            self._open_fixture_challenge(fixture)
            def cancel():
                self.window._cancel_download.click()

            for row, (on_start, expected) in enumerate((
                (lambda: destination.write_bytes(b"existing"), "already exists"),
                (cancel, "Cancelled"),
                (self.window.close, "Cancelled"),
            )):
                with self.subTest(expected=expected):
                    with patch.object(QFileDialog, "getOpenFileName", return_value=(str(source), "")):
                        self.window._import_file.click()
                    self._on_worker_start = on_start
                    self.window._download.click()
                    self._wait_until_idle()
                    self.app.processEvents()
                    self.assertIn(expected, self._row_status(row))
                    self.assertEqual(source.read_bytes(), original)
                    if row == 0:
                        self.assertEqual(destination.read_bytes(), b"existing")
                        destination.unlink()
                    self.assertEqual(list(output.iterdir()), [])
            self.assertFalse(self.window.isVisible())

    def _open_fixture_challenge(self, directory):
        from PySide6.QtGui import QDesktopServices

        self._configure_worker(directory, {"/": ("text/html", b"")}, responses={
            "/": ("403 Forbidden", {"cf-mitigated": "challenge"}),
        })
        self._inspect_page("https://page.example/", has_media=False)
        with patch.object(QDesktopServices, "openUrl", return_value=True):
            self.window._open_browser.click()
        self.assertTrue(self.window._import_file.isVisible())

    @unittest.skipUnless(WINDOWS_BROWSER, "Windows x64 desktop is required")
    def test_browser_offer_requires_confirmation_and_pairing_follows_the_page(self):
        from PySide6.QtCore import QProcess
        from PySide6.QtGui import QGuiApplication
        from skyte_tools.video_downloader.desktop.native_messaging import encode_frame

        from .test_native_messaging import HOST_COMMAND

        with TemporaryDirectory() as directory:
            fixture = Path(directory).resolve()
            source = fixture / "selected.mp4"
            original = make_video("mp4")
            source.write_bytes(original)
            output = fixture / "output"
            output.mkdir()
            self.window._folder.setText(str(output))
            self._open_fixture_challenge(fixture)

            def deliver(code):
                host = QProcess()
                host.start(HOST_COMMAND[0], HOST_COMMAND[1:])
                try:
                    self.assertTrue(host.waitForStarted(3_000))
                    host.write(encode_frame({"version": 1, "code": code, "path": str(source)}))
                    host.closeWriteChannel()
                    self._wait_for(lambda: host.state() == QProcess.ProcessState.NotRunning, "native host reply")
                    self.assertEqual(bytes(host.readAllStandardError()), b"")
                    return bytes(host.readAllStandardOutput())
                finally:
                    if host.state() != QProcess.ProcessState.NotRunning:
                        host.kill()
                        host.waitForFinished(3_000)

            with patch.object(QGuiApplication, "clipboard") as clipboard:
                self.window._pair_browser.click()
                retired_code = self.window._handoff.code
                clipboard.assert_not_called()
                self.window._copy_pairing.click()
                clipboard.return_value.setText.assert_called_once_with(retired_code)
                self.window._url.setText("https://other.example/")
                self.assertEqual(deliver(retired_code), encode_frame({"status": "unavailable"}))
                self._open_fixture_challenge(fixture)
                self.window._pair_browser.click()
                code = self.window._handoff.code
                with patch("skyte_tools.video_downloader.engine.local_import._open_source") as open_source:
                    self.assertEqual(deliver(code), encode_frame({"status": "received"}))
                    open_source.assert_not_called()
                self.assertEqual(self.window._table.rowCount(), 0)
                self.assertFalse((output / source.name).exists())
                self.assertEqual(self.window._filename.text(), "selected")
                self.assertEqual(deliver(code), encode_frame({"status": "unavailable"}))
                self.window._download.click()
                self._wait_until_idle()
                self.assertEqual((output / source.name).read_bytes(), original)
                self.assertEqual(source.read_bytes(), original)
                self.window._pair_browser.click()
                code = self.window._handoff.code
                self.window.close()
                self.assertEqual(deliver(code), encode_frame({"status": "unavailable"}))

    def test_find_and_save_video_through_desktop_worker(self):
        video = make_video("mp4")
        with TemporaryDirectory() as directory:
            fixture = Path(directory)
            self._configure_worker(fixture, {
                "/": ("text/html", b'<video src="http://media.example/video.mp4"></video>'),
                "/video.mp4": ("video/mp4", video),
            })
            self.assertFalse(self.window._search_activity.isVisible())
            self.window._url.setText("http://page.example/")
            self.window._inspect.click()
            self.assertTrue(self.window._search_activity.isVisible())
            self._wait_until_idle()
            self.assertFalse(self.window._search_activity.isVisible())
            self.assertEqual(self.window._media.count(), 1, self.window._status.text())

            destination = fixture / "result.mp4"
            with patch("skyte_tools.video_downloader.desktop.window.QFileDialog.getExistingDirectory", return_value=directory):
                self.window._browse.click()
            with patch(
                "skyte_tools.video_downloader.desktop.window.QFileDialog.getSaveFileName",
            ) as dialog:
                self.window._filename.setText(destination.stem)
                self.window._download.click()
                dialog.assert_not_called()
            self.assertFalse(self.window._search_activity.isVisible())
            self._wait_until_idle()
            self.assertEqual(self._row_status(), "Video saved.")
            self.assertEqual(destination.read_bytes(), video)
            self.assertEqual(list(fixture.glob(".skyte-tools-*")), [])

    def test_inline_filename_uses_selected_format_and_rejects_unsafe_names(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        video = make_video("webm")
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            self.window._folder.setText(directory)
            self._configure_worker(folder, {
                "/": ("text/html", b'<title>City walk</title><video src="/video.webm"></video>'),
                "/video.webm": ("video/webm", video),
            })
            self.assertFalse(self.window._filename.isVisible())
            self.assertFalse(self.window._download.isVisible())
            self._inspect_page("http://page.example/")
            self.assertTrue(self.window._filename.isVisible())
            self.assertEqual(self.window._filename.text(), "City walk")
            self.assertEqual(self.window._extension.text(), ".webm")
            for name in ("", "../escape", r"..\escape", "C:stream", "NUL.video", "COM¹", "Clip.", "a" * 251):
                with self.subTest(name=name):
                    self.window._filename.setText(name)
                    self.window._download.click()
                    self.assertTrue(self.window._status.property("error"))
                    self.assertEqual(self.window._table.rowCount(), 0)
                    self.assertEqual(self.window._queue.counts, (0, 0))

            destination = folder / "Edited video.webm"
            destination.write_bytes(b"existing")
            self.window._filename.setText(destination.stem)
            self.window._download.click()
            self.assertIn("already exists", self.window._status.text())
            self.assertEqual(destination.read_bytes(), b"existing")
            self.assertEqual(self.window._table.rowCount(), 0)

            destination = folder / "Walking tour.webm"
            self.window._filename.selectAll()
            QTest.keyClicks(self.window._filename, destination.name)
            QTest.keyClick(self.window._filename, Qt.Key.Key_Return)
            self._wait_until_idle()
            self.assertEqual(self.window._filename.text(), destination.stem)
            self.assertEqual(self._row_status(), "Video saved.")
            self.assertEqual(destination.read_bytes(), video)
            self.assertEqual(self.window._table.item(0, 0).text(), destination.name)
            self.assertEqual(self.window._table.item(0, 2).data(Qt.ItemDataRole.UserRole), 1.0)
            self.window._clear_finished.click()
            self.assertEqual(self.window._download_list.currentIndex(), 0)
            self.assertTrue(destination.is_file())

    def test_dragging_file_status_divider_resizes_file_column(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        from skyte_tools.video_downloader.desktop.queue import DownloadRequest

        destination = Path("example.mp4").absolute()
        self.window._add_download_row(DownloadRequest(0, {}, destination, destination))
        self.app.processEvents()
        header = self.window._table.horizontalHeader()
        original_width = header.sectionSize(0)
        divider = QPoint(header.sectionViewportPosition(1) - 1, header.height() // 2)
        new_position = divider - QPoint(40, 0)
        viewport = header.viewport()
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=divider)
        QTest.mouseMove(viewport, new_position)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=new_position)
        self.assertEqual(header.sectionSize(0), original_width - 40)

    def test_search_activity_clears_after_cancellation(self):
        with TemporaryDirectory() as directory:
            fixture = Path(directory)
            self._configure_worker(fixture, {
                "/waiting": ("text/html", b"<title>Waiting</title>"),
            }, gates=("/waiting",))
            self.window._url.setText("http://page.example/waiting")
            self.window._inspect.click()
            self._wait_for(lambda: (fixture / "waiting.started").exists(), "search to begin")
            self.assertTrue(self.window._search_activity.isVisible())
            self.window._cancel.click()
            self._wait_until_idle()
            self.assertFalse(self.window._search_activity.isVisible())
            self.assertEqual(self.window._status.text(), "Cancelled.")

    def test_download_folder_mnemonic_focuses_the_folder(self):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QKeySequence
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QLabel

        label = next(label for label in self.window.findChildren(QLabel) if label.text() == "&Download folder")
        self.assertIs(label.buddy(), self.window._folder)
        if QKeySequence.mnemonic(label.text()).isEmpty():
            return

        self.window._url.setFocus()
        self.app.processEvents()
        QTest.keyClick(self.window._url, Qt.Key.Key_D, Qt.KeyboardModifier.AltModifier)
        self.assertIs(self.app.focusWidget(), self.window._folder)

    def test_duplicate_source_titles_keep_distinct_recipes_and_literal_details(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        first = make_video("mp4")
        second = first + b"\x00\x00\x00\x08free"
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            self._configure_worker(folder, {
                "/": ("text/html", b"<title>Same title</title><video src='/video.mp4?t=private'></video>"
                      b"<video src='/stream.mp4?t=private'></video>"),
                "/video.mp4?t=private": ("video/mp4", first),
                "/stream.mp4?t=private": ("video/mp4", second),
            })
            self.window._url.setText("http://page.example/")
            QTest.keyClick(self.window._url, Qt.Key.Key_Return)
            self._wait_until_idle()
            self.assertTrue(self.window._media.itemText(0).endswith(" Same title (source 1)"))
            self.assertTrue(self.window._media.itemText(1).endswith(" Same title (source 2)"))
            self.window._media.setCurrentIndex(1)
            details = self.window._source_details.text()
            self.assertIn("MP4", details)
            self.assertIn("page.example", details)
            self.assertNotIn("private", self.window._media.toolTip())
            self.assertEqual(details, self.window._media.accessibleDescription())
            destination = folder / "second.mp4"
            self._enqueue(destination)
            self._wait_until_idle()
            self.assertEqual(destination.read_bytes(), second)
            self.window._url.setText("http://page.example/next")
            self.assertFalse(self.window._source_details.isVisible())
            self.assertEqual(self.window._media.accessibleDescription(), "")

    def test_source_menu_prefixes_known_and_estimated_sizes(self):
        from skyte_tools.video_downloader.desktop.desktop_job import JobResult

        source = {
            "url": "https://media.example/video.mp4", "extension": ".mp4", "filename": "Video.mp4", "hls": False,
        }
        self.window._job_finished(JobResult(inspection={"media": [
            {**source, "name": "Original", "size": 400_000_000, "estimated_size": False},
            {**source, "name": "Smaller", "size": 125_500_000, "estimated_size": True},
            {**source, "name": "Other source", "size": None, "estimated_size": False},
        ]}))
        self.assertEqual(self.window._media.itemText(0), "(400 MB) Original")
        self.assertEqual(self.window._media.itemText(1), "(~125.5 MB) Smaller")
        self.assertEqual(self.window._media.itemText(2), "Other source")
        self.window._media.setCurrentIndex(2)
        self.assertIn("Size unknown", self.window._source_details.text())

    def test_persists_download_folder_and_speed_limit(self):
        from PySide6.QtCore import QSettings
        from skyte_tools.video_downloader.desktop.window import DownloaderWindow

        self.assertFalse(self.window._speed_limit_enabled.isChecked())
        self.assertFalse(self.window._speed_limit.isEnabled())
        self.assertFalse(self.window._speed_limit_enabled.isVisible())
        self.window._settings_button.click()
        self.assertTrue(self.window._speed_limit_enabled.isVisible())
        with TemporaryDirectory() as directory:
            with patch("skyte_tools.video_downloader.desktop.window.QFileDialog.getExistingDirectory", return_value=directory):
                self.window._browse.click()
            self.window._speed_limit_enabled.click()
            self.window._speed_limit.setValue(2.4)
            self.window._speed_limit_enabled.click()
            self.window._max_parallel.setValue(3)
            self.settings.sync()
            reopened = DownloaderWindow(QSettings(self.settings_path, QSettings.Format.IniFormat))
            self.addCleanup(reopened.close)
            self.assertEqual(Path(reopened._folder.text()), Path(directory))
            self.assertFalse(reopened._speed_limit_enabled.isChecked())
            self.assertFalse(reopened._speed_limit.isEnabled())
            self.assertEqual(reopened._speed_limit.value(), 2.4)
            self.assertEqual(reopened._max_parallel.value(), 3)
            with patch.object(reopened._queue, "set_speed_limit", wraps=reopened._queue.set_speed_limit) as apply_limit:
                reopened._speed_limit_enabled.click()
                self.assertTrue(reopened._speed_limit.isEnabled())
                apply_limit.assert_called_once_with(2_400_000)

    def test_settings_steppers_use_clickable_up_and_down_arrows(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QAbstractSpinBox, QStyle, QStyleOptionSpinBox

        self.window._settings_button.click()
        self.window._speed_limit_enabled.setChecked(True)
        for stepper in (self.window._speed_limit, self.window._max_parallel):
            self.assertEqual(stepper.buttonSymbols(), QAbstractSpinBox.ButtonSymbols.UpDownArrows)
            initial = stepper.value()
            for part, expected in (
                (QStyle.SubControl.SC_SpinBoxUp, initial + stepper.singleStep()),
                (QStyle.SubControl.SC_SpinBoxDown, initial),
            ):
                option = QStyleOptionSpinBox()
                stepper.initStyleOption(option)
                arrow = stepper.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, option, part, stepper)
                QTest.mouseClick(stepper, Qt.MouseButton.LeftButton, pos=arrow.center())
                self.assertAlmostEqual(stepper.value(), expected)

    def test_appearance_changes_immediately_and_is_remembered(self):
        from PySide6.QtCore import QSettings, Qt
        from skyte_tools.video_downloader.desktop.window import DownloaderWindow

        hints = self.app.styleHints()
        self.addCleanup(hints.setColorScheme, Qt.ColorScheme.Unknown)
        appearance = self.window._appearance
        self.assertEqual(appearance.currentData(), "system")
        self.assertFalse(appearance.isVisible())
        self.window._settings_button.click()
        self.assertTrue(appearance.isVisible())
        url = "https://example.com/video"
        self.window._url.setText(url)

        appearance.setCurrentIndex(appearance.findData("dark"))
        dark = self.window.grab().toImage().pixelColor(5, 5)
        self.assertEqual(self.settings.value("appearance"), "dark")
        appearance.setCurrentIndex(appearance.findData("light"))
        light = self.window.grab().toImage().pixelColor(5, 5)
        self.assertLess(dark.lightness(), light.lightness())
        self.assertEqual(self.window._url.text(), url)

        self.settings.sync()
        reopened = DownloaderWindow(QSettings(self.settings_path, QSettings.Format.IniFormat))
        self.addCleanup(reopened.close)
        reopened.show()
        self.assertEqual(reopened._appearance.currentData(), "light")
        self.assertEqual(reopened.grab().toImage().pixelColor(5, 5), light)

        reopened._appearance.setCurrentIndex(reopened._appearance.findData("system"))
        expected = dark if hints.colorScheme() == Qt.ColorScheme.Dark else light
        self.assertEqual(reopened.grab().toImage().pixelColor(5, 5), expected)
        self.assertEqual(reopened._settings.value("appearance"), "system")

    def test_unrecognized_appearance_setting_falls_back_to_system(self):
        from skyte_tools.video_downloader.desktop.window import DownloaderWindow

        self.settings.setValue("appearance", "invalid")
        reopened = DownloaderWindow(self.settings)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened._appearance.currentData(), "system")

    def test_existing_speed_limit_remains_enabled(self):
        from skyte_tools.video_downloader.desktop.window import DownloaderWindow

        self.settings.setValue("speed_limit_mb", 2.4)
        with patch("skyte_tools.video_downloader.desktop.window.DownloadQueue.set_speed_limit") as apply_limit:
            reopened = DownloaderWindow(self.settings)
            self.addCleanup(reopened.close)
            self.assertTrue(reopened._speed_limit_enabled.isChecked())
            self.assertTrue(reopened._speed_limit.isEnabled())
            self.assertEqual(reopened._speed_limit.value(), 2.4)
            apply_limit.assert_called_once_with(2_400_000)

    def test_expired_selection_with_no_matching_source_never_publishes(self):
        body = b"\x00\x00\x00\x18ftypisom" + b"fixture"
        with TemporaryDirectory() as directory:
            fixture = Path(directory)
            self._configure_worker(fixture, {
                "/": ("text/html", b'<video src="/old.mp4"></video>'),
                "/old.mp4": ("video/mp4", body),
            })
            self.window._url.setText("http://page.example/")
            self.window._inspect.click()
            self._wait_until_idle()
            self.assertEqual(self.window._media.count(), 1)

            refreshed = fixture / "refreshed"
            refreshed.mkdir()
            self._configure_worker(refreshed, {
                "/": ("text/html", b'<video src="/replacement.mp4"></video>'),
                "/replacement.mp4": ("video/mp4", body),
            })
            destination = fixture / "result.mp4"
            self._enqueue(destination)
            self._wait_until_idle()
            self.assertIn("could not be matched", self._row_status())
            self.assertFalse(destination.exists())
            self.assertEqual(list(fixture.glob(".skyte-tools-*")), [])

    def test_suggests_filename_and_reports_progress_with_a_speed_limit(self):
        video = make_video("mp4") + (160_000).to_bytes(4, "big") + b"free" + b"x" * 159_992
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            self._configure_worker(folder, {
                "/": ("text/html", b'<title>Weekend clip</title><video src="http://media.example/video.mp4"></video>'),
                "/video.mp4": ("video/mp4", video),
            })
            self.window._folder.setText(directory)
            self.window._speed_limit_enabled.click()
            self.window._speed_limit.setValue(0.10)
            self.window._url.setText("http://page.example/")
            self.window._inspect.click()
            self._wait_until_idle()
            self.assertRegex(self.window._media.itemText(0), r"^\([\d.,]+ KB\) Weekend clip$")
            destination = folder / "Weekend clip.mp4"
            started = monotonic()
            self.assertEqual(self.window._filename.text(), destination.stem)
            self.window._download.click()
            self._wait_for(lambda: bool(self.window._table.item(0, 4).text()), "transfer ETA")
            self._wait_until_idle()
            self.assertGreaterEqual(monotonic() - started, len(video) / 100_000)
            self.assertEqual(destination.read_bytes(), video)

            cancelled = folder / "cancelled.mp4"
            self._enqueue(cancelled)
            self._wait_for(lambda: bool(self.window._queue._active), "started download")
            partial = Path(next(iter(self.window._queue._active.values())).command["stage"])
            deadline = monotonic() + 5
            while not partial.exists() and monotonic() < deadline:
                self.app.processEvents()
                sleep(0.01)
            self.assertTrue(partial.exists())
            self.window._table.selectRow(1)
            self.window._pause_download.click()
            self._wait_for(lambda: self._row_status(1) == "Paused", "download to pause before cancellation")
            self.window._cancel_download.click()
            self._wait_until_idle()
            self.assertEqual(self._row_status(), "Cancelled.")
            self.assertFalse(cancelled.exists())
            self.assertFalse(partial.parent.exists())

    def test_pause_resume_preserves_progress_and_queue_slot(self):
        from PySide6.QtTest import QTest

        video = make_video("mp4") + (240_000).to_bytes(4, "big") + b"free" + b"x" * 239_992
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            self._configure_worker(folder, {
                "/": ("text/html", b'<video src="/video.mp4"></video>'),
                "/video.mp4": ("video/mp4", video),
            })
            self._inspect_page("http://page.example/")
            self.window._speed_limit_enabled.setChecked(True)
            self.window._speed_limit.setValue(0.10)
            first = folder / "first.mp4"
            second = folder / "second.mp4"
            self._enqueue(first)
            self._wait_for(lambda: bool(self.window._table.item(0, 4).text()), "transfer progress")
            job = self.window._queue._active[0]
            stage = Path(job.command["stage"])
            self.assertTrue(self.window._pause_download.isEnabled())
            self.window._pause_download.click()
            self._wait_for(lambda: self._row_status(0) == "Paused", "download to pause")
            self.assertFalse(job.timer.isActive())
            self.assertEqual(self.window._pause_download.text(), "Resume")
            progress = self.window._table.item(0, 2).text()
            size = stage.stat().st_size
            self.assertGreater(size, 0)

            self._enqueue(second)
            QTest.qWait(350)
            self.assertEqual(stage.stat().st_size, size)
            self.assertEqual(self.window._table.item(0, 2).text(), progress)
            self.assertEqual(self._row_status(1), "Queued")
            self.assertFalse(self.window._pause_download.isEnabled())
            self.assertEqual(self.window._download_counts.text(), "0 running · 1 paused · 1 queued")

            self.window._table.selectRow(0)
            self.window._pause_download.click()
            self.assertTrue(job.timer.isActive())
            self.assertIs(self.window._queue._active[0], job)
            self.assertEqual(self._row_status(0), "Downloading…")
            self.window._speed_limit_enabled.setChecked(False)
            self._wait_until_idle()
            self.assertEqual(first.read_bytes(), video)
            self.assertEqual(second.read_bytes(), video)
            self.assertFalse(self.window._pause_download.isEnabled())
            self.assertEqual(list(folder.glob(".skyte-tools-*")), [])

    def test_prefers_fallback_mp4_for_the_site(self):
        body = make_video("mp4")
        token = base64.b64encode(b"https://cdn1.lewdteen.com/vid/deadbeef.vid").decode()[::-1]
        with TemporaryDirectory() as directory:
            fixture = Path(directory)
            self._configure_worker(fixture, {
                "/videos/abc/example/": ("text/html", b'<script type="application/ld+json">'
                                        b'{"@type":"VideoObject", "embedUrl":"https://cdn1.lewdteen.com/ts/abcdef/ts.m3u8"}'
                                        b"</script>"),
                "/videos/abc/example/fp.html": ("text/html", f"<script>var OLID = '{token}';</script>".encode()),
                "/vid/deadbeef.vid": ("application/octet-stream", body),
            })
            self.window._url.setText("https://lewdteen.com/videos/abc/example/")
            self.window._inspect.click()
            self._wait_until_idle()
            self.assertEqual(self.window._media.count(), 2, self.window._status.text())
            self.assertFalse(self.window._media.currentData()["hls"])

            destination = fixture / "result.mp4"
            self._enqueue(destination)
            self._wait_until_idle()
            self.assertEqual(self._row_status(), "Video saved.")
            self.assertEqual(destination.read_bytes(), body)

    @unittest.skipUnless(find_spec("av") and find_spec("m3u8"), "HLS dependencies are required")
    def test_find_and_save_hls_through_desktop_worker(self):
        import av

        with TemporaryDirectory() as directory:
            fixture = Path(directory)
            self._configure_worker(fixture, {
                "/": ("text/html", b'<script type="application/ld+json">'
                      b'{"@type":"VideoObject", "embedUrl":"http://media.example/video.m3u8"}</script>'),
                "/video.m3u8": ("application/vnd.apple.mpegurl",
                                b"#EXTM3U\n#EXTINF:0.1,\npart.ts\n#EXT-X-ENDLIST\n"),
                "/part.ts": ("video/mp2t", make_video("mpegts")),
            })
            self.window._url.setText("http://page.example/")
            self.window._inspect.click()
            self._wait_until_idle()
            self.assertIn("HLS → MP4", self.window._source_details.text(), self.window._status.text())

            destination = fixture / "result.mp4"
            self._enqueue(destination)
            self._wait_until_idle()
            self.assertEqual(self._row_status(), "Video saved.")
            with av.open(destination) as output:
                self.assertEqual(len(output.streams.video), 1)
                self.assertEqual(len(output.streams.audio), 1)
            self.assertEqual(list(fixture.glob(".skyte-tools-*")), [])

            raced_destination = fixture / "raced.mp4"
            self._on_worker_start = lambda: raced_destination.write_bytes(b"existing")
            self._enqueue(raced_destination)
            self._wait_until_idle()
            self.assertIn("already exists", self._row_status())
            self.assertEqual(raced_destination.read_bytes(), b"existing")
            self.assertEqual(list(fixture.glob(".skyte-tools-*")), [])

    def test_closing_cancels_the_worker_and_removes_partial_output(self):
        with TemporaryDirectory() as parent:
            destination = Path(parent) / "video.mp4"
            self._on_worker_start = self.window.close
            self.window._start_job({"action": "download"}, 10, "Testing shutdown", destination=destination)
            self._wait_until_idle()
            self.app.processEvents()
            self.assertFalse(self.window.isVisible())
            self.assertEqual(list(Path(parent).iterdir()), [])

    def test_failed_to_start_and_invalid_worker_results_do_not_publish(self):
        from skyte_tools.video_downloader.desktop.desktop_job import DesktopJob, JobResult

        with TemporaryDirectory() as parent:
            destination = Path(parent) / "video.mp4"
            for executable, arguments, message in (
                (str(Path(parent) / "missing.exe"), [], "Could not start"),
                (sys.executable, ["-c", "import sys; sys.stdin.buffer.readline(); print('garbage')"], "invalid result"),
            ):
                with self.subTest(message=message):
                    outcomes = []

                    def start(job):
                        job.completed.connect(lambda result: outcomes.append(result.message))
                        job.process.start(executable, arguments)

                    with patch.object(DesktopJob, "_start_process", start):
                        self.window._start_job({"action": "download"}, 10, "Testing", destination=destination)
                        self._wait_until_idle()
                    self.assertEqual(len(outcomes), 1)
                    self.assertIn(message, outcomes[0])
                    self.assertEqual(list(Path(parent).iterdir()), [])

            self.window._url.setText("http://127.0.0.1/")
            self.window._inspect.click()
            self._wait_until_idle()
            self.assertFalse(self.window._search_activity.isVisible())
            self.assertEqual(self.window._status.text(), "The destination resolves to a non-public address.")

            self.window._job_finished(JobResult(inspection={"media": [
                {"name": "Video", "extension": "/../outside.mp4", "filename": "Video/../outside.mp4"},
            ]}))
            self.assertEqual(self.window._media.count(), 0)
            self.assertFalse(self.window._download.isVisible())
            self.assertIn("invalid result", self.window._status.text())

    def test_download_timeout_tracks_inactivity_instead_of_total_runtime(self):
        from skyte_tools.video_downloader.desktop.desktop_job import DesktopJob

        with TemporaryDirectory() as parent:
            for active in (True, False):
                with self.subTest(active=active):
                    destination = Path(parent) / ("active.mp4" if active else "stalled.mp4")
                    script = """
import sys
from pathlib import Path
from time import sleep
for _ in range(8):
    print('progress {"received": 1}', file=sys.stderr, flush=True)
    sleep(0.25)
Path(sys.argv[1]).write_bytes(b"fixture")
print('{"downloaded": true}', flush=True)
""" if active else "from time import sleep; sleep(5)"

                    def start(job):
                        job.process.start(sys.executable, ["-c", script, job.command["stage"]])

                    with patch.object(DesktopJob, "_start_process", start):
                        self.window._start_job({"action": "download"}, 1, "Testing", destination=destination)
                        self._wait_until_idle()
                    if active:
                        self.assertEqual(destination.read_bytes(), b"fixture")
                    else:
                        self.assertIn("without progress", self.window._status.text())
                        self.assertFalse(destination.exists())
                    self.assertEqual(list(Path(parent).glob(".skyte-tools-*")), [])

    @unittest.skipUnless(WINDOWS_BROWSER, "Windows x64 containment is required")
    def test_containment_setup_failure_disables_browser_and_preserves_static_download(self):
        body = make_video("mp4")
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            self._configure_worker(folder, {
                "/": ("text/html", b'<video src="/video.mp4"></video>'),
                "/video.mp4": ("video/mp4", body),
            })
            commands = []

            def observe_inspection():
                if self.window._job is not None:
                    commands.append(dict(self.window._job.command))

            self._on_worker_start = observe_inspection
            with patch("skyte_tools.video_downloader.desktop.desktop_job.JobProcess", side_effect=OSError):
                self._inspect_page("http://page.example/")
            self.assertEqual(len(commands), 1)
            self.assertIs(commands[0]["browser"], False)
            destination = folder / "result.mp4"
            self._enqueue(destination)
            self._wait_until_idle()
            self.assertEqual(destination.read_bytes(), body)

    @unittest.skipUnless(WINDOWS_BROWSER and find_spec("playwright"), "Windows x64 and Playwright are required")
    def test_saves_video_discovered_by_the_real_browser(self):
        from tls_fixture import tls_fixture

        body = make_video("mp4")
        requested = []
        expired = False

        def replay(path, _headers):
            nonlocal expired
            requested.append(path)
            if path == "/":
                return (200, {"Content-Type": "text/html"}, b"<title>Dynamic fixture</title>"
                        b"<script>setTimeout(() => fetch('/stream?from=js'), 200)</script>")
            if path == "/stream?from=js":
                if expired:
                    expired = False
                    return 410, {}, b""
                return 200, {"Content-Type": "video/mp4"}, body
            return None

        with TemporaryDirectory() as directory, tls_fixture(replay) as address:
            fixture = Path(directory)
            self._configure_live_worker(fixture, address)
            self.window._url.setText("https://video.fixture/")
            self.window._inspect.click()
            inspection = Path(self.window._job.directory.name)
            self._wait_until_idle(seconds=INSPECT_SECONDS + 5)
            self.assertEqual(self.window._media.count(), 1, self.window._status.text())
            self.assertEqual(self.window._media.currentData()["recipe"]["strategy"], "browser")
            self.assertIn("Dynamic fixture", self.window._media.currentText())
            self.assertFalse(inspection.exists())
            expired = True
            destination = fixture / "result.mp4"
            self._enqueue(destination)
            self._wait_until_idle(seconds=INSPECT_SECONDS)
            self.assertEqual(self._row_status(), "Video saved.")
            self.assertEqual(destination.read_bytes(), body)
            self.assertGreaterEqual(requested.count("/stream?from=js"), 6)
            self.assertEqual(list(fixture.glob(".skyte-tools-*")), [])

    @unittest.skipUnless(WINDOWS_BROWSER and find_spec("playwright"), "Windows x64 and Playwright are required")
    def test_cancel_timeout_and_close_reap_chromium_before_job_cleanup(self):
        from tls_fixture import tls_fixture

        ready = Event()

        def replay(path, _headers):
            if path == "/":
                return 200, {"Content-Type": "text/html"}, b"<script>fetch('/chromium-ready')</script>"
            if path == "/chromium-ready":
                ready.set()
                return 204, {}, b""
            return None

        with TemporaryDirectory() as directory, tls_fixture(replay) as address:
            self._configure_live_worker(Path(directory), address)
            self.window._url.setText("https://video.fixture/")
            for action, message in (("cancel", "Cancelled."), ("timeout", "time limit"), ("close", "Cancelled.")):
                with self.subTest(action=action):
                    ready.clear()
                    self.window._inspect.click()
                    job = self.window._job
                    profile = Path(job.directory.name)
                    try:
                        self._wait_for(
                            lambda: ready.is_set() or self.window._job is not job,
                            "Chromium to execute the fixture script", seconds=INSPECT_SECONDS,
                        )
                        self.assertTrue(ready.is_set(), self.window._status.text())
                        self.assertIs(self.window._job, job)
                        self.assertGreaterEqual(job.process_tree.active(), 3)
                        if action == "cancel":
                            self.window._cancel.click()
                        elif action == "timeout":
                            job.timer.start(1)
                        else:
                            self.window.close()
                        self._wait_until_idle()
                        self.assertIn(message, self.window._status.text())
                        self.assertFalse(profile.exists(), self.window._status.text())
                        self.assertIsNone(job.process_tree._handle)
                        if action == "close":
                            self._wait_for(lambda: not self.window.isVisible(), "deferred close")
                    finally:
                        if self.window._job is job:
                            job.stop("Cancelled.")
                            self._wait_until_idle()

    def _configure_live_worker(self, fixture, address):
        (fixture / "sitecustomize.py").write_text(
            f"from tls_fixture import mapped_network\nnetwork = mapped_network({address!r})\nnetwork.__enter__()\n",
            encoding="utf-8",
        )
        self._use_fixture_environment(fixture)

    def _wait_until_idle(self, seconds=10):
        self._wait_for(
            lambda: self.window._job is None and self.window._queue.counts == (0, 0),
            "desktop jobs to settle",
            seconds,
        )

    def _wait_for(self, condition, message, seconds=10):
        deadline = monotonic() + seconds
        while not condition() and monotonic() < deadline:
            self.app.processEvents()
            sleep(0.01)
        self.assertTrue(condition(), f"{message}: {self.window._status.text()}")

    def _row_status(self, row=-1):
        if row == -1:
            row = self.window._table.rowCount() - 1
        return self.window._table.item(row, 1).text()

    def _inspect_page(self, url, *, has_media=True):
        self.window._url.setText(url)
        self.window._inspect.click()
        self._wait_for(lambda: self.window._job is None, "inspection to settle")
        self.assertEqual(self.window._media.count() > 0, has_media, self.window._status.text())

    def _enqueue(self, destination):
        self.assertEqual(self.window._extension.text(), destination.suffix)
        self.window._folder.setText(str(destination.parent))
        self.window._filename.setText(destination.stem)
        self.window._download.click()

    def test_running_downloads_share_the_total_speed_limit(self):
        body = make_video("mp4") + (160_000).to_bytes(4, "big") + b"free" + b"x" * 159_992
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            sources = ("first.mp4", "second.mp4")
            self._configure_worker(folder, {
                "/": ("text/html", b'<video src="/first.mp4"></video><video src="/second.mp4"></video>'),
                **{f"/{source}": ("video/mp4", body) for source in sources},
            }, gates=tuple(f"/{source}" for source in sources))
            self._inspect_page("http://page.example/")
            self.window._max_parallel.setValue(2)
            self.window._speed_limit_enabled.click()
            self.window._speed_limit.setValue(0.10)
            outputs = [folder / f"result-{i}.mp4" for i in range(2)]
            for index, output in enumerate(outputs):
                self.window._media.setCurrentIndex(index)
                self._enqueue(output)
            self._wait_for(
                lambda: all((folder / f"{source}.started").exists() for source in sources), "two active transfers",
            )
            started = monotonic()
            for source in sources:
                (folder / f"{source}.release").touch()
            self._wait_until_idle()
            self.assertGreaterEqual(monotonic() - started, 2 * len(body) / 100_000)
            self.assertEqual([output.read_bytes() for output in outputs], [body, body])

            self.window._speed_limit.setValue(0.01)
            output = folder / "unlimited.mp4"
            self._enqueue(output)
            self._wait_for(lambda: bool(self.window._table.item(2, 4).text()), "transfer in progress")
            self.window._speed_limit_enabled.click()
            self._wait_until_idle(seconds=5)
            self.assertEqual(output.read_bytes(), body)

    def test_fifo_backfill_cap_changes_and_reserved_paths(self):
        body = make_video("mp4")
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            routes = {}
            for name in "abcd":
                routes[f"/{name}"] = ("text/html", f'<video src="/{name}.mp4"></video>'.encode())
                routes[f"/{name}.mp4"] = ("video/mp4", body)
            self._configure_worker(folder, routes, gates=tuple(f"/{name}.mp4" for name in "abcd"))
            destinations = [folder / f"{name}.mp4" for name in "abcd"]
            self.assertEqual(self.window._download_counts.text(), "0 running · 0 queued")
            self._inspect_page("http://page.example/a")
            self._enqueue(destinations[0])
            self._enqueue(destinations[0])
            self.assertIn("already uses", self.window._status.text())
            for name, destination in zip("bcd", destinations[1:]):
                self._inspect_page(f"http://page.example/{name}")
                self._enqueue(destination)
            self._wait_for(lambda: (folder / "a.mp4.started").exists(), "first transfer")
            self.assertEqual(len(self.window._queue._active), 1)
            self.assertEqual(len(list(folder.glob(".skyte-tools-*"))), 1)
            self.assertEqual(self._row_status(1), "Queued")
            self.assertEqual(self.window._download_counts.text(), "1 running · 3 queued")

            self.window._max_parallel.setValue(2)
            self._wait_for(lambda: (folder / "b.mp4.started").exists(), "second transfer after raising cap")
            self.assertEqual(list(self.window._queue._active), [0, 1])
            self.assertEqual(len(list(folder.glob(".skyte-tools-*"))), 2)
            self.window._max_parallel.setValue(1)
            self.assertEqual(self.window._download_counts.text(), "2 running · 2 queued")
            (folder / "b.mp4.release").touch()
            self._wait_for(lambda: destinations[1].exists() and len(self.window._queue._active) == 1, "second finishes first")
            self.assertEqual(destinations[1].read_bytes(), body)
            self.assertFalse((folder / "c.mp4.started").exists())
            destinations[2].write_bytes(b"existing")
            (folder / "a.mp4.release").touch()
            self._wait_for(lambda: (folder / "d.mp4.started").exists(), "FIFO backfill past a destination race")
            self.assertEqual(destinations[0].read_bytes(), body)
            self.assertEqual(destinations[2].read_bytes(), b"existing")
            self.assertIn("already exists", self._row_status(2))
            self.assertFalse((folder / "c.mp4.started").exists())
            (folder / "d.mp4.release").touch()
            self._wait_until_idle()
            self.assertEqual(destinations[3].read_bytes(), body)
            self.assertEqual(self.window._table.item(3, 2).text(), "100%")
            self._wait_for(lambda: self.window._download_counts.text() == "0 running · 0 queued", "idle counts")
            self.assertEqual(list(folder.glob(".skyte-tools-*")), [])

    def test_cancel_selected_and_close_multiple_workers(self):
        body = make_video("mp4")
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            self._configure_worker(folder, {
                "/": ("text/html", b'<video src="/video.mp4"></video>'),
                "/video.mp4": ("video/mp4", body),
                "/waiting": ("text/html", b"<title>Waiting</title>"),
            }, gates=("/video.mp4", "/waiting"))
            self._inspect_page("http://page.example/")
            self.window._max_parallel.setValue(2)
            for i in range(5):
                self._enqueue(folder / f"result-{i}.mp4")
            self._wait_for(
                lambda: len(self.window._queue._active) == 2 and (folder / "video.mp4.started").exists(),
                "parallel transfer",
            )
            self.window._table.selectRow(2)
            self.window._cancel_download.click()
            self.assertEqual(self._row_status(2), "Cancelled.")
            self.window._table.selectRow(0)
            self.window._cancel_download.click()
            self._wait_for(lambda: list(self.window._queue._active) == [1, 3], "only cancelled slot is refilled")
            self.assertEqual(self._row_status(0), "Cancelled.")
            self.window._url.setText("http://page.example/waiting")
            self.window._inspect.click()
            self._wait_for(lambda: (folder / "waiting.started").exists(), "independent inspection")
            self.assertEqual(self.window._download_counts.text(), "2 running · 1 queued")
            self.window.close()
            self._wait_until_idle()
            self._wait_for(lambda: not self.window.isVisible(), "deferred close")
            self.assertEqual([self._row_status(i) for i in range(5)], ["Cancelled."] * 5)
            self.assertEqual(self.window._status.text(), "Cancelled.")
            self.assertEqual(self.window._download_counts.text(), "0 running · 0 queued")
            self.assertEqual(list(folder.glob("result-*.mp4")), [])
            self.assertEqual(list(folder.glob(".skyte-tools-*")), [])

    def test_finished_actions_follow_row_identity_after_removal(self):
        body = make_video("mp4")
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            saved = folder / "space # and %"
            saved.mkdir()
            self._configure_worker(folder, {
                "/": ("text/html", b'<video src="/video.mp4"></video>'),
                "/video.mp4": ("video/mp4", body),
            })
            self._inspect_page("http://page.example/")
            output = saved / "completed.mp4"
            self._enqueue(output)
            self._wait_until_idle()
            self.window._folder.setText(directory)
            self.window._table.selectRow(0)
            self.assertTrue(self.window._open_folder.isEnabled())
            with patch("skyte_tools.video_downloader.desktop.window.QDesktopServices.openUrl", return_value=True) as launch:
                self.window._open_folder.click()
                self.assertTrue(Path(launch.call_args.args[0].toLocalFile()).samefile(saved))
            with patch("skyte_tools.video_downloader.desktop.window.QDesktopServices.openUrl", return_value=False):
                self.window._open_folder.click()
            self.assertEqual(self.window._queue_status.text(), "Could not open the saved download folder.")

            self._configure_worker(folder, {
                "/": ("text/html", b'<video src="/video.mp4"></video>'),
                "/video.mp4": ("video/mp4", body),
            }, gates=("/video.mp4",))
            self._enqueue(folder / "cancelled.mp4")
            self.window._table.selectRow(1)
            self.window._cancel_download.click()
            pending = folder / "next.mp4"
            self._enqueue(folder / "running.mp4")
            self._enqueue(pending)
            self._wait_for(lambda: (folder / "video.mp4.started").exists(), "running download")
            self.assertFalse(self.window._open_folder.isEnabled())
            self.window._table.selectRow(2)
            self.window._clear_finished.click()
            self.assertEqual(self.window._table.rowCount(), 2)
            self.assertEqual(self.window._table.item(0, 0).text(), "running.mp4")
            self.assertEqual(self.window._table.item(1, 0).text(), "next.mp4")
            self.assertEqual(self.window._selected_row_id(), 2)
            self.assertFalse(self.window._clear_finished.isEnabled())
            self.window._cancel_download.click()
            (folder / "video.mp4.release").touch()
            self._wait_until_idle()
            self.assertIn("Cancelled", self._row_status(0))
            self.assertEqual(output.read_bytes(), body)
            self.assertEqual(pending.read_bytes(), body)

    def _configure_worker(self, fixture, routes, *, gates=(), responses=None):
        (fixture / "sitecustomize.py").write_text(
            f"""
import re
import socket
import ssl
from pathlib import Path
from time import monotonic, sleep
from http_fixture import FixtureSocket, resolved_ipv4, response_bytes

routes = {routes!r}
gates = {gates!r}
responses = {(responses or {})!r}
folder = Path({str(fixture)!r})

class RoutedSocket(FixtureSocket):
    def makefile(self, mode):
        path = self.request.split(b" ", 2)[1].decode("ascii")
        if path not in routes:
            self.response.write(response_bytes({{}}, status="404 Not Found"))
            self.response.seek(0)
            return super().makefile(mode)
        if path in gates and self.request.startswith(b"GET "):
            name = Path(path).name
            (folder / (name + ".started")).touch()
            deadline = monotonic() + 15
            while not (folder / (name + ".release")).exists() and monotonic() < deadline:
                sleep(0.01)
        kind, body = routes[path]
        status, extra = responses.get(path, ("200 OK", {{}}))
        headers = {{"Content-Type": kind, **extra}}
        requested = re.search(br"(?im)^range: bytes=([0-9]+)-([0-9]+)", self.request)
        if requested:
            start, end = map(int, requested.groups())
            total = len(body)
            end = min(end, total - 1)
            headers.update({{"Content-Range": f"bytes {{start}}-{{end}}/{{total}}", "ETag": '"fixture-version"'}})
            body = body[start:end+1]
            status = "206 Partial Content"
        headers["Content-Length"] = str(len(body))
        self.response.write(response_bytes(headers, body, status))
        self.response.seek(0)
        return super().makefile(mode)

def resolve(host, port, *, type):
    return [resolved_ipv4("93.184.216.34", port)]

def connect(address, *, timeout):
    return RoutedSocket(b"")

class FixtureTls:
    def wrap_socket(self, transport, *, server_hostname):
        return transport

socket.getaddrinfo = resolve
socket.create_connection = connect
ssl.create_default_context = lambda *, cafile=None: FixtureTls()
ssl.SSLContext = lambda protocol: FixtureTls()
""",
            encoding="utf-8",
        )
        self._use_fixture_environment(fixture)

    def _use_fixture_environment(self, fixture):
        from PySide6.QtCore import QProcessEnvironment

        environment = QProcessEnvironment.systemEnvironment()
        test_path = Path(__file__).resolve().parents[2]
        paths = [str(fixture), str(test_path), environment.value("PYTHONPATH")]
        environment.insert("PYTHONPATH", os.pathsep.join(path for path in paths if path))
        self._worker_environment = environment
