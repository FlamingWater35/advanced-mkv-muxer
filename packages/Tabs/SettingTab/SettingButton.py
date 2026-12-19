from PySide6.QtCore import QSize
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QPushButton

from packages.Startup.GlobalIcons import SettingIcon
from packages.Tabs.SettingTab.SettingDialog import SettingDialog
from packages.ToolUpdates.AppUpdateService import app_update_service


def make_setting_icon_with_indicator(base_icon, size=18):
    """Return the settings icon with a small red update dot on its corner."""
    pixmap = base_icon.pixmap(QSize(size, size))
    if pixmap.isNull():
        pixmap = QPixmap(size, size)
        pixmap.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        diameter = max(6, size // 3)
        left = size - diameter - 1
        top = 1
        painter.setPen(QPen(QColor("#ffffff"), 1))
        painter.setBrush(QColor("#e53935"))
        painter.drawEllipse(left, top, diameter, diameter)
    finally:
        painter.end()
    return QIcon(pixmap)


class SettingButton(QPushButton):
    def __init__(self):
        super().__init__()
        self._base_icon = SettingIcon
        self._indicator_icon = make_setting_icon_with_indicator(SettingIcon)
        self.update_indicator_visible = False
        self.has_update_indicator = False
        self.setIcon(SettingIcon)
        self.setIconSize(QSize(18, 18))
        self.setText(" Options")
        self.clicked.connect(self.open_setting_dialog)
        app_update_service.status_changed_signal.connect(self.on_update_status)
        if app_update_service.status is not None:
            self.on_update_status(app_update_service.status)

    def on_update_status(self, status):
        self.set_update_indicator(bool(status and status.update_available))

    def set_update_indicator(self, visible):
        visible = bool(visible)
        self.update_indicator_visible = visible
        self.has_update_indicator = visible
        self.setIcon(self._indicator_icon if visible else self._base_icon)
        self.setToolTip("Update available" if visible else "")
        self.update()

    def open_setting_dialog(self):
        setting_dialog = SettingDialog(parent=self)
        setting_dialog.execute()
