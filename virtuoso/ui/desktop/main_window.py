"""Main window of Virtuoso Desktop V2 — Modern AI Orchestration Studio Shell."""

from typing import Any, Dict, List, Optional, Set, Tuple
from PySide6.QtCore import Qt, QTimer, QThreadPool
from PySide6.QtGui import QAction, QFont
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QTabWidget,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from virtuoso.core.models import BOX_EVIDENCE_NETWORKS, BOX_EVIDENCE_RUNTIMES
from virtuoso.core.read_only_report import PUBLISH_NOT_APPLICABLE_READ_ONLY
from virtuoso.core.task_redaction import redact_task_text

from .agents_view import AgentsView
from .api_client import DesktopApiClient, ApiError
from .dag_view import DagPanel
from .dashboard_view import DashboardView
from .detail_widgets import (
    TASK_AGENT_ROLE,
    TASK_STATUS_ROLE,
    TASK_TITLE_ROLE,
    CollapsibleSection,
    ErrorSummaryView,
    ReportTextView,
    TaskListDelegate,
    WrapAnywhereLabel,
    status_color,
)
from .dialogs import (
    AcceptDialog,
    AdvisoryReviewDialog,
    ArtifactDecisionDialog,
    CleanupDialog,
    ContinuationDialog,
    CreateTaskDialog,
    DelegationDecisionDialog,
    IssuesDialog,
    PlanRejectDialog,
    PublishDialog,
    RemoteDeliveryDialog,
    ReworkDialog,
    TargetSyncDialog,
)

# Read-only report (#68, #111): the daemon sends it redacted and bounded to
# 20,000 chars; the drawer redacts again whole and keeps the same bound.
READ_ONLY_REPORT_DISPLAY_MAX_CHARS = 20_000
READ_ONLY_REPORT_MISSING = (
    "Daemon bu salt okuma görev için rapor döndürmedi. "
    "Ajanın ham çıktısı için ⋯ Diğer → Logları göster."
)
READ_ONLY_REPORT_EMPTY = "Ajan bu denemede çıktı üretmedi."


_DELEGATION_STATUS_TEXT = {
    "proposed": "Onay bekliyor",
    "stale": "Eskimiş",
    "rejected": "Reddedildi",
    "approved": "Onaylandı",
    "materialized": "Kuyrukta",
    "running": "Çalışıyor",
    "awaiting_artifact": "İnceleme bekliyor",
    "completed": "Tamamlandı",
}
DELEGATION_ACTIONS_NOTE = (
    "Değiştirerek onay henüz masaüstünde yok; "
    "Web'de /tasks/{project}/{task_id}/delegations sayfasını kullanın."
)


def continuation_choices(summary: Any) -> List[Tuple[str, str, List[Tuple[str, str]]]]:
    """Delegations the parent can continue with: specialist accepted, fresh accepted artifacts.

    Mirrors the daemon's ``continue_parent`` checks so the action is offered
    only when it could succeed; the daemon still decides.
    """
    if not isinstance(summary, dict) or summary.get("can_continue") is not True:
        return []
    choices: List[Tuple[str, str, List[Tuple[str, str]]]] = []
    for item in summary.get("delegations") or []:
        if not isinstance(item, dict):
            continue
        specialist = item.get("specialist_task")
        if not isinstance(specialist, dict) or specialist.get("human_review_accepted") is not True:
            continue
        artifacts = [
            (str(a.get("artifact_id")), f"{a.get('title') or a.get('artifact_id')} · {a.get('artifact_type') or '-'}")
            for a in item.get("artifacts") or []
            if isinstance(a, dict) and a.get("derived_status") == "accepted" and a.get("fresh") and a.get("artifact_id")
        ]
        delegation_id = str(item.get("delegation_id") or "")
        if delegation_id and artifacts:
            choices.append((delegation_id, f"{item.get('title') or delegation_id} · uzman: {specialist.get('agent') or '-'}", artifacts))
    return choices


def specialists_with_undecided_artifacts(summary: Any) -> List[str]:
    """Specialist task ids whose artifacts still wait for an operator decision."""
    if not isinstance(summary, dict):
        return []
    tasks: List[str] = []
    for item in summary.get("delegations") or []:
        if not isinstance(item, dict) or not isinstance(item.get("specialist_task"), dict):
            continue
        task_id = str(item["specialist_task"].get("id") or "")
        undecided = any(
            isinstance(a, dict) and a.get("derived_status") not in {"accepted", "rejected"}
            for a in item.get("artifacts") or []
        )
        if task_id and undecided and task_id not in tasks:
            tasks.append(task_id)
    return tasks


def pending_delegation_choices(summary: Any) -> List[Tuple[str, str]]:
    """``(delegation_id, label)`` of proposals still waiting for a decision."""
    if not isinstance(summary, dict) or summary.get("can_decide") is not True:
        return []
    choices: List[Tuple[str, str]] = []
    for item in summary.get("delegations") or []:
        if not isinstance(item, dict) or item.get("derived_status") != "proposed":
            continue
        delegation_id = str(item.get("delegation_id") or "")
        if delegation_id:
            label = f"{item.get('title') or delegation_id} · öneren: {item.get('proposed_by_agent') or '-'}"
            choices.append((delegation_id, label))
    return choices


def delegation_editable_fields(summary: Any) -> Dict[str, Dict[str, Any]]:
    """Daemon-redacted proposal fields per delegation id, for modify-and-approve."""
    if not isinstance(summary, dict) or summary.get("can_decide") is not True:
        return {}
    fields: Dict[str, Dict[str, Any]] = {}
    for item in summary.get("delegations") or []:
        if not isinstance(item, dict) or item.get("derived_status") != "proposed":
            continue
        delegation_id = str(item.get("delegation_id") or "")
        editable = item.get("editable")
        if delegation_id and isinstance(editable, dict):
            fields[delegation_id] = editable
    return fields


def delegation_lines(summary: Any) -> List[str]:
    """Plain-text lines for the drawer's delegation section (#88 P1-2).

    The daemon already redacts and bounds agent text; lines stay plain text, so
    nothing an agent wrote can render as markup.
    """
    if not isinstance(summary, dict):
        return []
    lines: List[str] = []
    for item in summary.get("delegations") or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("derived_status") or "")
        lines.append(
            f"● {item.get('title') or item.get('delegation_id') or '-'} — "
            f"{_DELEGATION_STATUS_TEXT.get(status, status or '-')} · öneren: {item.get('proposed_by_agent') or '-'}"
        )
        expected = ", ".join(item.get("expected_artifact_types") or []) or "yok"
        lines.append(f"   Beklenen artifact: {expected}")
        specialist = item.get("specialist_task")
        if isinstance(specialist, dict):
            artifacts = [a for a in item.get("artifacts") or [] if isinstance(a, dict)]
            fresh = sum(1 for a in artifacts if a.get("fresh"))
            lines.append(
                f"   Uzman: {specialist.get('id') or '-'} ({specialist.get('agent') or '-'}, "
                f"{specialist.get('status') or '-'}) · artifact: {len(artifacts)} ({fresh} güncel)"
            )
        decision = item.get("decision")
        if isinstance(decision, dict) and decision.get("reason"):
            lines.append(f"   Karar gerekçesi: {decision.get('reason')}")
    issues = summary.get("issue_count")
    if isinstance(issues, int) and issues > 0:
        lines.append(f"⚠ {issues} delegasyon kaydı okunamadı (Sorunlar listesine bakın).")
    return lines


