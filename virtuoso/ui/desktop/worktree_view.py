"""Isolated Git Worktrees Management view for Virtuoso Desktop M2."""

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


class WorktreePanel(QWidget):
    """Panel displaying canonical isolated Git worktree workspaces (read-only safe)."""

    task_selected = Signal(str)
    refresh_requested = Signal()
    sync_target_requested = Signal()
    cleanup_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.raw_workspaces: List[Dict[str, Any]] = []
        self.filtered_workspaces: List[Dict[str, Any]] = []
        self.selected_task_id: Optional[str] = None
        self.current_page: int = 1
        self.page_size: int = 50
        self.is_connected: bool = True
        self.sync_project: Optional[str] = None
        self._sync_busy: bool = False
        self._cleanup_busy: bool = False

        self._init_ui()
        self._apply_sync_target_state()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(6)

        # 1. Top Controls Bar
        top_bar = QHBoxLayout()

        self.lbl_title = QLabel("<b>WORKTREE YÖNETİMİ</b> (0 alan)", self)
        top_bar.addWidget(self.lbl_title)

        top_bar.addSpacing(10)
        top_bar.addWidget(QLabel("Git Durumu:", self))
        self.clean_filter_combo = QComboBox(self)
        self.clean_filter_combo.addItems(["Tümü", "Yalnızca Temiz (Clean)", "Yalnızca Değiştirilmiş (Dirty)"])
        self.clean_filter_combo.currentIndexChanged.connect(self._apply_filters)
        top_bar.addWidget(self.clean_filter_combo)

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
        top_bar.addWidget(self.btn_jump_to_task)

        self.btn_sync_target = QPushButton("Hedef Dalı Güncelle (ff-only)", self)
        self.btn_sync_target.setMaximumHeight(26)
        self.btn_sync_target.setStyleSheet(
            "QPushButton:disabled { color: #64748b; border-color: #1f2937; }"
        )
        self.btn_sync_target.clicked.connect(self._on_sync_target_clicked)
        top_bar.addWidget(self.btn_sync_target)

        self.btn_cleanup = QPushButton("Temizlik…", self)
        self.btn_cleanup.setMaximumHeight(26)
        self.btn_cleanup.setStyleSheet(
            "QPushButton:disabled { color: #64748b; border-color: #1f2937; }"
        )
        self.btn_cleanup.clicked.connect(self._on_cleanup_clicked)
        top_bar.addWidget(self.btn_cleanup)

        self.btn_refresh = QPushButton("Yenile", self)
        self.btn_refresh.setMaximumHeight(26)
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)
        top_bar.addWidget(self.btn_refresh)

        layout.addLayout(top_bar)

        # 2. Safety & Offline Notice Bar
        info_bar = QHBoxLayout()
        self.lbl_safety_notice = QLabel(
            "🔒 <b>Güvenlik Sınırı:</b> Worktree dizinleri salt okunur gösterilir. İstemcide shell komutu çalıştırılmaz, otomatik silme veya reset yapılmaz.",
            self,
        )
        self.lbl_safety_notice.setStyleSheet(
            "background-color: #161e2e; color: #94a3b8; padding: 6px 10px; border: 1px solid #1f2937; border-radius: 4px; font-size: 11px;"
        )
        info_bar.addWidget(self.lbl_safety_notice)
        layout.addLayout(info_bar)

        self.disconnect_banner = QLabel(
            "⚠ Daemon bağlantısı kesildi. Çevrimdışı moddasınız; son bilinen worktree verileri korunuyor.",
            self,
        )
        self.disconnect_banner.setStyleSheet(
            "background-color: #78350f; color: #fef3c7; font-weight: bold; padding: 6px; border: 1px solid #92400e; border-radius: 4px;"
        )
        self.disconnect_banner.setVisible(False)
        layout.addWidget(self.disconnect_banner)

        # 3. Worktrees Table
        self.table = QTableWidget(self)
        headers = [
            "Workspace ID",
            "Görev ID",
            "Gen / Attempt",
            "Durum",
            "Git Durumu",
            "Repository",
            "Branch",
            "Base Revision",
            "Dizin Yolu (Worktree Path)",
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

        self.table.setColumnWidth(0, 130)
        self.table.setColumnWidth(1, 200)
        self.table.setColumnWidth(2, 90)
        self.table.setColumnWidth(3, 90)
        self.table.setColumnWidth(4, 95)
        self.table.setColumnWidth(5, 130)
        self.table.setColumnWidth(6, 120)
        self.table.setColumnWidth(7, 110)
        header.setSectionResizeMode(7, QHeaderView.Interactive)
        header.setSectionResizeMode(8, QHeaderView.Stretch)

        self.table.itemSelectionChanged.connect(self._on_table_selection_changed)
        self.table.itemDoubleClicked.connect(self._on_table_double_clicked)
        layout.addWidget(self.table)

        # 4. Pagination Bar
        page_bar = QHBoxLayout()
        self.btn_prev_page = QPushButton("◀ Önceki", self)
        self.btn_prev_page.setEnabled(False)
        self.btn_prev_page.clicked.connect(self._prev_page)
        page_bar.addWidget(self.btn_prev_page)

        self.lbl_page_info = QLabel("Sayfa 1 / 1 (Toplam 0)", self)
        self.lbl_page_info.setAlignment(Qt.AlignCenter)
        page_bar.addWidget(self.lbl_page_info)

        self.btn_next_page = QPushButton("Sonraki ▶", self)
        self.btn_next_page.setEnabled(False)
        self.btn_next_page.clicked.connect(self._next_page)
        page_bar.addWidget(self.btn_next_page)

        layout.addLayout(page_bar)

    def set_sync_project(self, project: Optional[str]) -> None:
        """The project whose checked-out target branch the sync button acts on."""
        self.sync_project = project or None
        self._apply_sync_target_state()

    def set_sync_target_busy(self, busy: bool) -> None:
        self._sync_busy = bool(busy)
        self._apply_sync_target_state()

    def _apply_sync_target_state(self) -> None:
        if self._sync_busy:
            enabled, tip = False, "Hedef dal işlemi sürüyor..."
        elif not self.is_connected:
            enabled, tip = False, "Daemon bağlantısı yok."
        elif not self.sync_project:
            enabled, tip = False, "Önce bir proje seçin."
        else:
            enabled, tip = True, (
                f"{self.sync_project}: remote'u fetch eder ve yalnızca fast-forward "
                "mümkünse onayınızla günceller. Önce önizleme gösterilir."
            )
        self.btn_sync_target.setEnabled(enabled)
        self.btn_sync_target.setToolTip(tip)
        self._apply_cleanup_state()

    def set_cleanup_busy(self, busy: bool) -> None:
        self._cleanup_busy = bool(busy)
        self._apply_cleanup_state()

    def _apply_cleanup_state(self) -> None:
        # Built after the sync button; the first sync-state pass runs before it exists.
        if not hasattr(self, "btn_cleanup"):
            return
        if self._cleanup_busy:
            enabled, tip = False, "Temizlik verisi alınıyor..."
        elif not self.is_connected:
            enabled, tip = False, "Daemon bağlantısı yok."
        elif not self.sync_project:
            enabled, tip = False, "Önce bir proje seçin."
        else:
            enabled, tip = True, (
                f"{self.sync_project}: temizlik adaylarını ve planlarını gösterir. "
                "Silme ayrı onayla yapılır."
            )
        self.btn_cleanup.setEnabled(enabled)
        self.btn_cleanup.setToolTip(tip)

    def _on_cleanup_clicked(self) -> None:
        if self.is_connected and self.sync_project and not self._cleanup_busy:
            self.cleanup_requested.emit()

    def _on_sync_target_clicked(self) -> None:
        if self.is_connected and self.sync_project and not self._sync_busy:
            self.sync_target_requested.emit()

    def set_connection_status(self, is_connected: bool, message: Optional[str] = None) -> None:
        self.is_connected = is_connected
        self._apply_sync_target_state()
        if is_connected:
            self.disconnect_banner.setVisible(False)
        else:
            txt = message or "Daemon bağlantısı kesildi. Çevrimdışı moddasınız; son bilinen worktree verileri korunuyor."
            self.disconnect_banner.setText(f"⚠ {txt}")
            self.disconnect_banner.setVisible(True)

    def reset_pagination(self) -> None:
        self.current_page = 1

    def set_workspaces(self, workspaces_data: List[Dict[str, Any]]) -> None:
        self.raw_workspaces = list(workspaces_data or [])
        self._apply_filters()

    def filter_by_task(self, task_id: Optional[str]) -> None:
        self.selected_task_id = task_id
        if task_id:
            self.lbl_task_filter.setText(f"Filtre: {task_id}")
            self.lbl_task_filter.setVisible(True)
            self.btn_clear_task_filter.setVisible(True)
        else:
            self.lbl_task_filter.setVisible(False)
            self.btn_clear_task_filter.setVisible(False)
        self._apply_filters()

    def clear_task_filter(self) -> None:
        self.filter_by_task(None)

    def _apply_filters(self) -> None:
        clean_idx = self.clean_filter_combo.currentIndex()

        filtered = []
        for w in self.raw_workspaces:
            if self.selected_task_id and w.get("task_id") != self.selected_task_id:
                continue

            git_st = str(w.get("git_status") or "").lower()
            is_dirty = "dirty" in git_st or bool(w.get("changed_files")) or (w.get("insertions", 0) > 0)
            if clean_idx == 1 and is_dirty:
                continue
            if clean_idx == 2 and not is_dirty:
                continue

            filtered.append(w)

        self.filtered_workspaces = filtered
        self.current_page = 1
        self._render_current_page()

    def _render_current_page(self) -> None:
        total = len(self.filtered_workspaces)
        clean_count = sum(
            1 for w in self.filtered_workspaces
            if "dirty" not in str(w.get("git_status") or "").lower() and not w.get("changed_files")
        )
        dirty_count = total - clean_count

        filter_note = f" (Görev: {self.selected_task_id})" if self.selected_task_id else ""
        self.lbl_title.setText(
            f"<b>WORKTREE YÖNETİMİ</b>{filter_note} — {clean_count} temiz, {dirty_count} değişiklikli (Toplam {total})"
        )

        total_pages = max(1, (total + self.page_size - 1) // self.page_size)
        self.current_page = min(self.current_page, total_pages)
        start_idx = (self.current_page - 1) * self.page_size
        end_idx = min(start_idx + self.page_size, total)

        page_items = self.filtered_workspaces[start_idx:end_idx]

        self.table.setRowCount(len(page_items))
        for row, w in enumerate(page_items):
            ws_id = str(w.get("workspace_id") or "-")
            task_id = str(w.get("task_id") or "-")
            attempt = str(w.get("attempt") or "1")
            status_val = str(w.get("status") or "active")

            git_st = str(w.get("git_status") or "").lower()
            changed_count = len(w.get("changed_files") or [])
            is_dirty = "dirty" in git_st or changed_count > 0 or (w.get("insertions", 0) > 0)

            item_ws = QTableWidgetItem(ws_id)
            item_ws.setFont(QFont("Monospace", 9))
            item_ws.setData(Qt.UserRole, w)

            item_task = QTableWidgetItem(task_id)
            item_task.setFont(QFont("Monospace", 9))

            item_att = QTableWidgetItem(f"Gen {attempt}")
            item_att.setTextAlignment(Qt.AlignCenter)

            item_status = QTableWidgetItem(status_val.capitalize())
            if status_val in {"ready", "completed", "succeeded"}:
                item_status.setForeground(QColor("#198754"))
            elif status_val in {"failed"}:
                item_status.setForeground(QColor("#dc3545"))
            else:
                item_status.setForeground(QColor("#0d6efd"))

            if is_dirty:
                dirty_label = f"● Dirty ({changed_count} dosya)" if changed_count else "● Dirty"
                item_git = QTableWidgetItem(dirty_label)
                item_git.setForeground(QColor("#fd7e14"))
                f = item_git.font()
                f.setBold(True)
                item_git.setFont(f)
            else:
                item_git = QTableWidgetItem("✓ Clean")
                item_git.setForeground(QColor("#198754"))

            item_repo = QTableWidgetItem(str(w.get("repository") or "-"))
            item_branch = QTableWidgetItem(str(w.get("branch") or "-"))
            item_branch.setFont(QFont("Monospace", 9))

            base_rev = str(w.get("base_revision") or "-")[:12]
            item_base = QTableWidgetItem(base_rev)
            item_base.setFont(QFont("Monospace", 9))

            path_str = str(w.get("path") or "-")
            item_path = QTableWidgetItem(path_str)
            item_path.setFont(QFont("Monospace", 9))

            self.table.setItem(row, 0, item_ws)
            self.table.setItem(row, 1, item_task)
            self.table.setItem(row, 2, item_att)
            self.table.setItem(row, 3, item_status)
            self.table.setItem(row, 4, item_git)
            self.table.setItem(row, 5, item_repo)
            self.table.setItem(row, 6, item_branch)
            self.table.setItem(row, 7, item_base)
            self.table.setItem(row, 8, item_path)

        self.lbl_page_info.setText(
            f"Sayfa {self.current_page} / {total_pages} (Gösterilen: {len(page_items)} / Toplam: {total})"
        )
        self.btn_prev_page.setEnabled(self.current_page > 1)
        self.btn_next_page.setEnabled(self.current_page < total_pages)
        self._on_table_selection_changed()

    def _prev_page(self) -> None:
        if self.current_page > 1:
            self.current_page -= 1
            self._render_current_page()

    def _next_page(self) -> None:
        total_pages = max(1, (len(self.filtered_workspaces) + self.page_size - 1) // self.page_size)
        if self.current_page < total_pages:
            self.current_page += 1
            self._render_current_page()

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
            workspace_data = item.data(Qt.UserRole)
            task_id = workspace_data.get("task_id")
            if task_id:
                self.task_selected.emit(task_id)

    def _on_table_double_clicked(self, item: QTableWidgetItem) -> None:
        row = item.row()
        ws_item = self.table.item(row, 0)
        if ws_item:
            workspace_data = ws_item.data(Qt.UserRole)
            task_id = workspace_data.get("task_id")
            if task_id:
                self.task_selected.emit(task_id)
