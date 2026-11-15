"""Agent Fleet and Canonical Sessions view for Virtuoso Desktop V2."""

from typing import Any, Dict, List, Optional
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class AgentCard(QFrame):
    """Card displaying agent status, role, capabilities and priority."""

    def __init__(
        self,
        name: str,
        role: str,
        capabilities: str,
        priority: int,
        badge_color: str = "#38bdf8",
        parent=None,
    ):
        super().__init__(parent)
        self.setStyleSheet(f"""
            QFrame {{
                background-color: #161e2e;
                border: 1px solid #243047;
                border-radius: 8px;
                padding: 10px;
            }}
            QFrame:hover {{
                border-color: {badge_color};
            }}
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(4)

        header = QHBoxLayout()
        lbl_name = QLabel(f"<b>🤖 {name}</b>", self)
        lbl_name.setStyleSheet("font-size: 14px; color: #f8fafc;")
        header.addWidget(lbl_name)

        header.addStretch()

        self.lbl_status = QLabel("● HAZIR", self)
        self.lbl_status.setStyleSheet("font-size: 11px; font-weight: bold; color: #10b981;")
        header.addWidget(self.lbl_status)
        layout.addLayout(header)

        lbl_role = QLabel(f"<b>Rol:</b> {role}", self)
        lbl_role.setStyleSheet("color: #cbd5e1; font-size: 12px;")
        layout.addWidget(lbl_role)

        lbl_caps = QLabel(f"<b>Yetenekler:</b> {capabilities}", self)
        lbl_caps.setStyleSheet("color: #94a3b8; font-size: 11px;")
        layout.addWidget(lbl_caps)

        lbl_prio = QLabel(f"<b>Öncelik:</b> {priority} | <b>Deterministik Yönlendirme:</b> Etkin", self)
        lbl_prio.setStyleSheet("color: #64748b; font-size: 11px;")
        layout.addWidget(lbl_prio)


class AgentsView(QWidget):
    """Studio Agents View showing agent fleet status and canonical session telemetry."""

    task_selected = Signal(str)

    def __init__(self, sessions_panel: QWidget, parent=None) -> None:
        super().__init__(parent)
        self.sessions_panel = sessions_panel
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        # 1. Agent Fleet Overview
        fleet_title = QLabel("<b>🤖 VİRTÜÖZ AJAN FİLOSU (AGENT FLEET)</b>", self)
        layout.addWidget(fleet_title)

        grid = QGridLayout()
        grid.setSpacing(10)

        self.card_codex = AgentCard(
            "codex",
            "Kod Değiştirme ve Uygulama",
            "code.modify, test.write, refactor",
            priority=50,
            badge_color="#38bdf8",
        )
        self.card_claude = AgentCard(
            "claude-code",
            "Mimari İnceleme ve Güvenlik Denetimi",
            "code.modify, review.advisory, analysis",
            priority=60,
            badge_color="#a855f7",
        )
        self.card_antigravity = AgentCard(
            "antigravity",
            "Üst Düzey Planlama ve Görev Ayrıştırma",
            "plan.decompose, orchestrate, verify",
            priority=40,
            badge_color="#10b981",
        )

        grid.addWidget(self.card_codex, 0, 0)
        grid.addWidget(self.card_claude, 0, 1)
        grid.addWidget(self.card_antigravity, 0, 2)
        layout.addLayout(grid)

        # 2. Sessions telemetry panel embedded
        layout.addWidget(self.sessions_panel, 1)
