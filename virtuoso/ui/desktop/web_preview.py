"""Qt WebEngine integration with graceful fallback for Virtuoso Desktop."""

import html
import os
from typing import Optional
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

# Safe conditional import of QtWebEngine
_WEB_ENGINE_AVAILABLE = False
try:
    from PySide6.QtWebEngineWidgets import QWebEngineView
    _WEB_ENGINE_AVAILABLE = True
except (ImportError, ModuleNotFoundError):
    QWebEngineView = None


def is_headless() -> bool:
    """Return True if running in headless CI or offscreen mode without a real display."""
    platform = os.environ.get("QT_QPA_PLATFORM", "").lower()
    if "offscreen" in platform or "minimal" in platform:
        return True
    try:
        from PySide6.QtGui import QGuiApplication
        app = QGuiApplication.instance()
        if app is not None and app.platformName() in ("offscreen", "minimal"):
            return True
    except Exception:
        pass
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        return True
    return False


def is_web_engine_available() -> bool:
    """Check if native Qt WebEngine can be safely used in the current environment.

    Qt WebEngine requires an active windowing display (X11 / Wayland) and does not
    support the Qt offscreen QPA platform. In headless CI or offscreen mode,
    the fallback HTML renderer must be used to avoid Chromium profile release crashes.
    """
    if not _WEB_ENGINE_AVAILABLE or QWebEngineView is None:
        return False
    if is_headless():
        return False
    return True


class WebPreviewWidget(QWidget):
    """Optional Qt WebEngine view for live web routes, with automatic fallback."""

    def __init__(self, parent=None, enable_web_engine: Optional[bool] = None) -> None:
        super().__init__(parent)
        self.current_url: Optional[str] = None
        if enable_web_engine is False:
            self._use_engine = False
        elif enable_web_engine is True:
            self._use_engine = is_web_engine_available()
        else:
            self._use_engine = is_web_engine_available()
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        # Header bar
        header_bar = QHBoxLayout()
        self.lbl_title = QLabel("<b>🌐 CANLI GÖRÜNÜM / WEB</b>", self)
        header_bar.addWidget(self.lbl_title)

        self.lbl_engine_badge = QLabel(
            "● Qt WebEngine" if self._use_engine else "○ HTML Renderer (Fallback)",
            self,
        )
        self.lbl_engine_badge.setStyleSheet(
            "color: #10b981; font-size: 11px; font-weight: bold;"
            if self._use_engine else
            "color: #94a3b8; font-size: 11px;"
        )
        header_bar.addWidget(self.lbl_engine_badge)
        header_bar.addStretch()

        self.btn_refresh = QPushButton("⟳ Yenile", self)
        self.btn_refresh.setMaximumHeight(24)
        self.btn_refresh.clicked.connect(self.reload)
        header_bar.addWidget(self.btn_refresh)

        layout.addLayout(header_bar)

        if self._use_engine and QWebEngineView is not None:
            self.web_view = QWebEngineView(self)
            layout.addWidget(self.web_view)
            self.fallback_browser = None
        else:
            self.web_view = None
            self.fallback_browser = QTextBrowser(self)
            self.fallback_browser.setOpenExternalLinks(False)
            layout.addWidget(self.fallback_browser)

        self.set_html(
            "<div style='font-family:sans-serif;color:#94a3b8;padding:24px;text-align:center;'>"
            "<h3>Canlı Görev veya Web Görünümü</h3>"
            "<p>Bir görev seçildiğinde canlı durum sayfası burada görüntülenecektir.</p>"
            "</div>"
        )

    def cleanup(self) -> None:
        """Explicitly release WebEngine page and view before destruction."""
        if hasattr(self, "web_view") and self.web_view is not None:
            try:
                page = self.web_view.page()
                self.web_view.setPage(None)
                if page is not None:
                    page.deleteLater()
            except Exception:
                pass
            self.web_view.deleteLater()
            self.web_view = None

    def closeEvent(self, event) -> None:
        self.cleanup()
        super().closeEvent(event)

    def load_url(self, url: str) -> None:
        self.current_url = url
        if self.web_view is not None:
            self.web_view.setUrl(QUrl(url))
        elif self.fallback_browser is not None:
            self.fallback_browser.setHtml(
                f"<div style='font-family:sans-serif;color:#f8fafc;padding:20px;'>"
                f"<h4>Canlı Sayfa URL: <a href='{html.escape(url)}'>{html.escape(url)}</a></h4>"
                f"<p style='color:#94a3b8;'>Qt WebEngine bu ortamda yüklü olmadığından veya offscreen CI ortamında çalışıldığından canlı sayfa URL bağlantısı olarak gösterilmektedir.</p>"
                f"</div>"
            )

    def set_html(self, html_content: str) -> None:
        if self.web_view is not None:
            self.web_view.setHtml(html_content)
        elif self.fallback_browser is not None:
            self.fallback_browser.setHtml(html_content)

    def reload(self) -> None:
        if self.current_url:
            self.load_url(self.current_url)
