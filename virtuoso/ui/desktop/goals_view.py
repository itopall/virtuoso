"""Goals & plans view (#88 P1-3): goal list, plan lifecycle summary, goal and plan creation.

The daemon sends goal summaries redacted and bounded
(``GET /goals/{project}/{goal_id}/summary.json``); this view redacts once more,
shows every agent-written string as plain text, and drops results that arrive
for a project or goal that is no longer selected. Actions are offered only
where the daemon's permission flags allow them; the daemon still decides.
"""

from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from virtuoso.core.task_redaction import redact_task_text

from .dialogs import CreateGoalDialog, GeneratePlanDialog, PlanExecutionConfirmDialog
from .worker import AsyncWorker

GOAL_STATUS_LABELS = {
    "open": "Açık",
    "active": "Aktif",
    "completed": "Tamamlandı",
    "cancelled": "İptal edildi",
}

EXECUTION_STATUS_LABELS = {
    "approved": "Onaylı (aktif değil)",
    "active": "Aktif",
    "completed": "Tamamlandı",
    "blocked": "Engelli",
    "superseded": "Yerini yenisi aldı",
    "cancelled": "İptal edildi",
}

MUTED_STYLE = "color: #8b949e;"
VERSION_ROLE = Qt.UserRole + 1
READ_ONLY_TEXT_STYLE = (
    "QPlainTextEdit { color: #8b949e; background-color: #0d1117; border: 1px solid #21262d; }"
)


def _plain(value: Any) -> str:
    """Redact again on the client; the daemon is the first line, not the only one."""
    return redact_task_text(str(value or "")) or ""


def _short_time(value: Any) -> str:
    """``2026-12-02T10:00:00Z`` → ``2026-12-02 10:00``; anything else as is."""
    text = str(value or "")
    return text[:16].replace("T", " ") if text else "-"


def _status_label(labels: Dict[str, str], value: Any) -> str:
    key = str(value or "")
    return labels.get(key, key or "-")


