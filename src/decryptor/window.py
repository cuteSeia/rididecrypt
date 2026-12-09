"""Qt cloud downloader for RIDI books."""

import os
import threading
from pathlib import Path

from PySide6.QtCore import QSettings, QSize, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .ridi_download import browser_login, download_and_decrypt, load_library
from .device_identity import resolve_device_id, save_device_id

STYLE = """
* { font-family: "Apple SD Gothic Neo", "Malgun Gothic", sans-serif; }
QMainWindow, QWidget#root { background: #131416; color: #e8e8ea; }
QFrame#panel { background: #17181b; border: 1px solid #292a2e; border-radius: 16px; }
QLineEdit, QComboBox {
    background: #202124; color: #eeeeef; border: 1px solid #34363a;
    border-radius: 9px; padding: 6px 10px; font-size: 13px;
}
QLineEdit:focus, QComboBox:focus { border-color: #666970; }
QLineEdit::placeholder { color: #77797f; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox QAbstractItemView { background: #202124; color: #eeeeef; selection-background-color: #0866d5; }
QPushButton, QToolButton { background: transparent; color: #dedee1; border: 1px solid transparent; border-radius: 8px; padding: 4px 8px; }
QPushButton:hover, QToolButton:hover { background: #292a2e; }
QPushButton:disabled, QToolButton:disabled { color: #77797f; }
QPushButton#primary { background: #34363a; border-color: #45474c; color: #f4f4f5; padding: 5px 13px; }
QProgressBar { background: #303136; border: none; border-radius: 3px; max-height: 5px; }
QProgressBar::chunk { background: #a8a9ad; border-radius: 3px; }
QListWidget { background: #17181b; color: #e8e8ea; border: 1px solid #292a2e; border-radius: 14px; padding: 6px; outline: none; }
QListWidget::item { border-radius: 8px; }
QListWidget::item:selected { background: #292a2e; }
QLabel#author { color: #92949a; font-size: 12px; }
QDialog { background: #17181b; color: #eeeeef; }
QLabel { color: #d7d7da; }
"""


class RidiJob(QThread):
    progressed = Signal(int)
    finished_ok = Signal(int, int)
    failed = Signal(str)
    prompt_requested = Signal(str, list, object, object)

    def __init__(self, selected_rows, device_id, output, webp_direct, keep_images):
        super().__init__()
        self.selected_rows = selected_rows
        self.device_id = device_id
        self.output = output
        self.webp_direct = webp_direct
        self.keep_images = keep_images
        self._stop = threading.Event()

    def request_stop(self):
        self._stop.set()

    def _prompt(self, message, choices):
        event, result = threading.Event(), [None]
        self.prompt_requested.emit(message, choices, event, result)
        event.wait()
        return result[0]

    def run(self):
        try:
            progress_lock = threading.Lock()
            progress_value = [0]

            def on_progress(fraction):
                with progress_lock:
                    progress_value[0] = max(progress_value[0], int(fraction * 1000))
                    self.progressed.emit(progress_value[0])

            def on_conversion(fraction):
                with progress_lock:
                    progress_value[0] = max(progress_value[0], 600 + int(fraction * 400))
                    self.progressed.emit(progress_value[0])

            done, failed = download_and_decrypt(
                self.selected_rows, self.device_id, self.output,
                webp_direct=self.webp_direct, keep_images=self.keep_images,
                stop=self._stop, on_progress=on_progress,
                on_conversion_progress=on_conversion, prompt=self._prompt,
            )
            self.finished_ok.emit(done, failed)
        except Exception as exc:
            self.failed.emit(str(exc))


class ChromiumLoginJob(QThread):
    failed = Signal(str)
    succeeded = Signal()

    def run(self):
        try:
            browser_login(force=True)
            self.succeeded.emit()
        except Exception as exc:
            self.failed.emit(str(exc))


class LibraryJob(QThread):
    loaded = Signal(list)
    failed = Signal(str)

    def run(self):
        try:
            self.loaded.emit(load_library())
        except Exception as exc:
            self.failed.emit(str(exc))


