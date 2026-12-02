"""Readability helpers for the Projects view: wrap-anywhere labels, error summary,
collapsible sections and a two-line task list delegate (UI only, no business logic)."""

from typing import Optional

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QAction, QColor, QFont, QFontMetrics, QGuiApplication
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtGui import QTextCursor, QTextOption

# Item data roles used by the two-line task delegate
TASK_TITLE_ROLE = Qt.UserRole + 1
TASK_STATUS_ROLE = Qt.UserRole + 2
TASK_AGENT_ROLE = Qt.UserRole + 3

_BREAK_AFTER = "/_-.:|"
_ZWSP = "​"


def status_color(status: str) -> str:
    """Accent color for a task status string."""
    s = str(status or "").lower()
    if "accepted" in s or "succeeded" in s or "completed" in s:
        return "#34d399"
    if "review" in s:
        return "#fbbf24"
    if "running" in s or "in_progress" in s:
        return "#38bdf8"
    if "failed" in s or "error" in s or "rejected" in s:
        return "#f87171"
    return "#94a3b8"


class WrapAnywhereLabel(QLabel):
    """QLabel that wraps long tokens (paths, ids, hashes) instead of overflowing.

    Display text gets zero-width break opportunities after separators; ``text()``
    always returns the original value, and the context menu copies the original.
    """

    def __init__(self, text: str = "-", parent: Optional[QWidget] = None, mono: bool = False) -> None:
        super().__init__(parent)
        self._raw = ""
        self.setWordWrap(True)
        self.setTextFormat(Qt.PlainText)
        self.setMinimumWidth(40)
        if mono:
            self.setStyleSheet("font-family: Monospace; font-size: 11px; color: #cbd5e1; background: transparent;")
        else:
            self.setStyleSheet("color: #e2e8f0; background: transparent;")
        self.setContextMenuPolicy(Qt.ActionsContextMenu)
        act_copy = QAction("Kopyala", self)
        act_copy.triggered.connect(self._copy_raw)
        self.addAction(act_copy)
        self.setText(text)

    @staticmethod
    def _breakable(value: str) -> str:
        out = []
        run = 0
        for ch in value:
            out.append(ch)
            run = 0 if ch.isspace() else run + 1
            if ch in _BREAK_AFTER or run >= 24:
                out.append(_ZWSP)
                run = 0
        return "".join(out)

    def setText(self, text: str) -> None:  # noqa: N802 (Qt API)
        self._raw = "" if text is None else str(text)
        super().setText(self._breakable(self._raw))
        self.setToolTip(self._raw if len(self._raw) > 24 else "")

    def text(self) -> str:  # noqa: D401 (Qt API)
        return self._raw

    def _copy_raw(self) -> None:
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._raw)


class ErrorSummaryView(QPlainTextEdit):
    """Read-only, scrollable, wrapped error summary with a QLabel-like API."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self.setObjectName("ErrorSummaryView")
        self.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.setMinimumHeight(64)
        self.setMaximumHeight(150)
        self.setStyleSheet(
            "QPlainTextEdit#ErrorSummaryView {"
            " background-color: #1c1117; color: #fecaca; border: 1px solid #7f1d1d;"
            " border-radius: 6px; padding: 4px; font-family: Monospace; font-size: 11px; }"
        )

    def setText(self, text: str) -> None:  # noqa: N802 (Qt API)
        self.setPlainText("" if text is None else str(text))
        self.moveCursor(QTextCursor.Start)

    def text(self) -> str:
        return self.toPlainText()


class ReportTextView(ErrorSummaryView):
    """Read-only, scrollable agent report text in the neutral drawer palette."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("ReportTextView")
        self.setMinimumHeight(96)
        self.setMaximumHeight(320)
        self.setStyleSheet(
            "QPlainTextEdit#ReportTextView {"
            " background-color: #0b1220; color: #e2e8f0; border: 1px solid #1f2937;"
            " border-radius: 6px; padding: 4px; font-family: Monospace; font-size: 11px; }"
        )


