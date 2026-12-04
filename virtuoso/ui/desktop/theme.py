"""Modern dark theme styling and color tokens for Virtuoso Desktop V2."""

DARK_THEME_QSS = """
/* Virtuoso Desktop V2 - Modern Dark Theme */

QWidget {
    background-color: #0d1117;
    color: #e6edf3;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    font-size: 13px;
    selection-background-color: #1f6feb;
    selection-color: #ffffff;
}

QMainWindow {
    background-color: #0b0f14;
}

/* Sidebar Navigation */
QFrame#SidebarFrame {
    background-color: #111827;
    border-right: 1px solid #1f2937;
}

QPushButton.NavBtn {
    text-align: left;
    padding: 10px 8px;
    border: none;
    border-radius: 6px;
    background-color: transparent;
    color: #9ca3af;
    font-weight: 500;
    font-size: 13px;
}

QPushButton.NavBtn:hover {
    background-color: #1f2937;
    color: #f3f4f6;
}

QPushButton.NavBtn:checked, QPushButton.NavBtn[active="true"] {
    background-color: #1e3a5f;
    color: #38bdf8;
    font-weight: 600;
    border-left: 3px solid #38bdf8;
    padding-left: 5px;
}

/* Top Header Bar */
QFrame#HeaderBar {
    background-color: #111827;
    border-bottom: 1px solid #1f2937;
    padding: 6px 12px;
}

/* Stat Cards - Compact Single Card (No inner boxes) */
QFrame#StatCard, QFrame.StatCard {
    background-color: #111827;
    border: 1px solid #243047;
    border-radius: 8px;
    padding: 10px 14px;
}

QFrame#StatCard:hover, QFrame.StatCard:hover {
    border-color: #38bdf8;
    background-color: #162238;
}

QFrame#StatCard QLabel, QFrame.StatCard QLabel {
    border: none;
    background: transparent;
    padding: 0px;
    margin: 0px;
}

QLabel.StatValue {
    font-size: 22px;
    font-weight: 700;
    color: #f8fafc;
}

QLabel.StatTitle {
    font-size: 11px;
    font-weight: 600;
    color: #94a3b8;
    text-transform: uppercase;
}

/* Standard Buttons */
QPushButton {
    background-color: #21262d;
    color: #c9d1d9;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 6px 14px;
    font-weight: 500;
}

QPushButton:hover {
    background-color: #30363d;
    color: #f0f6fc;
    border-color: #8b949e;
}

QPushButton:pressed {
    background-color: #161b22;
}

QPushButton:disabled {
    background-color: #161b22;
    color: #484f58;
    border-color: #21262d;
}

QPushButton.PrimaryBtn {
    background-color: #0284c7;
    color: #ffffff;
    border: 1px solid #0369a1;
    font-weight: 600;
}

QPushButton.PrimaryBtn:hover {
    background-color: #0369a1;
    border-color: #38bdf8;
}

QPushButton.SuccessBtn {
    background-color: #059669;
    color: #ffffff;
    border: 1px solid #047857;
    font-weight: 600;
}

QPushButton.SuccessBtn:hover {
    background-color: #047857;
}

QPushButton.WarningBtn {
    background-color: #d97706;
    color: #ffffff;
    border: 1px solid #b45309;
    font-weight: 600;
}

QPushButton.WarningBtn:hover {
    background-color: #b45309;
}

QPushButton.DangerBtn {
    background-color: #dc2626;
    color: #ffffff;
    border: 1px solid #b91c1c;
    font-weight: 600;
}

QPushButton.DangerBtn:hover {
    background-color: #b91c1c;
}

/* Inputs & Form Controls */
QLineEdit, QPlainTextEdit, QTextEdit {
    background-color: #0d1117;
    color: #f0f6fc;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 6px 10px;
}

QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {
    border-color: #38bdf8;
    background-color: #0b0f14;
}

QComboBox {
    background-color: #161b22;
    color: #f0f6fc;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 5px 12px;
    min-width: 120px;
}

QComboBox:hover {
    border-color: #8b949e;
}

QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 20px;
    border-left: none;
}

QComboBox QAbstractItemView {
    background-color: #161b22;
    color: #f0f6fc;
    border: 1px solid #30363d;
    selection-background-color: #1f6feb;
    selection-color: #ffffff;
    outline: none;
}

/* Tree & Tables */
QTreeWidget, QTableWidget {
    background-color: #0d1117;
    color: #f0f6fc;
    border: 1px solid #21262d;
    border-radius: 6px;
    gridline-color: #21262d;
    alternate-background-color: #111620;
}

QTreeWidget::item, QTableWidget::item {
    padding: 4px 6px;
    border: none;
}

QTreeWidget::item:hover, QTableWidget::item:hover {
    background-color: #161e2e;
}

QTreeWidget::item:selected, QTableWidget::item:selected {
    background-color: #1e3a5f;
    color: #f0f6fc;
}

QHeaderView::section {
    background-color: #161b22;
    color: #8b949e;
    padding: 6px 8px;
    border: none;
    border-bottom: 1px solid #30363d;
    border-right: 1px solid #21262d;
    font-weight: 600;
    font-size: 11px;
    text-transform: uppercase;
}

/* Tabs */
QTabWidget::pane {
    border: 1px solid #21262d;
    border-radius: 6px;
    background-color: #0d1117;
    top: -1px;
}

QTabBar::tab {
    background-color: #161b22;
    color: #8b949e;
    padding: 8px 16px;
    border: 1px solid #21262d;
    border-bottom: none;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    margin-right: 2px;
    font-weight: 500;
}

QTabBar::tab:hover {
    background-color: #1f2937;
    color: #f0f6fc;
}

QTabBar::tab:selected {
    background-color: #0d1117;
    color: #38bdf8;
    border: 1px solid #30363d;
    border-bottom: 1px solid #0d1117;
    font-weight: 600;
}

/* Group Boxes */
QGroupBox {
    background-color: #111827;
    border: 1px solid #1f2937;
    border-radius: 8px;
    margin-top: 24px;
    padding: 12px 10px 10px 10px;
    font-weight: 600;
}

QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 12px;
    padding: 0 6px;
    color: #94a3b8;
    font-size: 11px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.5px;
}

/* Splitters */
QSplitter::handle {
    background-color: #1f2937;
}

QSplitter::handle:horizontal {
    width: 2px;
}

QSplitter::handle:vertical {
    height: 2px;
}

/* Scrollbars */
QScrollBar:vertical {
    background-color: #0d1117;
    width: 8px;
    margin: 0px;
}

QScrollBar::handle:vertical {
    background-color: #30363d;
    min-height: 24px;
    border-radius: 4px;
}

QScrollBar::handle:vertical:hover {
    background-color: #484f58;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}

QScrollBar:horizontal {
    background-color: #0d1117;
    height: 8px;
    margin: 0px;
}

QScrollBar::handle:horizontal {
    background-color: #30363d;
    min-width: 24px;
    border-radius: 4px;
}

QScrollBar::handle:horizontal:hover {
    background-color: #484f58;
}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
}

/* Status Bar */
QStatusBar {
    background-color: #111827;
    border-top: 1px solid #1f2937;
    color: #94a3b8;
    font-size: 12px;
    padding: 2px 8px;
}

/* Dialogs */
QDialog {
    background-color: #0d1117;
    color: #f0f6fc;
}

/* Checkbox */
QCheckBox {
    color: #c9d1d9;
    spacing: 8px;
}

QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border: 1px solid #30363d;
    border-radius: 3px;
    background-color: #161b22;
}

QCheckBox::indicator:hover {
    border-color: #38bdf8;
}

QCheckBox::indicator:checked {
    background-color: #0284c7;
    border-color: #38bdf8;
}
"""
