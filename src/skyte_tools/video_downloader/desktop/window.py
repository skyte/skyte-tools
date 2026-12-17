"""Qt Widgets frontend for video discovery and queued downloads."""

from collections import Counter
from dataclasses import dataclass
from html import escape
from math import ceil
from pathlib import Path
from urllib.parse import urlsplit

from PySide6.QtCore import QSettings, QStandardPaths, QTimer, Qt, QUrl, QVariantAnimation
from PySide6.QtGui import (
    QCloseEvent, QDesktopServices, QGuiApplication, QHideEvent, QPaintEvent, QPainter, QShowEvent,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from skyte_tools.crawler.public_http import MAX_URL_LENGTH

from .. import DownloadError
from ..filename import filename_error, safe_filename_stem
from ..job_policy import INSPECT_SECONDS, MAX_RATE, MB_BYTES, MIN_RATE, WINDOWS_BROWSER
from ..local_file import LocalImport
from .appearance import ProgressDelegate, style_window, update_style
from .browser_handoff import BrowserHandoff
from .desktop_job import DesktopJob, JobResult, PauseState
from .queue import DownloadQueue, DownloadRequest


_DEFAULT_SPEED_LIMIT_MB = 5.0
_APPEARANCE_SCHEMES = {
    "system": Qt.ColorScheme.Unknown,
    "light": Qt.ColorScheme.Light,
    "dark": Qt.ColorScheme.Dark,
}


class _SearchActivityBar(QProgressBar):
    def __init__(self) -> None:
        super().__init__()
        self.setRange(0, 0)
        self.setTextVisible(False)
        self.setAccessibleName("Video search in progress")
        self.setFixedHeight(4)

        self._animation = QVariantAnimation(self)
        self._animation.setDuration(2_000)
        self._animation.setLoopCount(-1)
        self._animation.setKeyValues([(0.0, 0.0), (0.5, 1.0), (1.0, 0.0)])
        self._animation.valueChanged.connect(lambda _: self.update())

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._animation.start()

    def hideEvent(self, event: QHideEvent) -> None:
        self._animation.stop()
        super().hideEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        segment_width = max(1, self.width() // 5)
        offset = round(self._animation.currentValue() * (self.width() - segment_width))
        with QPainter(self) as painter:
            palette = self.window().palette()
            painter.fillRect(self.rect(), palette.midlight())
            painter.fillRect(offset, 0, segment_width, self.height(), palette.link())


@dataclass
class DownloadRow:
    item: QTableWidgetItem
    local: bool = False
    finished: bool = False
    saved_parent: Path | None = None


class DownloaderWindow(QWidget):
    def __init__(self, settings: QSettings | None = None) -> None:
        super().__init__()
        self.setWindowTitle("Skyte Video Downloader")
        self.setObjectName("downloaderWindow")
        self.resize(940, 700)
        self._job: DesktopJob | None = None
        self._inspection_stale = False
        self._challenged_url: str | None = None
        self._browser_opened = False
        self._local_import: LocalImport | None = None
        self._handoff = BrowserHandoff(self._offer_browser_file, self) if WINDOWS_BROWSER else None
        self._closing = False
        self._rows: dict[int, DownloadRow] = {}
        self._next_row_id = 0
        self._settings = settings if settings is not None else QSettings("Skyte Tools", "Video Downloader")
        self._appearance = QComboBox()
        self._appearance.setMinimumWidth(120)
        for appearance in _APPEARANCE_SCHEMES:
            self._appearance.addItem(appearance.capitalize(), appearance)
        saved_appearance = self._settings.value("appearance", "system", type=str)
        self._appearance.setCurrentIndex(max(0, self._appearance.findData(saved_appearance)))

        self._url = QLineEdit()
        self._url.setMaxLength(MAX_URL_LENGTH + 1)
        self._url.setPlaceholderText("https://")
        self._url.setClearButtonEnabled(True)
        self._inspect = QPushButton("Find videos")
        self._open_browser = QPushButton("Open in &browser")
        self._use_public_link = QPushButton("Use public download &link")
        self._import_file = QPushButton("&Import downloaded file")
        self._pair_browser = QPushButton("&Pair browser extension")
        self._copy_pairing = QPushButton("&Copy pairing code")
        self._cancel_pairing = QPushButton("Cancel pairin&g")
        self._update_pairing_actions()
        self._media = QComboBox()
        self._media.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._media.setMinimumContentsLength(12)
        self._source_details = QLabel()
        self._source_details.setTextFormat(Qt.TextFormat.PlainText)
        self._source_details.setWordWrap(True)
        self._source_details.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._source_details.setProperty("muted", True)
        self._filename = QLineEdit()
        self._extension = QLabel()
        self._extension.setTextFormat(Qt.TextFormat.PlainText)
        self._extension.setProperty("muted", True)
        self._download = QPushButton("Add to downloads")
        self._cancel = QPushButton("Cancel search")
        self._pause_download = QPushButton("Pause")
        self._cancel_download = QPushButton("Cancel download")
        self._open_folder = QPushButton("Open folder")
        self._clear_finished = QPushButton("Clear finished")
        self._table = QTableWidget(0, 5)
        self._table.setHorizontalHeaderLabels(("File", "Status", "Progress", "Speed", "ETA"))
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setAccessibleName("Downloads")
        self._table.setAlternatingRowColors(True)
        self._table.setShowGrid(False)
        self._table.setWordWrap(False)
        self._table.setMinimumHeight(124)
        self._table.verticalHeader().hide()
        self._table.verticalHeader().setDefaultSectionSize(38)
        header = self._table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setSectionResizeMode(header.ResizeMode.Interactive)
        for column, width in enumerate((330, 158, 196, 94, 66)):
            self._table.setColumnWidth(column, width)
        self._table.setItemDelegateForColumn(2, ProgressDelegate(self._table))
        self._status = self._feedback_label()
        self._queue_status = self._feedback_label()
        self._search_activity = _SearchActivityBar()

        self._folder = QLineEdit(str(self._default_folder()))
        self._folder.setReadOnly(True)
        self._folder.textChanged.connect(self._set_folder_presentation)
        self._set_folder_presentation(self._folder.text())
        self._browse = QPushButton("Change…")
        self._browse.setAccessibleName("Change download folder")
        saved_speed = self._settings.value("speed_limit_mb", 0.0, type=float)
        self._speed_limit_enabled = QCheckBox("Limit total download &speed")
        self._speed_limit_enabled.setChecked(
            self._settings.value("speed_limit_enabled", saved_speed > 0, type=bool),
        )
        self._speed_limit = QDoubleSpinBox()
        self._speed_limit.setDecimals(2)
        self._speed_limit.setRange(MIN_RATE / MB_BYTES, MAX_RATE / MB_BYTES)
        self._speed_limit.setSingleStep(0.1)
        self._speed_limit.setSuffix(" MB/s")
        self._speed_limit.setAccessibleName("Total download speed limit")
        self._speed_limit.setValue(saved_speed if saved_speed > 0 else _DEFAULT_SPEED_LIMIT_MB)
        self._max_parallel = QSpinBox()
        self._max_parallel.setRange(1, 4)
        self._max_parallel.setKeyboardTracking(False)
        try:
            cap = int(self._settings.value("max_parallel_downloads", "1", type=str))
        except (TypeError, ValueError):
            cap = 1
        self._max_parallel.setValue(cap if 1 <= cap <= 4 else 1)
        self._queue = DownloadQueue(self._max_parallel.value(), self)
        self._queue.set_speed_limit(self._effective_speed_limit())
        self._queue.changed.connect(self._queue_changed)
        self._queue.started.connect(lambda row_id: self._set_row(row_id, self._running_status(row_id)))
        self._queue.cancelling.connect(lambda row_id: self._set_row(row_id, "Cancelling…"))
        self._queue.pause_changed.connect(self._show_download_pause)
        self._queue.progress.connect(self._show_download_progress)
        self._queue.completed.connect(self._finish_download)
        self._download_counts = QLabel()
        self._download_counts.setTextFormat(Qt.TextFormat.PlainText)
        self._download_counts.setProperty("muted", True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 18, 24, 20)
        layout.setSpacing(14)
        layout.addWidget(self._build_source_card())
        layout.addWidget(self._build_downloads_card(), 1)

        self._url.textChanged.connect(self._url_changed)
        self._url.returnPressed.connect(self._find_videos)
        self._inspect.clicked.connect(self._find_videos)
        self._open_browser.clicked.connect(self._open_challenged_page)
        self._use_public_link.clicked.connect(self._inspect_public_link)
        self._import_file.clicked.connect(self._choose_local_file)
        self._pair_browser.clicked.connect(self._pair_browser_extension)
        self._copy_pairing.clicked.connect(self._copy_pairing_code)
        self._cancel_pairing.clicked.connect(self._cancel_browser_pairing)
        if self._handoff is not None:
            self._handoff.invitation_closed.connect(self._update_pairing_actions)
        self._media.currentIndexChanged.connect(self._show_source_details)
        self._filename.returnPressed.connect(self._save_video)
        self._download.clicked.connect(self._save_video)
        self._browse.clicked.connect(self._choose_folder)
        self._appearance.currentIndexChanged.connect(self._save_appearance)
        self._speed_limit_enabled.toggled.connect(self._set_speed_limit)
        self._speed_limit.valueChanged.connect(self._set_speed_limit)
        self._cancel.clicked.connect(lambda: self._stop_job("Cancelled."))
        self._pause_download.clicked.connect(lambda: self._queue.toggle_pause(self._selected_row_id()))
        self._cancel_download.clicked.connect(self._cancel_selected)
        self._open_folder.clicked.connect(self._open_selected_folder)
        self._clear_finished.clicked.connect(self._clear_finished_rows)
        self._table.itemSelectionChanged.connect(self._update_download_actions)
        self._table.itemSelectionChanged.connect(lambda: self._queue_status.hide())
        self._max_parallel.valueChanged.connect(self._set_parallel_limit)
        tab_order = (
            self._url, self._inspect, self._cancel, self._open_browser, self._use_public_link, self._import_file,
            self._pair_browser, self._copy_pairing, self._cancel_pairing,
            self._media, self._filename, self._folder, self._browse,
            self._download, self._settings_button, self._appearance, self._speed_limit_enabled, self._speed_limit,
            self._max_parallel, self._table, self._open_folder, self._pause_download, self._cancel_download,
            self._clear_finished,
        )
        for first, second in zip(tab_order, tab_order[1:]):
            QWidget.setTabOrder(first, second)
        self._set_busy(False)
        self._queue_changed()
        QGuiApplication.styleHints().colorSchemeChanged.connect(self._apply_color_scheme)
        self._update_appearance()
        self._url.setFocus()

    def _save_appearance(self) -> None:
        self._settings.setValue("appearance", self._appearance.currentData())
        self._update_appearance()

    def _update_appearance(self) -> None:
        hints = QGuiApplication.styleHints()
        hints.setColorScheme(_APPEARANCE_SCHEMES[self._appearance.currentData()])
        self._apply_color_scheme(hints.colorScheme())

    def _apply_color_scheme(self, system_scheme: Qt.ColorScheme) -> None:
        preferred = _APPEARANCE_SCHEMES[self._appearance.currentData()]
        style_window(self, system_scheme if preferred == Qt.ColorScheme.Unknown else preferred)

    @staticmethod
    def _feedback_label() -> QLabel:
        label = QLabel()
        label.setObjectName("feedback")
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.hide()
        return label

    @staticmethod
    def _set_feedback(label: QLabel, message: str, *, error: bool = False) -> None:
        label.setText(message)
        update_style(label, "error", error)
        label.setVisible(bool(message))

    @staticmethod
    def _field_label(text: str, buddy: QWidget) -> QLabel:
        label = QLabel(text)
        label.setProperty("fieldLabel", True)
        label.setBuddy(buddy)
        return label

    @staticmethod
    def _card() -> tuple[QFrame, QVBoxLayout]:
        frame = QFrame()
        frame.setObjectName("card")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(18, 15, 18, 15)
        layout.setSpacing(9)
        return frame, layout

    def _build_source_card(self) -> QFrame:
        card, layout = self._card()
        layout.addWidget(self._field_label("&Page or video URL", self._url))
        url_row = QHBoxLayout()
        url_row.addWidget(self._url, 1)
        url_row.addWidget(self._inspect)
        url_row.addWidget(self._cancel)
        layout.addLayout(url_row)
        layout.addWidget(self._search_activity)

        self._source_options = QWidget()
        options = QHBoxLayout(self._source_options)
        options.setContentsMargins(0, 0, 0, 0)
        options.setSpacing(16)
        source = QVBoxLayout()
        self._source_label = self._field_label("&Video source", self._media)
        source.addWidget(self._source_label)
        source.addWidget(self._media)
        source.addWidget(self._source_details)
        options.addLayout(source, 1)
        name = QVBoxLayout()
        name.addWidget(self._field_label("File &name", self._filename))
        filename_row = QHBoxLayout()
        filename_row.addWidget(self._filename, 1)
        filename_row.addWidget(self._extension)
        name.addLayout(filename_row)
        name.addStretch()
        options.addLayout(name, 1)
        layout.addWidget(self._source_options)

        folder_row = QHBoxLayout()
        folder_row.addWidget(self._field_label("&Download folder", self._folder))
        folder_row.addWidget(self._folder, 1)
        folder_row.addWidget(self._browse)
        folder_row.addWidget(self._download)
        layout.addLayout(folder_row)
        layout.addWidget(self._status)
        self._browser_actions = QHBoxLayout()
        self._browser_actions.addWidget(self._open_browser)
        self._browser_actions.addWidget(self._use_public_link)
        self._browser_actions.addWidget(self._import_file)
        self._browser_actions.addStretch()
        layout.addLayout(self._browser_actions)
        pairing = QHBoxLayout()
        pairing.addWidget(self._pair_browser)
        pairing.addWidget(self._copy_pairing)
        pairing.addWidget(self._cancel_pairing)
        pairing.addStretch()
        layout.addLayout(pairing)
        return card

    def _build_downloads_card(self) -> QFrame:
        card, layout = self._card()
        header = QHBoxLayout()
        heading = QLabel("Downloads")
        heading.setObjectName("sectionHeading")
        header.addWidget(heading, 1)
        header.addWidget(self._download_counts)
        self._settings_button = QPushButton("Settings")
        self._settings_button.setCheckable(True)
        header.addWidget(self._settings_button)
        layout.addLayout(header)

        settings = QWidget()
        settings_layout = QVBoxLayout(settings)
        settings_layout.setContentsMargins(0, 0, 0, 0)
        settings_layout.setSpacing(8)
        appearance_row = QHBoxLayout()
        appearance_row.addWidget(self._field_label("&Appearance", self._appearance))
        appearance_row.addWidget(self._appearance)
        appearance_row.addStretch()
        settings_layout.addLayout(appearance_row)

        controls = QHBoxLayout()
        controls.setSpacing(10)
        controls.addWidget(self._speed_limit_enabled)
        controls.addWidget(self._speed_limit)
        controls.addSpacing(15)
        controls.addWidget(self._field_label("&Max parallel downloads", self._max_parallel))
        controls.addWidget(self._max_parallel)
        controls.addStretch()
        settings_layout.addLayout(controls)
        layout.addWidget(settings)
        settings.hide()
        self._settings_button.toggled.connect(settings.setVisible)

        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        title = QLabel("No downloads yet")
        title.setObjectName("emptyDownloads")
        description = QLabel("Find a video above to add your first download.")
        description.setProperty("muted", True)
        empty_layout.addStretch()
        for label in (title, description):
            empty_layout.addWidget(label, alignment=Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addStretch()
        self._download_list = QStackedWidget()
        self._download_list.addWidget(empty)
        self._download_list.addWidget(self._table)
        layout.addWidget(self._download_list, 1)

        self._row_actions = QWidget()
        actions = QHBoxLayout(self._row_actions)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.addWidget(self._open_folder)
        actions.addWidget(self._pause_download)
        actions.addWidget(self._cancel_download)
        actions.addStretch()
        actions.addWidget(self._clear_finished)
        layout.addWidget(self._row_actions)
        layout.addWidget(self._queue_status)
        return card

    def _default_folder(self) -> Path:
        saved = self._settings.value("download_folder", "", type=str)
        if saved and Path(saved).is_dir():
            return Path(saved)
        default = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        return Path(default) if default and Path(default).is_dir() else Path.home()

    def _choose_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Default download folder", self._folder.text())
        if path:
            self._folder.setText(path)
            self._settings.setValue("download_folder", path)

    def _set_folder_presentation(self, path: str) -> None:
        self._folder.setToolTip(f"<qt>{escape(path)}</qt>")
        self._folder.setCursorPosition(len(path))

    def _url_changed(self) -> None:
        if self._job is not None:
            self._inspection_stale = True
        self._clear_browser_actions()
        self._clear_sources()
        self._set_feedback(self._status, "")
        self._set_busy(self._job is not None)

    def _clear_browser_actions(self) -> None:
        self._challenged_url = None
        self._browser_opened = False
        self._open_browser.hide()
        self._use_public_link.hide()
        self._import_file.hide()
        if self._handoff is not None:
            self._handoff.close()
        self._update_pairing_actions()

    def _clear_sources(self) -> None:
        self._local_import = None
        self._media.clear()
        self._show_source_details(self._media.currentIndex())

    @staticmethod
    def _browser_url(url: str) -> QUrl:
        parsed = QUrl(url, QUrl.ParsingMode.StrictMode)
        if (
            parsed.isValid() and parsed.scheme() == "https" and parsed.host()
            and "@" not in parsed.authority() and parsed.port() in (-1, 443)
        ):
            return parsed
        return QUrl()

    def _open_challenged_page(self) -> None:
        if self._closing or self._job is not None or self._challenged_url != self._url.text().strip():
            return
        url = self._browser_url(self._challenged_url)
        if url.isEmpty() or not QDesktopServices.openUrl(url):
            self._set_feedback(self._status, "Could not open the default browser.", error=True)
            return
        self._browser_opened = True
        self._use_public_link.show()
        self._import_file.show()
        self._update_pairing_actions()
        self._set_feedback(self._status, "Complete verification in your browser.")

    def _inspect_public_link(self) -> None:
        if not self._browser_opened:
            return
        url, accepted = QInputDialog.getText(self, "Use public download link", "Public download URL")
        if accepted and self._browser_opened and (url := url.strip()):
            if len(url) > MAX_URL_LENGTH:
                self._set_feedback(self._status, "The public download URL is too long.", error=True)
                return
            self._url.setText(url)
            self._find_videos()

    def _choose_local_file(self) -> None:
        if not self._browser_opened:
            return
        folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        path, _ = QFileDialog.getOpenFileName(self, "Import downloaded file", folder, "Videos (*.mp4 *.webm)")
        if path and self._browser_opened:
            try:
                source = LocalImport.from_path(path)
                size = source.metadata().st_size
            except DownloadError as error:
                self._set_feedback(self._status, str(error), error=True)
            else:
                self._offer_local_file(source, size)

    def _update_pairing_actions(self) -> None:
        available = self._browser_opened and self._handoff is not None
        paired = available and self._handoff.code is not None
        self._pair_browser.setVisible(available and not paired)
        self._copy_pairing.setVisible(paired)
        self._cancel_pairing.setVisible(paired)

    def _pair_browser_extension(self) -> None:
        if not self._browser_opened or self._handoff is None:
            return
        if not self._handoff.start():
            self._set_feedback(self._status, "Could not start browser pairing.", error=True)
            return
        self._update_pairing_actions()
        self._set_feedback(self._status, "Copy the pairing code into the Skyte browser extension.")
        self._copy_pairing.setFocus()

    def _copy_pairing_code(self) -> None:
        if self._handoff is not None and (code := self._handoff.code) is not None:
            QGuiApplication.clipboard().setText(code)
            self._set_feedback(self._status, "Pairing code copied. Choose your download in the browser extension.")

    def _cancel_browser_pairing(self) -> None:
        if self._handoff is not None:
            self._handoff.close()
            self._set_feedback(self._status, "Browser pairing cancelled.")

    def _offer_browser_file(self, source: LocalImport, size: int) -> bool:
        if self._local_import is not None:
            return False
        return self._offer_local_file(source, size)

    def _offer_local_file(self, source: LocalImport, size: int) -> bool:
        if self._closing or self._job is not None or not self._browser_opened:
            return False
        self._media.clear()
        self._local_import = source
        self._source_label.setText("Downloaded file")
        self._source_label.setBuddy(self._filename)
        self._source_details.setText(f"{source.path.name} · {_format_size(size)}")
        self._extension.setText(source.extension)
        self._filename.setAccessibleDescription(f"File extension {source.extension}")
        self._filename.setText(safe_filename_stem(source.path.stem) or "Video")
        self._set_busy(False)
        self._set_feedback(self._status, "Review the file name and folder, then add the file to downloads.")
        self._filename.setFocus()
        return True

    def _show_source_details(self, index: int) -> None:
        candidate = self._media.itemData(index) if index >= 0 else None
        details = self._format_source_details(candidate) if candidate is not None else ""
        self._source_details.setText(details)
        self._media.setAccessibleDescription(details)
        tooltip = self._media.itemData(index, Qt.ItemDataRole.ToolTipRole) if index >= 0 else None
        self._media.setToolTip(tooltip or "")
        extension = candidate["extension"] if candidate is not None else ""
        self._extension.setText(extension)
        self._filename.setAccessibleDescription(f"File extension {extension}" if extension else "")
        if candidate is None:
            self._filename.setText("")
        elif not self._filename.isModified():
            self._filename.setText(candidate["filename"].removesuffix(extension))

    @staticmethod
    def _format_source_details(candidate: dict) -> str:
        host = urlsplit(candidate["url"]).hostname
        format_label = "HLS → MP4" if candidate["hls"] else candidate["extension"].lstrip(".").upper()
        size_text = "Size unknown" if candidate["size"] is None else ""
        return " · ".join(part for part in (format_label, size_text, host) if part)

    def _set_busy(self, busy: bool) -> None:
        composing = not busy and not self._closing
        searching = self._job is not None and self._job.command["action"] == "inspect"
        has_source = composing and (self._local_import is not None or self._media.count() > 0)
        self._media.setVisible(self._local_import is None)
        if self._local_import is None:
            self._source_label.setText("&Video source")
            self._source_label.setBuddy(self._media)
        self._search_activity.setVisible(searching and not self._closing)
        self._url.setEnabled(composing)
        self._inspect.setVisible(not searching)
        self._inspect.setEnabled(composing and bool(self._url.text().strip()))
        self._source_options.setVisible(has_source)
        self._download.setVisible(has_source)
        self._settings_button.setEnabled(not self._closing)
        self._appearance.setEnabled(not self._closing)
        self._browse.setEnabled(not self._closing)
        self._speed_limit_enabled.setEnabled(not self._closing)
        self._update_speed_limit_editor()
        self._max_parallel.setEnabled(not self._closing)
        self._cancel.setVisible(searching)
        self._cancel.setEnabled(searching and not self._closing)
        self._update_download_actions()

    def _find_videos(self) -> None:
        url = self._url.text().strip()
        if self._closing or self._job is not None or not url:
            return
        self._clear_browser_actions()
        self._inspection_stale = False
        self._clear_sources()
        self._start_job({"action": "inspect", "url": url}, INSPECT_SECONDS + 5, "Looking for videos…")

    def _save_video(self) -> None:
        candidate = self._media.currentData()
        local = self._local_import
        if self._closing or self._job is not None or (local is None and candidate is None):
            return
        extension = local.extension if local is not None else candidate["extension"]
        stem = self._filename.text()
        if self._filename.isModified() and stem.lower().endswith(extension):
            stem = stem[:-len(extension)]
        if error := filename_error(stem, extension):
            self._set_feedback(self._status, error, error=True)
            self._filename.setFocus()
            return
        try:
            selected = (Path(self._folder.text()) / (stem + extension)).absolute()
            parent = selected.parent.resolve(strict=True)
            if not parent.is_dir():
                raise NotADirectoryError
            destination = parent / selected.name
            if destination.exists() or destination.is_symlink():
                self._set_feedback(self._status, "A file already exists there. Choose another name.", error=True)
                self._filename.setFocus()
                return
        except (OSError, RuntimeError):
            self._set_feedback(self._status, "Could not access the download folder. Choose another folder.", error=True)
            return
        source = local if local is not None else candidate["recipe"]
        request = DownloadRequest(self._next_row_id, source, selected, destination)
        if not self._queue.enqueue(request):
            self._set_feedback(self._status, "A download already uses that file name. Choose another name.", error=True)
            self._filename.setFocus()
            return
        if self._filename.text() != stem:
            self._filename.setText(stem)
            self._filename.setModified(True)
        self._set_feedback(self._status, "")
        self._next_row_id += 1
        self._add_download_row(request)
        if local is not None:
            self._clear_sources()
            self._set_busy(False)

    def _start_job(self, command: dict, seconds: int, message: str, *, destination: Path | None = None) -> None:
        job = DesktopJob(command, seconds, self, destination=destination)
        self._job = job
        job.completed.connect(self._job_finished)
        self._set_busy(True)
        self._set_feedback(self._status, message)
        job.start()

    def _stop_job(self, message: str) -> None:
        if self._job is not None:
            self._cancel.setEnabled(False)
            self._job.stop(message)

    def _set_parallel_limit(self, cap: int) -> None:
        self._settings.setValue("max_parallel_downloads", cap)
        self._queue.set_limit(cap)

    def _effective_speed_limit(self) -> int:
        return round(self._speed_limit.value() * MB_BYTES) if self._speed_limit_enabled.isChecked() else 0

    def _update_speed_limit_editor(self) -> None:
        self._speed_limit.setEnabled(not self._closing and self._speed_limit_enabled.isChecked())

    def _set_speed_limit(self) -> None:
        self._settings.setValue("speed_limit_enabled", self._speed_limit_enabled.isChecked())
        self._settings.setValue("speed_limit_mb", self._speed_limit.value())
        self._update_speed_limit_editor()
        self._queue.set_speed_limit(self._effective_speed_limit())

    def _queue_changed(self) -> None:
        active, queued = self._queue.counts
        paused = self._queue.paused_count
        pause_count = f" · {paused} paused" if paused else ""
        self._download_counts.setText(f"{active - paused} running{pause_count} · {queued} queued")
        self._update_download_actions()

    def _add_download_row(self, request: DownloadRequest) -> None:
        row = self._table.rowCount()
        self._table.insertRow(row)
        values = (request.destination.name, "Queued", "", "", "")
        for column, value in enumerate(values):
            self._table.setItem(row, column, QTableWidgetItem(value))
        item = self._table.item(row, 0)
        item.setData(Qt.ItemDataRole.UserRole, request.row_id)
        item.setToolTip(f"<qt>{escape(request.destination.name)}</qt>")
        self._rows[request.row_id] = DownloadRow(item, local=isinstance(request.source, LocalImport))
        self._download_list.setCurrentWidget(self._table)
        self._table.selectRow(row)
        self._table.scrollToItem(item)
        self._update_download_actions()

    def _set_row(
        self, row_id: int, status: str, progress: str = "", speed: str = "", eta: str = "",
        *, fraction: float | None = None,
    ) -> None:
        row = self._table.row(self._rows[row_id].item)
        for column, value in enumerate((status, progress, speed, eta), start=1):
            self._table.item(row, column).setText(value)
        self._table.item(row, 1).setToolTip(f"<qt>{escape(status)}</qt>")
        self._table.item(row, 2).setData(Qt.ItemDataRole.UserRole, fraction)

    def _selected_row_id(self) -> int | None:
        selection = self._table.selectionModel().selectedRows()
        return selection[0].data(Qt.ItemDataRole.UserRole) if selection else None

    def _update_download_actions(self) -> None:
        row_id = self._selected_row_id()
        row = self._rows.get(row_id)
        pause = self._queue.pause_state(row_id)
        self._row_actions.setVisible(bool(self._rows))
        self._download_counts.setVisible(bool(self._rows))
        self._pause_download.setEnabled(pause is not None)
        self._pause_download.setText("Resume" if pause in (PauseState.PAUSING, PauseState.PAUSED) else "Pause")
        self._cancel_download.setEnabled(not self._closing and self._queue.can_cancel(row_id))
        self._open_folder.setEnabled(not self._closing and row is not None and row.saved_parent is not None)
        self._clear_finished.setEnabled(not self._closing and any(row.finished for row in self._rows.values()))

    def _open_selected_folder(self) -> None:
        row = self._rows.get(self._selected_row_id())
        if self._closing or row is None or row.saved_parent is None:
            return
        try:
            if row.saved_parent.is_dir() and QDesktopServices.openUrl(QUrl.fromLocalFile(str(row.saved_parent))):
                return
        except OSError:
            pass
        self._set_feedback(self._queue_status, "Could not open the saved download folder.", error=True)

    def _clear_finished_rows(self) -> None:
        if self._closing:
            return
        finished = [(self._table.row(row.item), row_id) for row_id, row in self._rows.items() if row.finished]
        if any(row_id == self._selected_row_id() for _, row_id in finished):
            self._table.clearSelection()
        for index, row_id in sorted(finished, reverse=True):
            del self._rows[row_id]
            self._table.removeRow(index)
        if not self._rows:
            self._download_list.setCurrentIndex(0)
            self._queue_status.hide()
        self._update_download_actions()

    def _cancel_selected(self) -> None:
        self._queue.cancel(self._selected_row_id())

    def _show_download_pause(self, row_id: int, state: PauseState) -> None:
        row = self._table.row(self._rows[row_id].item)
        progress = self._table.item(row, 2)
        self._set_row(row_id, state.value, progress.text(), fraction=progress.data(Qt.ItemDataRole.UserRole))
        self._queue_changed()

    def _running_status(self, row_id: int) -> str:
        return "Copying…" if self._rows[row_id].local else PauseState.RUNNING.value

    def _show_download_progress(self, row_id: int, progress: dict) -> None:
        state = self._queue.pause_state(row_id) or PauseState.RUNNING
        if progress.get("resolving"):
            if state == PauseState.RUNNING:
                self._set_row(row_id, "Finding the selected video again…")
            return
        try:
            if progress["processing"]:
                status = "Validating the video…" if self._rows[row_id].local else "Preparing the video…"
                self._set_row(row_id, status)
                self._queue_changed()
                return
            amount = _format_size(progress["received"])
            if progress["total_bytes"]:
                amount += f" / {_format_size(progress['total_bytes'])}"
            fraction = progress["fraction"]
            if fraction is not None:
                percent = max(0, min(99, int(fraction * 100)))
                amount = f"{percent}% · {amount}"
                fraction = percent / 100
            if state != PauseState.RUNNING:
                self._set_row(row_id, state.value, amount, fraction=fraction)
                return
            speed = f"{progress['rate'] / MB_BYTES:.2f} MB/s" if progress["rate"] > 0 else ""
            eta = ""
            if progress["eta_seconds"] is not None:
                minutes, seconds = divmod(ceil(progress["eta_seconds"]), 60)
                hours, minutes = divmod(minutes, 60)
                eta = f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        self._set_row(row_id, self._running_status(row_id), amount, speed, eta, fraction=fraction)

    def _finish_download(self, request: DownloadRequest, result: JobResult) -> None:
        row = self._rows[request.row_id]
        row.finished = True
        if result.published:
            row.saved_parent = request.destination.parent
        fraction = 1.0 if result.published else None
        self._set_row(request.row_id, result.message, "100%" if result.published else "", fraction=fraction)
        self._update_download_actions()
        self._close_if_idle()

    def _job_finished(self, result: JobResult) -> None:
        job, self._job = self._job, None
        message = result.message
        if self._inspection_stale and not self._closing:
            message = ""
        elif result.inspection is not None and not self._closing:
            try:
                status = self._show_inspection(result.inspection, job)
            except (KeyError, TypeError, ValueError):
                self._media.clear()
                status = "The desktop worker returned an invalid result."
            message = f"{status} {message}".strip()
        self._set_busy(False)
        self._set_feedback(self._status, message)
        self._close_if_idle()

    def _show_inspection(self, result: dict, job: DesktopJob) -> str:
        candidates = result["media"]
        if not candidates and result.get("browser_verification_required") is True:
            url = job.command["url"]
            if url == self._url.text().strip() and not self._browser_url(url).isEmpty():
                self._challenged_url = url
                self._open_browser.show()
        names = [
            f"Video {index}" if candidate["name"] == "Video" else candidate["name"]
            for index, candidate in enumerate(candidates, start=1)
        ]
        counts = Counter(names)
        for index, (candidate, name) in enumerate(zip(candidates, names), start=1):
            extension = candidate["extension"]
            filename = candidate["filename"]
            if extension not in (".mp4", ".webm") or not isinstance(filename, str) or not filename.endswith(extension):
                raise ValueError("Invalid output name in inspection result")
            title = f"{name} (source {index})" if counts[name] > 1 else name
            if (size := candidate["size"]) is not None:
                estimate = "~" if candidate["estimated_size"] else ""
                title = f"({estimate}{_format_size(size)}) {title}"
            details = self._format_source_details(candidate)
            tooltip = f"<qt>{escape(title)}<br>{escape(details)}</qt>"
            self._media.addItem(title, candidate)
            self._media.setItemData(index - 1, tooltip, Qt.ItemDataRole.ToolTipRole)
        self._show_source_details(self._media.currentIndex())
        if result.get("fallback_error"):
            return result["fallback_error"]
        if self._media.count():
            return ""
        if result["discovered"]:
            return "The page only exposed unsupported video sources."
        if job._can_contain_browser() and job.process_tree is None:
            return "Chromium discovery is unavailable because its process could not be contained."
        return "No supported video sources were found."

    def _close_if_idle(self) -> None:
        if self._closing and self._job is None and self._queue.counts == (0, 0):
            QTimer.singleShot(0, self, self.close)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._clear_browser_actions()
        if self._job is None and self._queue.counts == (0, 0):
            event.accept()
            return
        event.ignore()
        if self._closing:
            return
        self._closing = True
        self._set_busy(self._job is not None)
        self._queue.close()
        self._stop_job("Cancelled.")
        self._close_if_idle()


def _format_size(byte_count: int) -> str:
    if byte_count < 1000:
        return f"{byte_count:,} B"
    scale, unit = (MB_BYTES, "MB") if byte_count >= MB_BYTES else (1000, "KB")
    amount = f"{byte_count / scale:,.1f}".removesuffix(".0")
    return f"{amount} {unit}"