class CollapsibleSection(QWidget):
    """Header button that shows/hides a content widget (collapsed by default)."""

    def __init__(self, title: str, content: QWidget, parent: Optional[QWidget] = None, expanded: bool = False) -> None:
        super().__init__(parent)
        self._title = title
        self.content = content
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.toggle_button = QPushButton(self)
        self.toggle_button.setCheckable(True)
        self.toggle_button.setFlat(True)
        self.toggle_button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.toggle_button.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-top: 1px solid #1f2937;"
            " color: #94a3b8; font-size: 11px; font-weight: 700; padding: 8px 2px; text-align: left; }"
            "QPushButton:hover { color: #e2e8f0; }"
            "QPushButton:checked { background: transparent; color: #cbd5e1; }"
        )
        self.toggle_button.toggled.connect(self.set_expanded)
        layout.addWidget(self.toggle_button)
        layout.addWidget(content)
        self.set_expanded(expanded)

    def is_expanded(self) -> bool:
        return self.toggle_button.isChecked()

    def set_expanded(self, expanded: bool) -> None:
        if self.toggle_button.isChecked() != expanded:
            self.toggle_button.blockSignals(True)
            self.toggle_button.setChecked(expanded)
            self.toggle_button.blockSignals(False)
        arrow = "▾" if expanded else "▸"
        self.toggle_button.setText(f"{arrow}  {self._title}")
        self.content.setVisible(expanded)


class Divider(QFrame):
    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.HLine)
        self.setStyleSheet("color: #1f2937; background-color: #1f2937; max-height: 1px;")


class TaskListDelegate(QStyledItemDelegate):
    """Paints task rows as two lines: name on top, colored status and agent below.

    Project (top-level) rows use the default single-line painting.
    """

    V_PAD = 5

    def _is_task(self, index) -> bool:
        return bool(index.data(TASK_TITLE_ROLE))

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:  # noqa: N802
        base = super().sizeHint(option, index)
        if not self._is_task(index):
            return QSize(base.width(), max(base.height(), 26))
        fm = QFontMetrics(option.font)
        small = QFont(option.font)
        small.setPointSizeF(max(7.0, option.font.pointSizeF() - 1))
        height = fm.height() + QFontMetrics(small).height() + 2 * self.V_PAD + 2
        return QSize(base.width(), height)

    def paint(self, painter, option: QStyleOptionViewItem, index) -> None:
        if not self._is_task(index):
            super().paint(painter, option, index)
            return

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        title = str(index.data(TASK_TITLE_ROLE) or "")
        status = str(index.data(TASK_STATUS_ROLE) or "")
        agent = str(index.data(TASK_AGENT_ROLE) or "")

        # Draw background/selection/hover only (no text)
        opt.text = ""
        style = opt.widget.style() if opt.widget else None
        if style is not None:
            style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)

        rect: QRect = option.rect.adjusted(6, self.V_PAD, -6, -self.V_PAD)
        painter.save()
        title_font = QFont(option.font)
        title_font.setWeight(QFont.DemiBold)
        fm_title = QFontMetrics(title_font)
        painter.setFont(title_font)
        painter.setPen(QColor("#f1f5f9"))
        title_rect = QRect(rect.left(), rect.top(), rect.width(), fm_title.height())
        painter.drawText(title_rect, Qt.AlignLeft | Qt.AlignVCenter, fm_title.elidedText(title, Qt.ElideRight, rect.width()))

        small = QFont(option.font)
        small.setPointSizeF(max(7.0, option.font.pointSizeF() - 1))
        fm_small = QFontMetrics(small)
        painter.setFont(small)
        y2 = title_rect.bottom() + 2
        line_rect = QRect(rect.left(), y2, rect.width(), fm_small.height())

        status_text = f"● {status}"
        status_w = min(fm_small.horizontalAdvance(status_text), rect.width())
        painter.setPen(QColor(status_color(status)))
        painter.drawText(QRect(line_rect.left(), y2, status_w, line_rect.height()), Qt.AlignLeft | Qt.AlignVCenter,
                         fm_small.elidedText(status_text, Qt.ElideRight, rect.width()))
        remaining = rect.width() - status_w - 8
        if agent and agent != "-" and remaining > 20:
            painter.setPen(QColor("#94a3b8"))
            painter.drawText(QRect(line_rect.left() + status_w + 8, y2, remaining, line_rect.height()),
                             Qt.AlignLeft | Qt.AlignVCenter, fm_small.elidedText(agent, Qt.ElideRight, remaining))
        painter.restore()
