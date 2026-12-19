import logging

from PySide6.QtCore import QThread, Signal


class AppUpdateWorker(QThread):
    """Downloads and prepares an application update off the UI thread."""

    progress_signal = Signal(str, int)  # message, percentage (-1 = unknown)
    downloaded_signal = Signal(object)  # PreparedUpdate
    error_signal = Signal(str)

    def __init__(self, task, parent=None):
        super().__init__(parent)
        self.task = task

    def run(self):
        try:
            prepared = self.task(self.emit_progress)
        except Exception as exception:  # noqa: BLE001 - shown in the dialog
            logging.error("Application update download failed: %s", exception)
            self.error_signal.emit(str(exception))
        else:
            self.downloaded_signal.emit(prepared)

    def emit_progress(self, message, percent=-1):
        self.progress_signal.emit(str(message), int(percent))