def read_only_report_display(detail: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """Drawer content for a task's read-only report as ``(meta, text)``.

    ``None`` hides the section (a task that is not read-only). ``text`` is ""
    when there is nothing to show; ``meta`` then holds the empty-state message.
    """
    report = detail.get("read_only_report")
    read_only = detail.get("publish_status") == PUBLISH_NOT_APPLICABLE_READ_ONLY
    if report is None and not read_only:
        return None
    if not isinstance(report, dict) or not isinstance(report.get("text"), str):
        return READ_ONLY_REPORT_MISSING, ""
    raw = report["text"]
    attempt = report.get("attempt")
    prefix = f"Deneme {attempt} · " if isinstance(attempt, int) and not isinstance(attempt, bool) else ""
    if not raw:
        return prefix + READ_ONLY_REPORT_EMPTY, ""
    text = redact_task_text(raw) or ""
    shown = text[:READ_ONLY_REPORT_DISPLAY_MAX_CHARS]
    total = report.get("total_chars")
    if not isinstance(total, int) or isinstance(total, bool) or total < len(shown):
        total = len(text)
    if len(shown) < len(text) or report.get("truncated") is True or total > len(shown):
        size = f"ilk {len(shown):,} / {total:,} karakter".replace(",", ".")
    else:
        size = f"{len(shown):,} karakter".replace(",", ".")
    return f"{prefix}redakte · {size}", shown


# Settings → connect (#113): a short probe so a wrong address fails fast.
RECONNECT_PROBE_TIMEOUT_SECONDS = 3.0

BOX_EVIDENCE_NONE = "Bu denemede kutu kanıtı yok."
_BOX_RUNTIMES = BOX_EVIDENCE_RUNTIMES
_BOX_NETWORKS = BOX_EVIDENCE_NETWORKS


def _latest_run(detail: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    runs = [run for run in detail.get("runs") or [] if isinstance(run, dict)]
    if not runs:
        return None
    state = detail.get("state", detail)
    active = state.get("active_run_id") if isinstance(state, dict) else None
    for run in runs:
        if active and run.get("run_id") == active:
            return run

    def attempt_of(run: Dict[str, Any]) -> int:
        value = run.get("attempt")
        return value if isinstance(value, int) and not isinstance(value, bool) else -1

    return max(runs, key=attempt_of)


def box_evidence_display(detail: Dict[str, Any]) -> Tuple[str, str]:
    """Badge for the latest run's ``box_evidence`` (#51, #113) as ``(text, color)``.

    Only known enum values are shown, so the badge never carries a path.
    """
    run = _latest_run(detail)
    evidence = run.get("box_evidence") if run else None
    if not isinstance(evidence, dict) or not isinstance(evidence.get("boxed"), bool):
        return BOX_EVIDENCE_NONE, "#94a3b8"
    home = "run home izole" if evidence.get("run_home_isolated") is True else "run home paylaşılan"
    if evidence["boxed"]:
        runtime = evidence.get("box_runtime")
        network = evidence.get("box_network")
        runtime_text = runtime if runtime in _BOX_RUNTIMES else "?"
        network_text = network if network in _BOX_NETWORKS else "?"
        return f"🔒 Kutulu · {runtime_text} · ağ: {network_text} · {home}", "#10b981"
    return f"⚠ Kutusuz · {home}", "#f59e0b"


from .execution_view import ExecutionStudioView, task_error_text
from .goals_view import GoalsView
from .pr_review_view import PRReviewPanel
from .reviews_view import ReviewsView
from .sessions_view import SessionsPanel
from .settings_view import SettingsView
from .theme import DARK_THEME_QSS
from .worker import AsyncWorker
from .workflows_view import WorkflowsView
from .worktree_view import WorktreePanel


class CenterOverlayContainer(QWidget):
    """Container hosting center tabs and managing responsive overlay drawer."""

    def __init__(self, main_window: "VirtuosoMainWindow", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.main_window = main_window

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self.main_window, "_update_overlay_drawer_geometry"):
            self.main_window._update_overlay_drawer_geometry()


class VirtuosoMainWindow(QMainWindow):
    """Virtuoso Desktop Shell V2 — Modern PySide6 AI Orchestration Studio."""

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
        self.auto_fetch = auto_fetch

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
        self.raw_logs_content: str = ""
        self._is_closing: bool = False

        # Apply Modern Dark Theme
        self.setStyleSheet(DARK_THEME_QSS)

        self._init_ui()
        if refresh_interval_ms > 0:
            self._init_timer()
        if auto_fetch:
            self.refresh_all()

    def closeEvent(self, event) -> None:
        self._is_closing = True
        if self.timer and self.timer.isActive():
            self.timer.stop()
        if hasattr(self, "thread_pool") and self.thread_pool:
            self.thread_pool.clear()
            self.thread_pool.waitForDone(1000)
            # After the wait, a worker the pool had already picked up is
            # marked as running; only the ones clear() dropped are left out.
            AsyncWorker.discard_unstarted()
        super().closeEvent(event)

    def _init_ui(self) -> None:
        target_str = self.client.socket_path if self.client.is_uds else self.client.base_url
        self.setWindowTitle(f"Virtuoso AI Orchestration Studio V2 — [{target_str}]")
        self.resize(1340, 860)
        self.setMinimumSize(960, 600)

        # Central Root Layout: Left Navigation Sidebar + Right Main Area (Header + Stack + Status)
        root_widget = QWidget(self)
        self.setCentralWidget(root_widget)
        root_layout = QHBoxLayout(root_widget)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # ==========================================
        # 1. SOL NAVİGASYON (Sidebar Navigation)
        # ==========================================
        sidebar = QFrame(self)
        sidebar.setObjectName("SidebarFrame")
        sidebar.setFixedWidth(210)
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(10, 14, 10, 14)
        sidebar_layout.setSpacing(6)

        # App Brand Header
        brand_layout = QHBoxLayout()
        lbl_logo = QLabel("🎼", sidebar)
        lbl_logo.setStyleSheet("font-size: 22px;")
        brand_layout.addWidget(lbl_logo)

        brand_text = QLabel("<b>VIRTUOSO</b><br><span style='font-size:10px; color:#38bdf8; font-weight:600;'>STUDIO SHELL V2</span>", sidebar)
        brand_text.setStyleSheet("color: #f8fafc;")
        brand_layout.addWidget(brand_text)
        brand_layout.addStretch()
        sidebar_layout.addLayout(brand_layout)

        sidebar_layout.addSpacing(16)

        # Sidebar Buttons Group
        self.nav_button_group = QButtonGroup(self)
        self.nav_button_group.setExclusive(True)

        self.btn_side_dashboard = QPushButton("📊  Dashboard", sidebar)
        self.btn_side_dashboard.setProperty("class", "NavBtn")
        self.btn_side_dashboard.setCheckable(True)
        self.btn_side_dashboard.clicked.connect(lambda: self._set_active_view("dashboard"))
        self.nav_button_group.addButton(self.btn_side_dashboard)
        sidebar_layout.addWidget(self.btn_side_dashboard)

        self.btn_side_projects = QPushButton("📁  Projeler && Görevler", sidebar)
        self.btn_side_projects.setProperty("class", "NavBtn")
        self.btn_side_projects.setCheckable(True)
        self.btn_side_projects.clicked.connect(lambda: self._set_active_view("projects"))
        self.nav_button_group.addButton(self.btn_side_projects)
        sidebar_layout.addWidget(self.btn_side_projects)

        self.btn_side_workflows = QPushButton("⚡  İş Akışları (DAG)", sidebar)
        self.btn_side_workflows.setProperty("class", "NavBtn")
        self.btn_side_workflows.setCheckable(True)
        self.btn_side_workflows.clicked.connect(lambda: self._set_active_view("workflows"))
        self.nav_button_group.addButton(self.btn_side_workflows)
        sidebar_layout.addWidget(self.btn_side_workflows)

        self.btn_side_agents = QPushButton("🤖  Ajanlar && Oturumlar", sidebar)
        self.btn_side_agents.setProperty("class", "NavBtn")
        self.btn_side_agents.setCheckable(True)
        self.btn_side_agents.clicked.connect(lambda: self._set_active_view("agents"))
        self.nav_button_group.addButton(self.btn_side_agents)
        sidebar_layout.addWidget(self.btn_side_agents)

        self.btn_side_execution = QPushButton("📺  Canlı Yürütme", sidebar)
        self.btn_side_execution.setProperty("class", "NavBtn")
        self.btn_side_execution.setCheckable(True)
        self.btn_side_execution.clicked.connect(lambda: self._set_active_view("execution"))
        self.nav_button_group.addButton(self.btn_side_execution)
        sidebar_layout.addWidget(self.btn_side_execution)

        self.btn_side_reviews = QPushButton("🔍  İnceleme && Onay", sidebar)
        self.btn_side_reviews.setProperty("class", "NavBtn")
        self.btn_side_reviews.setCheckable(True)
        self.btn_side_reviews.clicked.connect(lambda: self._set_active_view("reviews"))
        self.nav_button_group.addButton(self.btn_side_reviews)
        sidebar_layout.addWidget(self.btn_side_reviews)

        sidebar_layout.addSpacing(10)

        self.btn_side_settings = QPushButton("⚙️  Sistem Ayarları", sidebar)
        self.btn_side_settings.setProperty("class", "NavBtn")
        self.btn_side_settings.setCheckable(True)
        self.btn_side_settings.clicked.connect(lambda: self._set_active_view("settings"))
        self.nav_button_group.addButton(self.btn_side_settings)
        sidebar_layout.addWidget(self.btn_side_settings)

        sidebar_layout.addStretch()

        # Quick New Task button in sidebar
        btn_quick_new = QPushButton("＋ Yeni Görev", sidebar)
        btn_quick_new.setStyleSheet("background-color: #0284c7; color: white; font-weight: bold; padding: 8px; border-radius: 6px;")
        btn_quick_new.clicked.connect(self._open_create_task_dialog)
        sidebar_layout.addWidget(btn_quick_new)

        version_badge = QLabel("<center style='color:#64748b; font-size:10px;'>Virtuoso Desktop v2.0<br>PySide6 Studio Shell</center>", sidebar)
        sidebar_layout.addWidget(version_badge)

        root_layout.addWidget(sidebar)

        # ==========================================
        # 2. SAĞ İÇERİK ALANI (Header + Stacked Views)
        # ==========================================
        content_area = QWidget(self)
        content_layout = QVBoxLayout(content_area)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)

        # --- Top Header Bar ---
        header_bar = QFrame(self)
        header_bar.setObjectName("HeaderBar")
        header_layout = QHBoxLayout(header_bar)
        header_layout.setContentsMargins(12, 6, 12, 6)
        header_layout.setSpacing(12)

        self.status_indicator = QLabel("● Başlatılıyor...", self)
        self.status_indicator.setStyleSheet("font-weight: bold; color: #6c757d; font-size: 12px;")
        header_layout.addWidget(self.status_indicator)

        header_layout.addSpacing(10)
        header_layout.addWidget(QLabel("Proje:", self))
        self.project_combo = QComboBox(self)
        self.project_combo.addItem("Tüm Projeler", None)
        self.project_combo.currentIndexChanged.connect(self._on_project_changed)
        header_layout.addWidget(self.project_combo)

        header_layout.addStretch()

        # "Yeni Görev" lives in the sidebar (always visible); the header keeps only
        # refresh + identity to avoid duplicated primary actions.
        self.refresh_btn = QPushButton("⟳ Yenile", self)
        self.refresh_btn.setToolTip("Proje, görev ve oturum verilerini yenile")
        self.refresh_btn.clicked.connect(self.refresh_all)
        header_layout.addWidget(self.refresh_btn)

        self.lbl_principal = QLabel("👤 operator:local", self)
        self.lbl_principal.setStyleSheet("color: #94a3b8; padding: 4px 6px; font-size: 11px;")
        header_layout.addWidget(self.lbl_principal)

        content_layout.addWidget(header_bar)

        # --- Stacked Views (Dashboard, Projects, Settings) ---
        self.main_stack = QStackedWidget(self)

        # View 0: Dashboard View
        self.dashboard_view = DashboardView(self)
        self.dashboard_view.navigate_requested.connect(self._set_active_view)
        self.dashboard_view.task_selected.connect(self._on_jump_to_task)
        self.dashboard_view.new_task_requested.connect(self._open_create_task_dialog)
        self.dashboard_view.issues_requested.connect(self._open_runtime_issues)
        self._issues_dialog: Optional[IssuesDialog] = None
        self.main_stack.addWidget(self.dashboard_view)

        # View 1: Projects & Operations View (Holds existing core Unified Operator Screen)
        self.projects_view = QWidget(self)
        proj_view_layout = QVBoxLayout(self.projects_view)
        proj_view_layout.setContentsMargins(8, 8, 8, 8)
        proj_view_layout.setSpacing(6)

        # Projects Sub-Toolbar: list toggle on the left, detail drawer + logs on the right.
        proj_toolbar = QHBoxLayout()
        proj_toolbar.setContentsMargins(2, 0, 2, 2)
        proj_toolbar.setSpacing(8)

        toolbar_btn_qss = """
            QPushButton {
                background-color: #1e293b;
                color: #cbd5e1;
                border: 1px solid #334155;
                border-radius: 4px;
                padding: 4px 10px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: #334155;
            }
            QPushButton:checked {
                background-color: #0c4a6e;
                color: #e0f2fe;
                border-color: #0284c7;
            }
        """

        self.btn_toggle_left = QPushButton("☰ Görev Listesi", self)
        self.btn_toggle_left.setCheckable(True)
        self.btn_toggle_left.setChecked(True)
        self.btn_toggle_left.setToolTip("Sol proje ve görev listesini gizler")
        self.btn_toggle_left.setStyleSheet(toolbar_btn_qss)
        self.btn_toggle_left.clicked.connect(self._toggle_left_panel)
        proj_toolbar.addWidget(self.btn_toggle_left)
        proj_toolbar.addStretch()

        self.btn_toggle_logs = QPushButton("📜 Loglar", self)
        self.btn_toggle_logs.setCheckable(True)
        self.btn_toggle_logs.setChecked(False)
        self.btn_toggle_logs.setToolTip("Alt görev log panelini açar")
        self.btn_toggle_logs.setStyleSheet(toolbar_btn_qss)
        self.btn_toggle_logs.clicked.connect(self._toggle_logs_panel)
        proj_toolbar.addWidget(self.btn_toggle_logs)

        self.btn_toggle_drawer = QPushButton("📋 Görev Detayı Aç", self)
        self.btn_toggle_drawer.setCheckable(True)
        self.btn_toggle_drawer.setChecked(False)
        self.btn_toggle_drawer.setToolTip("Sağdaki görev detay ve operasyon panelini açar")
        self.btn_toggle_drawer.setStyleSheet(toolbar_btn_qss)
        self.btn_toggle_drawer.clicked.connect(self._toggle_details_drawer)
        proj_toolbar.addWidget(self.btn_toggle_drawer)

        proj_view_layout.addLayout(proj_toolbar)

        vertical_splitter = QSplitter(Qt.Vertical, self)
        vertical_splitter.setChildrenCollapsible(True)

        top_splitter = QSplitter(Qt.Horizontal, self)
        top_splitter.setChildrenCollapsible(True)

        # --- Left Panel: Projects & Tasks Tree ---
        left_widget = QWidget(self)
        self.left_widget = left_widget
        self.left_widget.setMinimumWidth(160)
        self.left_widget.setMaximumWidth(450)
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        lbl_list_title = QLabel("PROJELER VE GÖREVLER", self)
        lbl_list_title.setStyleSheet("font-size: 11px; font-weight: 700; color: #94a3b8; padding: 2px 2px 4px 2px;")
        left_layout.addWidget(lbl_list_title)

        # Single visible column with two-line task rows (name / status · agent).
        # Status and agent columns stay in the model (hidden) for compatibility.
        self.tree_widget = QTreeWidget(self)
        self.tree_widget.setHeaderLabels(["İsim / Görev", "Durum", "Ajan"])
        self.tree_widget.setHeaderHidden(True)
        self.tree_widget.setColumnHidden(1, True)
        self.tree_widget.setColumnHidden(2, True)
        self.tree_widget.header().setStretchLastSection(True)
        self.tree_widget.setIndentation(12)
        self.tree_widget.setUniformRowHeights(False)
        self.tree_widget.setTextElideMode(Qt.ElideMiddle)
        self.tree_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tree_widget.setItemDelegate(TaskListDelegate(self.tree_widget))
        self.tree_widget.itemSelectionChanged.connect(self._on_tree_selection_changed)
        self.tree_widget.itemDoubleClicked.connect(lambda item, col: self._toggle_details_drawer(True))
        left_layout.addWidget(self.tree_widget)
        top_splitter.addWidget(left_widget)

        # --- Center Panel: Unified Multi-View Tabs (DAG, Sessions, Worktrees, PR Reviews) ---
        self.center_tabs = QTabWidget(self)
        self.center_tabs.setMinimumWidth(200)
        self.center_tabs.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        # Tab 0: Visual DAG / Interactive Workflow Canvas (M1b / V2)
        self.dag_panel = DagPanel(self)
        self.dag_panel.task_selected.connect(self._on_jump_to_task)
        self.dag_panel.refresh_requested.connect(self.refresh_all)
        self.workflows_view = WorkflowsView(self.dag_panel, self)
        self.workflows_view.approve_plan_requested.connect(self._approve_plan)
        self.workflows_view.replan_requested.connect(self._request_replan)
        self.workflows_view.reject_plan_requested.connect(self._reject_plan)
        self.center_tabs.addTab(self.workflows_view, "⚡ İş Akışı (DAG)")

        # Tab 1: Agent Sessions & Control Center (M2 & V2)
        self.sessions_panel = SessionsPanel(self)
        self.sessions_panel.task_selected.connect(self._on_jump_to_task)
        self.sessions_panel.refresh_requested.connect(self.refresh_all)
        self.sessions_panel.page_requested.connect(self._on_sessions_page_requested)
        self.agents_view = AgentsView(self.sessions_panel, self.client, self, auto_probe=self.auto_fetch)
        self.agents_view.task_selected.connect(self._on_jump_to_task)
        self.agents_view.refresh_requested.connect(self.refresh_all)
        self.center_tabs.addTab(self.agents_view, "🤖 Ajan Oturumları")

        # Tab 2: Worktree Management (M2)
        self.worktree_panel = WorktreePanel(self)
        self.worktree_panel.task_selected.connect(self._on_jump_to_task)
        self.worktree_panel.refresh_requested.connect(self.refresh_all)
        self.worktree_panel.sync_target_requested.connect(self._preview_target_sync)
        self.worktree_panel.cleanup_requested.connect(self._open_cleanup)
        self.center_tabs.addTab(self.worktree_panel, "📁 Worktree Yönetimi")

        # Tab 3: PR Review Panel (M2) & Review Studio (M3)
        self.pr_panel = PRReviewPanel(self)
        self.pr_panel.task_selected.connect(self._on_jump_to_task)
        self.pr_panel.refresh_requested.connect(self.refresh_all)
        self.pr_panel.ci_refresh_requested.connect(self._refresh_pull_request_ci)
        self.reviews_view = ReviewsView(pr_panel=self.pr_panel, parent=self)
        self.reviews_view.accept_requested.connect(self._accept_task)
        self.reviews_view.rework_requested.connect(self._request_rework)
        self.reviews_view.reject_requested.connect(self._reject_task)
        self.reviews_view.publish_requested.connect(self._open_publish_dialog)
        self.reviews_view.refresh_requested.connect(self.refresh_all)
        self.reviews_view.revalidate_requested.connect(lambda: self._run_workspace_action("revalidate"))
        self.reviews_view.snapshot_requested.connect(lambda: self._run_workspace_action("snapshot"))
        self.reviews_view.task_selected.connect(self._on_jump_to_task)
        self.center_tabs.addTab(self.reviews_view, "🔀 PR && İnceleme")

        # Tab 4: Live Execution Studio (V2)
        self.execution_view = ExecutionStudioView(self)
        self.execution_view.task_selected.connect(self._on_jump_to_task)
        self.execution_view.navigate_to_review.connect(self._jump_to_review_studio)
        self.execution_view.refresh_requested.connect(self.refresh_all)
        self.center_tabs.addTab(self.execution_view, "📺 Canlı Yürütme")

        # Tab 5: Goals & plan lifecycle, read-only (#88 P1-3)
        self.goals_view = GoalsView(self.client, self, thread_pool=self.thread_pool)
        self.goals_view.task_selected.connect(self._on_jump_to_task)
        self.center_tabs.addTab(self.goals_view, "🎯 Hedefler && Planlar")

        # Center Container (hosts center_tabs + overlay drawer on narrow screens)
        self.center_container = CenterOverlayContainer(self, self)
        center_container_layout = QVBoxLayout(self.center_container)
        center_container_layout.setContentsMargins(0, 0, 0, 0)
        center_container_layout.setSpacing(0)
        center_container_layout.addWidget(self.center_tabs)

        top_splitter.addWidget(self.center_container)

        # Right Dock Container in Splitter (used on wide screens >= 1600px)
        self.splitter_right_dock = QWidget(self)
        splitter_right_layout = QVBoxLayout(self.splitter_right_dock)
        splitter_right_layout.setContentsMargins(0, 0, 0, 0)
        splitter_right_layout.setSpacing(0)

        # --- Right Panel: Task Detail & Operations (Scrollable Drawer) ---
        # Layout: summary card (name, status, agent, primary actions) -> error summary
        # -> collapsible "Teknik Ayrıntılar". Secondary actions live in an overflow menu.
        right_widget = QWidget(self)
        right_widget.setObjectName("TaskDrawerContent")
        right_widget.setStyleSheet("QWidget#TaskDrawerContent QLabel { background: transparent; }")
        self.right_widget = right_widget
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(10, 8, 10, 12)
        right_layout.setSpacing(10)

        # Drawer Header with Close Button
        drawer_bar = QHBoxLayout()
        drawer_bar.setContentsMargins(0, 0, 0, 0)
        lbl_drawer_header = QLabel("GÖREV DETAYI", right_widget)
        lbl_drawer_header.setStyleSheet("font-size: 11px; font-weight: 700; color: #94a3b8; letter-spacing: 0.5px;")
        drawer_bar.addWidget(lbl_drawer_header)
        drawer_bar.addStretch()

        btn_close_drawer = QPushButton("✕", right_widget)
        btn_close_drawer.setToolTip("Detay Panelini Kapat")
        btn_close_drawer.setStyleSheet("""
            QPushButton {
                background: transparent;
                border: none;
                color: #94a3b8;
                font-size: 13px;
                font-weight: bold;
                padding: 2px 6px;
            }
            QPushButton:hover {
                color: #ef4444;
            }
        """)
        btn_close_drawer.clicked.connect(lambda: self._toggle_details_drawer(False))
        drawer_bar.addWidget(btn_close_drawer)
        right_layout.addLayout(drawer_bar)

        # ---- Summary card: what / state / who / what can I do ----
        summary_card = QFrame(right_widget)
        summary_card.setObjectName("TaskSummaryCard")
        summary_card.setStyleSheet(
            "QFrame#TaskSummaryCard { background-color: #111827; border: 1px solid #1f2937; border-radius: 8px; }"
            "QFrame#TaskSummaryCard QLabel { background: transparent; }"
        )
        summary_layout = QVBoxLayout(summary_card)
        summary_layout.setContentsMargins(10, 10, 10, 10)
        summary_layout.setSpacing(10)

        self.lbl_task_title = WrapAnywhereLabel("Görev seçilmedi", summary_card)
        self.lbl_task_title.setStyleSheet("font-size: 14px; font-weight: 700; color: #f8fafc; background: transparent;")
        summary_layout.addWidget(self.lbl_task_title)

        self.lbl_status = QLabel("-", summary_card)
        self.lbl_status.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self._apply_status_pill("-")
        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.addWidget(self.lbl_status)
        status_row.addStretch()
        summary_layout.addLayout(status_row)

        facts = QGridLayout()
        facts.setContentsMargins(0, 0, 0, 0)
        facts.setHorizontalSpacing(14)
        facts.setVerticalSpacing(6)
        facts.setColumnMinimumWidth(0, 64)
        facts.setColumnStretch(1, 1)

        self.lbl_agent = QLabel("-", summary_card)
        self.lbl_agent.setWordWrap(True)
        self.lbl_attempt = QLabel("-", summary_card)
        self.lbl_project = WrapAnywhereLabel("-", summary_card)
        for row_idx, (caption, value) in enumerate(
            (("Ajan", self.lbl_agent), ("Deneme", self.lbl_attempt), ("Proje", self.lbl_project))
        ):
            cap = QLabel(caption, summary_card)
            cap.setStyleSheet("color: #94a3b8; font-size: 11px;")
            cap.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            facts.addWidget(cap, row_idx, 0, Qt.AlignTop)
            facts.addWidget(value, row_idx, 1)
        summary_layout.addLayout(facts)

        self.lbl_review_status = QLabel("", summary_card)
        self.lbl_review_status.setWordWrap(True)
        self.lbl_review_status.setVisible(False)
        summary_layout.addWidget(self.lbl_review_status)

        # Primary decisions (enabled only while review is pending)
        action_btns_layout = QHBoxLayout()
        action_btns_layout.setSpacing(6)
        self.btn_accept = QPushButton("✓ Kabul", summary_card)
        self.btn_accept.setToolTip("Görevi kabul et")
        self.btn_accept.setStyleSheet("QPushButton { padding: 6px 2px; } QPushButton:enabled { background-color: #059669; color: white; font-weight: bold; }")
        self.btn_accept.setEnabled(False)
        self.btn_accept.clicked.connect(self._accept_task)
        action_btns_layout.addWidget(self.btn_accept)

        self.btn_rework = QPushButton("↺ Rework", summary_card)
        self.btn_rework.setToolTip("Yeniden çalışma iste")
        self.btn_rework.setStyleSheet("QPushButton { padding: 6px 2px; } QPushButton:enabled { background-color: #d97706; color: white; font-weight: bold; }")
        self.btn_rework.setEnabled(False)
        self.btn_rework.clicked.connect(self._request_rework)
        action_btns_layout.addWidget(self.btn_rework)

        self.btn_reject = QPushButton("✕ Reddet", summary_card)
        self.btn_reject.setToolTip("Görevi reddet")
        self.btn_reject.setStyleSheet("QPushButton { padding: 6px 2px; } QPushButton:enabled { background-color: #dc2626; color: white; }")
        self.btn_reject.setEnabled(False)
        self.btn_reject.clicked.connect(self._reject_task)
        action_btns_layout.addWidget(self.btn_reject)
        summary_layout.addLayout(action_btns_layout)

        # Let decision buttons share the drawer width instead of forcing it wider
        # (min-size hints of three text buttons would overflow a ~300px overlay).
        for btn in (self.btn_accept, self.btn_rework, self.btn_reject):
            btn.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            btn.setMinimumWidth(48)

        secondary_row = QHBoxLayout()
        secondary_row.setSpacing(6)
        self.btn_publish = QPushButton("🚀 Yayınla…", summary_card)
        self.btn_publish.setToolTip("Yayınlama (publish) penceresini aç")
        self.btn_publish.setEnabled(False)
        self.btn_publish.setStyleSheet("QPushButton:enabled { background-color: #1d4ed8; color: white; font-weight: bold; padding: 6px; }")
        self.btn_publish.clicked.connect(self._open_publish_dialog)
        secondary_row.addWidget(self.btn_publish, 1)

        # Overflow menu: navigation + plan actions (secondary)
        self.btn_task_more = QToolButton(summary_card)
        self.btn_task_more.setText("⋯ Diğer")
        self.btn_task_more.setToolTip("Görevle ilgili diğer işlemler ve geçişler")
        self.btn_task_more.setPopupMode(QToolButton.InstantPopup)
        self.btn_task_more.setStyleSheet(
            "QToolButton { background-color: #1e293b; color: #cbd5e1; border: 1px solid #334155;"
            " border-radius: 4px; padding: 6px 10px; font-weight: 600; }"
            "QToolButton:hover { background-color: #334155; color: #f8fafc; }"
            "QToolButton::menu-indicator { image: none; }"
        )
        self.task_more_menu = QMenu(self.btn_task_more)
        # QAction objects keep the historical btn_* names so callers/tests that
        # toggle enabled state keep working.
        self.btn_nav_execution = QAction("📺 Canlı Yürütme Stüdyosu", self)
        self.btn_nav_execution.setEnabled(False)
        self.btn_nav_execution.triggered.connect(lambda: self._set_active_view("execution"))
        self.btn_nav_dag = QAction("📊 DAG'da göster", self)
        self.btn_nav_dag.triggered.connect(lambda: self.center_tabs.setCurrentIndex(0))
        self.btn_nav_session = QAction("🤖 Ajan oturumuna git", self)
        self.btn_nav_session.setEnabled(False)
        self.btn_nav_session.triggered.connect(self._jump_to_current_session)
        self.btn_nav_worktree = QAction("📁 Worktree'ye git", self)
        self.btn_nav_worktree.setEnabled(False)
        self.btn_nav_worktree.triggered.connect(self._jump_to_current_worktree)
        self.btn_nav_pr = QAction("🔀 PR && İnceleme", self)
        self.btn_nav_pr.setEnabled(False)
        self.btn_nav_pr.triggered.connect(self._jump_to_current_pr)
        self.btn_approve_plan = QAction("✓ Planı Onayla", self)
        self.btn_approve_plan.setEnabled(False)
        self.btn_approve_plan.triggered.connect(self._approve_plan)
        self.btn_reject_plan = QAction("✕ Planı Reddet", self)
        self.btn_reject_plan.setEnabled(False)
        self.btn_reject_plan.triggered.connect(self._reject_plan)
        self.btn_replan = QAction("↺ Plan Revizyonu İste", self)
        self.btn_replan.setEnabled(False)
        self.btn_replan.triggered.connect(self._request_replan)
        self.act_show_logs = QAction("📜 Logları göster", self)
        self.act_show_logs.triggered.connect(lambda: self._toggle_logs_panel(True))
        # Task lifecycle: enabled only for the status the daemon accepts
        # (see _apply_lifecycle_actions); disabled until a task detail loads.
        self.act_cancel_task = QAction("⏹ Görevi İptal Et", self)
        self.act_cancel_task.setEnabled(False)
        self.act_cancel_task.triggered.connect(lambda: self._run_lifecycle_action("cancel"))
        self.act_retry_task = QAction("↻ Yeniden Dene", self)
        self.act_retry_task.setEnabled(False)
        self.act_retry_task.triggered.connect(lambda: self._run_lifecycle_action("retry"))
        self.act_resume_task = QAction("▶ Devam Ettir", self)
        self.act_resume_task.setEnabled(False)
        self.act_resume_task.triggered.connect(lambda: self._run_lifecycle_action("resume"))
        # Publish proposal cancellation (#88): enabled by the daemon's
        # can_cancel_publish flag for the loaded task's latest publish.
        self.act_cancel_publish = QAction("✕ Publish Teklifini İptal Et", self)
        self.act_cancel_publish.setEnabled(False)
        self.act_cancel_publish.triggered.connect(self._cancel_publish)
        self._publish_cancel_target: Optional[Tuple[str, str, str]] = None

        # Remote delivery and PR creation for a published task (#88 P2-1).
        self.act_remote_delivery = QAction("🌐 Remote Teslim ve PR…", self)
        self.act_remote_delivery.setEnabled(False)
        self.act_remote_delivery.setToolTip("Yalnızca yayınlanmış (published) görev için.")
        self.act_remote_delivery.triggered.connect(self._open_remote_delivery)
        self._remote_publish: Optional[Tuple[str, str, str]] = None
        self._remote_dialog: Optional[RemoteDeliveryDialog] = None
        self._cleanup_dialog: Optional[CleanupDialog] = None

        # Advisory review evidence and trigger (#88): offered only when the
        # daemon returned advisory records, i.e. the reader may see them.
        self.act_advisory_review = QAction("🧪 Advisory İnceleme…", self)
        self.act_advisory_review.setEnabled(False)
        self.act_advisory_review.triggered.connect(self._open_advisory_review)
        self._advisory_target: Optional[Tuple[str, str]] = None

        self.task_more_menu.aboutToShow.connect(self._sync_lifecycle_actions)
        self.task_more_menu.addSection("Görev")
        for act in (self.act_cancel_task, self.act_retry_task, self.act_resume_task,
                    self.act_cancel_publish):
            self.task_more_menu.addAction(act)
        self.task_more_menu.addAction(self.act_remote_delivery)
        self.task_more_menu.addAction(self.act_advisory_review)
        self.task_more_menu.addSection("Geçiş")
        for act in (self.btn_nav_execution, self.btn_nav_dag, self.btn_nav_session,
                    self.btn_nav_worktree, self.btn_nav_pr, self.act_show_logs):
            self.task_more_menu.addAction(act)
        self.task_more_menu.addSection("Plan")
        self.task_more_menu.addAction(self.btn_approve_plan)
        self.task_more_menu.addAction(self.btn_reject_plan)
        self.task_more_menu.addAction(self.btn_replan)
        self.btn_task_more.setMenu(self.task_more_menu)
        secondary_row.addWidget(self.btn_task_more)
        summary_layout.addLayout(secondary_row)

        right_layout.addWidget(summary_card)

        # ---- Error summary: separate, readable, scrollable ----
        self.error_section = QWidget(right_widget)
        error_layout = QVBoxLayout(self.error_section)
        error_layout.setContentsMargins(0, 0, 0, 0)
        error_layout.setSpacing(4)
        lbl_error_caption = QLabel("HATA ÖZETİ", self.error_section)
        lbl_error_caption.setStyleSheet("font-size: 11px; font-weight: 700; color: #f87171;")
        error_layout.addWidget(lbl_error_caption)
        self.lbl_error = ErrorSummaryView(self.error_section)
        self.lbl_error.setText("-")
        error_layout.addWidget(self.lbl_error)
        self.error_section.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.error_section.setVisible(False)
        right_layout.addWidget(self.error_section)

        # ---- Read-only report (#111): shown only for read-only tasks ----
        self.report_section = QWidget(right_widget)
        report_layout = QVBoxLayout(self.report_section)
        report_layout.setContentsMargins(0, 0, 0, 0)
        report_layout.setSpacing(4)
        lbl_report_caption = QLabel("SALT OKUMA RAPORU", self.report_section)
        lbl_report_caption.setStyleSheet("font-size: 11px; font-weight: 700; color: #94a3b8;")
        report_layout.addWidget(lbl_report_caption)
        self.lbl_report_meta = QLabel("", self.report_section)
        self.lbl_report_meta.setWordWrap(True)
        self.lbl_report_meta.setStyleSheet("color: #94a3b8; font-size: 11px;")
        report_layout.addWidget(self.lbl_report_meta)
        self.report_view = ReportTextView(self.report_section)
        self.report_view.setAccessibleName("Salt okuma raporu")
        self.report_view.setVisible(False)
        report_layout.addWidget(self.report_view)
        self.report_section.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.report_section.setVisible(False)
        right_layout.addWidget(self.report_section)

        # ---- Delegations (#88 P1-2): read-only summary for parent tasks ----
        self.delegation_section = QWidget(right_widget)
        delegation_layout = QVBoxLayout(self.delegation_section)
        delegation_layout.setContentsMargins(0, 0, 0, 0)
        delegation_layout.setSpacing(4)
        lbl_delegation_caption = QLabel("DELEGASYONLAR", self.delegation_section)
        lbl_delegation_caption.setStyleSheet("font-size: 11px; font-weight: 700; color: #94a3b8;")
        delegation_layout.addWidget(lbl_delegation_caption)
        self.lbl_delegations = QLabel("", self.delegation_section)
        self.lbl_delegations.setTextFormat(Qt.PlainText)
        self.lbl_delegations.setWordWrap(True)
        self.lbl_delegations.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_delegations.setStyleSheet("color: #e2e8f0; font-size: 11px;")
        delegation_layout.addWidget(self.lbl_delegations)
        self.lbl_delegation_note = QLabel("", self.delegation_section)
        self.lbl_delegation_note.setTextFormat(Qt.PlainText)
        self.lbl_delegation_note.setWordWrap(True)
        self.lbl_delegation_note.setStyleSheet("color: #94a3b8; font-size: 10px;")
        self.btn_delegation_decide = QPushButton("Delegasyon kararı…", self.delegation_section)
        self.btn_delegation_decide.setToolTip("Karar bekleyen bir delegasyonu onaylayın veya reddedin")
        self.btn_delegation_decide.setVisible(False)
        self.btn_delegation_decide.clicked.connect(self._decide_delegation)
        delegation_layout.addWidget(self.btn_delegation_decide)
        self.btn_artifact_decide = QPushButton("Artifact kararı…", self.delegation_section)
        self.btn_artifact_decide.setToolTip("Uzman görevin artifact'ını okuyup kabul edin veya reddedin")
        self.btn_artifact_decide.setVisible(False)
        self.btn_artifact_decide.clicked.connect(self._decide_artifact)
        delegation_layout.addWidget(self.btn_artifact_decide)
        self.btn_continue_parent = QPushButton("Üst görevi devam ettir…", self.delegation_section)
        self.btn_continue_parent.setToolTip("Kabul edilmiş artifact'larla üst görevi yeni bir denemeyle sürdürün")
        self.btn_continue_parent.setVisible(False)
        self.btn_continue_parent.clicked.connect(self._continue_parent)
        delegation_layout.addWidget(self.btn_continue_parent)
        delegation_layout.addWidget(self.lbl_delegation_note)
        self.delegation_section.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.delegation_section.setVisible(False)
        right_layout.addWidget(self.delegation_section)

        # ---- Technical details (collapsed by default) ----
        tech_content = QWidget(right_widget)
        tech_grid = QGridLayout(tech_content)
        tech_grid.setContentsMargins(2, 0, 0, 0)
        tech_grid.setHorizontalSpacing(14)
        tech_grid.setVerticalSpacing(8)
        tech_grid.setColumnMinimumWidth(0, 78)
        tech_grid.setColumnStretch(1, 1)

        self.lbl_session_mode = QLabel("● Salt Okunur İzleme (Gerçek PTY kapsam dışıdır)", tech_content)
        self.lbl_session_mode.setWordWrap(True)
        self.lbl_session_mode.setStyleSheet("color: #38bdf8; font-size: 11px;")
        self.lbl_task_id = WrapAnywhereLabel("-", tech_content, mono=True)
        self.lbl_run_id = WrapAnywhereLabel("-", tech_content, mono=True)
        self.lbl_pid = WrapAnywhereLabel("-", tech_content, mono=True)
        self.lbl_heartbeat = WrapAnywhereLabel("-", tech_content, mono=True)
        self.lbl_fingerprint = WrapAnywhereLabel("-", tech_content, mono=True)
        self.lbl_worktree = WrapAnywhereLabel("-", tech_content, mono=True)
        self.lbl_branch = WrapAnywhereLabel("-", tech_content, mono=True)
        self.lbl_created = WrapAnywhereLabel("-", tech_content, mono=True)
        self.lbl_timestamps = QLabel("-", tech_content)
        self.lbl_timestamps.setWordWrap(True)
        self.lbl_timestamps.setStyleSheet("font-family: Monospace; font-size: 11px; color: #cbd5e1;")
        self.lbl_plan_info = WrapAnywhereLabel("İlişkili plan bulunmuyor.", tech_content, mono=True)
        self.lbl_box_evidence = QLabel(BOX_EVIDENCE_NONE, tech_content)
        self.lbl_box_evidence.setWordWrap(True)
        self.lbl_box_evidence.setAccessibleName("Kutu kanıtı")
        self.lbl_box_evidence.setStyleSheet("font-size: 11px; color: #94a3b8;")

        tech_rows = (
            ("Oturum", self.lbl_session_mode),
            ("Görev ID", self.lbl_task_id),
            ("Run ID", self.lbl_run_id),
            ("Kutu", self.lbl_box_evidence),
            ("PID", self.lbl_pid),
            ("Heartbeat", self.lbl_heartbeat),
            ("Oluşturma", self.lbl_created),
            ("Zamanlar", self.lbl_timestamps),
            ("Parmak izi", self.lbl_fingerprint),
            ("Workspace", self.lbl_worktree),
            ("Branch", self.lbl_branch),
            ("Plan", self.lbl_plan_info),
        )
        for row_idx, (caption, value) in enumerate(tech_rows):
            cap = QLabel(caption, tech_content)
            cap.setStyleSheet("color: #94a3b8; font-size: 11px;")
            tech_grid.addWidget(cap, row_idx, 0, Qt.AlignTop)
            tech_grid.addWidget(value, row_idx, 1)

        self.tech_section = CollapsibleSection("TEKNİK AYRINTILAR", tech_content, right_widget, expanded=False)
        right_layout.addWidget(self.tech_section)
        right_layout.addStretch()

        right_scroll = QScrollArea(self)
        right_scroll.setObjectName("drawer_scroll")
        right_scroll.setWidgetResizable(True)
        right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        right_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        right_scroll.setStyleSheet("""
            QScrollArea#drawer_scroll {
                background-color: #0f172a;
                border-left: 1px solid #334155;
                border-top: none;
                border-bottom: none;
                border-right: none;
            }
            QScrollArea#drawer_scroll > QWidget > QWidget {
                background-color: #0f172a;
            }
        """)
        right_scroll.setWidget(right_widget)
        self.right_scroll = right_scroll
        self.right_scroll.setVisible(False)

        if self.is_narrow_screen():
            self.right_scroll.setParent(self.center_container)
        else:
            self.splitter_right_dock.layout().addWidget(self.right_scroll)

        top_splitter.addWidget(self.splitter_right_dock)

        self.top_splitter = top_splitter
        top_splitter.setCollapsible(0, True)
        top_splitter.setCollapsible(1, False)
        top_splitter.setCollapsible(2, True)
        top_splitter.setStretchFactor(0, 0)
        top_splitter.setStretchFactor(1, 1)
        top_splitter.setStretchFactor(2, 0)
        top_splitter.setSizes([220, 1000, 0])

        self.vertical_splitter = vertical_splitter
        vertical_splitter.addWidget(top_splitter)

        # --- Bottom Panel: Logs Viewer ---
        bottom_widget = QWidget(self)
        self.bottom_widget = bottom_widget
        bottom_layout = QVBoxLayout(bottom_widget)
        bottom_layout.setContentsMargins(0, 0, 0, 0)

        log_header = QHBoxLayout()
        self.lbl_logs_title = QLabel("<b>GÖREV LOGLARI</b> (Seçili görev yok)", self)
        log_header.addWidget(self.lbl_logs_title)

        log_header.addSpacing(10)
        log_header.addWidget(QLabel("Akış:", self))
        self.log_stream_combo = QComboBox(self)
        self.log_stream_combo.addItems(["Tümü", "STDOUT", "STDERR"])
        self.log_stream_combo.setToolTip("Gösterilecek akış: tümü (STDOUT ve STDERR), yalnızca STDOUT veya yalnızca STDERR")
        self.log_stream_combo.currentIndexChanged.connect(self._filter_logs)
        log_header.addWidget(self.log_stream_combo)

        log_header.addSpacing(10)
        log_header.addWidget(QLabel("Tail:", self))
        self.log_tail_combo = QComboBox(self)
        self.log_tail_combo.addItems(["100 satır", "500 satır", "1000 satır", "2000 satır", "5000 satır"])
        self.log_tail_combo.setCurrentIndex(2)
        self.log_tail_combo.currentIndexChanged.connect(self._on_tail_changed)
        log_header.addWidget(self.log_tail_combo)

        log_header.addStretch()

        self.log_filter_input = QLineEdit(self)
        self.log_filter_input.setPlaceholderText("Loglarda ara…")
        self.log_filter_input.setMinimumWidth(120)
        self.log_filter_input.setMaximumWidth(200)
        self.log_filter_input.textChanged.connect(self._filter_logs)
        log_header.addWidget(self.log_filter_input)

        self.auto_scroll_checkbox = QCheckBox("Oto-kaydır", self)
        self.auto_scroll_checkbox.setChecked(True)
        log_header.addWidget(self.auto_scroll_checkbox)

        self.btn_refresh_logs = QPushButton("Yenile", self)
        self.btn_refresh_logs.setMaximumHeight(24)
        self.btn_refresh_logs.clicked.connect(self._refresh_selected_task_logs)
        log_header.addWidget(self.btn_refresh_logs)

        btn_close_logs = QPushButton("✕", self)
        btn_close_logs.setToolTip("Log Panelini Kapat")
        btn_close_logs.setStyleSheet("""
            QPushButton {
                background: transparent;
                border: none;
                color: #94a3b8;
                font-size: 13px;
                font-weight: bold;
                padding: 2px 6px;
            }
            QPushButton:hover {
                color: #ef4444;
            }
        """)
        btn_close_logs.clicked.connect(lambda: self._toggle_logs_panel(False))
        log_header.addWidget(btn_close_logs)

        bottom_layout.addLayout(log_header)

        self.log_text_edit = QPlainTextEdit(self)
        self.log_text_edit.setReadOnly(True)
        self.log_text_edit.setFont(QFont("Monospace", 9))
        self.log_text_edit.setPlaceholderText("Seçili görevin logları burada gösterilecektir (salt okunur)...")
        bottom_layout.addWidget(self.log_text_edit)

        vertical_splitter.addWidget(bottom_widget)
        vertical_splitter.setChildrenCollapsible(True)
        vertical_splitter.setStretchFactor(0, 1)
        vertical_splitter.setStretchFactor(1, 0)
        self.bottom_widget.setMinimumHeight(170)
        self.bottom_widget.setVisible(False)
        vertical_splitter.setSizes([10000, 0])

        proj_view_layout.addWidget(vertical_splitter)
        self.main_stack.addWidget(self.projects_view)

        # View 2: Settings View
        self.settings_view = SettingsView(self.client, self.refresh_interval_ms, self)
        self.settings_view.refresh_interval_changed.connect(self._on_refresh_interval_changed)
        self.settings_view.reconnect_requested.connect(self._on_reconnect_requested)
        self.main_stack.addWidget(self.settings_view)

        # Initial view: Projects view for maximum immediate productivity and test readiness
        self._set_active_view("projects")

        content_layout.addWidget(self.main_stack, 1)

        # Status Bar
        self.status_bar = QStatusBar(self)
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("Hazır")

        root_layout.addWidget(content_area, 1)

    def is_narrow_screen(self) -> bool:
        """Check if current window width represents a narrow screen (< 1600px)."""
        return self.width() < 1600

    def _update_overlay_drawer_geometry(self) -> None:
        """Position overlay drawer on the right side of center_container without altering canvas size."""
        if not hasattr(self, "center_container") or not hasattr(self, "right_scroll"):
            return
        if not self.is_narrow_screen():
            return
        if self.right_scroll.parent() != self.center_container:
            return

        cw = self.center_container.width()
        ch = self.center_container.height()
        if cw <= 10 or ch <= 10:
            return

        drawer_w = min(360, max(280, int(cw * 0.35))) if cw > 700 else min(330, max(260, int(cw * 0.45)))
        drawer_x = max(0, cw - drawer_w)
        self.right_scroll.setGeometry(drawer_x, 0, drawer_w, ch)
        self.right_scroll.raise_()

    def _toggle_details_drawer(self, visible: Optional[bool] = None) -> None:
        """Toggle right details panel as an expandable/collapsible responsive drawer."""
        if visible is None:
            visible = not self.right_scroll.isVisible()

        is_narrow = self.is_narrow_screen()

        if is_narrow:
            # Narrow screen: overlay drawer floating over center_container
            if self.right_scroll.parent() != self.center_container:
                if hasattr(self, "splitter_right_dock") and self.splitter_right_dock.layout():
                    self.splitter_right_dock.layout().removeWidget(self.right_scroll)
                self.right_scroll.setParent(self.center_container)
            if hasattr(self, "splitter_right_dock"):
                self.splitter_right_dock.setVisible(False)
            self._update_overlay_drawer_geometry()
            self.right_scroll.setVisible(visible)
            if visible:
                self.right_scroll.raise_()
            self._apply_responsive_splitter_sizes()
        else:
            # Wide screen: docked inside splitter_right_dock
            if hasattr(self, "splitter_right_dock"):
                if self.right_scroll.parent() != self.splitter_right_dock:
                    self.right_scroll.setParent(self.splitter_right_dock)
                    self.splitter_right_dock.layout().addWidget(self.right_scroll)
                self.splitter_right_dock.setVisible(visible)
            self.right_scroll.setVisible(visible)
            self._apply_responsive_splitter_sizes()

        if hasattr(self, "btn_toggle_drawer"):
            self.btn_toggle_drawer.setChecked(visible)
            if visible:
                self.btn_toggle_drawer.setText("📋 Görev Detayı Kapat")
                self.btn_toggle_drawer.setToolTip("Sağdaki görev detay panelini kapatır")
            else:
                self.btn_toggle_drawer.setText("📋 Görev Detayı Aç")
                self.btn_toggle_drawer.setToolTip("Sağdaki görev detay panelini açar")

    def _toggle_left_panel(self, visible: Optional[bool] = None) -> None:
        """Toggle left project/task list panel."""
        if visible is None:
            visible = not self.left_widget.isVisible()

        self.left_widget.setVisible(visible)
        if hasattr(self, "btn_toggle_left"):
            self.btn_toggle_left.setChecked(visible)
            if visible:
                self.btn_toggle_left.setText("☰ Görev Listesi")
                self.btn_toggle_left.setToolTip("Sol proje ve görev listesini gizler")
            else:
                self.btn_toggle_left.setText("☰ Görev Listesi")
                self.btn_toggle_left.setToolTip("Sol proje ve görev listesini açar")
        self._apply_responsive_splitter_sizes()

    def _toggle_logs_panel(self, visible: Optional[bool] = None) -> None:
        """Toggle bottom task log panel."""
        if visible is None:
            visible = not self.bottom_widget.isVisible()

        self.bottom_widget.setVisible(visible)
        if hasattr(self, "btn_toggle_logs"):
            self.btn_toggle_logs.setChecked(visible)
            if visible:
                self.btn_toggle_logs.setText("📜 Loglar")
                self.btn_toggle_logs.setToolTip("Alt görev log panelini kapatır")
                h = self.vertical_splitter.height()
                if h > 300:
                    self.vertical_splitter.setSizes([max(200, h - 220), 220])
                else:
                    self.vertical_splitter.setSizes([450, 200])
            else:
                self.btn_toggle_logs.setText("📜 Loglar")
                self.btn_toggle_logs.setToolTip("Alt görev log panelini açar")
                self.vertical_splitter.setSizes([10000, 0])

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._apply_responsive_splitter_sizes()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_responsive_splitter_sizes()

    def _apply_responsive_splitter_sizes(self) -> None:
        """Calculate and apply fluid, responsive splitter proportions without rigid clipping."""
        if not hasattr(self, "top_splitter") or not hasattr(self, "right_scroll"):
            return
        w = self.top_splitter.width()
        if w <= 100:
            w = max(600, self.width() - 210)
        if w <= 100:
            return

        is_narrow = self.is_narrow_screen()
        left_vis = self.left_widget.isVisible()
        right_vis = self.right_scroll.isVisible()

        if is_narrow:
            # Narrow screen: right_scroll overlays center_container, dock is hidden (size 0)
            if self.right_scroll.parent() != self.center_container:
                if hasattr(self, "splitter_right_dock") and self.splitter_right_dock.layout():
                    self.splitter_right_dock.layout().removeWidget(self.right_scroll)
                self.right_scroll.setParent(self.center_container)
            if hasattr(self, "splitter_right_dock"):
                self.splitter_right_dock.setVisible(False)

            left = max(180, min(260, int(w * 0.20))) if left_vis else 0
            center = max(400, w - left)
            self.top_splitter.setSizes([left, center, 0])
            if right_vis:
                self._update_overlay_drawer_geometry()
        else:
            # Wide screen: right_scroll docked in splitter_right_dock
            if hasattr(self, "splitter_right_dock"):
                if self.right_scroll.parent() != self.splitter_right_dock:
                    self.right_scroll.setParent(self.splitter_right_dock)
                    self.splitter_right_dock.layout().addWidget(self.right_scroll)
                self.splitter_right_dock.setVisible(right_vis)

            if left_vis and right_vis:
                left = max(200, min(280, int(w * 0.18)))
                right = max(280, min(360, int(w * 0.22)))
                center = max(500, w - left - right)
                self.top_splitter.setSizes([left, center, right])
            elif left_vis and not right_vis:
                left = max(200, min(300, int(w * 0.20)))
                center = max(500, w - left)
                self.top_splitter.setSizes([left, center, 0])
            elif not left_vis and right_vis:
                right = max(280, min(360, int(w * 0.22)))
                center = max(500, w - right)
                self.top_splitter.setSizes([0, center, right])
            else:
                self.top_splitter.setSizes([0, w, 0])

    def _set_active_view(self, view_name: str) -> None:
        """Switch views via sidebar navigation with spacious dedicated layouts."""
        if view_name == "dashboard":
            self.btn_side_dashboard.setChecked(True)
            self.main_stack.setCurrentIndex(0)
        elif view_name == "projects":
            self.btn_side_projects.setChecked(True)
            self.main_stack.setCurrentIndex(1)
            self.left_widget.setVisible(True)
            if hasattr(self, "btn_toggle_left"):
                self.btn_toggle_left.setChecked(True)
                self.btn_toggle_left.setText("☰ Görev Listesi")
            self._toggle_details_drawer(False)
            self._toggle_logs_panel(False)
            self._apply_responsive_splitter_sizes()
        elif view_name == "workflows":
            self.btn_side_workflows.setChecked(True)
            self.main_stack.setCurrentIndex(1)
            self.center_tabs.setCurrentIndex(0)
            self.left_widget.setVisible(False)
            self.right_scroll.setVisible(False)
            if hasattr(self, "splitter_right_dock"):
                self.splitter_right_dock.setVisible(False)
            self.bottom_widget.setVisible(False)
            self.top_splitter.setSizes([0, 10000, 0])
            self.vertical_splitter.setSizes([10000, 0])
            self.dag_panel.fit_view()
        elif view_name == "agents":
            self.btn_side_agents.setChecked(True)
            self.main_stack.setCurrentIndex(1)
            self.center_tabs.setCurrentIndex(1)
            self.left_widget.setVisible(False)
            self.right_scroll.setVisible(False)
            if hasattr(self, "splitter_right_dock"):
                self.splitter_right_dock.setVisible(False)
            self.bottom_widget.setVisible(False)
            self.top_splitter.setSizes([0, 10000, 0])
            self.vertical_splitter.setSizes([10000, 0])
        elif view_name == "execution":
            self.btn_side_execution.setChecked(True)
            self.main_stack.setCurrentIndex(1)
            self.center_tabs.setCurrentIndex(4)
            self.left_widget.setVisible(False)
            self.right_scroll.setVisible(False)
            if hasattr(self, "splitter_right_dock"):
                self.splitter_right_dock.setVisible(False)
            self.bottom_widget.setVisible(False)
            self.top_splitter.setSizes([0, 10000, 0])
            self.vertical_splitter.setSizes([10000, 0])
            if hasattr(self, "execution_view"):
                raw_sess = getattr(self.sessions_panel, "raw_sessions", [])
                self.execution_view.update_data(
                    tasks=self.tasks_cache,
                    sessions=raw_sess,
                    projects=self.projects,
                )
                if self.selected_task_id:
                    self.execution_view.sessions_list.select_task(self.selected_task_id)
        elif view_name == "reviews":
            self.btn_side_reviews.setChecked(True)
            self.main_stack.setCurrentIndex(1)
            self.center_tabs.setCurrentIndex(3)
            self.left_widget.setVisible(False)
            self.right_scroll.setVisible(False)
            if hasattr(self, "splitter_right_dock"):
                self.splitter_right_dock.setVisible(False)
            self.bottom_widget.setVisible(False)
            self.top_splitter.setSizes([0, 10000, 0])
            self.vertical_splitter.setSizes([10000, 0])
        elif view_name == "settings":
            self.btn_side_settings.setChecked(True)
            self.main_stack.setCurrentIndex(2)

    def _open_create_task_dialog(self) -> None:
        """Launch the modern task creation dialog."""
        dialog = CreateTaskDialog(
            api_client=self.client,
            projects=self.projects,
            default_project=self.selected_project,
            parent=self,
        )
        if dialog.exec() == QDialog.Accepted:
            self.refresh_all()

    def _on_reconnect_requested(self, base_url: str, socket_path: str) -> None:
        """Settings → connect (#113): probe the new address, then switch in place.

        The current connection stays when the probe fails. All views share
        ``self.client``, so reconfiguring it moves every view at once.
        """
        probe = DesktopApiClient(
            base_url=base_url,
            socket_path=socket_path or None,
            timeout=RECONNECT_PROBE_TIMEOUT_SECONDS,
        )
        try:
            probe.health()
        except Exception as err:
            self.settings_view.show_reconnect_result(False, str(err))
            return
        self.client.reconfigure(base_url, socket_path or None)
        target = self.client.socket_path if self.client.is_uds else self.client.base_url
        self.settings_view.show_reconnect_result(True, str(target))
        self.refresh_all()

    def _on_refresh_interval_changed(self, new_interval: int) -> None:
        self.refresh_interval_ms = new_interval
        if self.timer:
            self.timer.setInterval(new_interval)

    def _init_timer(self) -> None:
        self.timer = QTimer(self)
        self.timer.setInterval(self.refresh_interval_ms)
        self.timer.timeout.connect(self._on_timer_tick)
        self.timer.start()

    def _on_timer_tick(self) -> None:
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

            supervisor_data = None
            try:
                supervisor_data = self.client.get_supervisor()
            except Exception:
                pass

            outbox_data = None
            try:
                outbox_data = self.client.get_outbox(selected_proj)
            except Exception:
                pass

            policy_data = None
            try:
                policy_data = self.client.get_operations_policy()
            except Exception:
                pass

            release_data = None
            try:
                release_data = self.client.get_operations_release()
            except Exception as err:
                release_data = {"error": str(err)}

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
                supervisor_data,
                outbox_data,
                policy_data,
                release_data,
            )

        worker = AsyncWorker(fetch)
        worker.signals.result.connect(lambda res: self._handle_fetch_success(res, silent))
        worker.signals.error.connect(lambda msg, trace: self._handle_fetch_error(msg, silent))
        self.thread_pool.start(worker)

    def _build_orchestration_graph(
        self,
        selected_project: Optional[str],
        dag_data: Optional[Dict[str, Any]],
        tasks_cache: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Construct a complete, real-time orchestration graph combining plans, canonical tasks, and delegations."""
        if not selected_project:
            return {"project": None, "nodes": [], "edges": [], "empty": True}

        # Index tasks by id for fast lookup
        task_lookup: Dict[str, Dict[str, Any]] = {}
        project_tasks: List[Dict[str, Any]] = []
        for t in tasks_cache:
            st = t.get("state", t)
            proj = st.get("project")
            if proj == selected_project:
                tid = st.get("id")
                if tid:
                    task_lookup[tid] = t
                    project_tasks.append(t)

        nodes: List[Dict[str, Any]] = []
        edges: List[Dict[str, Any]] = []
        node_ids: Set[str] = set()

        raw_nodes = (dag_data.get("nodes") or []) if dag_data else []
        raw_edges = (dag_data.get("edges") or []) if dag_data else []

        if raw_nodes:
            for n in raw_nodes:
                nid = str(n.get("planned_task_id") or n.get("node_id") or n.get("task_id"))
                linked_id = str(n.get("linked_task_id") or n.get("task_id") or nid)
                node_ids.add(nid)
                node_ids.add(linked_id)

                # Match with live task
                live_task = task_lookup.get(linked_id) or task_lookup.get(nid)
                live_st = live_task.get("state", live_task) if live_task else {}

                status = live_st.get("status") or n.get("derived_status") or n.get("status") or "queued"
                agent = live_st.get("agent") or live_st.get("selected_agent") or live_st.get("requested_agent") or n.get("agent") or "-"
                attempt = live_st.get("attempt") if live_st.get("attempt") is not None else n.get("current_attempt", n.get("attempt", 0))

                val_data = (live_task.get("validation") if live_task else None) or n.get("validation")
                val_status = "-"
                if isinstance(val_data, dict):
                    val_status = val_data.get("status") or "-"
                elif isinstance(val_data, str):
                    val_status = val_data
                elif live_task and live_task.get("validation_status"):
                    val_status = str(live_task.get("validation_status"))

                delegations = (live_task.get("delegations") if live_task else None) or n.get("delegations") or []
                category = live_st.get("task_category") or n.get("category") or "primary_task"

                node_entry = {
                    **n,
                    "planned_task_id": nid,
                    "node_id": nid,
                    "task_id": linked_id,
                    "linked_task_id": linked_id,
                    "title": live_st.get("title") or n.get("title") or n.get("node_key") or nid,
                    "status": status,
                    "derived_status": status,
                    "agent": agent,
                    "attempt": attempt,
                    "current_attempt": attempt,
                    "validation": val_data,
                    "validation_status": val_status,
                    "delegations": delegations,
                    "category": category,
                }
                nodes.append(node_entry)

            for e in raw_edges:
                edges.append({
                    "prerequisite": str(e.get("prerequisite") or e.get("from_node")),
                    "dependent": str(e.get("dependent") or e.get("to_node")),
                    "type": str(e.get("type") or "completion"),
                })
        else:
            # Build directly from canonical tasks in this project
            for t in project_tasks:
                st = t.get("state", t)
                tid = str(st.get("id"))
                node_ids.add(tid)

                val_data = t.get("validation")
                val_status = "-"
                if isinstance(val_data, dict):
                    val_status = val_data.get("status") or "-"
                elif isinstance(val_data, str):
                    val_status = val_data
                elif t.get("validation_status"):
                    val_status = str(t.get("validation_status"))

                delegations = t.get("delegations") or []

                task_status = t.get("status") or st.get("status") or "queued"
                task_agent = t.get("agent") or st.get("agent") or st.get("requested_agent") or "-"
                task_attempt = t.get("attempt") if t.get("attempt") is not None else st.get("attempt", 0)

                nodes.append({
                    "planned_task_id": tid,
                    "node_id": tid,
                    "task_id": tid,
                    "linked_task_id": tid,
                    "title": st.get("title") or tid,
                    "status": task_status,
                    "derived_status": task_status,
                    "agent": task_agent,
                    "attempt": task_attempt,
                    "current_attempt": task_attempt,
                    "validation": val_data,
                    "validation_status": val_status,
                    "delegations": delegations,
                    "category": st.get("task_category", "primary_task"),
                })

                # Parent-child dependency edges
                parent_id = st.get("parent_task_id")
                if parent_id:
                    edges.append({
                        "prerequisite": str(parent_id),
                        "dependent": tid,
                        "type": "parent",
                    })

                # Explicit task dependencies if present
                for dep in st.get("dependencies") or []:
                    edges.append({
                        "prerequisite": str(dep),
                        "dependent": tid,
                        "type": "completion",
                    })

                # Delegated tasks connections
                for d in delegations:
                    spec = d.get("specialist_task") or d.get("link") or {}
                    dtid = spec.get("id") or spec.get("delegated_task_id") or d.get("delegated_task_id")
                    if dtid:
                        edges.append({
                            "prerequisite": tid,
                            "dependent": str(dtid),
                            "type": "delegation",
                        })

        # Missing nodes detection
        missing_nodes = []
        for e in edges:
            pre = e.get("prerequisite")
            dep = e.get("dependent")
            if pre and pre not in node_ids and pre not in missing_nodes:
                missing_nodes.append(pre)
            if dep and dep not in node_ids and dep not in missing_nodes:
                missing_nodes.append(dep)

        # Cycle detection using Kahn's algorithm
        in_degree = {nid: 0 for nid in node_ids}
        adj = {nid: [] for nid in node_ids}
        for e in edges:
            pre = e.get("prerequisite")
            dep = e.get("dependent")
            if pre in adj and dep in in_degree:
                adj[pre].append(dep)
                in_degree[dep] += 1

        queue = [nid for nid, deg in in_degree.items() if deg == 0]
        visited_count = 0
        while queue:
            curr = queue.pop(0)
            visited_count += 1
            for neighbor in adj.get(curr, []):
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    queue.append(neighbor)

        has_cycle = visited_count < len(node_ids)

        return {
            "project": selected_project,
            "nodes": nodes,
            "edges": edges,
            "has_cycle": has_cycle,
            "missing_nodes": missing_nodes,
            "empty": len(nodes) == 0,
        }

    def _handle_fetch_success(self, result: tuple, silent: bool) -> None:
        if getattr(self, "_is_closing", False):
            return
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
        supervisor_data = result[11] if len(result) > 11 else None
        outbox_data = result[12] if len(result) > 12 else None
        policy_data = result[13] if len(result) > 13 else None
        release_data = result[14] if len(result) > 14 else None

        # Update connection status immediately upon successful API response
        target_str = self.client.socket_path if self.client.is_uds else self.client.base_url
        self.status_indicator.setText("● Connected")
        self.status_indicator.setToolTip(f"Virtuoso servisine bağlı: {target_str}")
        self.status_indicator.setStyleSheet("font-weight: bold; color: #10b981;")

        if isinstance(health, dict) and "principal" in health:
            self.lbl_principal.setText(f"👤 {health['principal']}")

        # Stale response guard
        if gen_id != self._refresh_generation or (self.selected_project is not None and fetch_proj != self.selected_project):
            if self._refresh_pending:
                self._refresh_pending = False
                self._async_fetch_data(silent=True)
            return

        if self.selected_project is None and fetch_proj:
            self.selected_project = fetch_proj

        self.projects = projects
        self.tasks_cache = tasks
        self.dag_data_cache = dag_data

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
            if hasattr(self, "agents_view"):
                self.agents_view.update_data(sessions=sessions_data, tasks=tasks)

        # Update Live Execution Studio unconditionally with tasks and available sessions
        if hasattr(self, "execution_view"):
            raw_sess = (
                sessions_data.get("sessions", [])
                if isinstance(sessions_data, dict)
                else (sessions_data or [])
            )
            self.execution_view.update_data(
                tasks=tasks,
                sessions=raw_sess,
                projects=self.projects,
            )

        if workspaces_error is not None:
            self.worktree_panel.set_connection_status(False, message=workspaces_error)
            self.status_bar.showMessage(workspaces_error, 5000)
        else:
            self.worktree_panel.set_workspaces(workspaces_data or [])
            self.worktree_panel.set_connection_status(True)
        self.worktree_panel.set_sync_project(self.selected_project)

        if isinstance(pr_data, dict):
            self.pr_panel.set_pr_data(pr_data)
            self.reviews_view.set_pr_data(pr_data)
        self.pr_panel.set_connection_status(True)
        self.reviews_view.set_connection_status(True)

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

        # Update DAG view with rich orchestration graph
        if dag_data and dag_data.get("error"):
            self.dag_panel.set_graph_data(dag_data)
            self.status_bar.showMessage(f"DAG Hatası: {dag_data['error']}", 5000)
        else:
            unified_graph = self._build_orchestration_graph(self.selected_project, dag_data, self.tasks_cache)
            self.dag_panel.set_graph_data(unified_graph)

        # Update WorkflowsView plan actions
        can_approve = False
        can_replan = False
        goal_text = f"Proje: {self.selected_project or 'Seçilmedi'}"
        if dag_data and not dag_data.get("error"):
            gid = dag_data.get("goal_id")
            if gid:
                goal_text = f"Hedef: {gid}"
                can_approve = bool(self.btn_approve_plan.isEnabled())
                can_replan = bool(self.btn_replan.isEnabled())
        if hasattr(self, "workflows_view"):
            self.workflows_view.set_plan_actions_enabled(can_approve, can_replan, goal_text)
        if hasattr(self, "goals_view"):
            self.goals_view.set_project(self.selected_project)

        self._populate_tree()

        # Update Studio Dashboard and Settings Views
        self.dashboard_view.update_data(
            projects=self.projects,
            tasks=self.tasks_cache,
            supervisor=supervisor_data,
            outbox=outbox_data,
            health=health,
        )
        self.settings_view.update_diagnostics(
            health=health,
            supervisor=supervisor_data,
            outbox=outbox_data,
        )
        self.settings_view.update_policy(policy_data)
        self.settings_view.update_release(release_data)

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
        if getattr(self, "_is_closing", False):
            return
        self._fetch_in_progress = False
        target_str = self.client.socket_path if self.client.is_uds else self.client.base_url
        self.status_indicator.setText("○ Disconnected")
        self.status_indicator.setToolTip(f"Virtuoso servisine ulaşılamıyor: {target_str}")
        self.status_indicator.setStyleSheet("font-weight: bold; color: #dc3545;")
        self.status_bar.showMessage(f"Bağlantı hatası: {error_message}")

        self.sessions_panel.set_connection_status(False, error_message)
        self.worktree_panel.set_connection_status(False, error_message)
        self.pr_panel.set_connection_status(False, error_message)
        self.reviews_view.set_connection_status(False, error_message)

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
            if hasattr(self, "agents_view"):
                self.agents_view.update_data(sessions=data, tasks=self.tasks_cache)

            if hasattr(self, "execution_view"):
                raw_sess = (
                    data.get("sessions", [])
                    if isinstance(data, dict)
                    else (data or [])
                )
                self.execution_view.update_data(
                    tasks=self.tasks_cache,
                    sessions=raw_sess,
                    projects=self.projects,
                )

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

        project_map: Dict[str, List[Dict[str, Any]]] = {}
        for p in self.projects:
            project_map[p] = []
        for t in self.tasks_cache:
            proj = t.get("state", {}).get("project") or t.get("project") or "unknown"
            project_map.setdefault(proj, []).append(t)

        title_map = self._dag_title_map()
        item_to_select = None
        for proj_name, task_list in project_map.items():
            if self.selected_project and proj_name != self.selected_project:
                continue
            proj_item = QTreeWidgetItem(self.tree_widget)
            proj_item.setText(0, f"📁 {proj_name} ({len(task_list)})")
            proj_item.setData(0, Qt.UserRole, {"type": "project", "name": proj_name})
            proj_item.setToolTip(0, f"{proj_name} — {len(task_list)} görev")
            proj_item.setExpanded(True)

            for t in task_list:
                state = t.get("state", t)
                task_id = state.get("id") or "unknown"
                status = state.get("status") or "queued"
                agent = state.get("agent") or state.get("requested_agent") or "-"
                title = self._task_display_title(state, title_map)
                status_text = str(status).upper()

                task_item = QTreeWidgetItem(proj_item)
                task_item.setText(0, f"{title}\n{status_text} · {agent}")
                task_item.setText(1, status_text)
                task_item.setText(2, str(agent))
                task_item.setData(0, Qt.UserRole, {"type": "task", "project": proj_name, "task_id": task_id})
                task_item.setData(0, TASK_TITLE_ROLE, title)
                task_item.setData(0, TASK_STATUS_ROLE, status_text)
                task_item.setData(0, TASK_AGENT_ROLE, str(agent))
                tooltip = f"{title}\nID: {task_id}\nDurum: {status_text}\nAjan: {agent}"
                task_item.setToolTip(0, tooltip)

                if task_id == selected_task:
                    item_to_select = task_item

        self.tree_widget.blockSignals(False)
        if item_to_select:
            self.tree_widget.setCurrentItem(item_to_select)

    def _dag_title_map(self) -> Dict[str, str]:
        """Map task id -> human title from the cached project DAG (if any)."""
        titles: Dict[str, str] = {}
        dag = self.dag_data_cache if isinstance(self.dag_data_cache, dict) else {}
        for node in dag.get("nodes") or []:
            if isinstance(node, dict) and node.get("id") and node.get("title"):
                titles[str(node["id"])] = str(node["title"])
        return titles

    @staticmethod
    def _task_display_title(state: Dict[str, Any], title_map: Optional[Dict[str, str]] = None) -> str:
        task_id = str(state.get("id") or "unknown")
        for key in ("title", "name"):
            value = state.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().splitlines()[0]
        if title_map and task_id in title_map:
            return title_map[task_id]
        return task_id

    @staticmethod
    def _fmt_ts(value: Any) -> str:
        """Compact ISO timestamp: 2026-11-04T19:33:52.136+00:00 -> 2026-11-04 19:33:52."""
        if not value or value == "-":
            return "-"
        text = str(value).replace("T", " ")
        if "." in text:
            text = text.split(".", 1)[0]
        for suffix in ("+00:00", "Z"):
            if text.endswith(suffix):
                text = text[: -len(suffix)]
        return text.strip()

    def _apply_status_pill(self, status: str) -> None:
        color = status_color(status)
        self.lbl_status.setStyleSheet(
            f"QLabel {{ color: {color}; border: 1px solid {color}; border-radius: 10px;"
            " padding: 2px 10px; font-size: 11px; font-weight: 700; background-color: #0b1220; }"
        )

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
            self.reviews_view.filter_by_task(self.selected_task_id)

    def _on_jump_to_task(self, task_id: str) -> None:
        """Universal synchronization across Tree, DAG, Sessions, Worktrees, PRs, and Details."""
        self.selected_task_id = task_id
        in_workflows_view = bool(
            (hasattr(self, "btn_side_workflows") and self.btn_side_workflows.isChecked())
            or (hasattr(self, "center_tabs") and self.center_tabs.currentIndex() == 0 and not self.left_widget.isVisible())
        )
        in_dedicated_studio = bool(
            in_workflows_view
            or (hasattr(self, "btn_side_agents") and self.btn_side_agents.isChecked())
            or (hasattr(self, "btn_side_execution") and self.btn_side_execution.isChecked())
            or (hasattr(self, "btn_side_reviews") and self.btn_side_reviews.isChecked())
        )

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

        if not in_dedicated_studio and self.main_stack.currentIndex() != 1:
            self._set_active_view("projects")

        self.dag_panel.select_node(task_id)
        self.sessions_panel.filter_by_task(task_id)
        if hasattr(self, "agents_view"):
            self.agents_view.filter_by_task(task_id)
        self.worktree_panel.filter_by_task(task_id)
        self.pr_panel.filter_by_task(task_id)
        self.reviews_view.filter_by_task(task_id)

        self.btn_nav_session.setEnabled(True)
        self.btn_nav_worktree.setEnabled(True)
        self.btn_nav_pr.setEnabled(True)
        if hasattr(self, "btn_nav_execution"):
            self.btn_nav_execution.setEnabled(True)
        # The previous task's status must not drive actions for another task.
        self._sync_lifecycle_actions()

        if self.selected_project:
            if in_workflows_view:
                self._toggle_details_drawer(True)
            self._async_load_task_detail(self.selected_project, task_id)
            self._async_fetch_sessions(0, self.sessions_panel.page_size)

    def _jump_to_review_studio(self, task_id: str) -> None:
        """Direct transition to Review Studio for the given task."""
        self._on_jump_to_task(task_id)
        self._set_active_view("reviews")

    def _on_dag_node_selected(self, task_id: str) -> None:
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

        self.dag_panel.select_node(task_id)
        self.sessions_panel.filter_by_task(task_id)
        if hasattr(self, "agents_view"):
            self.agents_view.filter_by_task(task_id)
        self.worktree_panel.filter_by_task(task_id)
        self.pr_panel.filter_by_task(task_id)
        self.reviews_view.filter_by_task(task_id)

        self.btn_nav_session.setEnabled(True)
        self.btn_nav_worktree.setEnabled(True)
        self.btn_nav_pr.setEnabled(True)
        if hasattr(self, "btn_nav_execution"):
            self.btn_nav_execution.setEnabled(True)
        # The previous task's status must not drive actions for another task.
        self._sync_lifecycle_actions()

        self._async_load_task_detail(project, task_id)

    def _async_load_task_detail(self, project: str, task_id: str) -> None:
        self._task_request_id += 1
        req_token = self._task_request_id
        tail_count = self._get_current_tail_limit()

        def fetch():
            detail = self.client.get_task(project, task_id)
            logs = self.client.get_task_logs(project, task_id, tail=tail_count)
            workspace = detail.get("workspace") or {}
            workspace_id = workspace.get("workspace_id")
            diff_text = ""
            if workspace_id:
                try:
                    diff_text = self.client.get_workspace_diff(project, workspace_id)
                except Exception:
                    diff_text = ""
            delegations: Tuple[Any, Optional[str]] = (None, None)
            if int(detail.get("delegation_proposal_count") or 0) > 0:
                try:
                    delegations = (self.client.get_task_delegations(project, task_id), None)
                except Exception as error:
                    delegations = (None, redact_task_text(str(error)))
            return detail, logs, project, task_id, req_token, diff_text, delegations

        worker = AsyncWorker(fetch)
        worker.signals.result.connect(self._handle_task_detail_loaded)
        worker.signals.error.connect(lambda msg, trace: self.status_bar.showMessage(f"Detay yükleme hatası: {msg}"))
        self.thread_pool.start(worker)

    def _handle_task_detail_loaded(self, result: tuple) -> None:
        detail, logs = result[0], result[1]
        req_token = result[4] if len(result) > 4 else self._task_request_id
        diff_text = result[5] if len(result) > 5 else ""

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
        workspace = detail.get("workspace") or {}
        worktree = workspace.get("worktree_path") or state.get("active_run_id") or "-"
        branch = workspace.get("branch") or "-"
        run_id = state.get("active_run_id") or "-"
        pid = detail.get("active_pid") or "-"
        heartbeat = detail.get("last_heartbeat") or "-"

        started = state.get("started_at") or "-"
        completed = state.get("completed_at") or "-"
        error_msg = redact_task_text(task_error_text(state)) or "-"

        self.lbl_task_title.setText(self._task_display_title(state, self._dag_title_map()))
        self.lbl_task_id.setText(str(task_id))
        self.lbl_project.setText(str(project))
        self.lbl_status.setText(str(status).upper())
        self._apply_status_pill(str(status))
        self.lbl_agent.setText(str(agent))
        self.lbl_attempt.setText(str(attempt))
        self.lbl_run_id.setText(str(run_id))
        self.lbl_pid.setText(str(pid))
        self.lbl_heartbeat.setText(self._fmt_ts(heartbeat))
        self.lbl_timestamps.setText(f"Başlangıç: {self._fmt_ts(started)}\nBitiş: {self._fmt_ts(completed)}")
        self.lbl_created.setText(self._fmt_ts(created))
        self.lbl_fingerprint.setText(str(fingerprint))
        self.lbl_worktree.setText(str(worktree))
        self.lbl_branch.setText(str(branch))
        box_text, box_color = box_evidence_display(detail)
        self.lbl_box_evidence.setText(box_text)
        self.lbl_box_evidence.setStyleSheet(f"font-size: 11px; color: {box_color};")

        has_error =error_msg not in ("-", "", None)
        self.lbl_error.setText(str(error_msg) if has_error else "-")
        self.error_section.setVisible(has_error)

        status_norm = str(status).lower().strip()
        is_review_pending = status_norm == "review_pending" or status_norm.endswith(".review_pending")

        # Status is already shown in the pill; only surface a hint when a decision is needed.
        if is_review_pending:
            self.lbl_review_status.setText("İnceleme bekliyor — kabul, rework veya ret kararı verin.")
            self.lbl_review_status.setStyleSheet("background-color: #78350f; color: #fef3c7; font-weight: 600; padding: 6px; border-radius: 4px;")
        else:
            self.lbl_review_status.setText("")
        self.lbl_review_status.setVisible(is_review_pending)

        self.btn_accept.setEnabled(is_review_pending)
        self.btn_rework.setEnabled(is_review_pending)
        self.btn_reject.setEnabled(is_review_pending)
        self._apply_lifecycle_actions(status_norm, str(project), str(task_id))
        self._apply_read_only_report(detail)
        delegations = result[6] if len(result) > 6 else (None, None)
        self._apply_delegations(detail, delegations)
        self._apply_publish_cancel_action(detail, str(project), str(task_id))
        publish_na =detail.get("publish_status") == PUBLISH_NOT_APPLICABLE_READ_ONLY
        self._apply_remote_delivery_action(detail, str(project), str(task_id))
        self._apply_advisory_review_action(detail, str(project), str(task_id))
        self.btn_publish.setEnabled(not publish_na)
        self.btn_publish.setToolTip(
            "Read-only task: nothing to publish"
            if publish_na
            else "Yayınlama (publish) penceresini aç"
        )
        self.reviews_view.load_task_review(detail, diff_text)
        if hasattr(self, "execution_view"):
            self.execution_view.load_task(detail, logs, project, task_id)
        if hasattr(self, "btn_nav_execution"):
            self.btn_nav_execution.setEnabled(True)

        goal_id = state.get("goal_id")
        plan_id = state.get("plan_id")
        plan_version_id = state.get("plan_version_id")
        if goal_id and plan_id:
            self.lbl_plan_info.setText(f"Goal: {goal_id} | Plan: {plan_id}")
            self.btn_approve_plan.setEnabled(True)
            self.btn_reject_plan.setEnabled(True)
            self.btn_replan.setEnabled(bool(plan_version_id))
        else:
            self.lbl_plan_info.setText("İlişkili bağımsız plan kaydı yok.")
            self.btn_approve_plan.setEnabled(False)
            self.btn_reject_plan.setEnabled(False)
            self.btn_replan.setEnabled(False)

        self.btn_nav_session.setEnabled(True)
        self.btn_nav_worktree.setEnabled(True)
        self.btn_nav_pr.setEnabled(True)

        content = logs.get("content", "")
        self.raw_logs_content = content
        self.lbl_logs_title.setText(f"<b>GÖREV LOGLARI</b> · {logs.get('returned_lines', 0)} satır")
        self.lbl_logs_title.setToolTip(f"Görev: {task_id}")
        self._filter_logs()

    def _apply_delegations(self, detail: Dict[str, Any], delegations: Any) -> None:
        count = detail.get("delegation_proposal_count")
        self._delegation_choices: List[Tuple[str, str]] = []
        self._delegation_editable: Dict[str, Dict[str, Any]] = {}
        self._delegation_target: Optional[Tuple[str, str]] = None
        self.btn_delegation_decide.setVisible(False)
        self._artifact_specialists: List[str] = []
        self.btn_artifact_decide.setVisible(False)
        self._continuation_choices: List[Tuple[str, str, List[Tuple[str, str]]]] = []
        self.btn_continue_parent.setVisible(False)
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            self.delegation_section.setVisible(False)
            self.lbl_delegations.setText("")
            return
        summary, error = delegations if isinstance(delegations, tuple) and len(delegations) == 2 else (None, None)
        state = detail.get("state", detail)
        self._delegation_choices = pending_delegation_choices(summary)
        self._delegation_editable = delegation_editable_fields(summary)
        self._delegation_target = (str(state.get("project") or ""), str(state.get("id") or ""))
        self.btn_delegation_decide.setVisible(bool(self._delegation_choices))
        self._artifact_specialists = specialists_with_undecided_artifacts(summary)
        self.btn_artifact_decide.setVisible(bool(self._artifact_specialists))
        self._continuation_choices = continuation_choices(summary)
        self.btn_continue_parent.setVisible(bool(self._continuation_choices))
        lines = delegation_lines(summary)
        if lines:
            self.lbl_delegations.setText("\n".join(lines))
        else:
            self.lbl_delegations.setText(
                f"{count} delegasyon önerisi var; ayrıntı alınamadı"
                + (f": {error}" if error else ".")
            )
        self.lbl_delegation_note.setText(
            DELEGATION_ACTIONS_NOTE.format(
                project=state.get("project") or "-", task_id=state.get("id") or "-"
            )
        )
        self.delegation_section.setVisible(True)

    def _continue_parent(self) -> None:
        """Continue the loaded parent task with accepted artifacts (#88 P1-2)."""
        target = getattr(self, "_delegation_target", None)
        choices = list(getattr(self, "_continuation_choices", []))
        if not choices or target is None or target != (self.selected_project, self.selected_task_id):
            return
        dialog = ContinuationDialog(choices, self)
        if dialog.exec() != QDialog.Accepted:
            return
        project, task_id = target
        delegation_id = dialog.selected_delegation_id()
        artifact_ids = dialog.selected_artifact_ids()
        instruction = dialog.get_instruction() or None
        carry = dialog.carry_source_snapshot()

        def on_success(res: Any) -> None:
            if getattr(self, "_is_closing", False):
                return
            self.status_bar.showMessage(f"{task_id} · Üst görev devam ettirildi; yeni deneme kuyrukta.", 8000)
            if (project, task_id) == (self.selected_project, self.selected_task_id):
                self._async_load_task_detail(project, task_id)

        worker = AsyncWorker(
            lambda: self.client.continue_parent(
                project, task_id, delegation_id, artifact_ids, instruction, carry_source_snapshot=carry
            )
        )
        worker.signals.result.connect(on_success)
        worker.signals.error.connect(
            lambda msg, trace: QMessageBox.critical(
                self, "Devam Başarısız", f"İşlem başarısız:\n{redact_task_text(str(msg))}"
            )
        )
        self.thread_pool.start(worker)

    def _decide_artifact(self) -> None:
        """Read the specialists' undecided artifacts, then decide one (#88 P1-2)."""
        target = getattr(self, "_delegation_target", None)
        specialists = list(getattr(self, "_artifact_specialists", []))
        if not specialists or target is None or target != (self.selected_project, self.selected_task_id):
            return
        project, parent_task_id = target

        def fetch():
            artifacts: List[Dict[str, Any]] = []
            can_decide = False
            for task_id in specialists:
                view = self.client.get_task_artifacts(project, task_id)
                can_decide = can_decide or bool(view.get("can_decide"))
                artifacts.extend(dict(item, task_id=task_id) for item in view.get("artifacts") or [])
            return artifacts, can_decide

        def on_loaded(res: Any) -> None:
            if getattr(self, "_is_closing", False):
                return
            if (project, parent_task_id) != (self.selected_project, self.selected_task_id):
                return
            artifacts, can_decide = res
            if not can_decide:
                QMessageBox.information(self, "Artifact Kararı", "Artifact kararı verme yetkiniz yok.")
                return
            self._open_artifact_dialog(project, parent_task_id, artifacts)

        worker = AsyncWorker(fetch)
        worker.signals.result.connect(on_loaded)
        worker.signals.error.connect(
            lambda msg, trace: QMessageBox.critical(
                self, "Artifact'lar Alınamadı", f"İşlem başarısız:\n{redact_task_text(str(msg))}"
            )
        )
        self.thread_pool.start(worker)

    def _open_artifact_dialog(self, project: str, parent_task_id: str, artifacts: List[Dict[str, Any]]) -> None:
        dialog = ArtifactDecisionDialog(artifacts, self)
        if not dialog.artifacts:
            QMessageBox.information(self, "Artifact Kararı", "Karar bekleyen artifact kalmadı.")
            return
        if dialog.exec() != QDialog.Accepted:
            return
        task_id, artifact_id = dialog.selected_artifact()
        decision = dialog.decision()
        reason = dialog.get_reason()

        def on_success(res: Any) -> None:
            if getattr(self, "_is_closing", False):
                return
            text = "Artifact kabul edildi." if decision == "accepted" else "Artifact reddedildi."
            self.status_bar.showMessage(f"{artifact_id} · {text}", 8000)
            if (project, parent_task_id) == (self.selected_project, self.selected_task_id):
                self._async_load_task_detail(project, parent_task_id)

        worker = AsyncWorker(lambda: self.client.decide_artifact(project, task_id, artifact_id, decision, reason))
        worker.signals.result.connect(on_success)
        worker.signals.error.connect(
            lambda msg, trace: QMessageBox.critical(
                self, "Artifact Kararı Başarısız", f"İşlem başarısız:\n{redact_task_text(str(msg))}"
            )
        )
        self.thread_pool.start(worker)

    def _decide_delegation(self) -> None:
        """Approve or reject a proposed delegation of the loaded task (#88 P1-2)."""
        target = getattr(self, "_delegation_target", None)
        choices = getattr(self, "_delegation_choices", [])
        # Act only on the task whose summary offered the choices, while still selected.
        if not choices or target is None or target != (self.selected_project, self.selected_task_id):
            return
        dialog = DelegationDecisionDialog(choices, self, editable=getattr(self, "_delegation_editable", {}))
        if dialog.exec() != QDialog.Accepted:
            return
        project, task_id = target
        delegation_id = dialog.selected_delegation_id()
        decision = dialog.decision()
        reason = dialog.get_reason()
        allow_parent = dialog.allow_parent_agent()
        modified = dialog.modified_fields() if decision == "modified" else None

        def do_decide():
            if modified is not None:
                return self.client.decide_delegation(
                    project, task_id, delegation_id, decision, reason,
                    allow_parent_agent=allow_parent, modified=modified,
                )
            return self.client.decide_delegation(
                project, task_id, delegation_id, decision, reason, allow_parent_agent=allow_parent
            )

        def on_success(res: Any) -> None:
            if getattr(self, "_is_closing", False):
                return
            text = {
                "approved": "Delegasyon onaylandı; uzman görev oluşturuldu.",
                "modified": "Delegasyon değiştirilerek onaylandı; uzman görev oluşturuldu.",
            }.get(decision, "Delegasyon reddedildi.")
            self.status_bar.showMessage(f"{task_id} · {text}", 8000)
            if (project, task_id) == (self.selected_project, self.selected_task_id):
                self._async_load_task_detail(project, task_id)

        worker = AsyncWorker(do_decide)
        worker.signals.result.connect(on_success)
        worker.signals.error.connect(
            lambda msg, trace: QMessageBox.critical(
                self, "Delegasyon Kararı Başarısız", f"İşlem başarısız:\n{redact_task_text(str(msg))}"
            )
        )
        self.thread_pool.start(worker)

    def _apply_read_only_report(self, detail: Dict[str, Any]) -> None:
        display = read_only_report_display(detail)
        if display is None:
            self.report_section.setVisible(False)
            self.lbl_report_meta.setText("")
            self.report_view.setText("")
            return
        meta, text = display
        self.lbl_report_meta.setText(meta)
        self.report_view.setText(text)
        self.report_view.setVisible(bool(text))
        self.report_section.setVisible(True)

    def _filter_logs(self) -> None:
        query = self.log_filter_input.text().strip().lower()
        stream_filter = self.log_stream_combo.currentIndex() if hasattr(self, "log_stream_combo") else 0
        logs_data = self.current_task_logs or {}
        attempts = logs_data.get("attempts", [])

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

        if not isinstance(content, str):
            content = str(content or "")

        if not query:
            self.log_text_edit.setPlainText(content)
        else:
            lines = [l for l in content.splitlines() if query in l.lower()]
            self.log_text_edit.setPlainText("\n".join(lines))

        if hasattr(self, "auto_scroll_checkbox") and self.auto_scroll_checkbox.isChecked():
            sb = self.log_text_edit.verticalScrollBar()
            sb.setValue(sb.maximum())

    # --- Actions ---
    def _accept_task(self) -> None:
        if not self.selected_project or not self.selected_task_id:
            return
        project, task_id = self.selected_project, self.selected_task_id
        dialog = AcceptDialog(task_id, self)
        if dialog.exec() != QDialog.Accepted:
            return
        reason = dialog.get_reason()

        def do_accept():
            return self.client.accept_task(project, task_id, reason)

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

    # Status sets mirror TaskStore.request_cancel / manual_retry / resume.
    _LIFECYCLE_ALLOWED_STATUSES = {
        "cancel": frozenset({"running"}),
        "retry": frozenset({"failed", "blocked"}),
        "resume": frozenset({"blocked", "cancelled"}),
    }

    _LIFECYCLE_TEXT = {
        "cancel": (
            "Görevi İptal Et",
            "Çalışan görev '{task}' için iptal istensin mi?\n\n"
            "Supervisor ajan sürecini durdurur; iptal edilen görev daha sonra 'Devam Ettir' ile yeniden kuyruğa alınabilir.",
            "İptal talebi iletildi.",
            "İptal Hatası",
        ),
        "retry": (
            "Görevi Yeniden Dene",
            "Görev '{task}' yeniden kuyruğa alınsın mı?\n\nYeni bir ajan çalışması (model çağrısı) başlar.",
            "Görev yeniden kuyruğa alındı.",
            "Yeniden Deneme Hatası",
        ),
        "resume": (
            "Göreve Devam Et",
            "Görev '{task}' devam ettirilmek üzere yeniden kuyruğa alınsın mı?\n\nYeni bir ajan çalışması (model çağrısı) başlar.",
            "Görev devam etmek üzere kuyruğa alındı.",
            "Devam Ettirme Hatası",
        ),
    }

    def _apply_lifecycle_actions(self, status_norm: str, project: str, task_id: str) -> None:
        """Record the loaded task's identity and status, then refresh the actions."""
        self._lifecycle_status = status_norm.rsplit(".", 1)[-1]
        self._lifecycle_target = (project, task_id) if project and task_id else None
        self._sync_lifecycle_actions()

    def _apply_remote_delivery_action(self, detail: Dict[str, Any], project: str, task_id: str) -> None:
        """Offer remote delivery only for a task whose latest publish is published."""
        publish = detail.get("publish") if isinstance(detail.get("publish"), dict) else {}
        publish_id = str(publish.get("publish_id") or "")
        if publish_id and publish.get("status") == "published" and project and task_id:
            self._remote_publish = (project, task_id, publish_id)
        else:
            self._remote_publish = None
        self.act_remote_delivery.setEnabled(self._remote_publish is not None)

    def _current_remote_publish(self) -> Optional[Tuple[str, str, str]]:
        target = self._remote_publish
        if target is None or target[:2] != (self.selected_project, self.selected_task_id):
            return None
        return target

    def _apply_advisory_review_action(self, detail: Dict[str, Any], project: str, task_id: str) -> None:
        """The daemon drops ``advisory_reviews`` for a reader without advisory access."""
        visible = "advisory_reviews" in detail and bool(project and task_id)
        self._advisory_target = (project, task_id) if visible else None
        self.act_advisory_review.setEnabled(visible)

    def _current_advisory_target(self) -> Optional[Tuple[str, str]]:
        target = self._advisory_target
        if target is None or target != (self.selected_project, self.selected_task_id):
            return None
        return target

    def _open_advisory_review(self) -> None:
        target = self._current_advisory_target()
        if target is None:
            return
        project, task_id = target
        worker = AsyncWorker(lambda: self.client.get_advisory_reviews(project, task_id))
        worker.signals.result.connect(lambda view: self._on_advisory_view(target, view))
        worker.signals.error.connect(lambda msg, trace: self._on_advisory_failed(msg))
        self.thread_pool.start(worker)

    def _on_advisory_view(self, target: Tuple[str, str], view: Any) -> None:
        if getattr(self, "_is_closing", False) or self._current_advisory_target() != target:
            return
        project, task_id = target
        dialog = AdvisoryReviewDialog(task_id, view if isinstance(view, dict) else {}, self)
        dialog.preview_requested.connect(
            lambda reviewer: self._run_reviewer_preview(dialog, project, task_id, reviewer)
        )
        self._advisory_dialog = dialog
        try:
            accepted = dialog.exec() == QDialog.Accepted
            reviewer, excluded = dialog.selected_reviewer(), dialog.excluded_reviewers()
        finally:
            self._advisory_dialog = None
            dialog.deleteLater()
        if not accepted:
            return
        self.status_bar.showMessage("Advisory review çalışıyor…", 8000)
        worker = AsyncWorker(
            lambda: self.client.run_advisory_review(project, task_id, reviewer, excluded)
        )
        worker.signals.result.connect(self._on_advisory_done)
        worker.signals.error.connect(lambda msg, trace: self._on_advisory_failed(msg))
        self.thread_pool.start(worker)

    def _run_reviewer_preview(
        self, dialog: AdvisoryReviewDialog, project: str, task_id: str, reviewer: str
    ) -> None:
        """Read-only reviewer routing preview; answers only the dialog still open."""
        worker = AsyncWorker(
            lambda: self.client.preview_reviewer_routing(project, task_id, reviewer)
        )
        worker.signals.result.connect(
            lambda res: self._on_reviewer_preview(dialog, res, None)
        )
        worker.signals.error.connect(
            lambda msg, trace: self._on_reviewer_preview(dialog, None, msg)
        )
        self.thread_pool.start(worker)

    def _on_reviewer_preview(
        self, dialog: AdvisoryReviewDialog, result: Any, error: Optional[str]
    ) -> None:
        if getattr(self, "_is_closing", False) or getattr(self, "_advisory_dialog", None) is not dialog:
            return
        if error is not None:
            dialog.set_preview_error(error)
        else:
            dialog.set_preview(result)

    def _on_advisory_done(self, result: Any) -> None:
        if getattr(self, "_is_closing", False):
            return
        outcome = result if isinstance(result, dict) else {}
        summary = redact_task_text(str(outcome.get("summary") or outcome.get("failure_reason") or ""))
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle("Advisory Review")
        box.setTextFormat(Qt.PlainText)
        box.setText(
            f"Durum: {redact_task_text(str(outcome.get('status') or '-'))}"
            f" · Karar önerisi: {redact_task_text(str(outcome.get('verdict') or '-'))}"
            f" · Bulgu: {len(outcome.get('findings') or [])}\n\n"
            f"{(summary or '-')[:2000]}\n\n"
            "Bu sonuç tavsiyedir; Kabul / Rework / Ret kararı ayrıca verilir."
        )
        box.exec()
        box.deleteLater()
        self.refresh_all()

    def _on_advisory_failed(self, message: str) -> None:
        if getattr(self, "_is_closing", False):
            return
        QMessageBox.critical(
            self,
            "Advisory Review",
            f"İşlem reddedildi veya başarısız:\n{redact_task_text(str(message))}",
        )

    def _open_remote_delivery(self) -> None:
        target = self._current_remote_publish()
        if target is None:
            return
        project, _, publish_id = target
        worker = AsyncWorker(lambda: self.client.get_remote_delivery_state(project, publish_id))
        worker.signals.result.connect(lambda view: self._on_remote_state_for_dialog(target, view))
        worker.signals.error.connect(lambda msg, trace: self._on_remote_step_failed(msg))
        self.thread_pool.start(worker)

    def _on_remote_state_for_dialog(self, target: Tuple[str, str, str], view: Any) -> None:
        if getattr(self, "_is_closing", False) or self._current_remote_publish() != target:
            return
        project, task_id, publish_id = target
        dialog = RemoteDeliveryDialog(project, task_id, publish_id, view if isinstance(view, dict) else {}, self)
        dialog.step_requested.connect(lambda step, subject: self._run_remote_step(target, step, subject))
        dialog.cancel_requested.connect(
            lambda kind, subject, reason: self._run_remote_cancel(target, kind, subject, reason)
        )
        self._remote_dialog = dialog
        try:
            dialog.exec()
        finally:
            self._remote_dialog = None
            self.refresh_all()

    def _run_remote_step(self, target: Tuple[str, str, str], step: str, subject_id: str) -> None:
        dialog = self._remote_dialog
        # The task may have been deselected while the dialog was open.
        if dialog is None or self._current_remote_publish() != target:
            return
        project, _, publish_id = target
        dialog.set_busy(True)

        def run():
            result = self.client.run_remote_step(project, step, subject_id)
            return result, self.client.get_remote_delivery_state(project, publish_id)

        worker = AsyncWorker(run)
        worker.signals.result.connect(lambda res: self._on_remote_step_done(step, res))
        worker.signals.error.connect(lambda msg, trace: self._on_remote_step_failed(msg, target))
        self.thread_pool.start(worker)

    def _on_remote_step_done(self, step: str, result: Any) -> None:
        if getattr(self, "_is_closing", False):
            return
        outcome, view = result if isinstance(result, tuple) and len(result) == 2 else ({}, {})
        status = str((outcome or {}).get("status") or "?")
        self.status_bar.showMessage(f"Remote adım {step}: {status}", 8000)
        if self._remote_dialog is not None:
            self._remote_dialog.set_busy(False)
            self._remote_dialog.set_state(view if isinstance(view, dict) else {})

    def _on_remote_step_failed(self, message: Any, target: Optional[Tuple[str, str, str]] = None) -> None:
        if getattr(self, "_is_closing", False):
            return
        dialog = self._remote_dialog
        if dialog is not None:
            dialog.set_busy(False)
        QMessageBox.critical(
            self, "Remote Teslim Adımı Başarısız",
            f"İşlem başarısız:\n{redact_task_text(str(message))}",
        )
        if dialog is not None and target is not None:
            project, _, publish_id = target
            worker = AsyncWorker(lambda: self.client.get_remote_delivery_state(project, publish_id))
            worker.signals.result.connect(
                lambda view: self._remote_dialog.set_state(view) if self._remote_dialog is dialog else None
            )
            self.thread_pool.start(worker)

    def _run_remote_cancel(
        self, target: Tuple[str, str, str], kind: str, subject_id: str, reason: str
    ) -> None:
        """Cancel the local delivery/PR proposal the dialog showed; nothing reaches the remote."""
        dialog = self._remote_dialog
        if dialog is None or self._current_remote_publish() != target:
            return
        project, _, publish_id = target
        dialog.set_busy(True)

        def run():
            result = self.client.cancel_remote_record(project, kind, subject_id, reason)
            return result, self.client.get_remote_delivery_state(project, publish_id)

        worker = AsyncWorker(run)
        worker.signals.result.connect(lambda res: self._on_remote_step_done(f"cancel_{kind}", res))
        worker.signals.error.connect(lambda msg, trace: self._on_remote_step_failed(msg, target))
        self.thread_pool.start(worker)

    def _apply_publish_cancel_action(self, detail: Dict[str, Any], project: str, task_id: str) -> None:
        """Offer cancellation only when the daemon says this principal may cancel the latest publish."""
        publish = detail.get("publish") if isinstance(detail.get("publish"), dict) else {}
        publish_id = str(publish.get("publish_id") or "")
        allowed = detail.get("can_cancel_publish") is True and bool(publish_id and project and task_id)
        self._publish_cancel_target = (project, task_id, publish_id) if allowed else None
        self.act_cancel_publish.setEnabled(allowed)

    def _cancel_publish(self) -> None:
        target = self._publish_cancel_target
        if target is None or target[:2] != (self.selected_project, self.selected_task_id):
            return
        project, task_id, publish_id = target
        confirm = QMessageBox.question(
            self,
            "Publish Teklifini İptal Et",
            f"Görev '{task_id}' için publish teklifi '{publish_id}' iptal edilsin mi?\n\n"
            "İptal geri alınamaz; hedef dal değişmez. Yayınlamak için yeni teklif ve preflight gerekir.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        worker = AsyncWorker(lambda: self.client.cancel_publish(project, task_id, publish_id))
        worker.signals.result.connect(lambda res: self._on_action_success("Publish teklifi iptal edildi."))
        worker.signals.error.connect(
            lambda msg, trace: QMessageBox.critical(
                self, "Publish İptal Hatası",
                f"İşlem reddedildi veya başarısız:\n{redact_task_text(str(msg))}",
            )
        )
        self.thread_pool.start(worker)

    def _current_lifecycle_target(self) -> Optional[Tuple[str, str]]:
        """The loaded task, only while it is still the selected task."""
        target = getattr(self, "_lifecycle_target", None)
        if target is None or target != (self.selected_project, self.selected_task_id):
            return None
        return target

    def _sync_lifecycle_actions(self) -> None:
        """Enable cancel/retry/resume only for the selected task's loaded status."""
        target = self._current_lifecycle_target()
        status = getattr(self, "_lifecycle_status", "")
        actions = {
            "cancel": self.act_cancel_task,
            "retry": self.act_retry_task,
            "resume": self.act_resume_task,
        }
        for name, action in actions.items():
            action.setEnabled(target is not None and status in self._LIFECYCLE_ALLOWED_STATUSES[name])

    def _run_lifecycle_action(self, action: str) -> None:
        # Act only on the task whose status enabled the action, and only while it is still selected.
        target = self._current_lifecycle_target()
        if target is None:
            return
        project, task_id = target
        title, question, success, error_title = self._LIFECYCLE_TEXT[action]
        confirm = QMessageBox.question(
            self,
            title,
            question.format(task=task_id),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        calls = {
            "cancel": self.client.cancel_task,
            "retry": self.client.retry_task,
            "resume": self.client.resume_task,
        }
        call = calls[action]

        worker = AsyncWorker(lambda: call(project, task_id))
        worker.signals.result.connect(lambda res: self._on_action_success(success))
        worker.signals.error.connect(
            lambda msg, trace: QMessageBox.critical(self, error_title, f"İşlem başarısız:\n{redact_task_text(str(msg))}")
        )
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
        confirm = QMessageBox.question(
            self,
            "Planı Onayla",
            f"Plan '{plan_id}' onaylansın mı?\n\nHedef: {goal_id}",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        self._submit_plan_approval(str(project), str(goal_id), str(plan_id), acknowledged=False)

    # Daemon refusal (409) for a replan that changes already-accepted nodes.
    PLAN_HIGH_IMPACT_ACK_REQUIRED = "accepted_node_change_acknowledgement_required"

    def _submit_plan_approval(self, project: str, goal_id: str, plan_id: str, *, acknowledged: bool) -> None:
        """Approve a plan; ask separately before acknowledging accepted-node changes."""
        captured: Dict[str, Any] = {}

        def do_approve():
            try:
                return self.client.approve_plan(
                    project, goal_id, plan_id, high_impact_acknowledged=acknowledged
                )
            except ApiError as error:
                captured["error"] = error
                raise

        def on_error(msg: Any, trace: Any) -> None:
            if getattr(self, "_is_closing", False):
                return
            error = captured.get("error")
            if (
                not acknowledged
                and isinstance(error, ApiError)
                and error.status_code == 409
                and str(error.detail) == self.PLAN_HIGH_IMPACT_ACK_REQUIRED
            ):
                self._confirm_high_impact_plan(project, goal_id, plan_id)
                return
            QMessageBox.critical(
                self, "Plan Onay Hatası", f"İşlem başarısız:\n{redact_task_text(str(msg))}"
            )

        worker = AsyncWorker(do_approve)
        worker.signals.result.connect(lambda res: self._on_action_success("Plan başarıyla onaylandı."))
        worker.signals.error.connect(on_error)
        self.thread_pool.start(worker)

    def _confirm_high_impact_plan(self, project: str, goal_id: str, plan_id: str) -> None:
        answer = QMessageBox.warning(
            self,
            "Kabul Edilmiş Görevler Değişiyor",
            "Bu plan revizyonu, daha önce kabul edilmiş görev düğümlerini değiştiriyor "
            "veya kaldırıyor. Karşılaştırma masaüstünde henüz yok; Web arayüzündeki plan "
            "karşılaştırma sayfasında inceleyebilirsiniz.\n\n"
            "Kabul edilmiş düğümlerdeki değişiklikleri onaylayıp planı onaylamak istiyor musunuz?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer == QMessageBox.Yes:
            self._submit_plan_approval(project, goal_id, plan_id, acknowledged=True)

    def _reject_plan(self) -> None:
        """Reject the selected task's generated plan with a mandatory reason (#88)."""
        if not self.current_task_detail:
            return
        state = self.current_task_detail.get("state", self.current_task_detail)
        goal_id = str(state.get("goal_id") or "")
        plan_id = str(state.get("plan_id") or "")
        project = str(state.get("project") or "")
        if not (goal_id and plan_id and project):
            return
        dialog = PlanRejectDialog(plan_id, goal_id, self)
        if dialog.exec() != QDialog.Accepted:
            return
        reason = dialog.get_reason()

        worker = AsyncWorker(lambda: self.client.reject_plan(project, goal_id, plan_id, reason))
        worker.signals.result.connect(lambda res: self._on_action_success("Plan reddedildi."))
        worker.signals.error.connect(
            lambda msg, trace: QMessageBox.critical(
                self, "Plan Red Hatası", f"İşlem başarısız:\n{redact_task_text(str(msg))}"
            )
        )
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

    _WORKSPACE_ACTION_ERRORS = {
        "revalidate": "Yeniden Doğrulama Başarısız",
        "snapshot": "Snapshot Alınamadı",
    }

    def _run_workspace_action(self, action: str) -> None:
        """Review Studio: revalidate or snapshot the loaded task's workspace (#112)."""
        detail = self.current_task_detail or {}
        state = detail.get("state", detail)
        project = str(state.get("project") or "")
        task_id = str(state.get("id") or "")
        workspace = detail.get("workspace")
        workspace_id = str(workspace.get("workspace_id") or "") if isinstance(workspace, dict) else ""
        if not (project and task_id and workspace_id):
            return
        # Act only on the task that is still selected; the panel shows its state.
        if (project, task_id) != (self.selected_project, self.selected_task_id):
            return
        call = (
            self.client.revalidate_workspace
            if action == "revalidate"
            else self.client.snapshot_workspace
        )
        panel = self.reviews_view.studio_panel
        panel.set_workspace_action_busy(action)
        worker = AsyncWorker(lambda: call(project, workspace_id))
        worker.signals.result.connect(
            lambda res: self._on_workspace_action_done(action, project, task_id, res)
        )
        worker.signals.error.connect(
            lambda msg, trace: self._on_workspace_action_failed(action, msg)
        )
        self.thread_pool.start(worker)

    def _on_workspace_action_done(self, action: str, project: str, task_id: str, result: Any) -> None:
        if getattr(self, "_is_closing", False):
            return
        self.reviews_view.studio_panel.set_workspace_action_busy(None)
        payload = result if isinstance(result, dict) else {}
        if action == "revalidate":
            status = str(payload.get("status") or "?").upper()
            message = f"Doğrulama yeniden çalıştı: {status}"
        else:
            commit = str(payload.get("commit") or "")[:12] or "?"
            message = f"Snapshot alındı: {commit}"
        self.status_bar.showMessage(f"{task_id} · {message}", 8000)
        if (project, task_id) == (self.selected_project, self.selected_task_id):
            self._async_load_task_detail(project, task_id)

    def _on_workspace_action_failed(self, action: str, message: Any) -> None:
        if getattr(self, "_is_closing", False):
            return
        self.reviews_view.studio_panel.set_workspace_action_busy(None)
        QMessageBox.critical(
            self,
            self._WORKSPACE_ACTION_ERRORS[action],
            f"İşlem başarısız:\n{redact_task_text(str(message))}",
        )

    def _preview_target_sync(self) -> None:
        """Worktree panel: fetch and show the target branch state before any change (#88 P2-1)."""
        project = str(self.selected_project or "")
        if not project:
            return
        self.worktree_panel.set_sync_target_busy(True)
        worker = AsyncWorker(lambda: self.client.preview_target_sync(project))
        worker.signals.result.connect(lambda res: self._on_target_sync_preview(project, res))
        worker.signals.error.connect(lambda msg, trace: self._on_target_sync_failed(msg))
        self.thread_pool.start(worker)

    def _on_target_sync_preview(self, project: str, state: Any) -> None:
        if getattr(self, "_is_closing", False):
            return
        self.worktree_panel.set_sync_target_busy(False)
        if project != self.selected_project:
            return
        dialog = TargetSyncDialog(project, state if isinstance(state, dict) else {}, self)
        if dialog.exec() != QDialog.Accepted or not dialog.can_apply:
            return
        # The operator may have switched projects while the dialog was open.
        if project != self.selected_project:
            return
        local_head, remote_head = dialog.expected_heads()
        self.worktree_panel.set_sync_target_busy(True)
        worker = AsyncWorker(lambda: self.client.sync_target(project, local_head, remote_head))
        worker.signals.result.connect(lambda res: self._on_target_synced(project, res))
        worker.signals.error.connect(lambda msg, trace: self._on_target_sync_failed(msg))
        self.thread_pool.start(worker)

    def _on_target_synced(self, project: str, state: Any) -> None:
        if getattr(self, "_is_closing", False):
            return
        self.worktree_panel.set_sync_target_busy(False)
        payload = state if isinstance(state, dict) else {}
        branch = payload.get("branch") or "?"
        if payload.get("changed"):
            message = f"{project}: {branch} fast-forward edildi → {str(payload.get('local_head') or '?')[:12]}"
        else:
            message = f"{project}: {branch} zaten güncel ({payload.get('relation') or '?'})"
        self.status_bar.showMessage(message, 8000)
        if project == self.selected_project:
            self.refresh_all()

    def _on_target_sync_failed(self, message: Any) -> None:
        if getattr(self, "_is_closing", False):
            return
        self.worktree_panel.set_sync_target_busy(False)
        QMessageBox.critical(
            self,
            "Hedef Dal Güncellenemedi",
            f"İşlem reddedildi veya başarısız:\n{redact_task_text(str(message))}",
        )

    def _open_cleanup(self) -> None:
        """Worktree panel: show cleanup candidates and plans of the selected project (#88 P2-3)."""
        project = str(self.selected_project or "")
        if not project or self._cleanup_dialog is not None:
            return
        self.worktree_panel.set_cleanup_busy(True)
        worker = AsyncWorker(lambda: self.client.get_cleanup_state(project))
        worker.signals.result.connect(lambda state: self._on_cleanup_state_for_dialog(project, state))
        worker.signals.error.connect(lambda msg, trace: self._on_cleanup_failed(msg))
        self.thread_pool.start(worker)

    def _on_cleanup_state_for_dialog(self, project: str, state: Any) -> None:
        if getattr(self, "_is_closing", False):
            return
        self.worktree_panel.set_cleanup_busy(False)
        if project != self.selected_project or self._cleanup_dialog is not None:
            return
        dialog = CleanupDialog(project, state if isinstance(state, dict) else {}, self)
        dialog.plan_requested.connect(lambda: self._run_cleanup_step(project, "plan", ""))
        dialog.execute_requested.connect(lambda plan_id: self._run_cleanup_step(project, "execute", plan_id))
        dialog.refresh_requested.connect(lambda: self._run_cleanup_step(project, "refresh", ""))
        self._cleanup_dialog = dialog
        try:
            dialog.exec()
        finally:
            self._cleanup_dialog = None
            dialog.deleteLater()
            self.refresh_all()

    def _run_cleanup_step(self, project: str, step: str, plan_id: str) -> None:
        """Run one cleanup request, then read the state again; the daemon decides."""
        dialog = self._cleanup_dialog
        if dialog is None or dialog.project != project:
            return
        calls = {
            "plan": lambda: self.client.create_cleanup_plan(project),
            "execute": lambda: self.client.execute_cleanup_plan(project, plan_id),
            "refresh": lambda: {},
        }
        call = calls[step]
        dialog.set_busy(True)

        def run():
            result = call()
            return result, self.client.get_cleanup_state(project)

        worker = AsyncWorker(run)
        worker.signals.result.connect(lambda res: self._on_cleanup_step_done(dialog, step, res))
        worker.signals.error.connect(lambda msg, trace: self._on_cleanup_failed(msg, dialog))
        self.thread_pool.start(worker)

    def _on_cleanup_step_done(self, dialog: CleanupDialog, step: str, result: Any) -> None:
        if getattr(self, "_is_closing", False) or self._cleanup_dialog is not dialog:
            return
        outcome, state = result if isinstance(result, tuple) and len(result) == 2 else ({}, {})
        outcome = outcome if isinstance(outcome, dict) else {}
        if step == "plan":
            self.status_bar.showMessage(
                f"Temizlik planı oluşturuldu: {len(outcome.get('actions') or [])} eylem", 8000
            )
        elif step == "execute":
            status = str(outcome.get("status") or "?")
            message = f"Temizlik planı: {status}"
            if outcome.get("failure_reason"):
                message += f" ({redact_task_text(str(outcome.get('failure_reason')))})"
            self.status_bar.showMessage(message, 8000)
        dialog.set_busy(False)
        dialog.set_state(state if isinstance(state, dict) else {})

    def _on_cleanup_failed(self, message: Any, dialog: Optional[CleanupDialog] = None) -> None:
        if getattr(self, "_is_closing", False):
            return
        self.worktree_panel.set_cleanup_busy(False)
        if dialog is not None and self._cleanup_dialog is dialog:
            dialog.set_busy(False)
        QMessageBox.critical(
            self,
            "Temizlik İşlemi Başarısız",
            f"İşlem reddedildi veya başarısız:\n{redact_task_text(str(message))}",
        )
        if dialog is not None and self._cleanup_dialog is dialog:
            # A refused execute may have marked the plan failed; show the daemon's state.
            project = dialog.project
            worker = AsyncWorker(lambda: self.client.get_cleanup_state(project))
            worker.signals.result.connect(
                lambda state: dialog.set_state(state) if self._cleanup_dialog is dialog else None
            )
            self.thread_pool.start(worker)

    def _refresh_pull_request_ci(self, pr_record_id: str) -> None:
        """PR panel: read one created PR's remote state and CI checks again (#88 P2-1)."""
        project = str(self.selected_project or "")
        # Act only on the PR that is still selected in the panel.
        if not (project and pr_record_id) or self.pr_panel.selected_pr_record_id() != pr_record_id:
            return
        self.pr_panel.set_ci_refresh_busy(pr_record_id)
        worker = AsyncWorker(lambda: self.client.refresh_pull_request(project, pr_record_id))
        worker.signals.result.connect(
            lambda res: self._on_pull_request_ci_refreshed(project, res)
        )
        worker.signals.error.connect(
            lambda msg, trace: self._on_pull_request_ci_failed(msg)
        )
        self.thread_pool.start(worker)

    def _on_pull_request_ci_refreshed(self, project: str, result: Any) -> None:
        if getattr(self, "_is_closing", False):
            return
        self.pr_panel.set_ci_refresh_busy(None)
        payload = result if isinstance(result, dict) else {}
        self.status_bar.showMessage(
            f"PR CI durumu: {payload.get('checks_state') or '?'} · "
            f"remote: {payload.get('remote_state') or '?'} · "
            f"{int(payload.get('checks_count') or 0)} check",
            8000,
        )
        if project == self.selected_project:
            self.refresh_all()

    def _on_pull_request_ci_failed(self, message: Any) -> None:
        if getattr(self, "_is_closing", False):
            return
        self.pr_panel.set_ci_refresh_busy(None)
        QMessageBox.critical(
            self,
            "CI Durumu Yenilenemedi",
            f"İşlem başarısız:\n{redact_task_text(str(message))}",
        )

    def _open_runtime_issues(self) -> None:
        """Dashboard: show the daemon's runtime issues (#88 P2-3)."""
        if self._issues_dialog is not None:
            return
        self.dashboard_view.btn_runtime_issues.setEnabled(False)
        worker = AsyncWorker(self.client.get_runtime_issues)
        worker.signals.result.connect(self._on_runtime_issues_for_dialog)
        worker.signals.error.connect(lambda msg, trace: self._on_runtime_issues_failed(msg))
        self.thread_pool.start(worker)

    def _on_runtime_issues_for_dialog(self, state: Any) -> None:
        if getattr(self, "_is_closing", False):
            return
        self.dashboard_view.btn_runtime_issues.setEnabled(True)
        if self._issues_dialog is not None:
            return
        dialog = IssuesDialog(state if isinstance(state, dict) else {}, self)
        dialog.resolve_requested.connect(
            lambda issue_id, reason: self._run_runtime_issue_step(dialog, issue_id, reason)
        )
        dialog.refresh_requested.connect(lambda: self._run_runtime_issue_step(dialog, "", ""))
        self._issues_dialog = dialog
        try:
            dialog.exec()
        finally:
            self._issues_dialog = None
            dialog.deleteLater()

    def _run_runtime_issue_step(self, dialog: IssuesDialog, issue_id: str, reason: str) -> None:
        """Resolve one issue (when ``issue_id`` is set) and read the list again."""
        if self._issues_dialog is not dialog:
            return
        dialog.set_busy(True)

        def run():
            if issue_id:
                self.client.resolve_runtime_issue(issue_id, reason)
            return self.client.get_runtime_issues()

        worker = AsyncWorker(run)
        worker.signals.result.connect(lambda state: self._on_runtime_issue_step_done(dialog, issue_id, state))
        worker.signals.error.connect(lambda msg, trace: self._on_runtime_issues_failed(msg, dialog))
        self.thread_pool.start(worker)

    def _on_runtime_issue_step_done(self, dialog: IssuesDialog, issue_id: str, state: Any) -> None:
        if getattr(self, "_is_closing", False) or self._issues_dialog is not dialog:
            return
        if issue_id:
            self.status_bar.showMessage("Sorun çözüldü olarak işaretlendi.", 8000)
        dialog.set_busy(False)
        dialog.set_state(state if isinstance(state, dict) else {})

    def _on_runtime_issues_failed(self, message: Any, dialog: Optional[IssuesDialog] = None) -> None:
        if getattr(self, "_is_closing", False):
            return
        self.dashboard_view.btn_runtime_issues.setEnabled(True)
        if dialog is not None and self._issues_dialog is dialog:
            dialog.set_busy(False)
        QMessageBox.critical(
            self,
            "Çalışma Zamanı Sorunları",
            f"İşlem reddedildi veya başarısız:\n{redact_task_text(str(message))}",
        )

    def _on_action_success(self, message: str) -> None:
        if getattr(self, "_is_closing", False):
            return
        QMessageBox.information(self, "İşlem Başarılı", message)
        self.refresh_all()
