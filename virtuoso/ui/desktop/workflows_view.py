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

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        # 1. Top Workflow Header Bar
        top_bar = QFrame(self)
        top_bar.setStyleSheet("background-color: #111827; border: 1px solid #1f2937; border-radius: 8px; padding: 6px 12px;")
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(4, 4, 4, 4)

        self.lbl_title = QLabel("<b>⚡ İŞ AKIŞLARI VE GÖREV BAĞIMLILIKLARI (DAG)</b>", self)
        top_layout.addWidget(self.lbl_title)

        top_layout.addSpacing(20)
        self.lbl_goal_info = QLabel("Hedef / Plan: Seçili proje grafiği", self)
        self.lbl_goal_info.setStyleSheet("color: #94a3b8;")
        top_layout.addWidget(self.lbl_goal_info)

        top_layout.addStretch()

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

        self.btn_refresh = QPushButton("⟳ Grafiği Yenile", self)
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)
        top_layout.addWidget(self.btn_refresh)

        layout.addWidget(top_bar)

        # 2. DAG Panel Container
        # The dag_panel is placed in the center
        layout.addWidget(self.dag_panel, 1)

    def set_plan_actions_enabled(self, can_approve: bool, can_replan: bool, info_text: Optional[str] = None) -> None:
        self.btn_approve_plan.setEnabled(can_approve)
        self.btn_replan.setEnabled(can_replan)
        if info_text:
            self.lbl_goal_info.setText(info_text)
