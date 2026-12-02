"""Workflows & Interactive DAG view for Virtuoso Desktop V2."""

from typing import Any, Dict, Optional
from PySide6.QtCore import Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)


class WorkflowsView(QWidget):
    """Studio Workflows View containing visual DAG canvas and plan decisions."""

    task_selected = Signal(str)
    approve_plan_requested = Signal()
    replan_requested = Signal()
    reject_plan_requested = Signal()
    refresh_requested = Signal()

    def __init__(self, dag_panel: QWidget, parent=None) -> None:
        super().__init__(parent)
        self.dag_panel = dag_panel
        self._init_ui()

        # Connect task selected signal
        if hasattr(self.dag_panel, "task_selected"):
            self.dag_panel.task_selected.connect(self.task_selected.emit)
        if hasattr(self.dag_panel, "refresh_requested"):
            self.dag_panel.refresh_requested.connect(self.refresh_requested.emit)

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # 1. Top Workflow Header Bar
        top_bar = QFrame(self)
        top_bar.setStyleSheet("background-color: #111827; border: 1px solid #1f2937; border-radius: 8px; padding: 4px 8px;")
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(4, 4, 4, 4)
        top_layout.setSpacing(6)

        self.lbl_title = QLabel("<b>⚡ İŞ AKIŞLARI (DAG)</b>", self)
        self.lbl_title.setStyleSheet("color: #e2e8f0; font-size: 12px;")
        top_layout.addWidget(self.lbl_title)

        top_layout.addSpacing(10)
        self.lbl_goal_info = QLabel("Hedef / Plan: Seçili proje iş akışı", self)
        self.lbl_goal_info.setStyleSheet("color: #94a3b8; font-size: 11px;")
        top_layout.addWidget(self.lbl_goal_info)

        top_layout.addStretch()

        # Primary Actions
        self.btn_fit = QPushButton("⊡ Sığdır", self)
        self.btn_fit.setToolTip("Tüm grafiği ekrana sığdır")
        self.btn_fit.setStyleSheet("padding: 4px 10px; font-size: 11px; font-weight: 600;")
        self.btn_fit.clicked.connect(self.fit_view)
        top_layout.addWidget(self.btn_fit)

        self.btn_auto_layout = QPushButton("⚡ Otomatik", self)
        self.btn_auto_layout.setToolTip("Düğümleri bağımlılık sırasına göre otomatik hizala")
        self.btn_auto_layout.setStyleSheet("padding: 4px 10px; font-size: 11px; font-weight: 600;")
        self.btn_auto_layout.clicked.connect(self.auto_layout)
        top_layout.addWidget(self.btn_auto_layout)

        # Plan Actions
        self.btn_approve_plan = QPushButton("✓ Onayla", self)
        self.btn_approve_plan.setStyleSheet("background-color: #059669; color: white; font-weight: bold; padding: 4px 10px; font-size: 11px;")
        self.btn_approve_plan.setToolTip("Aktif planı onayla")
        self.btn_approve_plan.setEnabled(False)
        self.btn_approve_plan.clicked.connect(self.approve_plan_requested.emit)
        top_layout.addWidget(self.btn_approve_plan)

        self.btn_replan = QPushButton("↺ Revizyon", self)
        self.btn_replan.setStyleSheet("background-color: #d97706; color: white; font-weight: bold; padding: 4px 10px; font-size: 11px;")
        self.btn_replan.setToolTip("Planda revizyon iste")
        self.btn_replan.setEnabled(False)
        self.btn_replan.clicked.connect(self.replan_requested.emit)
        top_layout.addWidget(self.btn_replan)

        self.btn_refresh = QPushButton("⟳", self)
        self.btn_refresh.setToolTip("İş akışını yenile")
        self.btn_refresh.setStyleSheet("padding: 4px 8px; font-size: 12px; font-weight: bold;")
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)
        top_layout.addWidget(self.btn_refresh)

        # Secondary Actions Overflow Menu
        self.btn_actions_menu = QToolButton(self)
        self.btn_actions_menu.setText("⋮")
        self.btn_actions_menu.setToolTip("Ek eylemler ve seçenekler menüsü")
        self.btn_actions_menu.setPopupMode(QToolButton.InstantPopup)
        self.btn_actions_menu.setStyleSheet("""
            QToolButton {
                background-color: #1e293b;
                color: #94a3b8;
                border: 1px solid #334155;
                border-radius: 4px;
                padding: 4px 8px;
                font-size: 12px;
                font-weight: bold;
            }
            QToolButton:hover {
                background-color: #334155;
                color: #f8fafc;
            }
        """)

        self.actions_menu = QMenu(self.btn_actions_menu)
        self.act_refresh = QAction("⟳ Verileri Yenile", self)
        self.act_refresh.triggered.connect(self.refresh_requested.emit)
        self.actions_menu.addAction(self.act_refresh)

        self.act_auto_layout = QAction("⚡ Otomatik Yerleşim", self)
        self.act_auto_layout.triggered.connect(self.auto_layout)
        self.actions_menu.addAction(self.act_auto_layout)

        self.act_fit = QAction("⊡ Grafiği Ekrana Sığdır", self)
        self.act_fit.triggered.connect(self.fit_view)
        self.actions_menu.addAction(self.act_fit)

        self.actions_menu.addSeparator()

        self.act_approve = QAction("✓ Planı Onayla", self)
        self.act_approve.setEnabled(False)
        self.act_approve.triggered.connect(self.approve_plan_requested.emit)
        self.actions_menu.addAction(self.act_approve)

        self.act_replan = QAction("↺ Plan Revizyonu İste", self)
        self.act_replan.setEnabled(False)
        self.act_replan.triggered.connect(self.replan_requested.emit)
        self.actions_menu.addAction(self.act_replan)

        self.act_reject_plan = QAction("✕ Planı Reddet", self)
        self.act_reject_plan.setEnabled(False)
        self.act_reject_plan.triggered.connect(self.reject_plan_requested.emit)
        self.actions_menu.addAction(self.act_reject_plan)

        self.actions_menu.addSeparator()

        self.act_zoom_in = QAction("＋ Yakınlaştır", self)
        self.act_zoom_in.triggered.connect(lambda: getattr(self.dag_panel, "view", None) and self.dag_panel.view.scale(1.2, 1.2))
        self.actions_menu.addAction(self.act_zoom_in)

        self.act_zoom_out = QAction("－ Uzaklaştır", self)
        self.act_zoom_out.triggered.connect(lambda: getattr(self.dag_panel, "view", None) and self.dag_panel.view.scale(1 / 1.2, 1 / 1.2))
        self.actions_menu.addAction(self.act_zoom_out)

        self.btn_actions_menu.setMenu(self.actions_menu)
        top_layout.addWidget(self.btn_actions_menu)

        layout.addWidget(top_bar)

        # 2. DAG Panel Container
        layout.addWidget(self.dag_panel, 1)

    def set_plan_actions_enabled(self, can_approve: bool, can_replan: bool, info_text: Optional[str] = None) -> None:
        self.btn_approve_plan.setEnabled(can_approve)
        self.btn_replan.setEnabled(can_replan)
        if hasattr(self, "act_approve"):
            self.act_approve.setEnabled(can_approve)
        if hasattr(self, "act_replan"):
            self.act_replan.setEnabled(can_replan)
        if hasattr(self, "act_reject_plan"):
            # A plan that can be approved can be rejected instead.
            self.act_reject_plan.setEnabled(can_approve)
        if info_text:
            self.lbl_goal_info.setText(info_text)

    def set_graph_data(self, graph_data: Dict[str, Any]) -> None:
        if hasattr(self.dag_panel, "set_graph_data"):
            self.dag_panel.set_graph_data(graph_data)

    def select_node(self, task_id: str) -> None:
        if hasattr(self.dag_panel, "select_node"):
            self.dag_panel.select_node(task_id)

    def fit_view(self) -> None:
        if hasattr(self.dag_panel, "fit_view"):
            self.dag_panel.fit_view()

    def auto_layout(self) -> None:
        if hasattr(self.dag_panel, "auto_layout"):
            self.dag_panel.auto_layout()
