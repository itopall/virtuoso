"""Studio Dashboard view for Virtuoso Desktop V2."""

from typing import Any, Dict, List, Optional
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


class StatCard(QFrame):
    """Single compact metric card: Title + Value + Short description. No inner boxes."""

    def __init__(self, title: str, initial_value: str = "0", subtitle: str = "", border_color: str = "#243047", parent=None):
        super().__init__(parent)
        self.setObjectName("StatCard")
        self.setProperty("class", "StatCard")
        self.setStyleSheet(f"""
            QFrame#StatCard {{
                background-color: #111827;
                border: 1px solid {border_color};
                border-radius: 8px;
            }}
            QFrame#StatCard:hover {{
                border-color: #38bdf8;
                background-color: #162238;
            }}
            QFrame#StatCard QLabel, QLabel {{
                border: none;
                background: transparent;
                padding: 0px;
                margin: 0px;
            }}
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(2)

        self.lbl_title = QLabel(title.upper(), self)
        self.lbl_title.setStyleSheet("font-size: 11px; font-weight: 700; color: #94a3b8; letter-spacing: 0.5px; border: none; background: transparent;")
        layout.addWidget(self.lbl_title)

        self.lbl_value = QLabel(initial_value, self)
        self.lbl_value.setStyleSheet("font-size: 22px; font-weight: 800; color: #f8fafc; border: none; background: transparent;")
        layout.addWidget(self.lbl_value)

        self.lbl_subtitle = QLabel(subtitle, self)
        self.lbl_subtitle.setStyleSheet("font-size: 11px; color: #64748b; border: none; background: transparent;")
        layout.addWidget(self.lbl_subtitle)

    def set_value(self, value: str, subtitle: Optional[str] = None) -> None:
        self.lbl_value.setText(str(value))
        if subtitle is not None:
            self.lbl_subtitle.setText(str(subtitle))


class DashboardView(QWidget):
    """Overview dashboard displaying studio metrics, recent tasks, and system health."""

    navigate_requested = Signal(str)  # "projects", "workflows", "agents", "reviews", "settings"
    task_selected = Signal(str)       # task_id
    new_task_requested = Signal()
    issues_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.tasks: List[Dict[str, Any]] = []
        self._init_ui()

    def _init_ui(self) -> None:
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(12, 12, 12, 12)
        main_layout.setSpacing(14)

        # 1. Top Welcome & Quick Actions Bar
        top_bar = QHBoxLayout()
        welcome_lbl = QLabel(
            "<h2 style='margin:0; color:#f8fafc;'>🎼 Virtuoso AI Orchestration Studio</h2>"
            "<span style='color:#94a3b8; font-size:12px;'>Masaüstü Shell V2 · Dağıtık Ajan & Süreç Kontrol Merkezi</span>"
        )
        top_bar.addWidget(welcome_lbl)
        top_bar.addStretch()

        self.btn_new_task = QPushButton("＋ Yeni Görev Başlat", self)
        self.btn_new_task.setStyleSheet("background-color: #0284c7; color: white; font-weight: bold; padding: 8px 16px; border-radius: 6px;")
        self.btn_new_task.clicked.connect(self.new_task_requested.emit)
        top_bar.addWidget(self.btn_new_task)

        main_layout.addLayout(top_bar)

        # 2. Metric Stat Cards Grid
        metrics_grid = QGridLayout()
        metrics_grid.setSpacing(10)

        self.card_projects = StatCard("Projeler", "0", "Aktif Çalışma Alanları", border_color="#334155")
        self.card_tasks = StatCard("Toplam Görev", "0", "Kayıtlı Görevler", border_color="#334155")
        self.card_pending_reviews = StatCard("Onay Bekleyen", "0", "İnceleme Gerektiren", border_color="#d97706")
        self.card_running = StatCard("Çalışan", "0", "Ajan Yürütmesinde", border_color="#0284c7")
        self.card_succeeded = StatCard("Başarılı", "0", "Tamamlandı / Kabul", border_color="#059669")
        self.card_supervisor = StatCard("Supervisor", "OFFLINE", "Heartbeat bekleniyor", border_color="#334155")

        metrics_grid.addWidget(self.card_projects, 0, 0)
        metrics_grid.addWidget(self.card_tasks, 0, 1)
        metrics_grid.addWidget(self.card_pending_reviews, 0, 2)
        metrics_grid.addWidget(self.card_running, 0, 3)
        metrics_grid.addWidget(self.card_succeeded, 0, 4)
        metrics_grid.addWidget(self.card_supervisor, 0, 5)

        main_layout.addLayout(metrics_grid)

        # 3. Main Splitter: Left (Recent Tasks) / Right (Studio Health & Quick Links)
        splitter = QSplitter(Qt.Horizontal, self)
        splitter.setChildrenCollapsible(False)

        # --- Left Panel: Recent Tasks Table ---
        left_frame = QFrame(self)
        left_frame.setStyleSheet("background-color: #111827; border: 1px solid #1f2937; border-radius: 8px;")
        left_layout = QVBoxLayout(left_frame)
        left_layout.setContentsMargins(10, 10, 10, 10)
        left_layout.setSpacing(8)

        table_header = QHBoxLayout()
        table_header.addWidget(QLabel("<b>📋 SON ORKESTRE EDİLEN GÖREVLER</b>", self))
        table_header.addStretch()

        btn_view_all = QPushButton("Tüm Görevleri Gör →", self)
        btn_view_all.setStyleSheet("background: transparent; color: #38bdf8; border: none; font-weight: bold;")
        btn_view_all.clicked.connect(lambda: self.navigate_requested.emit("projects"))
        table_header.addWidget(btn_view_all)

        left_layout.addLayout(table_header)

        self.tasks_table = QTableWidget(self)
        self.tasks_table.setColumnCount(6)
        self.tasks_table.setHorizontalHeaderLabels(["Proje", "Görev ID", "Durum", "Ajan", "Attempt", "İşlem"])
        header = self.tasks_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.Interactive)
        header.setSectionResizeMode(3, QHeaderView.Interactive)
        header.setSectionResizeMode(4, QHeaderView.Interactive)
        header.setSectionResizeMode(5, QHeaderView.Interactive)
        self.tasks_table.setColumnWidth(0, 140)
        self.tasks_table.setColumnWidth(2, 130)
        self.tasks_table.setColumnWidth(3, 95)
        self.tasks_table.setColumnWidth(4, 75)
        self.tasks_table.setColumnWidth(5, 75)
        self.tasks_table.verticalHeader().setDefaultSectionSize(34)
        self.tasks_table.verticalHeader().setVisible(False)
        self.tasks_table.setAlternatingRowColors(True)
        self.tasks_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.tasks_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.tasks_table.cellDoubleClicked.connect(self._on_table_double_clicked)
        left_layout.addWidget(self.tasks_table)

        splitter.addWidget(left_frame)

        # --- Right Panel: Studio Quick Navigation & Daemon Health ---
        right_frame = QFrame(self)
        right_frame.setStyleSheet("background-color: #111827; border: 1px solid #1f2937; border-radius: 8px;")
        right_layout = QVBoxLayout(right_frame)
        right_layout.setContentsMargins(12, 12, 12, 12)
        right_layout.setSpacing(10)

        right_layout.addWidget(QLabel("<b>🛡️ SİSTEM VE SERVİS DURUMU</b>", self))

        self.lbl_system_info = QLabel(
            "<b>Daemon:</b> Bağlantı kuruluyor...<br>"
            "<b>Principal:</b> -<br>"
            "<b>Supervisor PID:</b> -<br>"
            "<b>Outbox:</b> 0 bekleyen olay<br>",
            self,
        )
        self.lbl_system_info.setWordWrap(True)
        self.lbl_system_info.setStyleSheet("background-color: #161e2e; padding: 10px; border-radius: 6px; color: #cbd5e1; line-height: 1.4;")
        right_layout.addWidget(self.lbl_system_info)

        right_layout.addSpacing(6)
        right_layout.addWidget(QLabel("<b>⚡ HIZLI MODÜL GEÇİŞİ</b>", self))

        # Nav shortcut cards
        btn_nav_workflows = QPushButton("⚡ İş Akışları (Visual DAG)", self)
        btn_nav_workflows.clicked.connect(lambda: self.navigate_requested.emit("workflows"))
        right_layout.addWidget(btn_nav_workflows)

        btn_nav_agents = QPushButton("🤖 Ajan Filosu && Oturumlar", self)
        btn_nav_agents.clicked.connect(lambda: self.navigate_requested.emit("agents"))
        right_layout.addWidget(btn_nav_agents)

        btn_nav_reviews = QPushButton("🔍 İnceleme && Onay Merkezi", self)
        btn_nav_reviews.clicked.connect(lambda: self.navigate_requested.emit("reviews"))
        right_layout.addWidget(btn_nav_reviews)

        btn_nav_settings = QPushButton("⚙️ Sistem Ayarları && Bağlantı", self)
        btn_nav_settings.clicked.connect(lambda: self.navigate_requested.emit("settings"))
        right_layout.addWidget(btn_nav_settings)

        self.btn_runtime_issues = QPushButton("🩺 Çalışma Zamanı Sorunları", self)
        self.btn_runtime_issues.setToolTip("Daemon'un kaydettiği okunamayan kayıtlar ve bekleyen teslimatlar.")
        self.btn_runtime_issues.clicked.connect(self.issues_requested.emit)
        right_layout.addWidget(self.btn_runtime_issues)

        right_layout.addStretch()
        splitter.addWidget(right_frame)

        splitter.setSizes([640, 360])
        main_layout.addWidget(splitter)

    def _on_table_double_clicked(self, row: int, col: int) -> None:
        item = self.tasks_table.item(row, 1)
        if item:
            task_id = item.text()
            self.task_selected.emit(task_id)
            self.navigate_requested.emit("projects")

    def update_data(
        self,
        projects: List[str],
        tasks: List[Dict[str, Any]],
        supervisor: Optional[Dict[str, Any]] = None,
        outbox: Optional[Dict[str, Any]] = None,
        health: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.tasks = tasks

        # Count stats
        total_projects = len(projects)
        total_tasks = len(tasks)
        pending_reviews = 0
        running_tasks = 0
        succeeded_tasks = 0

        for t in tasks:
            st = t.get("state", t)
            status = str(st.get("status") or "").lower()
            if "review" in status:
                pending_reviews += 1
            elif "running" in status or "in_progress" in status:
                running_tasks += 1
            elif "succeeded" in status or "accepted" in status or "completed" in status:
                succeeded_tasks += 1

        self.card_projects.set_value(str(total_projects), f"{total_projects} Proje Kayıtlı")
        self.card_tasks.set_value(str(total_tasks), f"{total_tasks} Görev Bulunuyor")
        self.card_pending_reviews.set_value(str(pending_reviews), "Operatör Kararı Bekliyor")
        self.card_running.set_value(str(running_tasks), "Ajanlar Yürütüyor")
        self.card_succeeded.set_value(str(succeeded_tasks), "Başarıyla Tamamlandı")

        # Supervisor: a missing or failed /supervisor response is unknown, never healthy.
        sup_state = "BİLİNMİYOR"
        sup_pid = "-"
        if supervisor and isinstance(supervisor, dict):
            sup_state = str(supervisor.get("state", "offline")).upper()
            sup_pid = str(supervisor.get("pid") or "-")
            self.card_supervisor.set_value(sup_state, f"PID: {sup_pid}")
        else:
            self.card_supervisor.set_value(sup_state, "Supervisor durumu alınamadı")
        sup_color = "#10b981" if sup_state == "ACTIVE" else "#f59e0b"

        # System info box
        principal = (health or {}).get("principal", "operator:local")
        service_name = (health or {}).get("service", "virtuoso-daemon")
        outbox_pending = 0
        outbox_failed = 0
        if outbox and isinstance(outbox, dict):
            health_sub = outbox.get("health", {})
            outbox_pending = health_sub.get("pending_events", 0)
            outbox_failed = health_sub.get("failed_deliveries", 0)

        self.lbl_system_info.setText(
            f"<b>Servis:</b> {service_name} (Çevrimiçi)<br>"
            f"<b>Yetkili:</b> <code>{principal}</code><br>"
            f"<b>Supervisor:</b> <span style='color:{sup_color};font-weight:bold;'>{sup_state}</span> (PID {sup_pid})<br>"
            f"<b>Outbox Olayları:</b> {outbox_pending} bekleyen, {outbox_failed} başarısız<br>"
            f"<b>Aktif Proje Havuzu:</b> {total_projects} proje"
        )

        # Populate Recent Tasks Table (up to 30 tasks)
        self.tasks_table.setRowCount(0)
        recent_tasks = tasks[:30]
        self.tasks_table.setRowCount(len(recent_tasks))

        for row_idx, t in enumerate(recent_tasks):
            st = t.get("state", t)
            proj = str(st.get("project") or "-")
            task_id = str(st.get("id") or "-")
            status = str(st.get("status") or "queued").upper()
            agent = str(st.get("agent") or st.get("requested_agent") or "-")
            attempt = str(st.get("attempt", 0))

            item_proj = QTableWidgetItem(proj)
            item_id = QTableWidgetItem(task_id)
            item_status = QTableWidgetItem(status)
            item_agent = QTableWidgetItem(agent)
            item_attempt = QTableWidgetItem(attempt)

            # Color badge for status
            if "REVIEW" in status:
                item_status.setForeground(QColor("#f59e0b"))
            elif "SUCCEED" in status or "ACCEPT" in status or "COMPLETED" in status:
                item_status.setForeground(QColor("#10b981"))
            elif "FAIL" in status or "ERROR" in status:
                item_status.setForeground(QColor("#ef4444"))
            elif "RUN" in status:
                item_status.setForeground(QColor("#38bdf8"))
            else:
                item_status.setForeground(QColor("#94a3b8"))

            self.tasks_table.setItem(row_idx, 0, item_proj)
            self.tasks_table.setItem(row_idx, 1, item_id)
            self.tasks_table.setItem(row_idx, 2, item_status)
            self.tasks_table.setItem(row_idx, 3, item_agent)
            self.tasks_table.setItem(row_idx, 4, item_attempt)

            btn_open = QPushButton("Aç", self)
            btn_open.setMaximumHeight(24)
            btn_open.clicked.connect(lambda checked=False, tid=task_id: self._on_inspect_clicked(tid))
            self.tasks_table.setCellWidget(row_idx, 5, btn_open)

    def _on_inspect_clicked(self, task_id: str) -> None:
        self.task_selected.emit(task_id)
        self.navigate_requested.emit("projects")
