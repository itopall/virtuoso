"""Pull Request and Canonical Review panel for Virtuoso Desktop M2."""

import sys
from typing import Any, Dict, List, Optional
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QGroupBox,
)


def ensure_immortal_singletons() -> None:
    """Safeguard Python singletons (None) against PySide6/Shiboken6 refcount decref bugs.

    In Python < 3.12, PySide6 6.12.0 C++ bindings for methods returning void fail to
    incref Py_None before returning, causing Python to decref Py_None after statement
    execution until refcount reaches 0 (causing 'none_dealloc: deallocating None').
    By artificially boosting refcount by a large number, we emulate Python 3.12 immortal singletons.
    """
    if sys.version_info < (3, 12):
        try:
            import ctypes
            if sys.getrefcount(None) < 50_000_000:
                ctypes.c_long.from_address(id(None)).value += 100_000_000
        except Exception:
            pass


ensure_immortal_singletons()


class _SignalBlocker:
    """Context manager to block signals safely on QObjects during table reconstruction."""

    def __init__(self, *objects) -> None:
        self._objects = [o for o in objects if o is not None]
        self._blocked: List[tuple] = []

    def __enter__(self) -> "_SignalBlocker":
        for o in self._objects:
            try:
                self._blocked.append((o, o.signalsBlocked()))
                o.blockSignals(True)
            except (RuntimeError, AttributeError):
                pass
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        for o, was_blocked in reversed(self._blocked):
            try:
                o.blockSignals(was_blocked)
            except (RuntimeError, AttributeError):
                pass


