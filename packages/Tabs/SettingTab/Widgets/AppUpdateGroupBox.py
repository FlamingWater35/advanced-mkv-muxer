from PySide6.QtCore import QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QGroupBox,
    QGridLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QProgressBar,
)

from packages.Startup import GlobalFiles
from packages.Startup.MainApplication import get_dark_palette, get_light_palette
from packages.Startup.Options import Options
from packages.Startup.Version import Version
from packages.Tabs.SettingTab.Widgets.PresetTabWidget import try_to_create_windows_vista_style
from packages.ToolUpdates import AppSelfUpdate, AppUpdateChecker
from packages.ToolUpdates.AppUpdateChecker import AppUpdateStatus
from packages.ToolUpdates.AppUpdateService import app_update_service
from packages.ToolUpdates.AppUpdateWorker import AppUpdateWorker
from packages.ToolUpdates.ToolsUpdateWorker import ToolsUpdateWorker


class AppUpdateGroupBox(QGroupBox):
    """Shows the installed application version and checks for a newer release."""

    restart_requested_signal = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("Application Updates")
        self.setStyle(try_to_create_windows_vista_style())
        if Options.Dark_Mode:
            self.setPalette(get_dark_palette())
        else:
            self.setPalette(get_light_palette())

        self.installed_label = QLabel("Installed version:")
        self.installed_version_label = QLabel(str(Version))
        self.status_label = QLabel(
            'Click "Check for Updates" to look for a newer Advanced MKV Muxer release.'
        )
        self.status_label.setWordWrap(True)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        self.check_button = QPushButton("Check for Updates")
        self.update_button = QPushButton("Update")
        self.update_button.setVisible(False)
        self.update_button.setEnabled(False)
        self.release_button = QPushButton("Open Latest Release")
        self.release_button.setVisible(False)

        self.worker = None
        self.worker_factory = None
        self.update_worker_factory = None
        self.current_action = "check"
        self.current_version = str(Version)
        self.latest_version = None
        self.update_available = False
        self.release_url = None
        self.latest_status = None
        self.prepared_update = None
        self.service = app_update_service
        self._prompt_restart_after_download = False
        self._publishing_status = False
        self._self_update_override = None
        self.installation = AppSelfUpdate.detect_update_installation(
            bundle_folder=GlobalFiles.get_bundle_folder(),
            portable_marker_name=GlobalFiles.PORTABLE_MARKER_FILE_NAME,
        )
        self.confirm_restart = self.ask_restart_confirmation

        self.setup_layout()
        self.check_button.clicked.connect(self.start_check)
        self.update_button.clicked.connect(self.start_update)
        self.release_button.clicked.connect(self.open_release_page)

        self.service.status_changed_signal.connect(self.on_service_status)
        self.service.error_signal.connect(self.on_service_error)
        self.service.checking_changed_signal.connect(self.on_service_checking)
        if self.service.checking:
            self.on_service_checking(True)
        elif self.service.startup_status is not None:
            self.apply_check_result(self.service.startup_status, publish=False)
        elif self.service.startup_error:
            self.apply_error(self.service.startup_error, report=False)

    def setup_layout(self):
        self.main_layout = QGridLayout()
        self.main_layout.addWidget(self.installed_label, 0, 0)
        self.main_layout.addWidget(self.installed_version_label, 0, 1)
        self.main_layout.addWidget(self.status_label, 1, 0, 1, 4)
        self.main_layout.addWidget(self.progress_bar, 2, 0, 1, 4)
        self.main_layout.addWidget(self.check_button, 3, 2)
        self.main_layout.addWidget(self.update_button, 3, 3)
        self.main_layout.addWidget(self.release_button, 3, 3)
        self.main_layout.setColumnStretch(1, 1)
        self.main_layout.setColumnStretch(3, 1)
        self.setLayout(self.main_layout)

    @property
    def self_update_supported(self):
        if self._self_update_override is not None:
            return self._self_update_override
        return self.installation.self_update_supported

    @self_update_supported.setter
    def self_update_supported(self, value):
        self._self_update_override = bool(value)

    # -- actions ----------------------------------------------------------

    def create_worker(self, action):
        if self.worker_factory is not None:
            return self.worker_factory(action, self.current_version)
        return ToolsUpdateWorker(
            action,
            self.current_version,
            None,
            check=AppUpdateChecker.check_for_app_update,
        )

    def create_update_worker(self, status, installation):
        if self.update_worker_factory is not None:
            return self.update_worker_factory(status, installation)
        return AppUpdateWorker(
            lambda progress: AppSelfUpdate.prepare_update(
                status, installation, progress=progress
            )
        )

    def start_check(self):
        if self.worker is not None:
            return
        self.current_action = "check"
        self.set_busy(True)
        self.status_label.setText("Checking for updates…")
        self.worker = self.create_worker("check")
        self.worker.checked_signal.connect(self.apply_check_result)
        self.worker.error_signal.connect(self.apply_error)
        self.worker.finished.connect(self.on_worker_finished)
        self.worker.start()

    def start_update(self):
        if self.worker is not None or not self.update_available:
            return
        if not self.self_update_supported:
            return
        if self.prepared_update is not None:
            self.prompt_restart()
            return
        status = self.latest_status
        if status is None:
            status = AppUpdateStatus(
                current=self.current_version,
                latest=self.latest_version,
                update_available=True,
                release_url=self.release_url or "",
            )
        self.current_action = "update"
        self.set_busy(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.status_label.setText("Preparing the update…")
        self.worker = self.create_update_worker(status, self.installation)
        self.worker.progress_signal.connect(self.on_progress)
        self.worker.downloaded_signal.connect(self.on_update_downloaded)
        self.worker.error_signal.connect(self.apply_error)
        self.worker.finished.connect(self.on_worker_finished)
        self.worker.start()

    def on_progress(self, message, percent):
        self.status_label.setText(message)
        self.progress_bar.setVisible(True)
        if percent >= 0:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(min(percent, 100))
        else:
            self.progress_bar.setRange(0, 0)

    def on_update_downloaded(self, prepared):
        self.prepared_update = prepared
        self._prompt_restart_after_download = True
        self.status_label.setText(
            f"Version {prepared.version or self.latest_version} has been downloaded."
        )
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_bar.setVisible(True)
        if self.worker is None:
            self._prompt_restart_after_download = False
            self.prompt_restart()

    def prompt_restart(self):
        if self.prepared_update is None:
            return
        version = self.prepared_update.version or self.latest_version or ""
        if not self.confirm_restart(version):
            self.status_label.setText(
                'Update downloaded. Click "Restart to Update" when you are ready.'
            )
            self.update_button.setText("Restart to Update")
            self.update_button.setEnabled(True)
            return
        self.install_and_restart()

    def ask_restart_confirmation(self, version):
        answer = QMessageBox.question(
            self,
            "Restart to Update",
            f"Advanced MKV Muxer {version} has been downloaded.\n\n"
            "Restart the application now to install the update?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        return answer == QMessageBox.StandardButton.Yes

    def install_and_restart(self):
        if self.prepared_update is None:
            return
        self.status_label.setText("Installing the update and restarting…")
        self.update_button.setEnabled(False)
        try:
            AppSelfUpdate.apply_prepared_update(self.prepared_update)
        except Exception as exception:  # noqa: BLE001 - shown in the dialog
            self.prepared_update = None
            self.update_button.setText("Update")
            self.progress_bar.setVisible(False)
            self.status_label.setText(f"Update failed: {exception}")
            self.update_button.setEnabled(self.update_available and self.worker is None)
            return
        self.prepared_update = None
        self.restart_requested_signal.emit()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def open_release_page(self):
        if not self.release_url:
            return
        QDesktopServices.openUrl(QUrl(self.release_url))

    # -- results ----------------------------------------------------------

    def _apply_status_to_ui(self, status):
        self.latest_status = status
        self.latest_version = status.latest
        self.update_available = bool(status.update_available)
        self.release_url = status.release_url or AppUpdateChecker.LATEST_RELEASE_PAGE_URL
        installed = status.current or self.current_version or "unknown"
        if self.update_available:
            self.status_label.setText(
                f"Version {status.latest} is available (installed: {installed})."
            )
            if self.prepared_update is not None and (
                not self.prepared_update.version
                or self.prepared_update.version == status.latest
            ):
                self.update_button.setText("Restart to Update")
            else:
                self.prepared_update = None
                self.update_button.setText("Update")
        else:
            self.prepared_update = None
            self.status_label.setText(
                f"Up to date (installed: {installed}, latest: {status.latest})."
            )
        self._update_buttons()

    def _update_buttons(self):
        busy = self.is_busy()
        if self.update_available and self.self_update_supported:
            self.release_button.setVisible(False)
            self.update_button.setVisible(True)
            self.update_button.setEnabled(not busy)
        elif self.update_available:
            self.update_button.setVisible(False)
            self.release_button.setVisible(True)
            self.release_button.setEnabled(not busy)
        else:
            self.update_button.setVisible(False)
            self.release_button.setVisible(False)

    def apply_check_result(self, status, publish=True):
        self._apply_status_to_ui(status)
        if publish and not self._publishing_status:
            self._publishing_status = True
            try:
                self.service.report_status(status)
            finally:
                self._publishing_status = False

    def apply_error(self, message, report=True):
        if self.current_action == "update":
            self.status_label.setText(f"Update failed: {message}")
            self.prepared_update = None
            self._prompt_restart_after_download = False
        else:
            self.status_label.setText(f"Update check failed: {message}")
            if report and not self._publishing_status:
                self._publishing_status = True
                try:
                    self.service.report_error(message)
                finally:
                    self._publishing_status = False
        self._update_buttons()

    def on_service_status(self, status):
        if self._publishing_status or self.worker is not None:
            return
        self.apply_check_result(status, publish=False)

    def on_service_error(self, message):
        if self._publishing_status or self.worker is not None:
            return
        self.current_action = "check"
        self.apply_error(message, report=False)

    def on_service_checking(self, checking):
        if self.worker is not None:
            return
        if checking:
            self.status_label.setText("Checking for updates…")
            self.check_button.setEnabled(False)
            self.progress_bar.setVisible(True)
            self.progress_bar.setRange(0, 0)
        else:
            self.check_button.setEnabled(True)
            if self.current_action != "update":
                self.progress_bar.setRange(0, 100)
                self.progress_bar.setValue(0)
                self.progress_bar.setVisible(False)

    def on_worker_finished(self):
        action = self.current_action
        self.set_busy(False)
        self.worker = None
        if action == "update":
            if self._prompt_restart_after_download and self.prepared_update is not None:
                self._prompt_restart_after_download = False
                self.progress_bar.setRange(0, 100)
                self.progress_bar.setValue(100)
                self.progress_bar.setVisible(True)
                self.update_button.setText("Restart to Update")
                self._update_buttons()
                self.prompt_restart()
            else:
                self.progress_bar.setVisible(False)
                self._update_buttons()
        else:
            self._update_buttons()
        self.current_action = "check"

    def is_busy(self):
        return self.worker is not None

    def set_busy(self, busy):
        self.check_button.setEnabled(not busy)
        self.progress_bar.setVisible(busy)
        if busy:
            self.progress_bar.setRange(0, 0)
            self.update_button.setEnabled(False)
            self.release_button.setEnabled(False)
        else:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
            self.update_button.setEnabled(self.update_available and self.self_update_supported)
            self.release_button.setEnabled(self.update_available and not self.self_update_supported)
