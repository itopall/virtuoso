"""Agent Sessions view for Virtuoso Desktop M2."""

from typing import Any, Dict, List, Optional
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QComboBox,
)


class SessionsPanel(QWidget):
    """Panel listing live and finished agent execution sessions (Codex, Claude, etc.)."""

    task_selected = Signal(str)
    refresh_requested = Signal()
    page_requested = Signal(int, int)  # offset, limit

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.raw_sessions: List[Dict[str, Any]] = []
        self.filtered_sessions: List[Dict[str, Any]] = []
        self.selected_task_id: Optional[str] = None
        self.current_page: int = 1
        self.page_size: int = 50
        self.current_offset: int = 0
        self.total_count: int = 0
        self.is_connected: bool = True

        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(6)

        # 1. Top Controls: title row (title + actions) and filter row.
        # A single row overflowed the panel at 1366x768 and clipped the title/filter.
        title_row = QHBoxLayout()
        top_bar = QHBoxLayout()

        self.lbl_title = QLabel("<b>AJAN OTURUMLARI</b> (0 oturum)", self)
        title_row.addWidget(self.lbl_title)
        title_row.addStretch()

        top_bar.addWidget(QLabel("Ajan:", self))
        self.agent_filter_combo = QComboBox(self)
        self.agent_filter_combo.addItems(["Tüm Ajanlar", "codex", "claude", "antigravity"])
        self.agent_filter_combo.currentIndexChanged.connect(self._on_filter_changed)
        top_bar.addWidget(self.agent_filter_combo)

        top_bar.addSpacing(10)
        top_bar.addWidget(QLabel("Durum:", self))
        self.status_filter_combo = QComboBox(self)
        self.status_filter_combo.addItems(["Tümü", "Yalnızca Aktif", "Yalnızca Sonlanmış"])
        self.status_filter_combo.currentIndexChanged.connect(self._on_filter_changed)
        top_bar.addWidget(self.status_filter_combo)

        top_bar.addSpacing(10)
        self.lbl_task_filter = QLabel("", self)
        self.lbl_task_filter.setStyleSheet("color: #0d6efd; font-weight: bold;")
        self.lbl_task_filter.setVisible(False)
        top_bar.addWidget(self.lbl_task_filter)

        self.btn_clear_task_filter = QPushButton("✕ Filtreyi Kaldır", self)
        self.btn_clear_task_filter.setMaximumHeight(24)
        self.btn_clear_task_filter.setVisible(False)
        self.btn_clear_task_filter.clicked.connect(self.clear_task_filter)
        top_bar.addWidget(self.btn_clear_task_filter)

        top_bar.addStretch()

        self.btn_jump_to_task = QPushButton("➔ Göreve Git", self)
        self.btn_jump_to_task.setStyleSheet("font-weight: bold; background-color: #e2e8f0;")
        self.btn_jump_to_task.setEnabled(False)
        self.btn_jump_to_task.clicked.connect(self._on_jump_clicked)
        title_row.addWidget(self.btn_jump_to_task)

        self.btn_refresh = QPushButton("Yenile", self)
        self.btn_refresh.setMaximumHeight(26)
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)
        title_row.addWidget(self.btn_refresh)

        layout.addLayout(title_row)
        layout.addLayout(top_bar)

        # 2. Offline / Disconnect Banner
        self.disconnect_banner = QLabel(
            "⚠ Daemon bağlantısı kesildi. Çevrimdışı moddasınız; son bilinen oturumlar korunuyor.",
            self,
        )
        self.disconnect_banner.setStyleSheet(
            "background-color: #78350f; color: #fef3c7; font-weight: bold; padding: 6px; border: 1px solid #92400e; border-radius: 4px;"
        )
        self.disconnect_banner.setVisible(False)
        layout.addWidget(self.disconnect_banner)

        # 3. Sessions Table
        self.table = QTableWidget(self)
        headers = [
            "Durum",
            "Ajan",
            "Görev ID",
            "Attempt",
            "Run ID",
            "Başlangıç",
            "Bitiş / Sonlanma",
            "Workspace",
            "Son Log / Hata Özeti",
        ]
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setAlternatingRowColors(True)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        header.setSectionResizeMode(1, QHeaderView.Interactive)
        header.setSectionResizeMode(2, QHeaderView.Interactive)
        header.setSectionResizeMode(3, QHeaderView.Interactive)
        header.setSectionResizeMode(4, QHeaderView.Interactive)
        header.setSectionResizeMode(5, QHeaderView.Interactive)
        header.setSectionResizeMode(6, QHeaderView.Interactive)
        header.setSectionResizeMode(7, QHeaderView.Interactive)
        header.setSectionResizeMode(8, QHeaderView.Stretch)

        self.table.setColumnWidth(0, 105)
        self.table.setColumnWidth(1, 95)
        self.table.setColumnWidth(2, 210)
        self.table.setColumnWidth(3, 70)
        self.table.setColumnWidth(4, 120)
        self.table.setColumnWidth(5, 140)
        self.table.setColumnWidth(6, 140)
        self.table.setColumnWidth(7, 130)

        self.table.itemSelectionChanged.connect(self._on_table_selection_changed)
        self.table.itemDoubleClicked.connect(self._on_table_double_clicked)
        layout.addWidget(self.table)

        # 4. Pagination Bar
        page_bar = QHBoxLayout()
        self.btn_prev_page = QPushButton("◀ Önceki Sayfa", self)
        self.btn_prev_page.setEnabled(False)
        self.btn_prev_page.clicked.connect(self._prev_page)
        page_bar.addWidget(self.btn_prev_page)

        self.lbl_page_info = QLabel("Sayfa 1 / 1 (Toplam 0)", self)
        self.lbl_page_info.setAlignment(Qt.AlignCenter)
        page_bar.addWidget(self.lbl_page_info)

        self.btn_next_page = QPushButton("Sonraki Sayfa ▶", self)
        self.btn_next_page.setEnabled(False)
        self.btn_next_page.clicked.connect(self._next_page)
        page_bar.addWidget(self.btn_next_page)

        layout.addLayout(page_bar)

    def set_connection_status(self, is_connected: bool, message: Optional[str] = None) -> None:
        self.is_connected = is_connected
        if is_connected:
            self.disconnect_banner.setVisible(False)
        else:
            txt = message or "Daemon bağlantısı kesildi. Çevrimdışı moddasınız; son bilinen oturumlar korunuyor."
            self.disconnect_banner.setText(f"⚠ {txt}")
            self.disconnect_banner.setVisible(True)

    def reset_pagination(self) -> None:
        self.current_page = 1
        self.current_offset = 0

    def set_sessions(
        self,
        sessions_data: Any,
        total: Optional[int] = None,
        offset: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> None:
        if isinstance(sessions_data, dict):
            raw = sessions_data.get("sessions", [])
            tot = sessions_data.get("total", len(raw))
            off = sessions_data.get("offset", 0)
            lim = sessions_data.get("limit", self.page_size)
        else:
            raw = list(sessions_data or [])
            tot = total if total is not None else len(raw)
            off = offset if offset is not None else 0
            lim = limit if limit is not None else self.page_size

        self.raw_sessions = raw
        self.total_count = tot
        self.current_offset = off
        self.page_size = lim if lim > 0 else 50
        self.current_page = (self.current_offset // self.page_size) + 1 if self.page_size > 0 else 1
        self._apply_filters()

    def filter_by_task(self, task_id: Optional[str]) -> None:
        self.selected_task_id = task_id
        self.current_page = 1
        self.current_offset = 0
        if task_id:
            short_id = task_id if len(task_id) <= 14 else task_id[:13] + "…"
            self.lbl_task_filter.setText(f"Filtre: {short_id}")
            self.lbl_task_filter.setToolTip(f"Görev filtresi: {task_id}")
            self.lbl_task_filter.setVisible(True)
            self.btn_clear_task_filter.setVisible(True)
        else:
            self.lbl_task_filter.setVisible(False)
            self.btn_clear_task_filter.setVisible(False)
        self._apply_filters()

    def clear_task_filter(self) -> None:
        self.filter_by_task(None)
        self.page_requested.emit(0, self.page_size)

    def _on_filter_changed(self) -> None:
        self.current_page = 1
        self.current_offset = 0
        self._apply_filters()

    def _apply_filters(self) -> None:
        agent_idx = self.agent_filter_combo.currentIndex()
        agent_text = self.agent_filter_combo.currentText().lower()
        status_idx = self.status_filter_combo.currentIndex()

        filtered = []
        for s in self.raw_sessions:
            if self.selected_task_id and s.get("task_id") != self.selected_task_id:
                continue

            if agent_idx > 0:
                s_agent = str(s.get("agent") or "").lower()
                if agent_text not in s_agent:
                    continue

            is_active = bool(s.get("is_active"))
            if status_idx == 1 and not is_active:
                continue
            if status_idx == 2 and is_active:
                continue

            filtered.append(s)

        self.filtered_sessions = filtered
        self._render_current_page()

    def _render_current_page(self) -> None:
        if len(self.filtered_sessions) > self.page_size:
            start_idx = (self.current_page - 1) * self.page_size
            end_idx = min(start_idx + self.page_size, len(self.filtered_sessions))
            page_items = self.filtered_sessions[start_idx:end_idx]
            total_items = self.total_count if self.total_count > len(self.filtered_sessions) else len(self.filtered_sessions)
        else:
            page_items = self.filtered_sessions
            total_items = max(self.total_count, len(self.filtered_sessions))

        active_count = sum(1 for s in self.filtered_sessions if s.get("is_active"))
        finished_count = len(self.filtered_sessions) - active_count

        # The task filter is shown by lbl_task_filter; repeating the full id here
        # forced the header wider than the panel at 1366x768 and clipped it.
        self.lbl_title.setText(
            f"<b>AJAN OTURUMLARI</b> — {active_count} aktif, {finished_count} sonlanmış (Toplam {total_items})"
        )

        total_pages = max(1, (total_items + self.page_size - 1) // self.page_size)
        self.current_page = min(self.current_page, total_pages)

        self.table.setRowCount(len(page_items))
        for row, s in enumerate(page_items):
            is_active = bool(s.get("is_active"))
            status_val = str(s.get("status") or "")

            if is_active:
                status_text = "● AKTİF"
                status_color = QColor("#10b981")
            elif status_val in {"succeeded", "completed"} or s.get("exit_code") == 0:
                status_text = "✓ Başarılı"
                status_color = QColor("#38bdf8")
            elif status_val in {"failed"} or (s.get("exit_code") not in (None, 0)):
                status_text = "✕ Hata"
                status_color = QColor("#ef4444")
            elif status_val in {"cancelled"}:
                status_text = "⊘ İptal"
                status_color = QColor("#94a3b8")
            else:
                status_text = status_val.capitalize() or "Sonlandı"
                status_color = QColor("#cbd5e1")

            item_status = QTableWidgetItem(status_text)
            item_status.setForeground(status_color)
            font = item_status.font()
            font.setBold(True)
            item_status.setFont(font)
            item_status.setData(Qt.UserRole, s)

            item_agent = QTableWidgetItem(str(s.get("agent") or "unknown"))
            item_task = QTableWidgetItem(str(s.get("task_id") or "-"))
            item_task.setFont(QFont("Monospace", 9))

            item_att = QTableWidgetItem(str(s.get("attempt") or "1"))
            item_att.setTextAlignment(Qt.AlignCenter)

            item_run = QTableWidgetItem(str(s.get("run_id") or "-"))
            item_run.setFont(QFont("Monospace", 9))

            item_start = QTableWidgetItem(str(s.get("started_at") or "-")[:19])
            item_finish = QTableWidgetItem(str(s.get("completed_at") or "-")[:19])

            ws = str(s.get("workspace_id") or s.get("workspace_path") or "-")
            item_ws = QTableWidgetItem(ws)
            item_ws.setFont(QFont("Monospace", 9))

            log_preview = str(s.get("error") or s.get("log_preview") or "-")
            item_log = QTableWidgetItem(log_preview.replace("\n", " ⏎ "))
            if s.get("error"):
                item_log.setForeground(QColor("#dc3545"))

            self.table.setItem(row, 0, item_status)
            self.table.setItem(row, 1, item_agent)
            self.table.setItem(row, 2, item_task)
            self.table.setItem(row, 3, item_att)
            self.table.setItem(row, 4, item_run)
            self.table.setItem(row, 5, item_start)
            self.table.setItem(row, 6, item_finish)
            self.table.setItem(row, 7, item_ws)
            self.table.setItem(row, 8, item_log)

        self.lbl_page_info.setText(
            f"Sayfa {self.current_page} / {total_pages} (Gösterilen: {len(page_items)} / Toplam: {total_items})"
        )
        self.btn_prev_page.setEnabled(self.current_page > 1)
        self.btn_next_page.setEnabled(self.current_page < total_pages)
        self._on_table_selection_changed()

    def _prev_page(self) -> None:
        if self.current_page > 1:
            self.current_page -= 1
            self.current_offset = (self.current_page - 1) * self.page_size
            if len(self.filtered_sessions) > self.page_size:
                self._render_current_page()
            self.page_requested.emit(self.current_offset, self.page_size)

    def _next_page(self) -> None:
        total_items = max(self.total_count, len(self.filtered_sessions))
        total_pages = max(1, (total_items + self.page_size - 1) // self.page_size)
        if self.current_page < total_pages:
            self.current_page += 1
            self.current_offset = (self.current_page - 1) * self.page_size
            if len(self.filtered_sessions) > self.page_size:
                self._render_current_page()
            self.page_requested.emit(self.current_offset, self.page_size)

    def _on_table_selection_changed(self) -> None:
        selected_rows = self.table.selectionModel().selectedRows()
        has_sel = len(selected_rows) > 0
        self.btn_jump_to_task.setEnabled(has_sel)

    def _on_jump_clicked(self) -> None:
        selected_rows = self.table.selectionModel().selectedRows()
        if not selected_rows:
            return
        row = selected_rows[0].row()
        item = self.table.item(row, 0)
        if item:
            session_data = item.data(Qt.UserRole)
            task_id = session_data.get("task_id")
            if task_id:
                self.task_selected.emit(task_id)

    def _on_table_double_clicked(self, item: QTableWidgetItem) -> None:
        row = item.row()
        status_item = self.table.item(row, 0)
        if status_item:
            session_data = status_item.data(Qt.UserRole)
            task_id = session_data.get("task_id")
            if task_id:
                self.task_selected.emit(task_id)