class PRReviewPanel(QWidget):
    """Panel showing GitHub Pull Requests and canonical operator/advisory review evidence."""

    task_selected = Signal(str)
    refresh_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        ensure_immortal_singletons()
        self.raw_data: Dict[str, Any] = {}
        self.pull_requests: List[Dict[str, Any]] = []
        self.reviews: List[Dict[str, Any]] = []
        self.selected_task_id: Optional[str] = None
        self.is_connected: bool = True

        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(6)

        # 1. Top Controls & Status Banner
        top_bar = QHBoxLayout()

        self.lbl_title = QLabel("<b>GITHUB PR VE İNCELEME KANITLARI</b>", self)
        top_bar.addWidget(self.lbl_title)

        top_bar.addSpacing(15)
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

        self.btn_refresh = QPushButton("Yenile", self)
        self.btn_refresh.setMaximumHeight(26)
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)
        top_bar.addWidget(self.btn_refresh)

        layout.addLayout(top_bar)

        # 2. Connection & Provider Status Banner
        self.provider_banner = QLabel("", self)
        self.provider_banner.setWordWrap(True)
        self.provider_banner.setStyleSheet(
            "padding: 6px 10px; border-radius: 4px; font-size: 12px; font-weight: bold;"
        )
        layout.addWidget(self.provider_banner)

        # 3. Splitter for PRs (Top) and Reviews (Bottom)
        splitter = QSplitter(Qt.Vertical, self)
        splitter.setChildrenCollapsible(False)

        # --- Top: Pull Requests Group ---
        pr_group = QGroupBox("GITHUB PULL REQUESTLER (REMOTE DELIVERY)", self)
        pr_layout = QVBoxLayout(pr_group)
        pr_layout.setContentsMargins(4, 6, 4, 4)

        self.pr_table = QTableWidget(self)
        pr_headers = [
            "PR # / ID",
            "Başlık",
            "Görev / Delivery",
            "Head Ref",
            "Base Ref",
            "Kanonik Durum",
            "Remote State",
            "Checks",
        ]
        self.pr_table.setColumnCount(len(pr_headers))
        self.pr_table.setHorizontalHeaderLabels(pr_headers)
        self.pr_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.pr_table.setSelectionMode(QTableWidget.SingleSelection)
        self.pr_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.pr_table.setAlternatingRowColors(True)

        pr_header = self.pr_table.horizontalHeader()
        pr_header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        pr_header.setSectionResizeMode(1, QHeaderView.Stretch)
        pr_header.setSectionResizeMode(2, QHeaderView.Interactive)
        pr_header.setSectionResizeMode(3, QHeaderView.Interactive)
        pr_header.setSectionResizeMode(4, QHeaderView.Interactive)
        pr_header.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        pr_header.setSectionResizeMode(6, QHeaderView.ResizeToContents)
        pr_header.setSectionResizeMode(7, QHeaderView.ResizeToContents)

        self.pr_table.itemSelectionChanged.connect(self._on_pr_selection_changed)
        self.pr_table.itemDoubleClicked.connect(self._on_pr_double_clicked)
        pr_layout.addWidget(self.pr_table)

        self.lbl_pr_details = QLabel("Detay için bir PR seçin.", self)
        self.lbl_pr_details.setFont(QFont("Monospace", 9))
        self.lbl_pr_details.setStyleSheet("color: #495057; padding: 2px;")
        self.lbl_pr_details.setWordWrap(True)
        pr_layout.addWidget(self.lbl_pr_details)

        splitter.addWidget(pr_group)

        # --- Bottom: Canonical Review & Validation Evidence Group ---
        review_group = QGroupBox("KANONİK İNCELEME VE DOĞRULAMA KANITLARI (REVIEWS)", self)
        rev_layout = QVBoxLayout(review_group)
        rev_layout.setContentsMargins(4, 6, 4, 4)

        self.review_table = QTableWidget(self)
        rev_headers = [
            "Review ID",
            "Görev ID",
            "Karar",
            "İnceleyen",
            "Snapshot Commit",
            "Tarih",
            "Doğrulama Özeti",
        ]
        self.review_table.setColumnCount(len(rev_headers))
        self.review_table.setHorizontalHeaderLabels(rev_headers)
        self.review_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.review_table.setSelectionMode(QTableWidget.SingleSelection)
        self.review_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.review_table.setAlternatingRowColors(True)

        rev_header = self.review_table.horizontalHeader()
        rev_header.setSectionResizeMode(0, QHeaderView.Interactive)
        rev_header.setSectionResizeMode(1, QHeaderView.Interactive)
        rev_header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        rev_header.setSectionResizeMode(3, QHeaderView.Interactive)
        rev_header.setSectionResizeMode(4, QHeaderView.Interactive)
        rev_header.setSectionResizeMode(5, QHeaderView.Interactive)
        rev_header.setSectionResizeMode(6, QHeaderView.Stretch)

        self.review_table.itemSelectionChanged.connect(self._on_review_selection_changed)
        self.review_table.itemDoubleClicked.connect(self._on_review_double_clicked)
        rev_layout.addWidget(self.review_table)

        self.review_reason_box = QTextEdit(self)
        self.review_reason_box.setReadOnly(True)
        self.review_reason_box.setMaximumHeight(80)
        self.review_reason_box.setPlaceholderText("İnceleme kararı gerekçesi ve doğrulama kanıtı burada gösterilir...")
        self.review_reason_box.setFont(QFont("Monospace", 9))
        rev_layout.addWidget(self.review_reason_box)

        splitter.addWidget(review_group)
        splitter.setSizes([220, 260])
        layout.addWidget(splitter)

        # 4. Security Barrier Notice
        self.lbl_security = QLabel(
            "🔒 <b>Güvenlik Bariyeri:</b> Virtuoso Desktop üzerinden otomatik Git/GitHub merge, publish veya deploy tetiklenmez. Token'lar loglara ve arayüze sızdırılmaz.",
            self,
        )
        self.lbl_security.setStyleSheet(
            "background-color: #f8f9fa; color: #495057; padding: 4px 8px; border: 1px solid #dee2e6; border-radius: 4px; font-size: 11px;"
        )
        layout.addWidget(self.lbl_security)

    def set_connection_status(self, is_connected: bool, message: Optional[str] = None) -> None:
        self.is_connected = is_connected
        if not is_connected:
            txt = message or "Daemon bağlantısı kesildi. Çevrimdışı moddasınız; son bilinen PR ve inceleme verileri korunuyor."
            new_text = f"⚠ {txt}"
            if self.provider_banner.text() != new_text:
                self.provider_banner.setText(new_text)
                self.provider_banner.setStyleSheet(
                    "background-color: #fff3cd; color: #856404; border: 1px solid #ffeeba; padding: 6px 10px; border-radius: 4px; font-weight: bold;"
                )

    def set_pr_data(self, data: Dict[str, Any]) -> None:
        incoming = data or {}
        provider_st = incoming.get("provider_status") or {}
        is_avail = bool(provider_st.get("available"))
        msg = provider_st.get("message") or ("Bağlı" if is_avail else "Bağlanılamadı")

        banner_text = (
            f"● <b>GitHub Entegrasyonu:</b> Aktif ve Kimlik Doğrulandı — {msg}"
            if is_avail
            else f"○ <b>GitHub Entegrasyonu:</b> Bağlanılamadı / Çevrimdışı — {msg}"
        )
        if self.provider_banner.text() != banner_text:
            self.provider_banner.setText(banner_text)
            self.provider_banner.setStyleSheet(
                "background-color: #d1e7dd; color: #0f5132; border: 1px solid #badbcc; padding: 6px 10px; border-radius: 4px;"
                if is_avail
                else "background-color: #fff3cd; color: #664d03; border: 1px solid #ffecb5; padding: 6px 10px; border-radius: 4px;"
            )

        prs = list(incoming.get("pull_requests") or [])
        revs = list(incoming.get("reviews") or [])
        if self.raw_data == incoming and self.pull_requests == prs and self.reviews == revs:
            return

        self.raw_data = incoming
        self.pull_requests = prs
        self.reviews = revs

        self._render_tables()

    def filter_by_task(self, task_id: Optional[str]) -> None:
        if self.selected_task_id == task_id:
            return
        self.selected_task_id = task_id
        if task_id:
            self.lbl_task_filter.setText(f"Filtre: {task_id}")
            self.lbl_task_filter.setVisible(True)
            self.btn_clear_task_filter.setVisible(True)
        else:
            self.lbl_task_filter.setVisible(False)
            self.btn_clear_task_filter.setVisible(False)
        self._render_tables()

    def clear_task_filter(self) -> None:
        self.filter_by_task(None)

    @staticmethod
    def _get_selected_row(table: QTableWidget) -> Optional[int]:
        try:
            sm = table.selectionModel()
            if sm is None or not sm.hasSelection():
                return None
            selected_rows = sm.selectedRows()
            if selected_rows:
                return selected_rows[0].row()
            indexes = sm.selectedIndexes()
            if indexes:
                return indexes[0].row()
        except (RuntimeError, AttributeError):
            return None
        return None

    @staticmethod
    def _has_selection(table: QTableWidget) -> bool:
        try:
            sm = table.selectionModel()
            return bool(sm is not None and sm.hasSelection())
        except (RuntimeError, AttributeError):
            return False

    def _get_selected_pr_key(self) -> Optional[str]:
        row = self._get_selected_row(self.pr_table)
        if row is not None and 0 <= row < self.pr_table.rowCount():
            item = self.pr_table.item(row, 0)
            if item:
                pr = item.data(Qt.UserRole)
                if isinstance(pr, dict):
                    return str(pr.get("pr_record_id") or pr.get("remote_pr_number") or "")
        return None

    def _get_selected_rev_key(self) -> Optional[str]:
        row = self._get_selected_row(self.review_table)
        if row is not None and 0 <= row < self.review_table.rowCount():
            item = self.review_table.item(row, 0)
            if item:
                r = item.data(Qt.UserRole)
                if isinstance(r, dict):
                    return str(r.get("review_id") or "")
        return None

    def _render_tables(self) -> None:
        # Save selection keys to restore after rebuild
        saved_pr_key = self._get_selected_pr_key()
        saved_rev_key = self._get_selected_rev_key()

        # 1. Filter PRs
        filtered_prs = []
        for pr in self.pull_requests:
            if self.selected_task_id:
                pr_tid = pr.get("task_id") or (pr.get("source_provenance") or {}).get("task_id")
                if pr_tid and pr_tid != self.selected_task_id:
                    continue
            filtered_prs.append(pr)

        # 2. Filter Reviews
        filtered_revs = []
        for r in self.reviews:
            if self.selected_task_id and r.get("task_id") != self.selected_task_id:
                continue
            filtered_revs.append(r)

        # Block signals during table reconstruction to prevent re-entrant callbacks
        # on partially deleted or unpopulated rows.
        with _SignalBlocker(
            self.pr_table,
            self.pr_table.selectionModel(),
            self.review_table,
            self.review_table.selectionModel(),
        ):
            self._render_pr_rows(filtered_prs, saved_pr_key)
            self._render_review_rows(filtered_revs, saved_rev_key)

        self._on_pr_selection_changed()
        self._on_review_selection_changed()
        self._update_selection_state()

    def _render_pr_rows(self, filtered_prs: List[Dict[str, Any]], saved_key: Optional[str]) -> None:
        self.pr_table.setRowCount(len(filtered_prs))
        restore_row: Optional[int] = None

        for row, pr in enumerate(filtered_prs):
            pr_key = str(pr.get("pr_record_id") or pr.get("remote_pr_number") or "")
            if saved_key and pr_key == saved_key:
                restore_row = row

            pr_num = pr.get("remote_pr_number")
            num_str = f"#{pr_num}" if pr_num else str(pr.get("pr_record_id") or "-")[:12]
            pr_url = pr.get("remote_pr_url") or ""
            if pr_url:
                num_str = f"{num_str} ({pr_url})"

            item_num = QTableWidgetItem(num_str)
            item_num.setFont(QFont("Monospace", 9))
            item_num.setData(Qt.UserRole, pr)

            item_title = QTableWidgetItem(str(pr.get("title") or pr.get("body_summary") or "-"))
            item_deliv = QTableWidgetItem(str(pr.get("delivery_id") or pr.get("task_id") or "-"))
            item_deliv.setFont(QFont("Monospace", 9))

            item_head = QTableWidgetItem(str(pr.get("source_branch") or "-"))
            item_head.setFont(QFont("Monospace", 9))

            item_base = QTableWidgetItem(str(pr.get("target_branch") or "-"))
            item_base.setFont(QFont("Monospace", 9))

            st_val = str(pr.get("status") or "")
            item_st = QTableWidgetItem(st_val.capitalize())
            if st_val in {"created", "ready"}:
                item_st.setForeground(QColor("#198754"))
            elif st_val in {"cancelled", "failed"}:
                item_st.setForeground(QColor("#dc3545"))

            remote_st = str(pr.get("remote_state") or "unknown")
            item_remote = QTableWidgetItem(remote_st.capitalize())
            if remote_st in {"open"}:
                item_remote.setForeground(QColor("#0d6efd"))
            elif remote_st in {"merged"}:
                item_remote.setForeground(QColor("#6f42c1"))

            checks = str(pr.get("checks_state") or "-")
            item_checks = QTableWidgetItem(checks)

            self.pr_table.setItem(row, 0, item_num)
            self.pr_table.setItem(row, 1, item_title)
            self.pr_table.setItem(row, 2, item_deliv)
            self.pr_table.setItem(row, 3, item_head)
            self.pr_table.setItem(row, 4, item_base)
            self.pr_table.setItem(row, 5, item_st)
            self.pr_table.setItem(row, 6, item_remote)
            self.pr_table.setItem(row, 7, item_checks)

        if restore_row is not None:
            self.pr_table.selectRow(restore_row)
        else:
            self.pr_table.clearSelection()

    def _render_review_rows(self, filtered_revs: List[Dict[str, Any]], saved_key: Optional[str]) -> None:
        self.review_table.setRowCount(len(filtered_revs))
        restore_row: Optional[int] = None

        for row, r in enumerate(filtered_revs):
            rev_key = str(r.get("review_id") or "")
            if saved_key and rev_key == saved_key:
                restore_row = row

            rev_id = str(r.get("review_id") or "-")
            task_id = str(r.get("task_id") or "-")
            decision = str(r.get("decision") or r.get("status") or "-").lower()

            item_rev = QTableWidgetItem(rev_id)
            item_rev.setFont(QFont("Monospace", 9))
            item_rev.setData(Qt.UserRole, r)

            item_task = QTableWidgetItem(task_id)
            item_task.setFont(QFont("Monospace", 9))

            if decision in {"accepted", "approved"}:
                item_dec = QTableWidgetItem("✓ Kabul")
                item_dec.setForeground(QColor("#198754"))
            elif decision in {"rework"}:
                item_dec = QTableWidgetItem("↺ Rework")
                item_dec.setForeground(QColor("#ffc107"))
            elif decision in {"rejected"}:
                item_dec = QTableWidgetItem("✕ Red")
                item_dec.setForeground(QColor("#dc3545"))
            else:
                item_dec = QTableWidgetItem("⏳ Beklemede")
                item_dec.setForeground(QColor("#6c757d"))
            f = item_dec.font()
            f.setBold(True)
            item_dec.setFont(f)

            item_rev_by = QTableWidgetItem(str(r.get("reviewer") or r.get("reviewer_type") or "-"))

            snap = str(r.get("snapshot_commit") or "-")[:12]
            item_snap = QTableWidgetItem(snap)
            item_snap.setFont(QFont("Monospace", 9))

            dt = str(r.get("completed_at") or r.get("created_at") or "-")[:19]
            item_dt = QTableWidgetItem(dt)

            summary = str(r.get("validation_summary") or r.get("reason") or "-")
            item_summary = QTableWidgetItem(summary.replace("\n", " "))

            self.review_table.setItem(row, 0, item_rev)
            self.review_table.setItem(row, 1, item_task)
            self.review_table.setItem(row, 2, item_dec)
            self.review_table.setItem(row, 3, item_rev_by)
            self.review_table.setItem(row, 4, item_snap)
            self.review_table.setItem(row, 5, item_dt)
            self.review_table.setItem(row, 6, item_summary)

        if restore_row is not None:
            self.review_table.selectRow(restore_row)
        else:
            self.review_table.clearSelection()

    def _on_pr_selection_changed(self) -> None:
        self._update_selection_state()
        row = self._get_selected_row(self.pr_table)
        if row is None or row < 0 or row >= self.pr_table.rowCount():
            if self.lbl_pr_details.text() != "Detay için bir PR seçin.":
                self.lbl_pr_details.setText("Detay için bir PR seçin.")
            return
        item = self.pr_table.item(row, 0)
        if item:
            pr = item.data(Qt.UserRole)
            if isinstance(pr, dict):
                num = pr.get("remote_pr_number")
                url = pr.get("remote_pr_url") or "URL atanmadı"
                author = pr.get("created_by") or "operator"
                dt = pr.get("created_at") or "-"
                commit = str(pr.get("expected_source_commit") or "-")
                reason = pr.get("failure_reason") or ""
                detail_txt = f"PR: #{num} | URL: {url} | Oluşturan: {author} | Tarih: {dt} | Commit: {commit[:12]}"
                if reason:
                    detail_txt += f" | Hata: {reason}"
                if self.lbl_pr_details.text() != detail_txt:
                    self.lbl_pr_details.setText(detail_txt)

    def _on_review_selection_changed(self) -> None:
        self._update_selection_state()
        row = self._get_selected_row(self.review_table)
        if row is None or row < 0 or row >= self.review_table.rowCount():
            if self.review_reason_box.toPlainText():
                self.review_reason_box.clear()
            return
        item = self.review_table.item(row, 0)
        if item:
            r = item.data(Qt.UserRole)
            if isinstance(r, dict):
                reason = r.get("reason") or "Gerekçe belirtilmedi"
                val_summary = r.get("validation_summary") or ""
                text = f"GEREKÇE: {reason}\n"
                if val_summary:
                    text += f"\nDOĞRULAMA KANITI:\n{val_summary}"
                if self.review_reason_box.toPlainText() != text:
                    self.review_reason_box.setPlainText(text)

    def _update_selection_state(self) -> None:
        has_pr = self._has_selection(self.pr_table)
        has_rev = self._has_selection(self.review_table)
        target = bool(has_pr or has_rev)
        if self.btn_jump_to_task.isEnabled() != target:
            self.btn_jump_to_task.setEnabled(target)

    def _on_jump_clicked(self) -> None:
        pr_row = self._get_selected_row(self.pr_table)
        if pr_row is not None and 0 <= pr_row < self.pr_table.rowCount():
            item = self.pr_table.item(pr_row, 0)
            if item:
                pr = item.data(Qt.UserRole)
                if isinstance(pr, dict):
                    tid = pr.get("task_id") or (pr.get("source_provenance") or {}).get("task_id")
                    if tid:
                        self.task_selected.emit(tid)
                        return

        rev_row = self._get_selected_row(self.review_table)
        if rev_row is not None and 0 <= rev_row < self.review_table.rowCount():
            item = self.review_table.item(rev_row, 0)
            if item:
                r = item.data(Qt.UserRole)
                if isinstance(r, dict):
                    tid = r.get("task_id")
                    if tid:
                        self.task_selected.emit(tid)

    def _on_pr_double_clicked(self, item: QTableWidgetItem) -> None:
        if not item:
            return
        row = item.row()
        it = self.pr_table.item(row, 0)
        if it:
            pr = it.data(Qt.UserRole)
            if isinstance(pr, dict):
                tid = pr.get("task_id") or (pr.get("source_provenance") or {}).get("task_id")
                if tid:
                    self.task_selected.emit(tid)

    def _on_review_double_clicked(self, item: QTableWidgetItem) -> None:
        if not item:
            return
        row = item.row()
        it = self.review_table.item(row, 0)
        if it:
            r = it.data(Qt.UserRole)
            if isinstance(r, dict):
                tid = r.get("task_id")
                if tid:
                    self.task_selected.emit(tid)
