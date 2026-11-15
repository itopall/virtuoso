"""Workflows & Interactive DAG view for Virtuoso Desktop V2."""

from typing import Any, Dict, Optional
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class WorkflowsView(QWidget):
    """Studio Workflows View containing visual DAG canvas and plan decisions."""

    task_selected = Signal(str)
    approve_plan_requested = Signal()
    replan_requested = Signal()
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
        top_bar.setStyleSheet("background-color: #111827; border: 1px solid #1f2937; border-radius: 8px; padding: 6px 12px;")
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(4, 4, 4, 4)
        top_layout.setSpacing(8)

        self.lbl_title = QLabel("<b>⚡ İŞ AKIŞLARI VE GÖREV BAĞIMLILIKLARI (DAG)</b>", self)
        top_layout.addWidget(self.lbl_title)

        top_layout.addSpacing(15)
        self.lbl_goal_info = QLabel("Hedef / Plan: Seçili proje iş akışı", self)
        self.lbl_goal_info.setStyleSheet("color: #94a3b8; font-size: 11px;")
        top_layout.addWidget(self.lbl_goal_info)

        top_layout.addStretch()

        self.btn_auto_layout = QPushButton("⚡ Otomatik Yerleşim", self)
        self.btn_auto_layout.setToolTip("Düğümleri bağımlılık sırasına göre otomatik hizala")
        self.btn_auto_layout.clicked.connect(self.auto_layout)
        top_layout.addWidget(self.btn_auto_layout)

        self.btn_fit = QPushButton("⊡ Sığdır", self)
        self.btn_fit.setToolTip("Tüm grafiği ekrana sığdır")
        self.btn_fit.clicked.connect(self.fit_view)
        top_layout.addWidget(self.btn_fit)

        self.btn_approve_plan = QPushButton("✓ Planı Onayla", self)
        self.btn_approve_plan.setStyleSheet("background-color: #059669; color: white; font-weight: bold; padding: 5px 12px;")
        self.btn_approve_plan.setEnabled(False)
        self.btn_approve_plan.clicked.connect(self.approve_plan_requested.emit)
        top_layout.addWidget(self.btn_approve_plan)

        self.btn_replan = QPushButton("↺ Revizyon İste", self)
        self.btn_replan.setStyleSheet("background-color: #d97706; color: white; font-weight: bold; padding: 5px 12px;")
        self.btn_replan.setEnabled(False)
        self.btn_replan.clicked.connect(self.replan_requested.emit)
        top_layout.addWidget(self.btn_replan)

        self.btn_refresh = QPushButton("⟳ Yenile", self)
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)
        top_layout.addWidget(self.btn_refresh)

        layout.addWidget(top_bar)

        # 2. DAG Panel Container
        layout.addWidget(self.dag_panel, 1)

    def set_plan_actions_enabled(self, can_approve: bool, can_replan: bool, info_text: Optional[str] = None) -> None:
        self.btn_approve_plan.setEnabled(can_approve)
        self.btn_replan.setEnabled(can_replan)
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