class AccountDialog(QDialog):
    def __init__(self, device_id: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Account")
        self.setMinimumWidth(360)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.device_id = QLineEdit(device_id)
        self.device_id.setPlaceholderText("Device ID")
        form.addRow("Device ID", self.device_id)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Ridi")
        self.resize(780, 560)
        self.setMinimumSize(680, 400)
        config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
        config_dir = config_home / "rididecryptor"
        config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(config_dir, 0o700)
        self.settings = QSettings(str(config_dir / "settings.ini"), QSettings.IniFormat)
        self.settings.setFallbacksEnabled(False)
        self.legacy_settings = QSettings("Ridi", "Decryptor")
        self.device_id_value = ""
        self.job: RidiJob | None = None
        self.login_job: ChromiumLoginJob | None = None
        self._login_succeeded = False
        self.library_job: LibraryJob | None = None
        self.library_rows: list[tuple[str, str, str]] = []
        self.setStyleSheet(STYLE)
        self._build()
        self._restore()
        QTimer.singleShot(0, self.refresh_library)

    def _build(self):
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        list_header = QHBoxLayout()
        list_header.setContentsMargins(2, 0, 2, 0)
        self.selection_count = QLabel("0 / 0")
        list_header.addWidget(self.selection_count)
        list_header.addStretch(1)
        self.refresh_btn = QToolButton()
        self.refresh_btn.setText("↻")
        self.refresh_btn.setToolTip("Refresh library")
        self.refresh_btn.setFixedSize(30, 30)
        self.refresh_btn.clicked.connect(self.refresh_library)
        list_header.addWidget(self.refresh_btn)
        layout.addLayout(list_header)

        self.book_list = QListWidget()
        self.book_list.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)
        self.book_list.setSpacing(9)
        self.book_list.itemSelectionChanged.connect(self._update_selection_count)
        layout.addWidget(self.book_list, 1)

        self.panel = QFrame()
        self.panel.setObjectName("panel")
        footer = QHBoxLayout(self.panel)
        footer.setContentsMargins(8, 7, 8, 7)
        footer.setSpacing(6)

        self.account_btn = QToolButton()
        self.account_btn.setText("◉")
        self.account_btn.setToolTip("Account")
        self.account_btn.setFixedSize(30, 32)
        self.account_btn.clicked.connect(self.edit_account)
        footer.addWidget(self.account_btn)

        self.login_btn = QPushButton("Chromium 로그인")
        self.login_btn.setToolTip("Open the RIDI login page in Chromium")
        self.login_btn.clicked.connect(self.start_login)
        footer.addWidget(self.login_btn)

        self.output = QLineEdit()
        self.output.setPlaceholderText("Output folder")
        footer.addWidget(self.output, 1)

        self.browse_btn = QToolButton()
        self.browse_btn.setIcon(self.style().standardIcon(QStyle.SP_DirIcon))
        self.browse_btn.setToolTip("Choose output folder")
        self.browse_btn.setFixedSize(30, 32)
        self.browse_btn.clicked.connect(self.choose_output)
        footer.addWidget(self.browse_btn)

        self.image_mode = QComboBox()
        self.image_mode.addItems(["JPEG / PNG", "WebP"])
        self.image_mode.setFixedWidth(108)
        self.image_mode.currentIndexChanged.connect(self._save)
        footer.addWidget(self.image_mode)

        self.keep_images = QCheckBox("Keep images")
        self.keep_images.toggled.connect(self._save)
        footer.addWidget(self.keep_images)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress.setFixedWidth(50)
        footer.addWidget(self.progress)

        self.start_btn = QPushButton("다운로드 + EPUB/PDF")
        self.start_btn.setObjectName("primary")
        self.start_btn.clicked.connect(self.start_or_stop)
        footer.addWidget(self.start_btn)
        layout.addWidget(self.panel)

    def _restore(self):
        for key in ("device_id", "output", "webp_direct", "keep_images"):
            if not self.settings.contains(key) and self.legacy_settings.contains(key):
                self.settings.setValue(key, self.legacy_settings.value(key))
        self.settings.sync()
        self.device_id_value = resolve_device_id(
            self.settings.value("device_id", "") or self.legacy_settings.value("device_id", "")
        )
        self.settings.setValue("device_id", self.device_id_value)
        self.settings.sync()
        self.settings.remove("user_idx")
        default_output = str(Path.home() / "Desktop" / "Ridibooks")
        self.output.setText(self.settings.value("output", default_output))
        self.image_mode.setCurrentIndex(1 if self.settings.value("webp_direct", False, type=bool) else 0)
        self.keep_images.setChecked(self.settings.value("keep_images", False, type=bool))

    def refresh_library(self):
        if self.library_job is not None or self.job is not None or self.login_job is not None:
            return
        self.refresh_btn.setEnabled(False)
        self.refresh_btn.setText("…")
        self.login_btn.setEnabled(False)
        self.start_btn.setEnabled(False)
        self.library_job = LibraryJob(self)
        self.library_job.loaded.connect(self._show_library)
        self.library_job.failed.connect(self._library_error)
        self.library_job.finished.connect(self._library_finished)
        self.library_job.start()

    def _show_library(self, rows):
        self.library_rows = rows
        self.book_list.blockSignals(True)
        self.book_list.clear()
        for row in rows:
            _book_id, title, author = row
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, row)
            item.setSizeHint(QSize(100, 52))
            self.book_list.addItem(item)

            cell = QWidget()
            cell.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            cell_layout = QVBoxLayout(cell)
            cell_layout.setContentsMargins(10, 4, 10, 4)
            cell_layout.setSpacing(0)
            title_label = QLabel(title)
            title_label.setFont(QFont("sans-serif", 13))
            author_label = QLabel(author)
            author_label.setObjectName("author")
            cell_layout.addWidget(title_label)
            cell_layout.addWidget(author_label)
            self.book_list.setItemWidget(item, cell)
        self.book_list.blockSignals(False)
        self._update_selection_count()

    def _update_selection_count(self):
        self.selection_count.setText(
            f"{len(self.book_list.selectedItems())} / {len(self.library_rows)}"
        )

    def _library_error(self, message):
        QMessageBox.warning(self, "RIDI", message)

    def _library_finished(self):
        if self.library_job is not None:
            self.library_job.deleteLater()
            self.library_job = None
        self.refresh_btn.setText("↻")
        self.refresh_btn.setEnabled(True)
        self.login_btn.setEnabled(True)
        self.start_btn.setEnabled(True)

    def _save(self, *_args):
        self.settings.setValue("device_id", self.device_id_value)
        self.settings.setValue("output", self.output.text().strip())
        self.settings.setValue("webp_direct", self.image_mode.currentIndex() == 1)
        self.settings.setValue("keep_images", self.keep_images.isChecked())
        self.settings.sync()
        if self.settings.status() != QSettings.NoError:
            return False
        try:
            os.chmod(self.settings.fileName(), 0o600)
        except OSError:
            return False
        return True

    def edit_account(self):
        dialog = AccountDialog(self.device_id_value, self)
        if dialog.exec() == QDialog.Accepted:
            try:
                self.device_id_value = save_device_id(dialog.device_id.text())
            except (ValueError, OSError) as exc:
                QMessageBox.critical(self, "Account", f"Invalid Device ID: {exc}")
                return
            if not self._save():
                QMessageBox.critical(self, "Account", "Device ID could not be saved.")

    def choose_output(self):
        current = self.output.text().strip() or str(Path.home())
        path = QFileDialog.getExistingDirectory(self, "Choose output folder", current)
        if path:
            self.output.setText(path)
            self._save()

    def start_login(self):
        if self.login_job is not None or self.job is not None or self.library_job is not None:
            return
        self._set_controls_enabled(False)
        self.start_btn.setEnabled(False)
        self.login_btn.setText("Chromium 여는 중")
        self._login_succeeded = False
        self.login_job = ChromiumLoginJob(self)
        self.login_job.failed.connect(self._on_login_error)
        self.login_job.succeeded.connect(self._mark_login_success)
        self.login_job.finished.connect(self._on_login_finished)
        self.login_job.start()

    def _mark_login_success(self):
        self._login_succeeded = True

    def _on_login_error(self, message):
        QMessageBox.warning(self, "RIDI Login", message)

    def _on_login_finished(self):
        succeeded = self._login_succeeded
        self._login_succeeded = False
        if self.login_job is not None:
            self.login_job.deleteLater()
            self.login_job = None
        self.login_btn.setText("Chromium 로그인")
        self._set_controls_enabled(True)
        self.start_btn.setEnabled(True)
        if succeeded:
            QTimer.singleShot(0, self.refresh_library)

    def start_or_stop(self):
        if self.job is not None:
            self.job.request_stop()
            self.start_btn.setText("중지 중")
            return
        device_id = self.device_id_value.strip()
        output = self.output.text().strip()
        if len(device_id) != 36 or not output:
            QMessageBox.warning(self, "Check account", "Device ID and output folder are required.")
            return
        if not self._save():
            QMessageBox.critical(self, "Settings", "Settings could not be saved.")
            return
        self.progress.setValue(0)
        self.start_btn.setText("중지")
        self._set_controls_enabled(False)
        selected_rows = [
            item.data(Qt.ItemDataRole.UserRole) for item in self.book_list.selectedItems()
        ]
        self.job = RidiJob(
            selected_rows, device_id, Path(output),
            self.image_mode.currentIndex() == 1, self.keep_images.isChecked(),
        )
        self.job.progressed.connect(self.progress.setValue)
        self.job.finished_ok.connect(self._on_done)
        self.job.failed.connect(self._on_error)
        self.job.prompt_requested.connect(self._ridi_prompt)
        self.job.finished.connect(self._on_worker_finished)
        self.job.start()

    def _ridi_prompt(self, message, choices, event, result):
        if len(choices) == 2:
            box = QMessageBox(QMessageBox.Question, "RIDI", message, QMessageBox.Yes | QMessageBox.No, self)
            box.setButtonText(QMessageBox.Yes, choices[1])
            box.setButtonText(QMessageBox.No, choices[0])
            result[0] = 1 if box.exec() == QMessageBox.Yes else 0
        else:
            choice, accepted = QInputDialog.getItem(self, "RIDI", message, choices, 0, False)
            result[0] = choices.index(choice) if accepted else None
        event.set()

    def _set_controls_enabled(self, enabled):
        for control in (
            self.account_btn, self.login_btn, self.output, self.browse_btn,
            self.image_mode, self.keep_images, self.refresh_btn, self.book_list,
        ):
            control.setEnabled(enabled)

    def _on_done(self, done, failed):
        if done or failed:
            self.progress.setValue(1000)
        if failed:
            QMessageBox.warning(self, "Finished", f"Success {done} · Failed {failed}")

    def _on_error(self, message):
        QMessageBox.critical(self, "Error", message)

    def _on_worker_finished(self):
        if self.job is not None:
            self.job.deleteLater()
            self.job = None
        self.start_btn.setText("다운로드 + EPUB/PDF")
        self._set_controls_enabled(True)

    def closeEvent(self, event):
        if self.library_job is not None and self.library_job.isRunning():
            QMessageBox.information(self, "In progress", "Wait for the library to load before closing.")
            event.ignore()
            return
        if self.login_job is not None and self.login_job.isRunning():
            QMessageBox.information(self, "In progress", "Close the Chromium login before closing the app.")
            event.ignore()
            return
        if self.job is not None and self.job.isRunning():
            QMessageBox.information(self, "In progress", "Stop the current job before closing.")
            event.ignore()
            return
        event.accept()


def font() -> QFont:
    chosen = QFont("Apple SD Gothic Neo", 13)
    chosen.setStyleStrategy(QFont.PreferAntialias)
    return chosen
