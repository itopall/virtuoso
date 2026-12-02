"""Live Execution Studio view for Virtuoso Desktop V2.

Provides real-time, read-only observation of agent executions:
- Left Column: Task & Agent Sessions Browser with live filtering
- Center Column: Live terminal-like console with STDOUT/STDERR/Events/Validation switching,
                 search, tail limit, auto-scroll, and performance protection
- Right Column: Run Details & Telemetry (Active agent, Model, Attempt, PID, Heartbeat,
                 Uptime/Runtime, Last error, Quota & Fallback indicators, and Review Studio transition)
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.core.task_redaction import redact_task_text


# Agent to model lookup fallback table
AGENT_MODEL_MAP = {
    "claude-code": "claude-3-5-sonnet",
    "claude": "claude-3-5-sonnet",
    "codex": "gpt-6.1-sol",
    "openai-codex": "gpt-6.1-sol",
    "antigravity": "gemini-3.8-flash",
    "agy": "gemini-3.8-flash",
}


def resolve_canonical_run(
    detail: Dict[str, Any],
    logs: Dict[str, Any],
    target_attempt: Optional[int] = None,
) -> Dict[str, Any]:
    """Resolve telemetry fields strictly from the same canonical run record.

    Ensures zero cross-attempt contamination between agent, model, PID, exit code,
    and heartbeat metrics.
    """
    state = detail.get("state", detail)
    runs = detail.get("runs", [])
    attempts = logs.get("attempts", [])
    active_pid = detail.get("active_pid")
    last_hb = detail.get("last_heartbeat")

    # 1. Determine target attempt number
    chosen_att_num: Optional[int] = None
    if target_attempt is not None:
        chosen_att_num = target_attempt
    else:
        # Check if an active run exists
        for r in runs:
            r_status = str(r.get("status") or "").lower()
            if r_status in ("running", "starting") or (active_pid and r.get("pid") == active_pid):
                chosen_att_num = r.get("attempt")
                break
        if chosen_att_num is None:
            # Check state attempt or latest attempt
            chosen_att_num = state.get("attempt")
            if chosen_att_num is None and attempts:
                chosen_att_num = attempts[-1].get("attempt")
            if chosen_att_num is None and runs:
                chosen_att_num = runs[-1].get("attempt")
            if chosen_att_num is None:
                chosen_att_num = 1

    # 2. Locate corresponding attempt and run dicts
    target_att: Dict[str, Any] = {}
    for att in attempts:
        if att.get("attempt") == chosen_att_num:
            target_att = att
            break
    if not target_att and attempts and chosen_att_num == len(attempts):
        target_att = attempts[-1]

    target_run: Dict[str, Any] = {}
    for r in runs:
        if r.get("attempt") == chosen_att_num:
            target_run = r
            break
    if not target_run and runs and chosen_att_num == len(runs):
        target_run = runs[-1]

    # 3. Resolve agent
    agent = (
        target_att.get("agent")
        or target_run.get("agent")
        or (state.get("agent") if state.get("attempt") == chosen_att_num else None)
        or state.get("requested_agent")
        or "-"
    )

    # 4. Resolve model strictly from target_att and its own agent
    model = target_att.get("model") or target_run.get("model") or ""
    if not model:
        # Inspect ONLY this specific attempt's stderr
        target_stderr = target_att.get("stderr") or ""
        if "model:" in target_stderr:
            m = re.search(r"model:\s*([A-Za-z0-9_\-\.]+)", target_stderr)
            if m:
                model = m.group(1)

    if not model or model == "-":
        model = AGENT_MODEL_MAP.get(agent, "-")

    # 5. Resolve provider
    provider_map = {
        "claude-code": "Anthropic (CLI Adapter)",
        "claude": "Anthropic (CLI Adapter)",
        "codex": "OpenAI (Codex CLI Adapter)",
        "openai-codex": "OpenAI (Codex CLI Adapter)",
        "antigravity": "Google DeepMind (AGY CLI)",
        "agy": "Google DeepMind (AGY CLI)",
    }
    provider = provider_map.get(agent, "Yerel Runner")

    # 6. Resolve PID & active status
    is_active = False
    pid_display = "-"
    pid_color = "#64748b"
    r_pid = target_run.get("pid")

    state_status = str(state.get("status") or "").lower()
    run_status = str(target_run.get("status") or target_att.get("status") or "").lower()
    if not run_status and chosen_att_num == state.get("attempt"):
        run_status = state_status

    if active_pid and (chosen_att_num == state.get("attempt") or r_pid == active_pid):
        is_active = True
        pid_display = f"PID: {active_pid} (Aktif)"
        pid_color = "#38bdf8"
    elif r_pid:
        pid_display = f"PID: {r_pid} (Sonlandı)"
        pid_color = "#94a3b8"
    else:
        pid_display = "Aktif Değil (-)"
        pid_color = "#64748b"

    # 7. Heartbeat
    heartbeat = "-"
    if is_active and last_hb:
        heartbeat = str(last_hb).replace("T", " ")[:19]
    elif target_run.get("heartbeat_at"):
        heartbeat = str(target_run.get("heartbeat_at")).replace("T", " ")[:19]

    # 8. Uptime
    started_at = target_run.get("started_at") or target_att.get("started_at")
    finished_at = target_run.get("finished_at") or target_att.get("finished_at")
    if not started_at and chosen_att_num == state.get("attempt"):
        started_at = state.get("started_at")
        finished_at = state.get("completed_at")

    uptime_str, _ = calculate_uptime(started_at, finished_at)

    # 9. Exit code and error
    exit_code = "-"
    if target_att.get("exit_code") is not None:
        exit_code = str(target_att.get("exit_code"))
    elif target_run.get("exit_code") is not None:
        exit_code = str(target_run.get("exit_code"))

    error_type = target_att.get("error_type") or target_run.get("error_type") or "-"
    error_msg = target_att.get("error_message") or target_run.get("error_message") or ""
    if not error_msg and chosen_att_num == state.get("attempt"):
        error_msg = task_error_text(state)
    error_msg = redact_task_text(error_msg) or ""

    return {
        "attempt": chosen_att_num,
        "agent": agent,
        "model": model,
        "provider": provider,
        "pid_display": pid_display,
        "pid_color": pid_color,
        "is_active": is_active,
        "heartbeat": heartbeat,
        "uptime": uptime_str,
        "status": run_status or state_status,
        "exit_code": exit_code,
        "error_type": error_type,
        "error_message": error_msg,
    }


ERROR_DISPLAY_MAX_CHARS = 500
TASK_ERROR_KEYS = ("last_error_message", "last_error", "error")


def task_error_text(state: Dict[str, Any]) -> str:
    """First non-empty task error field, raw; callers redact before display (#76)."""
    for key in TASK_ERROR_KEYS:
        value = state.get(key)
        if value:
            return str(value)
    return ""


@dataclass
class ExecutionEvent:
    """A synthesized or canonical execution event."""
    timestamp: str
    event_type: str  # task_created, routing, workspace, run_started, run_finished, quota_error, fallback, validation, review
    title: str
    detail: str
    actor: str = "-"
    attempt: int = 1
    badge: str = "INFO"
    badge_color: str = "#38bdf8"
    is_alert: bool = False
    is_fallback: bool = False


def format_duration(seconds: Optional[float]) -> str:
    """Format duration in seconds into a friendly human readable string."""
    if seconds is None or seconds < 0:
        return "-"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes = int(seconds // 60)
    rem_sec = int(seconds % 60)
    if minutes < 60:
        return f"{minutes}m {rem_sec}s"
    hours = int(minutes // 60)
    rem_min = int(minutes % 60)
    return f"{hours}h {rem_min}m"


def parse_iso_timestamp(ts: Optional[str]) -> Optional[datetime]:
    """Parse ISO datetime safely."""
    if not ts or not isinstance(ts, str):
        return None
    try:
        cleaned = ts.replace("Z", "+00:00")
        return datetime.fromisoformat(cleaned)
    except Exception:
        return None


def calculate_uptime(started_at: Optional[str], finished_at: Optional[str] = None) -> Tuple[str, bool]:
    """Calculate elapsed duration between start and finish (or now if active).

    Returns (formatted_str, is_active).
    """
    dt_start = parse_iso_timestamp(started_at)
    if not dt_start:
        return "-", False

    if finished_at:
        dt_finish = parse_iso_timestamp(finished_at)
        if dt_finish:
            sec = max(0.0, (dt_finish - dt_start).total_seconds())
            return format_duration(sec), False

    # Still running or active
    now = datetime.now(timezone.utc)
    sec = max(0.0, (now - dt_start).total_seconds())
    return format_duration(sec), True


# ============================================================================
# 1. SOL KOLON: GÖREV VE AJAN OTURUMLARI LİSTESİ (Sessions List)
# ============================================================================

class ExecutionSessionsList(QWidget):
    """Left column panel for browsing and filtering task/agent execution sessions."""

    session_selected = Signal(str, str)  # project, task_id

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.raw_tasks: List[Dict[str, Any]] = []
        self.raw_sessions: List[Dict[str, Any]] = []
        self.selected_task_id: Optional[str] = None
        self.selected_project: Optional[str] = None

        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        # Header Title
        title_box = QHBoxLayout()
        lbl_title = QLabel("<b>YÜRÜTME OTURUMLARI</b>", self)
        lbl_title.setStyleSheet("font-size: 11px; font-weight: bold; color: #94a3b8; letter-spacing: 0.5px;")
        title_box.addWidget(lbl_title)
        title_box.addStretch()

        self.lbl_count = QLabel("0 oturum", self)
        self.lbl_count.setStyleSheet("color: #64748b; font-size: 11px;")
        title_box.addWidget(self.lbl_count)
        layout.addLayout(title_box)

        # Search Input
        self.search_input = QLineEdit(self)
        self.search_input.setPlaceholderText("Görev / Oturum ara...")
        self.search_input.setStyleSheet("""
            QLineEdit {
                background-color: #0f172a;
                border: 1px solid #334155;
                border-radius: 4px;
                padding: 4px 8px;
                color: #f8fafc;
                font-size: 11px;
            }
            QLineEdit:focus {
                border-color: #38bdf8;
            }
        """)
        self.search_input.textChanged.connect(self._apply_filters)
        layout.addWidget(self.search_input)

        # Filters Row
        filters_grid = QGridLayout()
        filters_grid.setContentsMargins(0, 0, 0, 0)
        filters_grid.setSpacing(4)

        filters_grid.addWidget(QLabel("Proje:", self), 0, 0)
        self.combo_project = QComboBox(self)
        self.combo_project.addItem("Tüm Projeler", None)
        self.combo_project.currentIndexChanged.connect(self._apply_filters)
        filters_grid.addWidget(self.combo_project, 0, 1)

        filters_grid.addWidget(QLabel("Ajan:", self), 1, 0)
        self.combo_agent = QComboBox(self)
        self.combo_agent.addItems(["Tüm Ajanlar", "codex", "claude-code", "antigravity"])
        self.combo_agent.currentIndexChanged.connect(self._apply_filters)
        filters_grid.addWidget(self.combo_agent, 1, 1)

        filters_grid.addWidget(QLabel("Durum:", self), 2, 0)
        self.combo_status = QComboBox(self)
        self.combo_status.addItems(["Tümü", "Yalnızca Aktif", "Tamamlandı / İnceleme", "Hata / Kota"])
        self.combo_status.currentIndexChanged.connect(self._apply_filters)
        filters_grid.addWidget(self.combo_status, 2, 1)

        layout.addLayout(filters_grid)

        # Sessions List Widget
        self.list_widget = QListWidget(self)
        self.list_widget.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list_widget.setStyleSheet("""
            QListWidget {
                background-color: #0b1120;
                border: 1px solid #1e293b;
                border-radius: 6px;
                padding: 2px;
            }
            QListWidget::item {
                border-bottom: 1px solid #1e293b;
                padding: 6px 4px;
                border-radius: 4px;
                color: #cbd5e1;
            }
            QListWidget::item:hover {
                background-color: #1e293b;
            }
            QListWidget::item:selected {
                background-color: #1e3a5f;
                color: #38bdf8;
                border-left: 3px solid #38bdf8;
            }
        """)
        self.list_widget.itemSelectionChanged.connect(self._on_item_selected)
        layout.addWidget(self.list_widget, 1)

    def ensure_task(self, detail: Dict[str, Any], project: str, task_id: str) -> None:
        """Ensure the specified task exists in raw_tasks and projects list."""
        if not task_id:
            return
        state = detail.get("state", detail)
        # Check if already present in raw_tasks
        found = False
        for t in self.raw_tasks:
            st = t.get("state", t)
            if str(st.get("id") or "") == str(task_id):
                found = True
                break
        proj_str = str(project or state.get("project") or "").strip()
        if not found:
            entry = {
                "id": str(task_id),
                "project": proj_str,
                "state": state,
            }
            self.raw_tasks.append(entry)

        # Ensure project exists in combo_project if known
        if proj_str:
            idx = self.combo_project.findData(proj_str)
            if idx < 0:
                self.combo_project.addItem(proj_str, proj_str)

        self._apply_filters()

    def update_sessions(
        self,
        tasks: List[Dict[str, Any]],
        sessions: Optional[List[Dict[str, Any]]] = None,
        projects: Optional[List[str]] = None,
    ) -> None:
        """Update tasks and sessions data while preserving operator selection."""
        self.raw_tasks = list(tasks or [])
        self.raw_sessions = list(sessions or [])

        # Populate projects combo
        if projects:
            current = self.combo_project.currentData()
            self.combo_project.blockSignals(True)
            self.combo_project.clear()
            self.combo_project.addItem("Tüm Projeler", None)
            for p in projects:
                p_str = str(p)
                self.combo_project.addItem(p_str, p_str)
            if current:
                idx = self.combo_project.findData(current)
                if idx >= 0:
                    self.combo_project.setCurrentIndex(idx)
            self.combo_project.blockSignals(False)

        self._apply_filters()

    def _apply_filters(self) -> None:
        query = self.search_input.text().strip().lower()
        sel_project = self.combo_project.currentData()
        sel_agent = self.combo_agent.currentText()
        sel_status = self.combo_status.currentIndex()

        self.list_widget.blockSignals(True)
        self.list_widget.clear()

        # Combine sessions and tasks into unique entries
        combined_items: Dict[str, Dict[str, Any]] = {}

        # 1. From raw_tasks
        for t in self.raw_tasks:
            st = t.get("state", t)
            tid = str(st.get("id") or "")
            if tid:
                combined_items[tid] = {
                    "id": tid,
                    "project": str(st.get("project") or t.get("project") or ""),
                    "agent": str(st.get("agent") or st.get("selected_agent") or st.get("requested_agent") or "-"),
                    "status": str(st.get("status") or "queued").lower(),
                    "attempt": st.get("attempt", 1),
                    "error": redact_task_text(task_error_text(st)) or "",
                }

        # 2. From raw_sessions (merge or add)
        for s in self.raw_sessions:
            tid = str(s.get("task_id") or "")
            if tid:
                if tid not in combined_items:
                    combined_items[tid] = {
                        "id": tid,
                        "project": str(s.get("project") or ""),
                        "agent": str(s.get("agent") or "-"),
                        "status": str(s.get("status") or ("running" if s.get("is_active") else "queued")).lower(),
                        "attempt": s.get("attempt", 1),
                        "error": str(s.get("error") or ""),
                    }
                else:
                    # Update active / agent info if session has fresher state
                    if s.get("is_active"):
                        combined_items[tid]["status"] = "running"
                    if s.get("agent"):
                        combined_items[tid]["agent"] = str(s.get("agent"))

        item_to_reselect = None
        count = 0

        for item_data in combined_items.values():
            tid = item_data["id"]
            proj = item_data["project"]
            agent = item_data["agent"]
            status = item_data["status"]
            attempt = item_data["attempt"]
            error = item_data["error"]
            is_active = status in ("running", "starting")

            # Project filter
            if sel_project and proj != sel_project:
                continue

            # Agent filter
            if sel_agent != "Tüm Ajanlar":
                if sel_agent not in agent.lower():
                    continue

            # Status filter
            if sel_status == 1 and not is_active:
                continue
            if sel_status == 2 and status not in ("succeeded", "completed", "review_pending", "accepted"):
                continue
            if sel_status == 3 and not (status in ("failed", "blocked") or "quota" in error.lower() or "limit" in error.lower()):
                continue

            # Query filter
            if query and query not in tid.lower() and query not in agent.lower() and query not in proj.lower():
                continue

            # Determine badge & icon
            badge_text = status.upper()
            badge_color = "#64748b"
            if is_active:
                badge_text = "ÇALIŞIYOR"
                badge_color = "#38bdf8"
                icon_str = "▶"
            elif "quota" in error.lower() or "session limit" in error.lower():
                badge_text = "KOTA"
                badge_color = "#ef4444"
                icon_str = "⚠"
            elif status in ("succeeded", "completed", "accepted"):
                badge_text = "BAŞARILI"
                badge_color = "#10b981"
                icon_str = "✓"
            elif status == "review_pending":
                badge_text = "İNCELEME"
                badge_color = "#f59e0b"
                icon_str = "★"
            elif status == "failed":
                badge_text = "HATA"
                badge_color = "#f87171"
                icon_str = "✕"
            else:
                icon_str = "•"

            item = QListWidgetItem(self.list_widget)
            item.setData(Qt.UserRole, {"project": proj, "task_id": tid})

            # Create rich custom widget
            w = QWidget()
            w_layout = QVBoxLayout(w)
            w_layout.setContentsMargins(6, 4, 6, 4)
            w_layout.setSpacing(2)

            top_row = QHBoxLayout()
            top_row.setSpacing(4)
            lbl_id = QLabel(f"<b>{icon_str} {tid}</b>", w)
            lbl_id.setStyleSheet("color: #f1f5f9; font-size: 11px;")
            top_row.addWidget(lbl_id)
            top_row.addStretch()

            lbl_badge = QLabel(badge_text, w)
            lbl_badge.setStyleSheet(f"background-color: #1e293b; color: {badge_color}; font-size: 9px; font-weight: bold; padding: 1px 4px; border-radius: 3px;")
            top_row.addWidget(lbl_badge)
            w_layout.addLayout(top_row)

            bot_row = QHBoxLayout()
            bot_row.setSpacing(4)
            lbl_sub = QLabel(f"🤖 {agent} | Att: {attempt} | 📁 {proj}", w)
            lbl_sub.setStyleSheet("color: #94a3b8; font-size: 10px;")
            bot_row.addWidget(lbl_sub)
            bot_row.addStretch()
            w_layout.addLayout(bot_row)

            item.setSizeHint(w.sizeHint())
            self.list_widget.setItemWidget(item, w)

            count += 1
            if self.selected_task_id and tid == self.selected_task_id:
                item_to_reselect = item

        self.lbl_count.setText(f"{count} oturum")
        # Restoring the previous selection is not an operator choice: keep it
        # silent. Announcing it made the main window load the task and fetch
        # sessions again, whose result rebuilt this list: an endless loop (#92).
        if item_to_reselect:
            self.list_widget.setCurrentItem(item_to_reselect)
        self.list_widget.blockSignals(False)

        if not item_to_reselect and self.list_widget.count() > 0 and not self.selected_task_id:
            self.list_widget.setCurrentRow(0)

    def _on_item_selected(self) -> None:
        items = self.list_widget.selectedItems()
        if not items:
            return
        data = items[0].data(Qt.UserRole)
        if data and "task_id" in data:
            self.selected_task_id = data["task_id"]
            self.selected_project = data["project"]
            self.session_selected.emit(data["project"], data["task_id"])

    def select_task(self, task_id: str) -> None:
        """Mirror a selection made elsewhere; silent, like a refresh (#92)."""
        self.selected_task_id = task_id
        for i in range(self.list_widget.count()):
            item = self.list_widget.item(i)
            data = item.data(Qt.UserRole)
            if data and data.get("task_id") == task_id:
                self.list_widget.blockSignals(True)
                self.list_widget.setCurrentItem(item)
                self.list_widget.blockSignals(False)
                break


# ============================================================================
# 2. MERKEZ KOLON: CANLI TERMİNAL & OBSERVABILITY STUDIO
# ============================================================================

class ExecutionTerminalStudio(QWidget):
    """Center column panel: live terminal output, stream switching, events timeline, validation results."""

    refresh_requested = Signal()
    tail_changed = Signal(int)

    MAX_BUFFER_LINES = 5000

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.redactor = ConservativeContextRedactor()

        self.current_project: str = ""
        self.current_task_id: str = ""
        self.current_task_detail: Dict[str, Any] = {}
        self.current_task_logs: Dict[str, Any] = {}

        self.raw_stdout: str = ""
        self.raw_stderr: str = ""
        self.raw_combined: str = ""
        self.active_stream_tab: int = 0  # 0: Combined, 1: STDOUT, 2: STDERR, 3: Events, 4: Validation

        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        # 1. Header Toolbar
        top_header = QHBoxLayout()
        top_header.setSpacing(8)

        self.lbl_active_header = QLabel("<b>▶ CANLI ÇIKTI: Seçili Oturum Yok</b>", self)
        self.lbl_active_header.setStyleSheet("color: #38bdf8; font-size: 12px; font-weight: bold;")
        top_header.addWidget(self.lbl_active_header)

        top_header.addStretch()

        # Tail Selector
        top_header.addWidget(QLabel("Tail:", self))
        self.combo_tail = QComboBox(self)
        self.combo_tail.addItems(["100 satır", "500 satır", "1000 satır", "2000 satır", "5000 satır"])
        self.combo_tail.setCurrentIndex(2)
        self.combo_tail.currentIndexChanged.connect(self._on_tail_changed)
        top_header.addWidget(self.combo_tail)

        # Auto-Scroll Checkbox
        self.chk_auto_scroll = QCheckBox("Otomatik Kaydır", self)
        self.chk_auto_scroll.setChecked(True)
        top_header.addWidget(self.chk_auto_scroll)

        # Copy Button
        self.btn_copy = QPushButton("⎘ Kopyala", self)
        self.btn_copy.setToolTip("Terminal içeriğini panoya kopyalar")
        self.btn_copy.setMaximumHeight(26)
        self.btn_copy.clicked.connect(self._copy_to_clipboard)
        top_header.addWidget(self.btn_copy)

        # Refresh Button
        self.btn_refresh = QPushButton("⟳ Yenile", self)
        self.btn_refresh.setMaximumHeight(26)
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)
        top_header.addWidget(self.btn_refresh)

        layout.addLayout(top_header)

        # 2. Navigation Mode Tabs Bar (Combined, STDOUT, STDERR, Events, Validation)
        mode_bar = QHBoxLayout()
        mode_bar.setSpacing(4)

        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)

        self.btn_tab_combined = QPushButton("📜 Tüm Akış (Combined)", self)
        self.btn_tab_combined.setCheckable(True)
        self.btn_tab_combined.setChecked(True)
        self.btn_tab_combined.clicked.connect(lambda: self._set_stream_mode(0))
        self.mode_group.addButton(self.btn_tab_combined)
        mode_bar.addWidget(self.btn_tab_combined)

        self.btn_tab_stdout = QPushButton("📤 STDOUT", self)
        self.btn_tab_stdout.setCheckable(True)
        self.btn_tab_stdout.clicked.connect(lambda: self._set_stream_mode(1))
        self.mode_group.addButton(self.btn_tab_stdout)
        mode_bar.addWidget(self.btn_tab_stdout)

        self.btn_tab_stderr = QPushButton("📥 STDERR", self)
        self.btn_tab_stderr.setCheckable(True)
        self.btn_tab_stderr.clicked.connect(lambda: self._set_stream_mode(2))
        self.mode_group.addButton(self.btn_tab_stderr)
        mode_bar.addWidget(self.btn_tab_stderr)

        self.btn_tab_events = QPushButton("⏱ Yürütme Olayları", self)
        self.btn_tab_events.setCheckable(True)
        self.btn_tab_events.clicked.connect(lambda: self._set_stream_mode(3))
        self.mode_group.addButton(self.btn_tab_events)
        mode_bar.addWidget(self.btn_tab_events)

        self.btn_tab_validation = QPushButton("🛡 Validation Sonuçları", self)
        self.btn_tab_validation.setCheckable(True)
        self.btn_tab_validation.clicked.connect(lambda: self._set_stream_mode(4))
        self.mode_group.addButton(self.btn_tab_validation)
        mode_bar.addWidget(self.btn_tab_validation)

        mode_bar.addStretch()

        # Log Search Filter Input
        self.search_filter_input = QLineEdit(self)
        self.search_filter_input.setPlaceholderText("Loglarda / Çıktıda ara...")
        self.search_filter_input.setMaximumWidth(200)
        self.search_filter_input.setStyleSheet("""
            QLineEdit {
                background-color: #0f172a;
                border: 1px solid #334155;
                border-radius: 4px;
                padding: 3px 6px;
                color: #f8fafc;
                font-size: 11px;
            }
        """)
        self.search_filter_input.textChanged.connect(self._filter_terminal_output)
        mode_bar.addWidget(self.search_filter_input)

        self.lbl_match_count = QLabel("", self)
        self.lbl_match_count.setStyleSheet("color: #38bdf8; font-size: 10px; font-weight: bold;")
        mode_bar.addWidget(self.lbl_match_count)

        layout.addLayout(mode_bar)

        # Style tab buttons
        tab_style = """
            QPushButton {
                background-color: #1e293b;
                color: #94a3b8;
                border: 1px solid #334155;
                border-radius: 4px;
                padding: 4px 10px;
                font-size: 11px;
                font-weight: 500;
            }
            QPushButton:hover {
                background-color: #334155;
                color: #f8fafc;
            }
            QPushButton:checked {
                background-color: #0c4a6e;
                color: #38bdf8;
                border-color: #0284c7;
                font-weight: 600;
            }
        """
        for btn in (self.btn_tab_combined, self.btn_tab_stdout, self.btn_tab_stderr, self.btn_tab_events, self.btn_tab_validation):
            btn.setStyleSheet(tab_style)

        # 3. Stacked Output Views (Terminal, Events Timeline, Validation)
        self.output_stack = QStackedWidget(self)

        # Page 0: High-Contrast Monospace Dark Terminal (Combined / STDOUT / STDERR)
        self.terminal_container = QWidget(self)
        term_layout = QVBoxLayout(self.terminal_container)
        term_layout.setContentsMargins(0, 0, 0, 0)
        term_layout.setSpacing(2)

        self.lbl_perf_guard = QLabel("", self.terminal_container)
        self.lbl_perf_guard.setStyleSheet("background-color: #1e1b4b; color: #a5b4fc; padding: 2px 8px; font-size: 10px; border-radius: 2px;")
        self.lbl_perf_guard.setVisible(False)
        term_layout.addWidget(self.lbl_perf_guard)

        self.terminal_text = QPlainTextEdit(self.terminal_container)
        self.terminal_text.setReadOnly(True)
        self.terminal_text.setFont(QFont("Monospace", 9))
        self.terminal_text.document().setMaximumBlockCount(self.MAX_BUFFER_LINES)
        self.terminal_text.setStyleSheet("""
            QPlainTextEdit {
                background-color: #080d1a;
                color: #e2e8f0;
                border: 1px solid #1e293b;
                border-radius: 6px;
                font-family: 'JetBrains Mono', 'Consolas', 'Courier New', monospace;
                font-size: 12px;
                padding: 6px;
                line-height: 1.4;
            }
        """)
        self.terminal_text.setPlaceholderText("Seçili görevin terminal çıktısı burada canlı olarak gösterilecektir...")
        term_layout.addWidget(self.terminal_text)
        self.output_stack.addWidget(self.terminal_container)

        # Page 1: Execution Events Timeline
        self.events_widget = QWidget(self)
        events_layout = QVBoxLayout(self.events_widget)
        events_layout.setContentsMargins(0, 0, 0, 0)
        events_layout.setSpacing(4)

        self.events_table = QTableWidget(self.events_widget)
        self.events_table.setColumnCount(5)
        self.events_table.setHorizontalHeaderLabels(["Zaman", "Tür", "Olay & Detay", "Aktör", "Deneme"])
        evt_hdr = self.events_table.horizontalHeader()
        evt_hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        evt_hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        evt_hdr.setSectionResizeMode(2, QHeaderView.Stretch)
        evt_hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        evt_hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.events_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.events_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.events_table.setAlternatingRowColors(True)
        events_layout.addWidget(self.events_table)
        self.output_stack.addWidget(self.events_widget)

        # Page 2: Validation Results
        self.validation_widget = QWidget(self)
        val_layout = QVBoxLayout(self.validation_widget)
        val_layout.setContentsMargins(0, 0, 0, 0)
        val_layout.setSpacing(4)

        self.validation_table = QTableWidget(self.validation_widget)
        self.validation_table.setColumnCount(4)
        self.validation_table.setHorizontalHeaderLabels(["Durum", "Validation ID", "Özet / Sonuç", "Parmak İzi"])
        val_hdr = self.validation_table.horizontalHeader()
        val_hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        val_hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        val_hdr.setSectionResizeMode(2, QHeaderView.Stretch)
        val_hdr.setSectionResizeMode(3, QHeaderView.Interactive)
        self.validation_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.validation_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.validation_table.setAlternatingRowColors(True)
        val_layout.addWidget(self.validation_table)
        self.output_stack.addWidget(self.validation_widget)

        layout.addWidget(self.output_stack, 1)

    def _set_stream_mode(self, mode: int) -> None:
        self.active_stream_tab = mode
        if mode in (0, 1, 2):
            self.output_stack.setCurrentIndex(0)
            self._filter_terminal_output()
        elif mode == 3:
            self.output_stack.setCurrentIndex(1)
        elif mode == 4:
            self.output_stack.setCurrentIndex(2)

    def _on_tail_changed(self) -> None:
        txt = self.combo_tail.currentText()
        try:
            val = int(txt.split()[0])
            self.tail_changed.emit(val)
        except Exception:
            pass

    def _copy_to_clipboard(self) -> None:
        from PySide6.QtGui import QGuiApplication
        clip = QGuiApplication.clipboard()
        if self.output_stack.currentIndex() == 0:
            clip.setText(self.terminal_text.toPlainText())
        elif self.output_stack.currentIndex() == 1:
            # Copy events as text
            rows = []
            for r in range(self.events_table.rowCount()):
                row_txt = " | ".join(self.events_table.item(r, c).text() if self.events_table.item(r, c) else "" for c in range(self.events_table.columnCount()))
                rows.append(row_txt)
            clip.setText("\n".join(rows))

    def load_task_data(
        self,
        detail: Dict[str, Any],
        logs: Dict[str, Any],
        project: str,
        task_id: str,
    ) -> None:
        """Load and display task output, synthesize events, and populate views."""
        self.current_project = project
        self.current_task_id = task_id
        self.current_task_detail = detail
        self.current_task_logs = logs

        state = detail.get("state", detail)
        agent = state.get("agent") or state.get("selected_agent") or "-"
        attempt = state.get("attempt", 1)
        status = str(state.get("status") or "").upper()

        self.lbl_active_header.setText(f"<b>▶ CANLI ÇIKTI: {task_id}</b> [{status}] (Ajan: {agent} | Attempt {attempt})")

        # Extract streams with secret redaction
        attempts = logs.get("attempts", [])
        combined_text = logs.get("content", "")

        stdout_lines = []
        stderr_lines = []

        if attempts:
            for att in attempts:
                att_num = att.get("attempt", 1)
                ag = att.get("agent", "unknown")
                st = att.get("stdout") or ""
                se = att.get("stderr") or ""
                if st:
                    stdout_lines.append(f"=== [STDOUT] Attempt {att_num} | Agent: {ag} ===")
                    stdout_lines.append(self.redactor.redact_text(st, max_chars=1_000_000))
                if se:
                    stderr_lines.append(f"=== [STDERR] Attempt {att_num} | Agent: {ag} ===")
                    stderr_lines.append(self.redactor.redact_text(se, max_chars=1_000_000))

        self.raw_stdout = "\n".join(stdout_lines)
        self.raw_stderr = "\n".join(stderr_lines)
        self.raw_combined = self.redactor.redact_text(combined_text, max_chars=1_000_000)

        # Update Terminal
        self._filter_terminal_output()

        # Update Events Timeline
        self._populate_events_timeline()

        # Update Validation Table
        self._populate_validation_table()

    def _filter_terminal_output(self) -> None:
        """Apply stream filter (combined/stdout/stderr) and search query with performance protection."""
        if self.active_stream_tab == 1:
            base_content = self.raw_stdout
        elif self.active_stream_tab == 2:
            base_content = self.raw_stderr
        else:
            base_content = self.raw_combined

        query = self.search_filter_input.text().strip().lower()

        lines = base_content.splitlines()
        total_lines = len(lines)

        if query:
            filtered_lines = [l for l in lines if query in l.lower()]
            match_count = len(filtered_lines)
            self.lbl_match_count.setText(f"{match_count}/{total_lines} satır")
            display_lines = filtered_lines
        else:
            self.lbl_match_count.setText("")
            display_lines = lines

        # Performance protection: Cap maximum lines displayed to prevent UI stutter
        limit = self.MAX_BUFFER_LINES
        if len(display_lines) > limit:
            display_lines = display_lines[-limit:]
            self.lbl_perf_guard.setText(f"⚡ Performans Koruması: Çıktı son {limit} satırla sınırlandırıldı (Toplam: {len(lines)} satır)")
            self.lbl_perf_guard.setVisible(True)
        else:
            self.lbl_perf_guard.setVisible(False)

        final_text = "\n".join(display_lines)
        self.terminal_text.setPlainText(final_text)

        if self.chk_auto_scroll.isChecked():
            self.terminal_text.moveCursor(QTextCursor.End)

    def _populate_events_timeline(self) -> None:
        """Synthesize and populate chronological events timeline with prominent Quota & Fallback callouts."""
        events = self._synthesize_events()

        self.events_table.setRowCount(0)
        self.events_table.setRowCount(len(events))

        for row, ev in enumerate(events):
            # Column 0: Timestamp
            ts_str = ev.timestamp or "-"
            if "T" in ts_str:
                ts_str = ts_str.replace("T", " ")[:19]
            it_ts = QTableWidgetItem(ts_str)
            it_ts.setForeground(QColor("#94a3b8"))
            self.events_table.setItem(row, 0, it_ts)

            # Column 1: Type / Badge
            it_type = QTableWidgetItem(f"[{ev.badge}]")
            it_type.setForeground(QColor(ev.badge_color))
            it_type.setFont(QFont("Monospace", 9, QFont.Bold))
            if ev.is_alert:
                it_type.setBackground(QColor("#450a0a"))
            elif ev.is_fallback:
                it_type.setBackground(QColor("#3b0764"))
            self.events_table.setItem(row, 1, it_type)

            # Column 2: Title & Detail
            desc = f"{ev.title}: {ev.detail}" if ev.detail else ev.title
            it_desc = QTableWidgetItem(desc)
            if ev.is_alert:
                it_desc.setForeground(QColor("#fca5a5"))
                it_desc.setBackground(QColor("#2d0606"))
            elif ev.is_fallback:
                it_desc.setForeground(QColor("#e9d5ff"))
                it_desc.setBackground(QColor("#24033b"))
            else:
                it_desc.setForeground(QColor("#e2e8f0"))
            self.events_table.setItem(row, 2, it_desc)

            # Column 3: Actor
            it_actor = QTableWidgetItem(ev.actor)
            it_actor.setForeground(QColor("#38bdf8"))
            self.events_table.setItem(row, 3, it_actor)

            # Column 4: Attempt
            it_att = QTableWidgetItem(str(ev.attempt))
            it_att.setTextAlignment(Qt.AlignCenter)
            self.events_table.setItem(row, 4, it_att)

    def _synthesize_events(self) -> List[ExecutionEvent]:
        """Synthesize unified timeline events from task runs, routings, validations, and logs."""
        events: List[ExecutionEvent] = []
        detail = self.current_task_detail
        logs = self.current_task_logs
        state = detail.get("state", detail)

        # 1. Task Created
        created_at = state.get("created_at")
        if created_at:
            events.append(ExecutionEvent(
                timestamp=created_at,
                event_type="task_created",
                title="Görev Oluşturuldu",
                detail=f"Görev havuzuna alındı (Kategori: {state.get('task_category', 'primary')})",
                actor="operator",
                attempt=1,
                badge="CREATED",
                badge_color="#94a3b8",
            ))

        # 2. Routing Decisions
        routings = detail.get("routings", [])
        if not routings and detail.get("routing"):
            routings = [detail.get("routing")]

        for r in routings:
            r_att = r.get("attempt", 1)
            sel_agent = r.get("selected_agent") or "-"
            reason = r.get("reason") or "En uygun ajan atandı"
            ts = r.get("created_at") or created_at or ""
            events.append(ExecutionEvent(
                timestamp=ts,
                event_type="routing",
                title="Ajan Yönlendirmesi (Routing)",
                detail=f"Seçilen Ajan: {sel_agent} — Gerekçe: {reason}",
                actor="router",
                attempt=r_att,
                badge="ROUTED",
                badge_color="#38bdf8",
            ))

        # 3. Workspaces
        for ws in detail.get("workspaces", []):
            ws_id = ws.get("workspace_id", "-")
            ws_att = ws.get("attempt", 1)
            ws_ts = ws.get("created_at") or ""
            events.append(ExecutionEvent(
                timestamp=ws_ts,
                event_type="workspace",
                title="İzole Workspace Oluşturuldu",
                detail=f"ID: {ws_id} (Branch: {ws.get('branch', '-')})",
                actor="supervisor",
                attempt=ws_att,
                badge="WORKSPACE",
                badge_color="#64748b",
            ))

        # 4. Attempt Logs & Errors (Including Quota and Fallbacks)
        attempts = logs.get("attempts", [])
        for att in attempts:
            att_num = att.get("attempt", 1)
            agent = att.get("agent", "unknown")
            started_at = att.get("started_at") or ""
            finished_at = att.get("finished_at") or ""
            exit_code = att.get("exit_code")
            error_type = str(att.get("error_type") or "").lower()
            stdout_txt = att.get("stdout") or ""
            stderr_txt = att.get("stderr") or ""
            combined_txt = (stdout_txt + " " + stderr_txt).lower()

            # Run Started
            if started_at:
                events.append(ExecutionEvent(
                    timestamp=started_at,
                    event_type="run_started",
                    title="Ajan Yürütmesi Başlatıldı",
                    detail=f"Ajan: {agent} oturumu başlatıldı",
                    actor=agent,
                    attempt=att_num,
                    badge="START",
                    badge_color="#0284c7",
                ))

            # Detect Quota Error (Requirement #6)
            is_quota = (
                error_type == "quota"
                or "session limit" in combined_txt
                or "usage limit" in combined_txt
                or "rate limit" in combined_txt
                or "quota_exceeded" in combined_txt
                or "429" in combined_txt
            )

            if is_quota:
                events.append(ExecutionEvent(
                    timestamp=finished_at or started_at,
                    event_type="quota_error",
                    title="⚠️ [KOTA HATASI] Oturum / Kullanım Kotası Aşıldı",
                    detail=f"{agent.upper()} sağlayıcı kotası veya hız limiti aşıldı (Attempt {att_num})",
                    actor=agent,
                    attempt=att_num,
                    badge="KOTA AŞIMI",
                    badge_color="#ef4444",
                    is_alert=True,
                ))

            # Detect Fallback Event (Requirement #6)
            # If this attempt failed with quota or nonzero_exit and next attempt/routing uses a different agent
            if att_num < len(attempts):
                next_att = attempts[att_num]  # 0-indexed: att_num is index of next
                next_agent = next_att.get("agent")
                if next_agent and next_agent != agent:
                    events.append(ExecutionEvent(
                        timestamp=next_att.get("started_at") or finished_at,
                        event_type="fallback",
                        title="🔀 [FALLBACK] Otomatik Fallback Zinciri Devrede",
                        detail=f"Önceki deneme sonrası yedek ajana aktarıldı: {agent} ➔ {next_agent}",
                        actor="supervisor",
                        attempt=next_att.get("attempt", att_num + 1),
                        badge="FALLBACK",
                        badge_color="#c084fc",
                        is_fallback=True,
                    ))

            # Run Finished
            if finished_at:
                success = (exit_code == 0) and not is_quota
                events.append(ExecutionEvent(
                    timestamp=finished_at,
                    event_type="run_finished",
                    title="Ajan Yürütmesi Tamamlandı" if success else "Ajan Yürütmesi Sonlandı (Hata)",
                    detail=f"Çıkış Kodu: {exit_code} | Hata Türü: {error_type or 'Yok'}",
                    actor=agent,
                    attempt=att_num,
                    badge="SUCCESS" if success else "ERROR",
                    badge_color="#10b981" if success else "#f87171",
                    is_alert=not success,
                ))

        # 5. Validations
        for val in detail.get("validations", []):
            v_id = val.get("validation_id", "-")
            v_status = str(val.get("status") or "").upper()
            v_summary = val.get("summary") or "Doğrulama kontrolleri yapıldı"
            events.append(ExecutionEvent(
                timestamp=val.get("started_at") or "",
                event_type="validation",
                title=f"Doğrulama Kontrolü ({v_status})",
                detail=f"{v_id}: {v_summary}",
                actor="validator",
                attempt=state.get("attempt", 1),
                badge="VALIDATION",
                badge_color="#10b981" if v_status == "PASS" else "#f59e0b",
            ))

        # 6. Reviews
        for rev in detail.get("reviews", []):
            r_id = rev.get("review_id", "-")
            r_status = str(rev.get("status") or "").upper()
            r_actor = rev.get("reviewer") or "human"
            events.append(ExecutionEvent(
                timestamp=rev.get("created_at") or "",
                event_type="review",
                title=f"İnceleme Kararı ({r_status})",
                detail=f"Review ID: {r_id} | Karar: {rev.get('decision') or r_status}",
                actor=r_actor,
                attempt=state.get("attempt", 1),
                badge="REVIEW",
                badge_color="#10b981" if "ACCEPT" in r_status else "#f59e0b",
            ))

        # Sort chronologically
        events.sort(key=lambda x: (x.timestamp == "", x.timestamp))
        return events

    def _populate_validation_table(self) -> None:
        """Populate the structured validation results table."""
        validations = self.current_task_detail.get("validations", [])
        self.validation_table.setRowCount(0)
        self.validation_table.setRowCount(len(validations))

        for row, v in enumerate(validations):
            st = str(v.get("status") or "-").upper()
            it_status = QTableWidgetItem(st)
            if st == "PASS":
                it_status.setForeground(QColor("#10b981"))
            elif st == "FAIL":
                it_status.setForeground(QColor("#ef4444"))
            else:
                it_status.setForeground(QColor("#f59e0b"))
            self.validation_table.setItem(row, 0, it_status)

            vid = str(v.get("validation_id") or "-")
            self.validation_table.setItem(row, 1, QTableWidgetItem(vid))

            summary = self.redactor.redact_text(str(v.get("summary") or "-"), max_chars=1000)
            self.validation_table.setItem(row, 2, QTableWidgetItem(summary))

            fp = str(v.get("workspace_fingerprint") or "-")[:24]
            self.validation_table.setItem(row, 3, QTableWidgetItem(fp))


# ============================================================================
# 3. SAĞ KOLON: RUN DETAYLARI & TELEMETRİ (Run Details Panel)
# ============================================================================

class ExecutionRunDetailsPanel(QWidget):
    """Right column panel: active agent, model, attempt, PID, heartbeat, uptime, error, and Review Studio button."""

    navigate_to_review = Signal(str)  # task_id
    navigate_to_dag = Signal(str)
    navigate_to_agents = Signal(str)
    refresh_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.redactor = ConservativeContextRedactor()
        self.current_task_id: str = ""
        self.current_project: str = ""

        self._init_ui()

    def _init_ui(self) -> None:
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(6, 6, 6, 6)
        main_layout.setSpacing(6)

        # Header Title
        lbl_header = QLabel("<b>RUN DETAYLARI & TELEMETRİ</b>", self)
        lbl_header.setStyleSheet("font-size: 11px; font-weight: bold; color: #94a3b8; letter-spacing: 0.5px;")
        main_layout.addWidget(lbl_header)

        # Scroll Area for responsive sizing
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        inner_widget = QWidget()
        layout = QVBoxLayout(inner_widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        # ---------------------------------------------------------
        # Group 1: Aktif Ajan & Model Bilgisi
        # ---------------------------------------------------------
        grp_agent = QGroupBox("AJAN VE MODEL", inner_widget)
        grid_agent = QGridLayout(grp_agent)
        grid_agent.setContentsMargins(6, 6, 6, 6)
        grid_agent.setSpacing(4)
        grid_agent.setColumnStretch(0, 0)
        grid_agent.setColumnStretch(1, 1)

        grid_agent.addWidget(QLabel("Ajan:", grp_agent), 0, 0)
        self.lbl_agent = QLabel("-", grp_agent)
        self.lbl_agent.setStyleSheet("font-weight: bold; color: #38bdf8; font-size: 11px;")
        grid_agent.addWidget(self.lbl_agent, 0, 1)

        grid_agent.addWidget(QLabel("Model:", grp_agent), 1, 0)
        self.lbl_model = QLabel("-", grp_agent)
        self.lbl_model.setStyleSheet("font-weight: 600; color: #a5b4fc; font-size: 11px;")
        grid_agent.addWidget(self.lbl_model, 1, 1)

        grid_agent.addWidget(QLabel("Sağlayıcı:", grp_agent), 2, 0)
        self.lbl_provider = QLabel("-", grp_agent)
        self.lbl_provider.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        grid_agent.addWidget(self.lbl_provider, 2, 1)

        layout.addWidget(grp_agent)

        # ---------------------------------------------------------
        # Group 2: Yürütme Telemetrisi (Attempt, PID, Heartbeat, Uptime)
        # ---------------------------------------------------------
        grp_telemetry = QGroupBox("YÜRÜTME METRİKLERİ", inner_widget)
        grid_telem = QGridLayout(grp_telemetry)
        grid_telem.setContentsMargins(6, 6, 6, 6)
        grid_telem.setSpacing(4)
        grid_telem.setColumnStretch(0, 0)
        grid_telem.setColumnStretch(1, 1)

        grid_telem.addWidget(QLabel("Deneme:", grp_telemetry), 0, 0)
        self.lbl_attempt = QLabel("-", grp_telemetry)
        self.lbl_attempt.setStyleSheet("font-weight: bold; color: #f8fafc;")
        grid_telem.addWidget(self.lbl_attempt, 0, 1)

        grid_telem.addWidget(QLabel("PID:", grp_telemetry), 1, 0)
        self.lbl_pid = QLabel("-", grp_telemetry)
        self.lbl_pid.setStyleSheet("font-family: Monospace; font-weight: bold; color: #e2e8f0; font-size: 11px;")
        grid_telem.addWidget(self.lbl_pid, 1, 1)

        grid_telem.addWidget(QLabel("Heartbeat:", grp_telemetry), 2, 0)
        self.lbl_heartbeat = QLabel("-", grp_telemetry)
        self.lbl_heartbeat.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        grid_telem.addWidget(self.lbl_heartbeat, 2, 1)

        grid_telem.addWidget(QLabel("Süre:", grp_telemetry), 3, 0)
        self.lbl_uptime = QLabel("-", grp_telemetry)
        self.lbl_uptime.setStyleSheet("font-weight: bold; color: #34d399; font-size: 11px;")
        grid_telem.addWidget(self.lbl_uptime, 3, 1)

        grid_telem.addWidget(QLabel("Durum:", grp_telemetry), 4, 0)
        self.lbl_status = QLabel("-", grp_telemetry)
        self.lbl_status.setStyleSheet("font-weight: bold; font-size: 11px;")
        grid_telem.addWidget(self.lbl_status, 4, 1)

        layout.addWidget(grp_telemetry)

        # ---------------------------------------------------------
        # Group 3: Hata & Durum Analizi (Last Error, Exit Code, Quota)
        # ---------------------------------------------------------
        grp_error = QGroupBox("HATA VE ÇIKIŞ DURUMU", inner_widget)
        grid_err = QGridLayout(grp_error)
        grid_err.setContentsMargins(6, 6, 6, 6)
        grid_err.setSpacing(4)
        grid_err.setColumnStretch(0, 0)
        grid_err.setColumnStretch(1, 1)

        grid_err.addWidget(QLabel("Çıkış Kodu:", grp_error), 0, 0)
        self.lbl_exit_code = QLabel("-", grp_error)
        self.lbl_exit_code.setStyleSheet("font-size: 11px; color: #cbd5e1;")
        grid_err.addWidget(self.lbl_exit_code, 0, 1)

        grid_err.addWidget(QLabel("Hata Türü:", grp_error), 1, 0)
        self.lbl_error_type = QLabel("-", grp_error)
        self.lbl_error_type.setStyleSheet("font-size: 11px; color: #cbd5e1;")
        grid_err.addWidget(self.lbl_error_type, 1, 1)

        grid_err.addWidget(QLabel("Hata Mesajı:", grp_error), 2, 0, 1, 2)
        self.lbl_error_msg = QLabel("-", grp_error)
        self.lbl_error_msg.setWordWrap(True)
        self.lbl_error_msg.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_error_msg.setStyleSheet("color: #ef4444; font-size: 10px; background-color: #1e1b1b; padding: 4px; border-radius: 4px;")
        grid_err.addWidget(self.lbl_error_msg, 3, 0, 1, 2)

        # Quota & Fallback Alert Banner (Requirement #6)
        self.banner_quota_fallback = QLabel("", grp_error)
        self.banner_quota_fallback.setWordWrap(True)
        self.banner_quota_fallback.setStyleSheet("""
            background-color: #450a0a;
            color: #fca5a5;
            border: 1px solid #dc2626;
            border-radius: 4px;
            padding: 6px;
            font-size: 11px;
            font-weight: bold;
        """)
        self.banner_quota_fallback.setVisible(False)
        grid_err.addWidget(self.banner_quota_fallback, 4, 0, 1, 2)

        layout.addWidget(grp_error)

        # ---------------------------------------------------------
        # Group 4: Review Studio Transition (Requirement #7) & Fast Navigation
        # ---------------------------------------------------------
        grp_actions = QGroupBox("AKSİYONLAR VE GEÇİŞ", inner_widget)
        act_layout = QVBoxLayout(grp_actions)
        act_layout.setContentsMargins(6, 6, 6, 6)
        act_layout.setSpacing(6)

        # Big Direct Transition to Review Studio Button
        self.btn_jump_to_review = QPushButton("🔍 Review Studio'ya Git ➔", grp_actions)
        self.btn_jump_to_review.setToolTip("Görevin Git diff ve doğrulama sonuçlarını Review Studio'da inceler")
        self.btn_jump_to_review.setStyleSheet("""
            QPushButton {
                background-color: #059669;
                color: #ffffff;
                font-size: 12px;
                font-weight: bold;
                padding: 10px;
                border-radius: 6px;
                border: 1px solid #10b981;
            }
            QPushButton:hover {
                background-color: #10b981;
            }
            QPushButton:disabled {
                background-color: #1e293b;
                color: #64748b;
                border-color: #334155;
            }
        """)
        self.btn_jump_to_review.clicked.connect(self._on_jump_to_review_clicked)
        act_layout.addWidget(self.btn_jump_to_review)

        # Secondary Navigation Buttons Row
        sec_btns = QHBoxLayout()
        sec_btns.setSpacing(4)

        self.btn_jump_dag = QPushButton("📊 DAG", grp_actions)
        self.btn_jump_dag.clicked.connect(lambda: self.navigate_to_dag.emit(self.current_task_id))
        sec_btns.addWidget(self.btn_jump_dag)

        self.btn_jump_agents = QPushButton("🤖 Ajan Merkezi", grp_actions)
        self.btn_jump_agents.clicked.connect(lambda: self.navigate_to_agents.emit(self.current_task_id))
        sec_btns.addWidget(self.btn_jump_agents)

        act_layout.addLayout(sec_btns)

        layout.addWidget(grp_actions)
        layout.addStretch()

        scroll.setWidget(inner_widget)
        main_layout.addWidget(scroll, 1)

    def update_run_details(
        self,
        detail: Dict[str, Any],
        logs: Dict[str, Any],
        project: str,
        task_id: str,
    ) -> None:
        """Populate the run details panel with real telemetry and quota/fallback status."""
        self.current_project = project
        self.current_task_id = task_id

        state = detail.get("state", detail)
        attempts = logs.get("attempts", [])

        # Sourced strictly from the canonical run record
        canon = resolve_canonical_run(detail, logs)
        agent = canon["agent"]
        model = canon["model"]
        attempt = canon["attempt"]
        provider = canon["provider"]
        pid_display = canon["pid_display"]
        pid_color = canon["pid_color"]
        heartbeat = canon["heartbeat"]
        uptime_str = canon["uptime"]
        status = canon["status"]
        exit_code = canon["exit_code"]
        error_type = canon["error_type"]
        error_msg = canon["error_message"]

        # 1. Agent and Model
        self.lbl_agent.setText(str(agent))
        self.lbl_agent.setToolTip(f"Ajan: {agent}")

        self.lbl_model.setText(str(model))
        self.lbl_model.setToolTip(f"Model: {model}")

        self.lbl_provider.setText(str(provider))
        self.lbl_provider.setToolTip(f"Sağlayıcı: {provider}")

        # 2. Telemetry
        self.lbl_attempt.setText(f"Attempt {attempt}")
        self.lbl_pid.setText(pid_display)
        self.lbl_pid.setStyleSheet(f"font-family: Monospace; font-weight: bold; color: {pid_color}; font-size: 11px;")
        self.lbl_heartbeat.setText(str(heartbeat))
        self.lbl_uptime.setText(uptime_str)

        # Status text & color
        status_text = status.upper()
        if status in ("running", "starting"):
            self.lbl_status.setText(f"<font color='#38bdf8'>● {status_text}</font>")
        elif status in ("succeeded", "completed", "accepted"):
            self.lbl_status.setText(f"<font color='#10b981'>✓ {status_text}</font>")
        elif status == "review_pending":
            self.lbl_status.setText("<font color='#f59e0b'>★ İNCELEME BEKLİYOR</font>")
        elif status in ("failed", "blocked"):
            self.lbl_status.setText(f"<font color='#ef4444'>✕ {status_text}</font>")
        else:
            self.lbl_status.setText(f"<font color='#94a3b8'>{status_text}</font>")

        # 3. Error analysis & Exit code
        self.lbl_exit_code.setText(str(exit_code))
        self.lbl_error_type.setText(str(error_type))

        if error_msg:
            # Redact the whole value first, then bound for display (#72, #91).
            redacted_err = redact_task_text(str(error_msg), redactor=self.redactor) or ""
            if len(redacted_err) > ERROR_DISPLAY_MAX_CHARS:
                redacted_err = redacted_err[:ERROR_DISPLAY_MAX_CHARS] + "…"
            self.lbl_error_msg.setText(redacted_err)
            self.lbl_error_msg.setVisible(True)
        else:
            self.lbl_error_msg.setText("Hata kaydı yok (-)")
            self.lbl_error_msg.setVisible(True)

        # Quota & Fallback banner detection (Requirement #6)
        quota_detected = False
        fallback_detected = False
        fallback_msg = ""

        for idx, att in enumerate(attempts):
            err_t = str(att.get("error_type") or "").lower()
            std_comb = (str(att.get("stdout") or "") + " " + str(att.get("stderr") or "")).lower()
            if err_t == "quota" or "session limit" in std_comb or "usage limit" in std_comb or "429" in std_comb:
                quota_detected = True
                ag = att.get("agent", "Ajan")
                fallback_msg = f"⚠ {ag.upper()} kota aşımı gerçekleşti (Attempt {att.get('attempt', idx+1)})."

        # Check for fallback across any consecutive attempts
        fallback_pairs = []
        for i in range(len(attempts) - 1):
            a1 = attempts[i].get("agent")
            a2 = attempts[i + 1].get("agent")
            if a1 and a2 and a1 != a2:
                fallback_pairs.append((a1, a2))

        if fallback_pairs:
            fallback_detected = True
            chains = ", ".join(f"{p[0]} ➔ {p[1]}" for p in fallback_pairs)
            fallback_msg += f"\n🔀 Otomatik fallback zinciri uygulandı: {chains}."

        if quota_detected or fallback_detected:
            self.banner_quota_fallback.setText(fallback_msg.strip())
            self.banner_quota_fallback.setVisible(True)
        else:
            self.banner_quota_fallback.setVisible(False)

        # 4. Review Studio Transition Button (Requirement #7)
        has_reviews = bool(detail.get("reviews") or detail.get("review"))
        task_status = str(state.get("status") or "").lower()
        is_review_ready = task_status in ("review_pending", "succeeded", "completed", "accepted") or has_reviews

        self.btn_jump_to_review.setEnabled(is_review_ready)
        if task_status == "review_pending":
            self.btn_jump_to_review.setText("🔍 Review Studio'ya Git (Onay Bekliyor) ➔")
            self.btn_jump_to_review.setStyleSheet("""
                QPushButton {
                    background-color: #059669;
                    color: white;
                    font-size: 12px;
                    font-weight: bold;
                    padding: 10px;
                    border-radius: 6px;
                    border: 2px solid #34d399;
                }
                QPushButton:hover {
                    background-color: #10b981;
                }
            """)
        elif task_status in ("succeeded", "completed", "accepted"):
            self.btn_jump_to_review.setText("🔍 Review Studio'ya Git (Kabul Edildi) ➔")
            self.btn_jump_to_review.setStyleSheet("""
                QPushButton {
                    background-color: #0c4a6e;
                    color: #38bdf8;
                    font-size: 12px;
                    font-weight: bold;
                    padding: 10px;
                    border-radius: 6px;
                    border: 1px solid #0284c7;
                }
                QPushButton:hover {
                    background-color: #075985;
                }
            """)
        else:
            self.btn_jump_to_review.setText("🔍 Review Studio'ya Git ➔")

    def _on_jump_to_review_clicked(self) -> None:
        if self.current_task_id:
            self.navigate_to_review.emit(self.current_task_id)


# ============================================================================
# 4. ANA BİLEŞEN: MODERN EXECUTION STUDIO VIEW (3-Column Layout)
# ============================================================================

class ExecutionStudioView(QWidget):
    """Modern Live Execution Studio for Virtuoso Desktop V2.

    3-Column Layout:
    - Left Column: Task & Agent Sessions Browser (ExecutionSessionsList)
    - Center Column: Live Terminal Output & Observability Studio (ExecutionTerminalStudio)
    - Right Column: Run Details & Telemetry & Actions (ExecutionRunDetailsPanel)
    """

    task_selected = Signal(str)
    navigate_to_review = Signal(str)
    refresh_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.selected_project: Optional[str] = None
        self.selected_task_id: Optional[str] = None

        self._init_ui()

    def _init_ui(self) -> None:
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(8, 8, 8, 8)
        root_layout.setSpacing(6)

        # Studio Title Bar
        title_bar = QHBoxLayout()
        title_bar.setContentsMargins(2, 2, 2, 2)
        lbl_brand = QLabel("<b>CANLI YÜRÜTME STÜDYOSU (LIVE EXECUTION STUDIO)</b>", self)
        lbl_brand.setStyleSheet("font-size: 13px; color: #38bdf8; font-weight: bold; letter-spacing: 0.5px;")
        title_bar.addWidget(lbl_brand)

        lbl_mode = QLabel("● Salt Okunur Güvenli Gözlemci Modu", self)
        lbl_mode.setStyleSheet("color: #94a3b8; font-size: 11px;")
        title_bar.addWidget(lbl_mode)
        title_bar.addStretch()

        self.btn_refresh_all = QPushButton("⟳ Stüdyoyu Yenile", self)
        self.btn_refresh_all.setMaximumHeight(26)
        self.btn_refresh_all.clicked.connect(self.refresh_requested.emit)
        title_bar.addWidget(self.btn_refresh_all)

        root_layout.addLayout(title_bar)

        # 3-Column Splitter
        self.splitter = QSplitter(Qt.Horizontal, self)
        self.splitter.setChildrenCollapsible(False)

        # Left Column
        self.sessions_list = ExecutionSessionsList(self)
        self.sessions_list.setMinimumWidth(180)
        self.sessions_list.session_selected.connect(self._on_session_selected)
        self.splitter.addWidget(self.sessions_list)

        # Center Column
        self.terminal_studio = ExecutionTerminalStudio(self)
        self.terminal_studio.setMinimumWidth(360)
        self.terminal_studio.refresh_requested.connect(self.refresh_requested.emit)
        self.splitter.addWidget(self.terminal_studio)

        # Right Column
        self.details_panel = ExecutionRunDetailsPanel(self)
        self.details_panel.setMinimumWidth(260)
        self.details_panel.navigate_to_review.connect(self.navigate_to_review.emit)
        self.details_panel.navigate_to_dag.connect(self.task_selected.emit)
        self.details_panel.refresh_requested.connect(self.refresh_requested.emit)
        self.splitter.addWidget(self.details_panel)

        # Proportional Splitter Sizes responsive default: 220px (left), 680px (center), 300px (right)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 4)
        self.splitter.setStretchFactor(2, 2)
        self.splitter.setSizes([220, 680, 300])

        root_layout.addWidget(self.splitter, 1)

    def resizeEvent(self, event) -> None:
        """Dynamically allocate splitter proportions to guarantee complete readability at all resolutions."""
        super().resizeEvent(event)
        total_w = self.splitter.width()
        if total_w > 0:
            if total_w <= 1100:  # e.g. 1200x750 screen
                left_w = 200
                right_w = 270
                center_w = max(360, total_w - left_w - right_w)
                self.splitter.setSizes([left_w, center_w, right_w])
            elif total_w <= 1350:  # e.g. 1440x900 screen
                left_w = 220
                right_w = 300
                center_w = max(420, total_w - left_w - right_w)
                self.splitter.setSizes([left_w, center_w, right_w])
            else:  # >= 1920x1080 screen
                left_w = 250
                right_w = 340
                center_w = max(500, total_w - left_w - right_w)
                self.splitter.setSizes([left_w, center_w, right_w])

    def _on_session_selected(self, project: str, task_id: str) -> None:
        self.selected_project = project
        self.selected_task_id = task_id
        self.task_selected.emit(task_id)

    def update_data(
        self,
        tasks: List[Dict[str, Any]],
        sessions: Optional[List[Dict[str, Any]]] = None,
        projects: Optional[List[str]] = None,
    ) -> None:
        """Update tasks and sessions list."""
        self.sessions_list.update_sessions(tasks=tasks, sessions=sessions, projects=projects)

    def load_task(
        self,
        detail: Dict[str, Any],
        logs: Dict[str, Any],
        project: str,
        task_id: str,
    ) -> None:
        """Load selected task details into terminal and run details panel."""
        self.selected_project = project
        self.selected_task_id = task_id

        # Ensure task exists in sessions list and select it
        self.sessions_list.ensure_task(detail, project, task_id)
        self.sessions_list.select_task(task_id)

        # Update Center
        self.terminal_studio.load_task_data(detail, logs, project, task_id)

        # Update Right
        self.details_panel.update_run_details(detail, logs, project, task_id)
