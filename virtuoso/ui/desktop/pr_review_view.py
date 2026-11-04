"""Pull Request and Canonical Review panel for Virtuoso Desktop M2."""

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


class PRReviewPanel(QWidget):
    """Panel showing GitHub Pull Requests and canonical operator/advisory review evidence."""

    task_selected = Signal(str)
    refresh_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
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
            self.provider_banner.setText(f"⚠ {txt}")
            self.provider_banner.setStyleSheet(
                "background-color: #fff3cd; color: #856404; border: 1px solid #ffeeba; padding: 6px 10px; border-radius: 4px; font-weight: bold;"
            )

    def set_pr_data(self, data: Dict[str, Any]) -> None:
        self.raw_data = data or {}
        self.pull_requests = list(self.raw_data.get("pull_requests") or [])
        self.reviews = list(self.raw_data.get("reviews") or [])

        provider_st = self.raw_data.get("provider_status") or {}
        is_avail = bool(provider_st.get("available"))
        msg = provider_st.get("message") or ("Bağlı" if is_avail else "Bağlanılamadı")

        if is_avail:
            self.provider_banner.setText(f"● <b>GitHub Entegrasyonu:</b> Aktif ve Kimlik Doğrulandı — {msg}")
            self.provider_banner.setStyleSheet(
                "background-color: #d1e7dd; color: #0f5132; border: 1px solid #badbcc; padding: 6px 10px; border-radius: 4px;"
            )
        else:
            self.provider_banner.setText(
                f"○ <b>GitHub Entegrasyonu:</b> Bağlanılamadı / Çevrimdışı — {msg}"
            )
            self.provider_banner.setStyleSheet(
                "background-color: #fff3cd; color: #664d03; border: 1px solid #ffecb5; padding: 6px 10px; border-radius: 4px;"
            )

        self._render_tables()

    def filter_by_task(self, task_id: Optional[str]) -> None:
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

    def _render_tables(self) -> None:
        # 1. Filter PRs
        filtered_prs = []
        for pr in self.pull_requests:
            if self.selected_task_id:
                # Check task_id in provenance or delivery
                pr_tid = pr.get("task_id") or (pr.get("source_provenance") or {}).get("task_id")
                if pr_tid and pr_tid != self.selected_task_id:
                    continue
            filtered_prs.append(pr)

        self.pr_table.setRowCount(len(filtered_prs))
        for row, pr in enumerate(filtered_prs):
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

        # 2. Filter Reviews
        filtered_revs = []
        for r in self.reviews:
            if self.selected_task_id and r.get("task_id") != self.selected_task_id:
                continue
            filtered_revs.append(r)

        self.review_table.setRowCount(len(filtered_revs))
        for row, r in enumerate(filtered_revs):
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

        self._update_selection_state()

    def _on_pr_selection_changed(self) -> None:
        self._update_selection_state()
        selected_rows = self.pr_table.selectionModel().selectedRows()
        if not selected_rows:
            self.lbl_pr_details.setText("Detay için bir PR seçin.")
            return
        row = selected_rows[0].row()
        item = self.pr_table.item(row, 0)
        if item:
            pr = item.data(Qt.UserRole)
            num = pr.get("remote_pr_number")
            url = pr.get("remote_pr_url") or "URL atanmadı"
            author = pr.get("created_by") or "operator"
            dt = pr.get("created_at") or "-"
            commit = pr.get("expected_source_commit") or "-"
            reason = pr.get("failure_reason") or ""
            detail_txt = f"PR: #{num} | URL: {url} | Oluşturan: {author} | Tarih: {dt} | Commit: {commit[:12]}"
            if reason:
                detail_txt += f" | Hata: {reason}"
            self.lbl_pr_details.setText(detail_txt)

    def _on_review_selection_changed(self) -> None:
        self._update_selection_state()
        selected_rows = self.review_table.selectionModel().selectedRows()
        if not selected_rows:
            self.review_reason_box.clear()
            return
        row = selected_rows[0].row()
        item = self.review_table.item(row, 0)
        if item:
            r = item.data(Qt.UserRole)
            reason = r.get("reason") or "Gerekçe belirtilmedi"
            val_summary = r.get("validation_summary") or ""
            text = f"GEREKÇE: {reason}\n"
            if val_summary:
                text += f"\nDOĞRULAMA KANITI:\n{val_summary}"
            self.review_reason_box.setPlainText(text)

    def _update_selection_state(self) -> None:
        has_pr = len(self.pr_table.selectionModel().selectedRows()) > 0
        has_rev = len(self.review_table.selectionModel().selectedRows()) > 0
        self.btn_jump_to_task.setEnabled(has_pr or has_rev)

    def _on_jump_clicked(self) -> None:
        pr_rows = self.pr_table.selectionModel().selectedRows()
        if pr_rows:
            item = self.pr_table.item(pr_rows[0].row(), 0)
            if item:
                pr = item.data(Qt.UserRole)
                tid = pr.get("task_id") or (pr.get("source_provenance") or {}).get("task_id")
                if tid:
                    self.task_selected.emit(tid)
                    return

        rev_rows = self.review_table.selectionModel().selectedRows()
        if rev_rows:
            item = self.review_table.item(rev_rows[0].row(), 0)
            if item:
                r = item.data(Qt.UserRole)
                tid = r.get("task_id")
                if tid:
                    self.task_selected.emit(tid)

    def _on_pr_double_clicked(self, item: QTableWidgetItem) -> None:
        row = item.row()
        it = self.pr_table.item(row, 0)
        if it:
            pr = it.data(Qt.UserRole)
            tid = pr.get("task_id") or (pr.get("source_provenance") or {}).get("task_id")
            if tid:
                self.task_selected.emit(tid)

    def _on_review_double_clicked(self, item: QTableWidgetItem) -> None:
        row = item.row()
        it = self.review_table.item(row, 0)
        if it:
            r = it.data(Qt.UserRole)
            tid = r.get("task_id")
            if tid:
                self.task_selected.emit(tid)
