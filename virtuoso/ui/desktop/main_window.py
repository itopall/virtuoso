"""Main window of Virtuoso Desktop (PySide6 M1b / M2 Operations & Unified Operator Screen)."""

import os
from typing import Any, Dict, List, Optional
from PySide6.QtCore import Qt, QTimer, QThreadPool
from PySide6.QtGui import QFont, QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStatusBar,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .api_client import DesktopApiClient, ApiError, DaemonConnectionError
from .dag_view import DagPanel
from .dialogs import PublishDialog, ReworkDialog
from .pr_review_view import PRReviewPanel
from .sessions_view import SessionsPanel
from .worker import AsyncWorker
from .worktree_view import WorktreePanel


class VirtuosoMainWindow(QMainWindow):
    """Virtuoso Desktop primary window adhering to M1a and M1b specifications."""

    def __init__(
        self,
        api_client: Optional[DesktopApiClient] = None,
        refresh_interval_ms: int = 5000,
        auto_fetch: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.client = api_client or DesktopApiClient()
        self.thread_pool = QThreadPool.globalInstance()
        self.refresh_interval_ms = refresh_interval_ms

        self.projects: List[str] = []
        self.tasks_cache: List[Dict[str, Any]] = []
        self.dag_data_cache: Dict[str, Any] = {}
        self.selected_project: Optional[str] = None
        self.selected_task_id: Optional[str] = None
        self.current_task_detail: Optional[Dict[str, Any]] = None
        self.current_task_logs: Optional[Dict[str, Any]] = None
        self.timer = None

        # Concurrency & Race condition / Stale response guards
        self._fetch_in_progress: bool = False
        self._refresh_generation: int = 0
        self._refresh_pending: bool = False
        self._sessions_fetch_generation: int = 0
        self._task_request_id: int = 0

        self._init_ui()
        if refresh_interval_ms > 0:
            self._init_timer()
        if auto_fetch:
            self.refresh_all()

    def closeEvent(self, event) -> None:
        if self.timer and self.timer.isActive():
            self.timer.stop()
        super().closeEvent(event)

    def _init_ui(self) -> None:
        target_str = self.client.socket_path if self.client.is_uds else self.client.base_url
        self.setWindowTitle(f"Virtuoso Desktop [M2] - Daemon: {target_str}")
        self.resize(1280, 820)
        self.setMinimumSize(980, 680)

        central_widget = QWidget(self)
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(8, 8, 8, 8)
        main_layout.setSpacing(6)

        # 1. Top Header Bar
        header_bar = QHBoxLayout()
        self.status_indicator = QLabel("● Başlatılıyor...", self)
        self.status_indicator.setStyleSheet("font-weight: bold; color: #6c757d;")
        header_bar.addWidget(self.status_indicator)

        header_bar.addSpacing(15)
        header_bar.addWidget(QLabel("Proje:", self))
        self.project_combo = QComboBox(self)
        self.project_combo.addItem("Tüm Projeler", None)
        self.project_combo.currentIndexChanged.connect(self._on_project_changed)
        header_bar.addWidget(self.project_combo)

        header_bar.addStretch()

        self.refresh_btn = QPushButton("Yenile (Refresh)", self)
        self.refresh_btn.clicked.connect(self.refresh_all)
        header_bar.addWidget(self.refresh_btn)

        main_layout.addLayout(header_bar)

        # 2. Main Vertical Splitter: Top (3 panels: Tree | Multi-View Tabs | Details) / Bottom (Logs)
        vertical_splitter = QSplitter(Qt.Vertical, self)
        vertical_splitter.setChildrenCollapsible(False)

        # Top Horizontal Splitter
        top_splitter = QSplitter(Qt.Horizontal, self)
        top_splitter.setChildrenCollapsible(False)

        # --- Left Panel: Projects & Tasks Tree ---
        left_widget = QWidget(self)
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(QLabel("<b>PROJELER VE GÖREVLER</b>", self))

        self.tree_widget = QTreeWidget(self)
        self.tree_widget.setHeaderLabels(["İsim / Görev", "Durum", "Ajan"])
        self.tree_widget.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree_widget.itemSelectionChanged.connect(self._on_tree_selection_changed)
        left_layout.addWidget(self.tree_widget)
        top_splitter.addWidget(left_widget)

        # --- Center Panel: Unified Multi-View Tabs (DAG, Sessions, Worktrees, PR Reviews) ---
        self.center_tabs = QTabWidget(self)

        # Tab 0: Visual DAG (M1b)
        self.dag_panel = DagPanel(self)
        self.dag_panel.task_selected.connect(self._on_jump_to_task)
        self.center_tabs.addTab(self.dag_panel, "📊 Görsel DAG")

        # Tab 1: Agent Sessions (M2)
        self.sessions_panel = SessionsPanel(self)
        self.sessions_panel.task_selected.connect(self._on_jump_to_task)
        self.sessions_panel.refresh_requested.connect(self.refresh_all)
        self.sessions_panel.page_requested.connect(self._on_sessions_page_requested)
        self.center_tabs.addTab(self.sessions_panel, "🤖 Ajan Oturumları")

        # Tab 2: Worktree Management (M2)
        self.worktree_panel = WorktreePanel(self)
        self.worktree_panel.task_selected.connect(self._on_jump_to_task)
        self.worktree_panel.refresh_requested.connect(self.refresh_all)
        self.center_tabs.addTab(self.worktree_panel, "📁 Worktree Yönetimi")

        # Tab 3: PR Review Panel (M2)
        self.pr_panel = PRReviewPanel(self)
        self.pr_panel.task_selected.connect(self._on_jump_to_task)
        self.pr_panel.refresh_requested.connect(self.refresh_all)
        self.center_tabs.addTab(self.pr_panel, "🔀 PR & İnceleme")

        top_splitter.addWidget(self.center_tabs)

        # --- Right Panel: Task Details & Live Agent Sessions & Decisions ---
        right_widget = QWidget(self)
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)

        detail_group = QGroupBox("GÖREV VE CANLI AJAN DETAYI", self)
        self.form_layout = QFormLayout(detail_group)

        self.lbl_session_mode = QLabel("● Salt Okunur İzleme (Gerçek PTY kapsam dışıdır)", self)
        self.lbl_session_mode.setStyleSheet("color: #0d6efd; font-size: 11px; font-weight: bold;")
        self.lbl_task_id = QLabel("-", self)
        self.lbl_project = QLabel("-", self)
        self.lbl_status = QLabel("-", self)
        self.lbl_agent = QLabel("-", self)
        self.lbl_attempt = QLabel("-", self)
        self.lbl_run_id = QLabel("-", self)
        self.lbl_timestamps = QLabel("-", self)
        self.lbl_created = QLabel("-", self)
        self.lbl_fingerprint = QLabel("-", self)
        self.lbl_worktree = QLabel("-", self)
        self.lbl_error = QLabel("-", self)
        self.lbl_error.setWordWrap(True)

        self.form_layout.addRow("Oturum Modu:", self.lbl_session_mode)
        self.form_layout.addRow("Görev ID:", self.lbl_task_id)
        self.form_layout.addRow("Proje:", self.lbl_project)
        self.form_layout.addRow("Durum:", self.lbl_status)
        self.form_layout.addRow("Canlı Ajan:", self.lbl_agent)
        self.form_layout.addRow("Deneme (Attempt):", self.lbl_attempt)
        self.form_layout.addRow("Run ID:", self.lbl_run_id)
        self.form_layout.addRow("Zamanlar:", self.lbl_timestamps)
        self.form_layout.addRow("Tarih:", self.lbl_created)
        self.form_layout.addRow("Parmak İzi:", self.lbl_fingerprint)
        self.form_layout.addRow("Workspace:", self.lbl_worktree)
        self.form_layout.addRow("Hata Özeti:", self.lbl_error)

        right_layout.addWidget(detail_group)

        # Operator Quick Jump Navigation Bar
        nav_group = QGroupBox("GÖREV BAĞLANTILARI VE GEÇİŞ", self)
        nav_layout = QHBoxLayout(nav_group)

        self.btn_nav_dag = QPushButton("📊 DAG", self)
        self.btn_nav_dag.clicked.connect(lambda: self.center_tabs.setCurrentIndex(0))
        nav_layout.addWidget(self.btn_nav_dag)

        self.btn_nav_session = QPushButton("🤖 Oturum", self)
        self.btn_nav_session.setEnabled(False)
        self.btn_nav_session.clicked.connect(self._jump_to_current_session)
        nav_layout.addWidget(self.btn_nav_session)

        self.btn_nav_worktree = QPushButton("📁 Worktree", self)
        self.btn_nav_worktree.setEnabled(False)
        self.btn_nav_worktree.clicked.connect(self._jump_to_current_worktree)
        nav_layout.addWidget(self.btn_nav_worktree)

        self.btn_nav_pr = QPushButton("🔀 PR & Review", self)
        self.btn_nav_pr.setEnabled(False)
        self.btn_nav_pr.clicked.connect(self._jump_to_current_pr)
        nav_layout.addWidget(self.btn_nav_pr)

        right_layout.addWidget(nav_group)

        # Plan Actions Box
        self.plan_group = QGroupBox("PLAN AKSİYONLARI", self)
        plan_layout = QVBoxLayout(self.plan_group)

        self.lbl_plan_info = QLabel("İlişkili plan bulunmuyor.", self)
        plan_layout.addWidget(self.lbl_plan_info)

        plan_btn_layout = QHBoxLayout()
        self.btn_approve_plan = QPushButton("Planı Onayla", self)
        self.btn_approve_plan.setEnabled(False)
        self.btn_approve_plan.clicked.connect(self._approve_plan)
        plan_btn_layout.addWidget(self.btn_approve_plan)

        self.btn_replan = QPushButton("Revizyon İste", self)
        self.btn_replan.setEnabled(False)
        self.btn_replan.clicked.connect(self._request_replan)
        plan_btn_layout.addWidget(self.btn_replan)

        plan_layout.addLayout(plan_btn_layout)
        right_layout.addWidget(self.plan_group)

        # Review & Decisions Box
        review_group = QGroupBox("İNCELEME VE KARAR", self)
        review_layout = QVBoxLayout(review_group)

        self.lbl_review_status = QLabel("Seçim bekleniyor", self)
        self.lbl_review_status.setStyleSheet("font-size: 13px; font-weight: bold; padding: 4px;")
        review_layout.addWidget(self.lbl_review_status)

        action_btns_layout = QHBoxLayout()
        self.btn_accept = QPushButton("✓ Kabul Et", self)
        self.btn_accept.setStyleSheet("QPushButton:enabled { background-color: #28a745; color: white; font-weight: bold; padding: 5px; }")
        self.btn_accept.setEnabled(False)
        self.btn_accept.clicked.connect(self._accept_task)
        action_btns_layout.addWidget(self.btn_accept)

        self.btn_rework = QPushButton("↺ Rework", self)
        self.btn_rework.setStyleSheet("QPushButton:enabled { background-color: #ffc107; color: black; font-weight: bold; padding: 5px; }")
        self.btn_rework.setEnabled(False)
        self.btn_rework.clicked.connect(self._request_rework)
        action_btns_layout.addWidget(self.btn_rework)

        self.btn_reject = QPushButton("✕ Reddet", self)
        self.btn_reject.setStyleSheet("QPushButton:enabled { background-color: #dc3545; color: white; padding: 5px; }")
        self.btn_reject.setEnabled(False)
        self.btn_reject.clicked.connect(self._reject_task)
        action_btns_layout.addWidget(self.btn_reject)

        review_layout.addLayout(action_btns_layout)

        self.btn_publish = QPushButton("🚀 Yayınla... (Publish Modal)", self)
        self.btn_publish.setEnabled(False)
        self.btn_publish.clicked.connect(self._open_publish_dialog)
        review_layout.addWidget(self.btn_publish)

        right_layout.addWidget(review_group)
        right_layout.addStretch()
        top_splitter.addWidget(right_widget)

        # Splitter sizing (Tree 20% : Multi-View Tabs 52% : Detail/Review 28%)
        top_splitter.setSizes([260, 560, 380])
        vertical_splitter.addWidget(top_splitter)

        # --- Bottom Panel: Logs Viewer (M1b Read-Only Terminal-like Log Viewer) ---
        bottom_widget = QWidget(self)
        bottom_layout = QVBoxLayout(bottom_widget)
        bottom_layout.setContentsMargins(0, 0, 0, 0)

        log_header = QHBoxLayout()
        self.lbl_logs_title = QLabel("<b>GÖREV LOGLARI</b> (Seçili görev yok)", self)
        log_header.addWidget(self.lbl_logs_title)

        log_header.addSpacing(10)
        log_header.addWidget(QLabel("Akış:", self))
        self.log_stream_combo = QComboBox(self)
        self.log_stream_combo.addItems(["Tümü (STDOUT & STDERR)", "Yalnızca STDOUT", "Yalnızca STDERR"])
        self.log_stream_combo.currentIndexChanged.connect(self._filter_logs)
        log_header.addWidget(self.log_stream_combo)

        log_header.addSpacing(10)
        log_header.addWidget(QLabel("Tail:", self))
        self.log_tail_combo = QComboBox(self)
        self.log_tail_combo.addItems(["100 satır", "500 satır", "1000 satır", "2000 satır", "5000 satır"])
        self.log_tail_combo.setCurrentIndex(2)  # default 1000
        self.log_tail_combo.currentIndexChanged.connect(self._on_tail_changed)
        log_header.addWidget(self.log_tail_combo)

        log_header.addStretch()

        self.log_filter_input = QLineEdit(self)
        self.log_filter_input.setPlaceholderText("Loglarda ara...")
        self.log_filter_input.setMaximumWidth(180)
        self.log_filter_input.textChanged.connect(self._filter_logs)
        log_header.addWidget(self.log_filter_input)

        self.auto_scroll_checkbox = QCheckBox("Otomatik Kaydır (Auto-scroll)", self)
        self.auto_scroll_checkbox.setChecked(True)
        log_header.addWidget(self.auto_scroll_checkbox)

        self.btn_refresh_logs = QPushButton("Yenile", self)
        self.btn_refresh_logs.setMaximumHeight(24)
        self.btn_refresh_logs.clicked.connect(self._refresh_selected_task_logs)
        log_header.addWidget(self.btn_refresh_logs)

        bottom_layout.addLayout(log_header)

        self.log_text_edit = QPlainTextEdit(self)
        self.log_text_edit.setReadOnly(True)
        self.log_text_edit.setFont(QFont("Monospace", 9))
        self.log_text_edit.setPlaceholderText("Seçili görevin logları burada gösterilecektir (salt okunur)...")
        bottom_layout.addWidget(self.log_text_edit)

        vertical_splitter.addWidget(bottom_widget)
        vertical_splitter.setSizes([490, 250])

        main_layout.addWidget(vertical_splitter)

        # Status Bar
        self.status_bar = QStatusBar(self)
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("Hazır")

    def _init_timer(self) -> None:
        self.timer = QTimer(self)
        self.timer.setInterval(self.refresh_interval_ms)
        self.timer.timeout.connect(self._on_timer_tick)
        self.timer.start()

    def _on_timer_tick(self) -> None:
        # Periodic poll with guard against worker pile-up
        if self._fetch_in_progress:
            return
        self._async_fetch_data(silent=True)

    def refresh_all(self) -> None:
        self.status_bar.showMessage("Veriler güncelleniyor...")
        self._async_fetch_data(silent=False)

    def _get_current_tail_limit(self) -> int:
        txt = self.log_tail_combo.currentText()
        try:
            return int(txt.split()[0])
        except (ValueError, IndexError):
            return 1000

    def _on_tail_changed(self) -> None:
        if self.selected_project and self.selected_task_id:
            self._refresh_selected_task_logs()

    def _refresh_selected_task_logs(self) -> None:
        if self.selected_project and self.selected_task_id:
            self._async_load_task_detail(self.selected_project, self.selected_task_id)

    def _async_fetch_data(self, silent: bool = False) -> None:
        if self._fetch_in_progress:
            # Polling backpressure: record that another refresh was requested
            self._refresh_pending = True
            return

        self._refresh_generation += 1
        gen_id = self._refresh_generation
        self._fetch_in_progress = True

        selected_proj = self.selected_project
        sessions_offset = self.sessions_panel.current_offset
        sessions_limit = self.sessions_panel.page_size
        sessions_task_id = self.sessions_panel.selected_task_id

        def fetch():
            health = self.client.health()
            projects = self.client.list_projects()
            tasks = self.client.list_tasks(project=selected_proj)
            dag_data = None
            if selected_proj:
                try:
                    dag_data = self.client.get_project_dag(selected_proj)
                except ApiError as ae:
                    detail_text = getattr(ae, "detail", getattr(ae, "message", str(ae)))
                    if ae.status_code == 403:
                        err_msg = f"Yetki Hatası (403): DAG görüntüleme yetkiniz yok ({detail_text or 'Erişim reddedildi'})"
                    else:
                        err_msg = f"API Hatası ({ae.status_code}): {detail_text}"
                    dag_data = {"error": err_msg, "status_code": ae.status_code, "nodes": [], "edges": []}
                except Exception as e:
                    dag_data = {"error": f"Bağlantı/Grafik Hatası: {str(e)}", "nodes": [], "edges": []}

            sessions_data = None
            sessions_error = None
            try:
                sessions_data = self.client.list_sessions(
                    project=selected_proj,
                    task_id=sessions_task_id,
                    limit=sessions_limit,
                    offset=sessions_offset,
                )
            except ApiError as ae:
                detail_text = getattr(ae, "detail", getattr(ae, "message", str(ae)))
                if ae.status_code == 403:
                    sessions_error = f"Yetki Hatası (403): Oturum görüntüleme yetkiniz yok ({detail_text or 'Erişim reddedildi'})"
                else:
                    sessions_error = f"API Hatası ({ae.status_code}): {detail_text}"
            except Exception as e:
                sessions_error = f"Oturum Listeleme Hatası: {str(e)}"

            workspaces_data = None
            workspaces_error = None
            try:
                workspaces_data = self.client.list_workspaces(project=selected_proj)
            except ApiError as ae:
                detail_text = getattr(ae, "detail", getattr(ae, "message", str(ae)))
                if ae.status_code == 403:
                    workspaces_error = f"Yetki Hatası (403): Worktree görüntüleme yetkiniz yok ({detail_text or 'Erişim reddedildi'})"
                else:
                    workspaces_error = f"API Hatası ({ae.status_code}): {detail_text}"
            except Exception as e:
                workspaces_error = f"Worktree Listeleme Hatası: {str(e)}"

            pr_data = {}
            if selected_proj:
                try:
                    pr_data = self.client.get_project_prs_and_reviews(selected_proj)
                except Exception as e:
                    pr_data = {"error": str(e), "provider_status": {"available": False, "message": str(e)}}

            return (
                health,
                projects,
                tasks,
                dag_data,
                sessions_data,
                workspaces_data,
                pr_data,
                gen_id,
                selected_proj,
                workspaces_error,
                sessions_error,
            )

        worker = AsyncWorker(fetch)
        worker.signals.result.connect(lambda res: self._handle_fetch_success(res, silent))
        worker.signals.error.connect(lambda msg, trace: self._handle_fetch_error(msg, silent))
        self.thread_pool.start(worker)

    def _handle_fetch_success(self, result: tuple, silent: bool) -> None:
        self._fetch_in_progress = False
        health = result[0]
        projects = result[1]
        tasks = result[2]
        dag_data = result[3] if len(result) > 3 else {}
        sessions_data = result[4] if len(result) > 4 else None
        workspaces_data = result[5] if len(result) > 5 else None
        pr_data = result[6] if len(result) > 6 else {}
        gen_id = result[7] if len(result) > 7 else self._refresh_generation
        fetch_proj = result[8] if len(result) > 8 else self.selected_project
        workspaces_error = result[9] if len(result) > 9 else None
        sessions_error = result[10] if len(result) > 10 else None

        # Stale response guard: check generation and project mismatch
        if gen_id != self._refresh_generation or fetch_proj != self.selected_project:
            if self._refresh_pending:
                self._refresh_pending = False
                self._async_fetch_data(silent=True)
            return

        self.projects = projects
        self.tasks_cache = tasks
        self.dag_data_cache = dag_data

        target_str = self.client.socket_path if self.client.is_uds else self.client.base_url
        self.status_indicator.setText(f"● Connected ({target_str})")
        self.status_indicator.setStyleSheet("font-weight: bold; color: #28a745;")

        # Update M2 operator views
        if sessions_error is not None:
            self.sessions_panel.set_connection_status(False, message=sessions_error)
            self.status_bar.showMessage(sessions_error, 5000)
        else:
            if isinstance(sessions_data, dict):
                self.sessions_panel.set_sessions(
                    sessions_data.get("sessions", []),
                    total=sessions_data.get("total"),
                    offset=sessions_data.get("offset", self.sessions_panel.current_offset),
                    limit=sessions_data.get("limit", self.sessions_panel.page_size),
                )
            elif isinstance(sessions_data, list):
                self.sessions_panel.set_sessions(sessions_data)
            self.sessions_panel.set_connection_status(True)

        if workspaces_error is not None:
            # Preserve existing worktrees cache; never wipe with empty list on error!
            self.worktree_panel.set_connection_status(False, message=workspaces_error)
            self.status_bar.showMessage(workspaces_error, 5000)
        else:
            self.worktree_panel.set_workspaces(workspaces_data or [])
            self.worktree_panel.set_connection_status(True)

        if isinstance(pr_data, dict):
            self.pr_panel.set_pr_data(pr_data)
        self.pr_panel.set_connection_status(True)

        # Update project combo without clobbering selection
        current_data = self.project_combo.currentData()
        self.project_combo.blockSignals(True)
        self.project_combo.clear()
        self.project_combo.addItem("Tüm Projeler", None)
        for proj in self.projects:
            self.project_combo.addItem(proj, proj)
        if current_data in self.projects:
            idx = self.project_combo.findData(current_data)
            self.project_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.project_combo.blockSignals(False)

        # Update DAG view with new graph data
        if dag_data:
            self.dag_panel.set_graph_data(dag_data)
            if dag_data.get("error"):
                self.status_bar.showMessage(f"DAG Hatası: {dag_data['error']}", 5000)
        elif self.selected_project:
            # Construct fallback graph from tasks_cache
            nodes = []
            for t in self.tasks_cache:
                st = t.get("state", t)
                if st.get("project") == self.selected_project:
                    nodes.append({
                        "node_id": st.get("id"),
                        "task_id": st.get("id"),
                        "title": st.get("id"),
                        "derived_status": st.get("status"),
                        "agent": st.get("agent") or st.get("requested_agent"),
                        "attempt": st.get("attempt", 0),
                    })
            self.dag_panel.set_graph_data({"nodes": nodes, "edges": []})
        else:
            self.dag_panel.set_graph_data({"nodes": [], "edges": []})

        self._populate_tree()

        # Re-fetch selected task if present
        if self.selected_task_id and self.selected_project:
            self.dag_panel.select_node(self.selected_task_id)
            self._async_load_task_detail(self.selected_project, self.selected_task_id)

        if not silent:
            self.status_bar.showMessage(f"Güncellendi: {len(self.projects)} proje, {len(self.tasks_cache)} görev", 3000)

        if self._refresh_pending:
            self._refresh_pending = False
            self._async_fetch_data(silent=True)

    def _handle_fetch_error(self, error_message: str, silent: bool) -> None:
        self._fetch_in_progress = False
        target_str = self.client.socket_path if self.client.is_uds else self.client.base_url
        self.status_indicator.setText(f"○ Disconnected ({target_str})")
        self.status_indicator.setStyleSheet("font-weight: bold; color: #dc3545;")
        self.status_bar.showMessage(f"Bağlantı hatası: {error_message}")

        # Update connection status across all panels while preserving buffer/cache
        self.sessions_panel.set_connection_status(False, error_message)
        self.worktree_panel.set_connection_status(False, error_message)
        self.pr_panel.set_connection_status(False, error_message)

        if self._refresh_pending:
            self._refresh_pending = False
            self._async_fetch_data(silent=True)

        if not silent:
            QMessageBox.warning(
                self,
                "Virtuoso Daemon Bağlantı Hatası",
                f"Virtuoso servisine ulaşılamıyor:\n\n{error_message}\n\n"
                "Lütfen daemon/servisin arka planda çalıştığını kontrol edin (start_system.sh veya server.py)."
            )

    def _on_sessions_page_requested(self, offset: int, limit: int) -> None:
        self._async_fetch_sessions(offset, limit)

    def _async_fetch_sessions(self, offset: int, limit: int) -> None:
        self._sessions_fetch_generation += 1
        sess_gen = self._sessions_fetch_generation
        selected_proj = self.selected_project
        task_id = self.sessions_panel.selected_task_id

        def fetch():
            try:
                data = self.client.list_sessions(
                    project=selected_proj,
                    task_id=task_id,
                    limit=limit,
                    offset=offset,
                )
                return data, None
            except ApiError as ae:
                detail_text = getattr(ae, "detail", getattr(ae, "message", str(ae)))
                if ae.status_code == 403:
                    err_msg = f"Yetki Hatası (403): Oturum görüntüleme yetkiniz yok ({detail_text or 'Erişim reddedildi'})"
                else:
                    err_msg = f"API Hatası ({ae.status_code}): {detail_text}"
                return None, err_msg
            except Exception as e:
                return None, f"Oturum Listeleme Hatası: {str(e)}"

        def on_success(res):
            data, err = res
            if sess_gen != self._sessions_fetch_generation:
                return
            if selected_proj != self.selected_project:
                return
            if err is not None:
                self.sessions_panel.set_connection_status(False, message=err)
                self.status_bar.showMessage(err, 5000)
                return

            if isinstance(data, dict):
                self.sessions_panel.set_sessions(
                    data.get("sessions", []),
                    total=data.get("total"),
                    offset=data.get("offset", offset),
                    limit=data.get("limit", limit),
                )
            elif isinstance(data, list):
                self.sessions_panel.set_sessions(data, offset=offset, limit=limit)
            self.sessions_panel.set_connection_status(True)

        def on_error(err_msg, trace):
            if sess_gen != self._sessions_fetch_generation:
                return
            if selected_proj != self.selected_project:
                return
            self.sessions_panel.set_connection_status(False, message=err_msg)

        worker = AsyncWorker(fetch)
        worker.signals.result.connect(on_success)
        worker.signals.error.connect(on_error)
        self.thread_pool.start(worker)

    def _on_project_changed(self) -> None:
        self.selected_project = self.project_combo.currentData()
        self.sessions_panel.reset_pagination()
        self.worktree_panel.reset_pagination()
        self._sessions_fetch_generation += 1
        self._refresh_generation += 1
        self._fetch_in_progress = False
        self.refresh_all()

    def _populate_tree(self) -> None:
        selected_task = self.selected_task_id
        self.tree_widget.blockSignals(True)
        self.tree_widget.clear()

        # Group tasks by project
        project_map: Dict[str, List[Dict[str, Any]]] = {}
        for p in self.projects:
            project_map[p] = []
        for t in self.tasks_cache:
            proj = t.get("state", {}).get("project") or t.get("project") or "unknown"
            project_map.setdefault(proj, []).append(t)

        item_to_select = None
        for proj_name, task_list in project_map.items():
            if self.selected_project and proj_name != self.selected_project:
                continue
            proj_item = QTreeWidgetItem(self.tree_widget)
            proj_item.setText(0, f"📁 {proj_name} ({len(task_list)})")
            proj_item.setData(0, Qt.UserRole, {"type": "project", "name": proj_name})
            proj_item.setExpanded(True)

            for t in task_list:
                state = t.get("state", t)
                task_id = state.get("id") or "unknown"
                status = state.get("status") or "queued"
                agent = state.get("agent") or state.get("requested_agent") or "-"

                icon_str = self._status_icon(status)
                task_item = QTreeWidgetItem(proj_item)
                task_item.setText(0, f"{icon_str} {task_id}")
                task_item.setText(1, str(status).upper())
                task_item.setText(2, str(agent))
                task_item.setData(0, Qt.UserRole, {"type": "task", "project": proj_name, "task_id": task_id})

                if task_id == selected_task:
                    item_to_select = task_item

        self.tree_widget.blockSignals(False)
        if item_to_select:
            self.tree_widget.setCurrentItem(item_to_select)

    def _status_icon(self, status: str) -> str:
        s = str(status).lower()
        if "accepted" in s or "succeeded" in s or "completed" in s:
            return "[✓]"
        if "review" in s:
            return "[!]"
        if "running" in s or "in_progress" in s:
            return "[>]"
        if "failed" in s or "error" in s:
            return "[✕]"
        return "[-]"

    def _jump_to_current_session(self) -> None:
        self.center_tabs.setCurrentIndex(1)
        if self.selected_task_id:
            self.sessions_panel.filter_by_task(self.selected_task_id)
            self._async_fetch_sessions(0, self.sessions_panel.page_size)

    def _jump_to_current_worktree(self) -> None:
        self.center_tabs.setCurrentIndex(2)
        if self.selected_task_id:
            self.worktree_panel.filter_by_task(self.selected_task_id)

    def _jump_to_current_pr(self) -> None:
        self.center_tabs.setCurrentIndex(3)
        if self.selected_task_id:
            self.pr_panel.filter_by_task(self.selected_task_id)

    def _on_jump_to_task(self, task_id: str) -> None:
        """Universal synchronization across Tree, DAG, Sessions, Worktrees, PRs, and Details."""
        self.selected_task_id = task_id

        # Find matching item in tree and select it
        found_project = None
        for i in range(self.tree_widget.topLevelItemCount()):
            proj_item = self.tree_widget.topLevelItem(i)
            for j in range(proj_item.childCount()):
                child = proj_item.child(j)
                data = child.data(0, Qt.UserRole)
                if data and data.get("task_id") == task_id:
                    found_project = data["project"]
                    self.selected_project = found_project
                    self.tree_widget.blockSignals(True)
                    self.tree_widget.setCurrentItem(child)
                    self.tree_widget.blockSignals(False)
                    break
            if found_project:
                break

        # Sync DAG node highlight
        self.dag_panel.select_node(task_id)

        # Sync filter in multi-view panels
        self.sessions_panel.filter_by_task(task_id)
        self.worktree_panel.filter_by_task(task_id)
        self.pr_panel.filter_by_task(task_id)

        # Enable navigation buttons
        self.btn_nav_session.setEnabled(True)
        self.btn_nav_worktree.setEnabled(True)
        self.btn_nav_pr.setEnabled(True)

        if self.selected_project:
            self._async_load_task_detail(self.selected_project, task_id)
            self._async_fetch_sessions(0, self.sessions_panel.page_size)

    def _on_dag_node_selected(self, task_id: str) -> None:
        """Handle user clicking a node on the visual DAG."""
        self._on_jump_to_task(task_id)

    def _on_tree_selection_changed(self) -> None:
        items = self.tree_widget.selectedItems()
        if not items:
            return
        data = items[0].data(0, Qt.UserRole)
        if not data or data.get("type") != "task":
            return

        project = data["project"]
        task_id = data["task_id"]
        self.selected_project = project
        self.selected_task_id = task_id

        # Sync DAG node highlight
        self.dag_panel.select_node(task_id)

        # Sync filter in multi-view panels
        self.sessions_panel.filter_by_task(task_id)
        self.worktree_panel.filter_by_task(task_id)
        self.pr_panel.filter_by_task(task_id)

        # Enable navigation buttons
        self.btn_nav_session.setEnabled(True)
        self.btn_nav_worktree.setEnabled(True)
        self.btn_nav_pr.setEnabled(True)

        self._async_load_task_detail(project, task_id)

    def _async_load_task_detail(self, project: str, task_id: str) -> None:
        self._task_request_id += 1
        req_token = self._task_request_id
        tail_count = self._get_current_tail_limit()

        def fetch():
            detail = self.client.get_task(project, task_id)
            logs = self.client.get_task_logs(project, task_id, tail=tail_count)
            return detail, logs, project, task_id, req_token

        worker = AsyncWorker(fetch)
        worker.signals.result.connect(self._handle_task_detail_loaded)
        worker.signals.error.connect(lambda msg, trace: self.status_bar.showMessage(f"Detay yükleme hatası: {msg}"))
        self.thread_pool.start(worker)

    def _handle_task_detail_loaded(self, result: tuple) -> None:
        detail, logs = result[0], result[1]
        req_token = result[4] if len(result) > 4 else self._task_request_id

        # Stale response guard: ignore if a newer task selection occurred
        if req_token != self._task_request_id:
            return

        self.current_task_detail = detail
        self.current_task_logs = logs
        state = detail.get("state", detail)

        task_id = state.get("id", "-")
        project = state.get("project", "-")
        status = state.get("status", "-")
        agent = state.get("agent") or state.get("requested_agent") or "-"
        attempt = state.get("attempt", 0)
        created = state.get("created_at", "-")
        fingerprint = state.get("requirement_resolution_id") or state.get("routing_decision_id") or "MATCH"
        worktree = (detail.get("workspace") or {}).get("worktree_path") or state.get("active_run_id") or "-"
        run_id = state.get("active_run_id") or "-"

        # Timestamps and error
        started = state.get("started_at") or "-"
        completed = state.get("completed_at") or "-"
        timestamps_str = f"Başlangıç: {started} | Bitiş: {completed}"
        error_msg = state.get("last_error_message") or state.get("error") or "-"

        self.lbl_task_id.setText(str(task_id))
        self.lbl_project.setText(str(project))
        self.lbl_status.setText(f"<b>{str(status).upper()}</b>")
        self.lbl_agent.setText(str(agent))
        self.lbl_attempt.setText(str(attempt))
        self.lbl_run_id.setText(str(run_id))
        self.lbl_timestamps.setText(timestamps_str)
        self.lbl_created.setText(str(created))
        self.lbl_fingerprint.setText(str(fingerprint))
        self.lbl_worktree.setText(str(worktree))

        if error_msg != "-":
            self.lbl_error.setText(f"<font color='#dc3545'>{error_msg}</font>")
        else:
            self.lbl_error.setText("-")

        # Update Review & Decisions Buttons
        status_norm = str(status).lower().strip()
        is_review_pending = status_norm == "review_pending" or status_norm.endswith(".review_pending")

        self.lbl_review_status.setText(f"Durum: {status_norm.upper()}")
        if is_review_pending:
            self.lbl_review_status.setStyleSheet("background-color: #fff3cd; color: #856404; font-weight: bold; padding: 4px; border-radius: 3px;")
        else:
            self.lbl_review_status.setStyleSheet("background-color: #e9ecef; color: #495057; font-weight: bold; padding: 4px; border-radius: 3px;")

        self.btn_accept.setEnabled(is_review_pending)
        self.btn_rework.setEnabled(is_review_pending)
        self.btn_reject.setEnabled(is_review_pending)
        self.btn_publish.setEnabled(True)  # Protected dialog handles internal state

        # Plan Info and Buttons
        goal_id = state.get("goal_id")
        plan_id = state.get("plan_id")
        plan_version_id = state.get("plan_version_id")
        if goal_id and plan_id:
            self.lbl_plan_info.setText(f"Goal: {goal_id} | Plan: {plan_id}")
            self.btn_approve_plan.setEnabled(True)
            self.btn_replan.setEnabled(bool(plan_version_id))
        else:
            self.lbl_plan_info.setText("İlişkili bağımsız plan kaydı yok.")
            self.btn_approve_plan.setEnabled(False)
            self.btn_replan.setEnabled(False)

        # Enable navigation buttons
        self.btn_nav_session.setEnabled(True)
        self.btn_nav_worktree.setEnabled(True)
        self.btn_nav_pr.setEnabled(True)

        # Update Logs Viewer
        content = logs.get("content", "")
        self.raw_logs_content = content
        self.lbl_logs_title.setText(f"<b>GÖREV VE AJAN LOGLARI</b> ({task_id} - {logs.get('returned_lines', 0)} satır)")
        self._filter_logs()

    def _filter_logs(self) -> None:
        query = self.log_filter_input.text().strip().lower()
        stream_filter = self.log_stream_combo.currentIndex() if hasattr(self, "log_stream_combo") else 0
        logs_data = self.current_task_logs or {}
        attempts = logs_data.get("attempts", [])

        # If stdout/stderr distinction is available from attempts
        if attempts and stream_filter in (1, 2):
            stream_lines = []
            for att in attempts:
                att_num = att.get("attempt", 1)
                agent = att.get("agent", "unknown")
                if stream_filter == 1:
                    stdout = att.get("stdout") or ""
                    if stdout:
                        stream_lines.append(f"=== [STDOUT] Attempt {att_num} | Agent: {agent} ===")
                        stream_lines.append(stdout)
                elif stream_filter == 2:
                    stderr = att.get("stderr") or ""
                    if stderr:
                        stream_lines.append(f"=== [STDERR] Attempt {att_num} | Agent: {agent} ===")
                        stream_lines.append(stderr)
            content = "\n".join(stream_lines)
        else:
            content = getattr(self, "raw_logs_content", "")

        if not query:
            self.log_text_edit.setPlainText(content)
        else:
            lines = [l for l in content.splitlines() if query in l.lower()]
            self.log_text_edit.setPlainText("\n".join(lines))

        # Auto-scroll handling
        if hasattr(self, "auto_scroll_checkbox") and self.auto_scroll_checkbox.isChecked():
            sb = self.log_text_edit.verticalScrollBar()
            sb.setValue(sb.maximum())

    # --- Actions ---
    def _accept_task(self) -> None:
        if not self.selected_project or not self.selected_task_id:
            return
        confirm = QMessageBox.question(
            self,
            "Görevi Kabul Et",
            f"Görev '{self.selected_task_id}' kabul edilsin mi?\n\nNot: Bu işlem ASLA otomatik yayınlama yapmaz.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if confirm != QMessageBox.Yes:
            return

        def do_accept():
            return self.client.accept_task(self.selected_project, self.selected_task_id)

        worker = AsyncWorker(do_accept)
        worker.signals.result.connect(lambda res: self._on_action_success("Görev başarıyla kabul edildi."))
        worker.signals.error.connect(lambda msg, trace: QMessageBox.critical(self, "Kabul Hatası", f"İşlem başarısız:\n{msg}"))
        self.thread_pool.start(worker)

    def _request_rework(self) -> None:
        if not self.selected_project or not self.selected_task_id:
            return
        dialog = ReworkDialog(self.selected_task_id, self)
        if dialog.exec() == QDialog.Accepted:
            reason = dialog.get_reason()

            def do_rework():
                return self.client.rework_task(self.selected_project, self.selected_task_id, reason)

            worker = AsyncWorker(do_rework)
            worker.signals.result.connect(lambda res: self._on_action_success("Yeniden çalışma talebi iletildi."))
            worker.signals.error.connect(lambda msg, trace: QMessageBox.critical(self, "Rework Hatası", f"İşlem başarısız:\n{msg}"))
            self.thread_pool.start(worker)

    def _reject_task(self) -> None:
        if not self.selected_project or not self.selected_task_id:
            return
        dialog = ReworkDialog(self.selected_task_id, self)
        dialog.setWindowTitle(f"Görevi Reddet - {self.selected_task_id}")
        if dialog.exec() == QDialog.Accepted:
            reason = dialog.get_reason()

            def do_reject():
                return self.client.reject_task(self.selected_project, self.selected_task_id, reason)

            worker = AsyncWorker(do_reject)
            worker.signals.result.connect(lambda res: self._on_action_success("Görev reddedildi."))
            worker.signals.error.connect(lambda msg, trace: QMessageBox.critical(self, "Red Hatası", f"İşlem başarısız:\n{msg}"))
            self.thread_pool.start(worker)

    def _approve_plan(self) -> None:
        if not self.current_task_detail:
            return
        state = self.current_task_detail.get("state", self.current_task_detail)
        goal_id = state.get("goal_id")
        plan_id = state.get("plan_id")
        project = state.get("project")
        if not (goal_id and plan_id and project):
            return

        def do_approve():
            return self.client.approve_plan(project, goal_id, plan_id)

        worker = AsyncWorker(do_approve)
        worker.signals.result.connect(lambda res: self._on_action_success("Plan başarıyla onaylandı."))
        worker.signals.error.connect(lambda msg, trace: QMessageBox.critical(self, "Plan Onay Hatası", f"İşlem başarısız:\n{msg}"))
        self.thread_pool.start(worker)

    def _request_replan(self) -> None:
        if not self.current_task_detail:
            return
        state = self.current_task_detail.get("state", self.current_task_detail)
        goal_id = state.get("goal_id")
        version_id = state.get("plan_version_id")
        project = state.get("project")
        if not (goal_id and version_id and project):
            return

        dialog = ReworkDialog(f"Plan-{version_id}", self)
        dialog.setWindowTitle("Plan Revizyon Talebi")
        if dialog.exec() == QDialog.Accepted:
            reason = dialog.get_reason()

            def do_replan():
                return self.client.request_replan(project, goal_id, version_id, reason)

            worker = AsyncWorker(do_replan)
            worker.signals.result.connect(lambda res: self._on_action_success("Plan revizyon talebi iletildi."))
            worker.signals.error.connect(lambda msg, trace: QMessageBox.critical(self, "Revizyon Hatası", f"İşlem başarısız:\n{msg}"))
            self.thread_pool.start(worker)

    def _open_publish_dialog(self) -> None:
        if not self.selected_project or not self.selected_task_id:
            QMessageBox.information(self, "Görev Seçimi Gerekli", "Lütfen önce bir görev seçiniz.")
            return
        dialog = PublishDialog(self.client, self.selected_project, self.selected_task_id, self)
        dialog.exec()
        self.refresh_all()

    def _on_action_success(self, message: str) -> None:
        QMessageBox.information(self, "İşlem Başarılı", message)
        self.refresh_all()
