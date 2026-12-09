"""Runtime Forge - isolated per-plugin runtimes for QAH.

GPLv3 or later.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

# Qt is optional at import time: runtime_forge.api and runtime_forge.forge_core
# must be usable headless (CLI, CI, a cluster node).  The GUI imports PySide6
# when it is available; without it the plugin still exposes the API.
try:
    from PySide6.QtCore import QObject
    from PySide6.QtGui import QAction, QIcon
    from PySide6.QtWidgets import QWidget
    _HAS_QT = True
except Exception:                     # headless import
    QObject = object                  # type: ignore
    QAction = QIcon = QWidget = None  # type: ignore
    _HAS_QT = False

try:
    from plugins.libs.plugin_manager import PluginInfo
except Exception:
    PluginInfo = object  # type: ignore


class RuntimeForge(QObject):
    def __init__(self, plugin_info: PluginInfo):
        super().__init__()
        self.plugin_info = plugin_info
        self.ui_widget: Optional[QWidget] = None
        self.icon: Optional[QIcon] = None
        icon_path = Path(__file__).parent / "icon.svg"
        if icon_path.is_file():
            self.icon = QIcon(str(icon_path))

    def initialize(self) -> bool:
        logging.info("Initializing %s v%s", self.plugin_info.name, self.plugin_info.version)
        return True

    def get_widget(self) -> Optional[QWidget]:
        if self.ui_widget is None:
            try:
                from .forge_widget import RuntimeForgeWidget

                self.ui_widget = RuntimeForgeWidget(self)
            except Exception as exc:
                logging.error("Could not build Runtime Forge: %s", exc)
                logging.debug("Traceback", exc_info=True)
                return None
        return self.ui_widget

    def open_forge(self):
        """Open the Runtime Forge widget from the menu."""
        widget = self.get_widget()
        if widget is not None:
            widget.show()
            widget.raise_()
            widget.activateWindow()
        return widget

    def get_menu_actions(self):
        action = QAction("Runtime Forge", self)
        if self.icon is not None:
            action.setIcon(self.icon)
        action.setToolTip("Isolated per-plugin runtimes with hash-locked wheels")
        action.triggered.connect(self.open_forge)
        return [action]

    def cleanup(self):
        if self.ui_widget is not None:
            try:
                if hasattr(self.ui_widget, "cleanup"):
                    self.ui_widget.cleanup()
            finally:
                self.ui_widget.deleteLater()
                self.ui_widget = None
        try:
            from . import forge_core

            forge_core.shutdown_hosts()
        except Exception:
            pass


Plugin = RuntimeForge
