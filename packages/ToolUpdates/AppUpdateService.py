"""Shared state for the application update check.

The check runs in the background at start-up so the settings button can show
an indicator without opening the settings dialog.  The result is cached and
shown when the settings dialog is opened later.
"""

import threading

from PySide6.QtCore import QObject, Signal

from packages.Startup.Version import Version
from packages.ToolUpdates import AppUpdateChecker


class AppUpdateService(QObject):
    status_changed_signal = Signal(object)  # AppUpdateChecker.AppUpdateStatus
    checking_changed_signal = Signal(bool)
    error_signal = Signal(str)

    def __init__(self):
        super().__init__()
        self.status = None
        self.error_message = None
        self.startup_status = None
        self.startup_error = None
        self.checking = False
        self._startup_check_started = False

    def check_async(self, current_version=None, fetch_text=None):
        if self.checking:
            return
        version = current_version or str(Version)
        self.checking = True
        self.error_message = None
        self.checking_changed_signal.emit(True)

        def run_check():
            try:
                if fetch_text is None:
                    status = AppUpdateChecker.check_for_app_update(version)
                else:
                    status = AppUpdateChecker.check_for_app_update(
                        version, fetch_text=fetch_text
                    )
            except Exception as exception:  # noqa: BLE001 - stored for the dialog
                self._finish(error=str(exception))
            else:
                self._finish(status=status)

        threading.Thread(
            target=run_check,
            name="ApplicationUpdateCheck",
            daemon=True,
        ).start()

    def check_on_startup(self, current_version=None, fetch_text=None):
        if self._startup_check_started:
            return
        self._startup_check_started = True
        self.check_async(current_version=current_version, fetch_text=fetch_text)

    def _finish(self, status=None, error=None):
        if status is not None:
            self.status = status
            self.startup_status = status
            self.error_message = None
            self.startup_error = None
        elif error is not None:
            self.error_message = str(error)
            self.startup_error = str(error)
        self.checking = False
        if status is not None:
            self.status_changed_signal.emit(status)
        elif error is not None:
            self.error_signal.emit(str(error))
        self.checking_changed_signal.emit(False)

    def report_status(self, status):
        self.status = status
        self.error_message = None
        self.status_changed_signal.emit(status)

    def report_error(self, message):
        self.error_message = str(message)
        self.error_signal.emit(str(message))


app_update_service = AppUpdateService()