class GoalsView(QWidget):
    """Read-only list of a project's goals and the selected goal's plan lifecycle."""

    task_selected = Signal(str)

    def __init__(self, client: Any, parent: Optional[QWidget] = None, thread_pool: Optional[QThreadPool] = None) -> None:
        super().__init__(parent)
        self.client = client
        self.thread_pool = thread_pool or QThreadPool.globalInstance()
        self.project: Optional[str] = None
        self.selected_goal_id: Optional[str] = None
        self._list_generation = 0
        self._summary_generation = 0
        self._can_create = False
        self._summary: Dict[str, Any] = {}
        self._busy = False
        self._notice = ""
        self._init_ui()
        self._clear_detail()
        self._show_no_project()

    # ------------------------------------------------------------------ UI
    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        header = QHBoxLayout()
        self.lbl_title = QLabel("Hedefler ve planlar", self)
        self.lbl_title.setTextFormat(Qt.PlainText)
        self.lbl_title.setStyleSheet("font-weight: 600; font-size: 13px;")
        header.addWidget(self.lbl_title)
        self.lbl_project = QLabel("", self)
        self.lbl_project.setTextFormat(Qt.PlainText)
        self.lbl_project.setStyleSheet(MUTED_STYLE)
        header.addWidget(self.lbl_project)
        header.addStretch()
        self.btn_new_goal = QPushButton("＋ Yeni Hedef", self)
        self.btn_new_goal.clicked.connect(self._create_goal)
        header.addWidget(self.btn_new_goal)
        self.btn_refresh = QPushButton("⟳ Yenile", self)
        self.btn_refresh.setToolTip("Hedef listesini ve seçili hedefi yeniden yükle")
        self.btn_refresh.clicked.connect(self.refresh)
        header.addWidget(self.btn_refresh)
        layout.addLayout(header)

        self.lbl_status = QLabel("", self)
        self.lbl_status.setTextFormat(Qt.PlainText)
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setStyleSheet(MUTED_STYLE)
        layout.addWidget(self.lbl_status)

        splitter = QSplitter(Qt.Horizontal, self)

        self.goal_list = QTreeWidget(splitter)
        self.goal_list.setHeaderLabels(["Hedef", "Durum", "Güncelleme"])
        self.goal_list.setRootIsDecorated(False)
        self.goal_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.goal_list.itemSelectionChanged.connect(self._on_goal_selection_changed)
        self.goal_list.setMinimumWidth(320)
        self.goal_list.header().setStretchLastSection(False)
        self.goal_list.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.goal_list.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.goal_list.header().setSectionResizeMode(2, QHeaderView.ResizeToContents)

        detail = QWidget(splitter)
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(6)
        self.lbl_goal_header = QLabel("", detail)
        self.lbl_goal_header.setTextFormat(Qt.PlainText)
        self.lbl_goal_header.setWordWrap(True)
        self.lbl_goal_header.setStyleSheet("font-weight: 600;")
        detail_layout.addWidget(self.lbl_goal_header)
        self.lbl_goal_meta = QLabel("", detail)
        self.lbl_goal_meta.setTextFormat(Qt.PlainText)
        self.lbl_goal_meta.setWordWrap(True)
        self.lbl_goal_meta.setStyleSheet(MUTED_STYLE)
        detail_layout.addWidget(self.lbl_goal_meta)
        self.txt_objective = QPlainTextEdit(detail)
        self.txt_objective.setReadOnly(True)
        self.txt_objective.setMaximumHeight(90)
        self.txt_objective.setStyleSheet(READ_ONLY_TEXT_STYLE)
        self.txt_objective.setToolTip("Hedef açıklaması (salt okunur)")
        detail_layout.addWidget(self.txt_objective)
        actions = QHBoxLayout()
        self.btn_generate_plan = QPushButton("Plan Üret", detail)
        self.btn_generate_plan.clicked.connect(self._generate_plan)
        actions.addWidget(self.btn_generate_plan)
        self.btn_generate_replan = QPushButton("Seçili Revizyon İçin Plan Üret", detail)
        self.btn_generate_replan.clicked.connect(self._generate_replan)
        actions.addWidget(self.btn_generate_replan)
        self.btn_activate = QPushButton("Seçili Sürümü Aktive Et", detail)
        self.btn_activate.clicked.connect(self._activate_version)
        actions.addWidget(self.btn_activate)
        self.btn_cancel_plan = QPushButton("Seçili Sürümün Planını İptal Et", detail)
        self.btn_cancel_plan.setStyleSheet("QPushButton:enabled { color: #f87171; }")
        self.btn_cancel_plan.clicked.connect(self._cancel_version)
        actions.addWidget(self.btn_cancel_plan)
        actions.addStretch()
        detail_layout.addLayout(actions)

        self.detail_tabs = QTabWidget(detail)
        self.proposals_table = self._make_table(
            ["Plan", "Planlayıcı", "Durum", "Karar", "Güven", "Düğüm/Kenar", "Özet"]
        )
        self.detail_tabs.addTab(self.proposals_table, "Teklifler")
        self.versions_tree = QTreeWidget(detail)
        self.versions_tree.setHeaderLabels(["Sürüm / düğüm", "Durum", "Görev", "Bağımlılıklar"])
        self.versions_tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.versions_tree.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.versions_tree.header().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.versions_tree.itemDoubleClicked.connect(self._on_version_item_activated)
        self.versions_tree.setToolTip("Bir düğüme çift tıklayarak ilgili göreve git")
        self.versions_tree.itemSelectionChanged.connect(self._sync_actions)
        self.detail_tabs.addTab(self.versions_tree, "Sürümler")
        self.comparisons_table = self._make_table(
            ["Karşılaştırma", "Kaynak sürüm → teklif", "Etki", "Düğüm +/-/~", "Kenar +/-", "Yetenek", "Kabul edilmiş düğüm"]
        )
        self.detail_tabs.addTab(self.comparisons_table, "Karşılaştırmalar")
        self.replans_table = self._make_table(["İstek", "Kaynak sürüm", "İsteyen", "Gerekçe", "Tarih", "Üretilen teklif"])
        self.replans_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.replans_table.itemSelectionChanged.connect(self._sync_actions)
        self.detail_tabs.addTab(self.replans_table, "Revizyon istekleri")
        detail_layout.addWidget(self.detail_tabs, 1)

        splitter.addWidget(self.goal_list)
        splitter.addWidget(detail)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        layout.addWidget(splitter, 1)

    def _make_table(self, headers: List[str]) -> QTableWidget:
        table = QTableWidget(0, len(headers), self)
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        table.horizontalHeader().setStretchLastSection(True)
        return table

    # ------------------------------------------------------------ public API
    def set_project(self, project: Optional[str]) -> None:
        """Switch to ``project``; a change drops the shown goal and reloads."""
        project = project or None
        if project == self.project:
            return
        self.project = project
        self.selected_goal_id = None
        self._list_generation += 1
        self._summary_generation += 1
        self.goal_list.clear()
        self._clear_detail()
        if project is None:
            self._show_no_project()
            return
        self.lbl_project.setText(f"Proje: {project}")
        self.btn_refresh.setEnabled(True)
        self.refresh()

    def refresh(self) -> None:
        if not self.project:
            return
        project = self.project
        self._list_generation += 1
        generation = self._list_generation
        self.lbl_status.setText("Hedefler yükleniyor…")
        worker = AsyncWorker(self.client.list_goals, project)
        worker.signals.result.connect(
            lambda data, p=project, g=generation: self._on_goals_loaded(p, g, data)
        )
        worker.signals.error.connect(
            lambda msg, _trace, p=project, g=generation: self._on_goals_error(p, g, msg)
        )
        self.thread_pool.start(worker)

    # -------------------------------------------------------------- loading
    def _is_current_list(self, project: str, generation: int) -> bool:
        return project == self.project and generation == self._list_generation

    def _on_goals_loaded(self, project: str, generation: int, data: Any) -> None:
        if not self._is_current_list(project, generation):
            return
        goals = data.get("goals") if isinstance(data, dict) else None
        goals = [item for item in goals or [] if isinstance(item, dict) and item.get("goal_id")]
        self._can_create = bool(isinstance(data, dict) and data.get("can_create"))
        keep = self.selected_goal_id
        self.goal_list.blockSignals(True)
        self.goal_list.clear()
        reselect = None
        for goal in goals:
            item = QTreeWidgetItem([
                _plain(goal.get("title")) or str(goal["goal_id"]),
                _status_label(GOAL_STATUS_LABELS, goal.get("status")),
                _short_time(goal.get("updated_at")),
            ])
            item.setData(0, Qt.UserRole, str(goal["goal_id"]))
            item.setToolTip(0, f"{item.text(0)}\n{goal['goal_id']}")
            self.goal_list.addTopLevelItem(item)
            if goal["goal_id"] == keep:
                reselect = item
        self.goal_list.blockSignals(False)
        if not goals:
            text = "Bu projede görünür hedef yok."
        elif isinstance(data, dict) and data.get("truncated"):
            text = f"En yeni {len(goals)} hedef gösteriliyor."
        else:
            text = f"{len(goals)} hedef."
        # A just-finished action's result stays visible after the reload.
        self.lbl_status.setText(f"{self._notice} · {text}" if self._notice else text)
        self._notice = ""
        if reselect is not None:
            self.goal_list.blockSignals(True)
            self.goal_list.setCurrentItem(reselect)
            self.goal_list.blockSignals(False)
            self._load_summary(project, str(keep))
        else:
            self.selected_goal_id = None
            self._clear_detail()
        self._sync_actions()

    def _on_goals_error(self, project: str, generation: int, message: str) -> None:
        if not self._is_current_list(project, generation):
            return
        self.lbl_status.setText(f"Hedefler alınamadı: {_plain(message)}")

    def _on_goal_selection_changed(self) -> None:
        items = self.goal_list.selectedItems()
        goal_id = items[0].data(0, Qt.UserRole) if items else None
        if not goal_id or not self.project:
            self.selected_goal_id = None
            self._summary_generation += 1
            self._clear_detail()
            return
        self.selected_goal_id = str(goal_id)
        self._load_summary(self.project, self.selected_goal_id)

    def _load_summary(self, project: str, goal_id: str) -> None:
        self._summary_generation += 1
        generation = self._summary_generation
        self.lbl_goal_meta.setText("Plan özeti yükleniyor…")
        worker = AsyncWorker(self.client.get_goal_summary, project, goal_id)
        worker.signals.result.connect(
            lambda data, p=project, gid=goal_id, g=generation: self._on_summary_loaded(p, gid, g, data)
        )
        worker.signals.error.connect(
            lambda msg, _trace, p=project, gid=goal_id, g=generation: self._on_summary_error(p, gid, g, msg)
        )
        self.thread_pool.start(worker)

    def _is_current_goal(self, project: str, goal_id: str, generation: int) -> bool:
        return (
            project == self.project
            and goal_id == self.selected_goal_id
            and generation == self._summary_generation
        )

    def _on_summary_error(self, project: str, goal_id: str, generation: int, message: str) -> None:
        if not self._is_current_goal(project, goal_id, generation):
            return
        self._clear_detail()
        self.lbl_goal_meta.setText(f"Plan özeti alınamadı: {_plain(message)}")

    def _on_summary_loaded(self, project: str, goal_id: str, generation: int, data: Any) -> None:
        if not self._is_current_goal(project, goal_id, generation):
            return
        if not isinstance(data, dict):
            self._on_summary_error(project, goal_id, generation, "Beklenmeyen yanıt biçimi")
            return
        self._summary = data
        self.lbl_goal_header.setText(_plain(data.get("title")) or goal_id)
        meta = [
            f"Durum: {_status_label(GOAL_STATUS_LABELS, data.get('status'))}",
            f"Revizyon: {int(data.get('revision') or 1)}",
            f"Kimlik: {goal_id}",
        ]
        if data.get("issue_count"):
            meta.append(f"Okunamayan kayıt: {int(data['issue_count'])}")
        self.lbl_goal_meta.setText(" · ".join(meta))
        self.txt_objective.setPlainText(_plain(data.get("objective")))
        self._fill_proposals(data.get("proposals") or [])
        self._fill_versions(data.get("versions") or [])
        self._fill_comparisons(data.get("comparisons") or [])
        self._fill_replans(data.get("replan_requests") or [])
        self._sync_actions()

    # -------------------------------------------------------------- filling
    @staticmethod
    def _fill_rows(table: QTableWidget, rows: List[List[str]]) -> None:
        table.setRowCount(0)
        for values in rows:
            row = table.rowCount()
            table.insertRow(row)
            for column, value in enumerate(values):
                cell = QTableWidgetItem(value)
                cell.setToolTip(value)
                table.setItem(row, column, cell)

    def _fill_proposals(self, proposals: List[Dict[str, Any]]) -> None:
        rows = []
        for item in reversed(proposals):
            summary = _plain(item.get("summary"))
            if item.get("failure_reason"):
                summary = f"{summary} (hata: {_plain(item['failure_reason'])})".strip()
            if item.get("warnings"):
                summary = f"{summary} · uyarılar: {', '.join(_plain(w) for w in item['warnings'])}"
            rows.append([
                str(item.get("plan_id") or ""),
                _plain(item.get("planner")),
                str(item.get("status") or "-"),
                str(item.get("decision") or "karar yok"),
                f"%{float(item.get('confidence') or 0.0) * 100:.0f}",
                f"{int(item.get('node_count') or 0)} / {int(item.get('edge_count') or 0)}",
                summary,
            ])
        self._fill_rows(self.proposals_table, rows)

    def _fill_versions(self, versions: List[Dict[str, Any]]) -> None:
        self.versions_tree.clear()
        for version in reversed(versions):
            status = _status_label(EXECUTION_STATUS_LABELS, version.get("execution_status"))
            if version.get("policy_stale"):
                status += " · politika değişti"
            if version.get("failure_reason"):
                status += f" · {_plain(version['failure_reason'])}"
            top = QTreeWidgetItem([
                f"v{int(version.get('version') or 0)} — {_plain(version.get('summary')) or version.get('version_id')}",
                status,
                "",
                f"{int(version.get('node_count') or 0)} düğüm",
            ])
            top.setToolTip(0, str(version.get("version_id") or ""))
            top.setData(0, VERSION_ROLE, str(version.get("version_id") or ""))
            for node in version.get("nodes") or []:
                task_id = str(node.get("task_id") or "")
                child = QTreeWidgetItem([
                    _plain(node.get("title")) or str(node.get("node_key") or ""),
                    str(node.get("derived_status") or "-"),
                    task_id or "-",
                    ", ".join(_plain(dep) for dep in node.get("depends_on") or []) or "kök",
                ])
                if task_id:
                    child.setData(0, Qt.UserRole, task_id)
                top.addChild(child)
            if int(version.get("node_count") or 0) > len(version.get("nodes") or []):
                note = QTreeWidgetItem(["… diğer düğümler gösterilmiyor", "", "", ""])
                note.setForeground(0, self.palette().placeholderText())
                top.addChild(note)
            self.versions_tree.addTopLevelItem(top)
        if self.versions_tree.topLevelItemCount():
            self.versions_tree.topLevelItem(0).setExpanded(True)

    def _fill_comparisons(self, comparisons: List[Dict[str, Any]]) -> None:
        rows = [
            [
                str(item.get("comparison_id") or ""),
                f"{item.get('from_version') or '-'} → {item.get('to_proposal_id') or '-'}",
                str(item.get("impact") or "none"),
                f"+{int(item.get('added_nodes') or 0)} / -{int(item.get('removed_nodes') or 0)} / ~{int(item.get('modified_nodes') or 0)}",
                f"+{int(item.get('added_edges') or 0)} / -{int(item.get('removed_edges') or 0)}",
                str(int(item.get("capability_changes") or 0)),
                str(int(item.get("accepted_node_changes") or 0)),
            ]
            for item in reversed(comparisons)
        ]
        self._fill_rows(self.comparisons_table, rows)

    def _fill_replans(self, replans: List[Dict[str, Any]]) -> None:
        rows = [
            [
                str(item.get("request_id") or ""),
                str(item.get("source_plan_version") or "")
                + ("" if item.get("source_is_current") else " (güncel değil)"),
                _plain(item.get("requested_by")),
                _plain(item.get("reason")),
                str(item.get("created_at") or "-"),
                ", ".join(str(plan) for plan in item.get("generated_plan_ids") or []) or "yok",
            ]
            for item in reversed(replans)
        ]
        self._fill_rows(self.replans_table, rows)

    def _on_version_item_activated(self, item: QTreeWidgetItem, _column: int) -> None:
        task_id = item.data(0, Qt.UserRole)
        if task_id:
            self.task_selected.emit(str(task_id))

    # --------------------------------------------------------------- states
    def _clear_detail(self) -> None:
        self._summary = {}
        self.lbl_goal_header.setText("Bir hedef seçin.")
        self.lbl_goal_meta.setText("")
        self.txt_objective.setPlainText("")
        for table in (self.proposals_table, self.comparisons_table, self.replans_table):
            table.setRowCount(0)
        self.versions_tree.clear()
        self._sync_actions()

    def _show_no_project(self) -> None:
        self.lbl_project.setText("Proje seçilmedi")
        self.lbl_status.setText("Hedefleri görmek için üst çubuktan bir proje seçin.")
        self.btn_refresh.setEnabled(False)
        self._can_create = False
        self._sync_actions()

    # -------------------------------------------------------------- actions
    def _selected_replan(self) -> Optional[Dict[str, Any]]:
        row = self.replans_table.currentRow()
        if row < 0 or not self.replans_table.selectedItems():
            return None
        cell = self.replans_table.item(row, 0)
        request_id = cell.text() if cell else ""
        for item in self._summary.get("replan_requests") or []:
            if str(item.get("request_id") or "") == request_id:
                return item
        return None

    def _selected_version(self) -> Optional[Dict[str, Any]]:
        items = self.versions_tree.selectedItems()
        if not items:
            return None
        item = items[0]
        while item.parent() is not None:
            item = item.parent()
        version_id = item.data(0, VERSION_ROLE)
        for version in self._summary.get("versions") or []:
            if version_id and str(version.get("version_id") or "") == version_id:
                return version
        return None

    def _sync_actions(self) -> None:
        """Offer only what the daemon's flags allow; the daemon still decides."""
        busy = " (başka bir işlem sürüyor)" if self._busy else ""
        can_create = bool(self.project) and self._can_create and not self._busy
        self.btn_new_goal.setEnabled(can_create)
        self.btn_new_goal.setToolTip(
            "Bu projede yeni hedef oluştur" if can_create
            else "Hedef oluşturma yetkiniz yok veya proje seçilmedi" + busy
        )
        shown = bool(self._summary) and self._summary.get("goal_id") == self.selected_goal_id
        planners = list(self._summary.get("planners") or []) if shown else []
        can_generate = shown and bool(self._summary.get("can_generate")) and bool(planners) and not self._busy
        self.btn_generate_plan.setEnabled(can_generate)
        self.btn_generate_plan.setToolTip(
            "Seçili hedef için planlayıcıyla yeni plan teklifi üret" if can_generate
            else "Plan üretme yetkiniz yok, etkin planlayıcı yok veya hedef seçilmedi" + busy
        )
        request = self._selected_replan() if shown else None
        can_replan = can_generate and bool(request and request.get("source_is_current"))
        self.btn_generate_replan.setEnabled(can_replan)
        self.btn_generate_replan.setToolTip(
            "Seçili revizyon isteği için plan teklifi üret" if can_replan
            else "Revizyon istekleri sekmesinde, kaynağı güncel sürüm olan bir istek seçin" + busy
        )
        version = self._selected_version() if shown else None
        can_execute = shown and bool(self._summary.get("can_execute"))
        can_activate = bool(version and version.get("can_activate")) and not self._busy
        self.btn_activate.setEnabled(can_activate)
        if can_activate:
            tip = "Onaylı sürümün düğümlerini göreve dönüştür"
        elif not can_execute:
            tip = "Plan aktivasyonu yalnız PLAN_EXECUTE yetkili operatöre açık"
        elif version is None:
            tip = "Sürümler sekmesinden bir sürüm seçin"
        else:
            tip = "Yalnız onaylı ve henüz aktive edilmemiş sürüm aktive edilebilir"
        self.btn_activate.setToolTip(tip + busy)
        can_cancel = bool(version and version.get("can_cancel")) and not self._busy
        self.btn_cancel_plan.setEnabled(can_cancel)
        if can_cancel:
            tip = "Bu sürümün planını iptal et"
        elif not can_execute:
            tip = "Plan iptali yalnız PLAN_EXECUTE yetkili operatöre açık"
        elif version is None:
            tip = "Sürümler sekmesinden bir sürüm seçin"
        elif int(version.get("active_node_count") or 0):
            tip = f"{int(version['active_node_count'])} düğüm çalışıyor; önce bitmeleri gerekir"
        else:
            tip = "Yalnız onaylı, aktif veya engelli sürüm iptal edilebilir"
        self.btn_cancel_plan.setToolTip(tip + busy)

    def _show_action_error(self, title: str, message: str) -> None:
        QMessageBox.critical(self, title, f"İşlem başarısız:\n{_plain(message)}")

    def _run_action(self, label: str, fn, on_done, error_title: str) -> None:
        self._busy = True
        self._sync_actions()
        self.lbl_status.setText(label)
        worker = AsyncWorker(fn)

        def finish():
            self._busy = False
            self._sync_actions()

        def done(result):
            finish()
            on_done(result)

        def failed(message, _trace):
            finish()
            self.lbl_status.setText("")
            self._show_action_error(error_title, message)

        worker.signals.result.connect(done)
        worker.signals.error.connect(failed)
        self.thread_pool.start(worker)

    def _create_goal(self) -> None:
        project = self.project
        if not project or not self._can_create or self._busy:
            return
        dialog = CreateGoalDialog(project, self)
        if dialog.exec() != QDialog.Accepted:
            return
        title, description = dialog.get_values()

        def created(result):
            if project != self.project:
                return
            goal_id = result.get("goal_id") if isinstance(result, dict) else None
            if goal_id:
                self.selected_goal_id = str(goal_id)
            self.refresh()

        self._run_action(
            "Hedef oluşturuluyor…",
            lambda: self.client.create_goal(project, title, description),
            created,
            "Hedef Oluşturulamadı",
        )

    def _activate_version(self) -> None:
        self._execute_version("activate")

    def _cancel_version(self) -> None:
        self._execute_version("cancel")

    def _execute_version(self, action: str) -> None:
        project, goal_id, summary = self.project, self.selected_goal_id, self._summary
        if not (project and goal_id and summary.get("goal_id") == goal_id) or self._busy:
            return
        version = self._selected_version()
        flag = "can_activate" if action == "activate" else "can_cancel"
        if not (version and version.get(flag)):
            return
        version_id = str(version.get("version_id"))
        context = (
            f"Hedef: {_plain(summary.get('title')) or goal_id}\n"
            f"Sürüm: v{int(version.get('version') or 0)} ({version_id})\n"
            f"Düğüm sayısı: {int(version.get('node_count') or 0)}"
        )
        dialog = PlanExecutionConfirmDialog(action, context, self)
        if dialog.exec() != QDialog.Accepted:
            return
        if action == "activate":
            call = lambda: self.client.activate_plan(project, goal_id, version_id)  # noqa: E731
            done_text, busy_text, error_title = (
                "Sürüm aktive edildi; görevler oluşturuldu.", "Sürüm aktive ediliyor…", "Aktivasyon Başarısız"
            )
        else:
            call = lambda: self.client.cancel_plan(project, goal_id, version_id)  # noqa: E731
            done_text, busy_text, error_title = (
                "Plan iptal edildi.", "Plan iptal ediliyor…", "Plan İptali Başarısız"
            )

        def finished(result):
            if project != self.project:
                return
            status = result.get("status") if isinstance(result, dict) else None
            # The goal's own status changes too, so reload the list (it reselects the goal).
            self._notice = f"{done_text} Yürütme durumu: {_status_label(EXECUTION_STATUS_LABELS, status)}"
            self.refresh()

        self._run_action(busy_text, call, finished, error_title)

    def _generate_plan(self) -> None:
        self._start_generation(replan=False)

    def _generate_replan(self) -> None:
        self._start_generation(replan=True)

    def _start_generation(self, *, replan: bool) -> None:
        project, goal_id, summary = self.project, self.selected_goal_id, self._summary
        if not (project and goal_id and summary.get("goal_id") == goal_id) or self._busy:
            return
        request = self._selected_replan() if replan else None
        if not (summary.get("can_generate") and summary.get("planners")):
            return
        if replan and not (request and request.get("source_is_current")):
            return
        context = f"Hedef: {_plain(summary.get('title')) or goal_id}"
        if request:
            context += f"\nRevizyon isteği: {request.get('request_id')}\nGerekçe: {_plain(request.get('reason'))}"
        dialog = GeneratePlanDialog(context, summary.get("planners") or [], self, replan=replan)
        if dialog.exec() != QDialog.Accepted or not dialog.get_planner():
            return
        planner = dialog.get_planner()
        if request:
            request_id = str(request.get("request_id"))
            call = lambda: self.client.generate_replan(project, goal_id, request_id, planner)  # noqa: E731
        else:
            call = lambda: self.client.generate_plan(project, goal_id, planner)  # noqa: E731

        def generated(result):
            if project != self.project:
                return
            status = result.get("status") if isinstance(result, dict) else None
            if status == "failed":
                self.lbl_status.setText(
                    f"Planlayıcı geçerli bir plan üretemedi: {_plain(result.get('failure_reason')) or '-'}"
                )
            else:
                self.lbl_status.setText("Plan teklifi üretildi; onay için Teklifler sekmesine bakın.")
            if goal_id == self.selected_goal_id:
                self._load_summary(project, goal_id)

        self._run_action(
            "Plan üretiliyor… (planlayıcı çalışıyor, birkaç dakika sürebilir)",
            call,
            generated,
            "Plan Üretilemedi",
        )
