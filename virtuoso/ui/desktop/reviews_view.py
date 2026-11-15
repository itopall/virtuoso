"""Reviews, Approvals and Protected Publish view for Virtuoso Desktop V2."""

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


class ReviewsView(QWidget):
    """Studio Reviews View unifying PR analysis, advisory reviews, human decisions, and protected publish."""

    accept_requested = Signal()
    rework_requested = Signal()
    reject_requested = Signal()
    publish_requested = Signal()
    refresh_requested = Signal()

    def __init__(self, pr_panel: QWidget, parent=None) -> None:
        super().__init__(parent)
        self.pr_panel = pr_panel
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        # 1. Top Review Decisions Bar
        top_bar = QFrame(self)
        top_bar.setStyleSheet("background-color: #111827; border: 1px solid #1f2937; border-radius: 8px; padding: 6px 12px;")
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(4, 4, 4, 4)

        self.lbl_title = QLabel("<b>🔍 İNCELEME, ONAY VE KORUMALI YAYINLAMA</b>", self)
        top_layout.addWidget(self.lbl_title)

        top_layout.addSpacing(16)
        self.lbl_review_info = QLabel("Görev Seçimi: Bekleniyor", self)
        self.lbl_review_info.setStyleSheet("color: #94a3b8;")
        top_layout.addWidget(self.lbl_review_info)

        top_layout.addStretch()

        self.btn_accept = QPushButton("✓ Kabul Et (Accept)", self)
        self.btn_accept.setStyleSheet("background-color: #059669; color: white; font-weight: bold; padding: 6px 14px;")
        self.btn_accept.setEnabled(False)
        self.btn_accept.clicked.connect(self.accept_requested.emit)
        top_layout.addWidget(self.btn_accept)

        self.btn_rework = QPushButton("↺ Rework İste", self)
        self.btn_rework.setStyleSheet("background-color: #d97706; color: white; font-weight: bold; padding: 6px 14px;")
        self.btn_rework.setEnabled(False)
        self.btn_rework.clicked.connect(self.rework_requested.emit)
        top_layout.addWidget(self.btn_rework)

        self.btn_reject = QPushButton("✕ Reddet", self)
        self.btn_reject.setStyleSheet("background-color: #dc2626; color: white; padding: 6px 14px;")
        self.btn_reject.setEnabled(False)
        self.btn_reject.clicked.connect(self.reject_requested.emit)
        top_layout.addWidget(self.btn_reject)

        self.btn_publish = QPushButton("🚀 Yayınla... (Publish)", self)
        self.btn_publish.setStyleSheet("background-color: #1d4ed8; color: white; font-weight: bold; padding: 6px 14px;")
        self.btn_publish.setEnabled(False)
        self.btn_publish.clicked.connect(self.publish_requested.emit)
        top_layout.addWidget(self.btn_publish)

        layout.addWidget(top_bar)

        # 2. Safety notice banner
        notice = QLabel(
            "<b>ℹ️ Human-in-the-Loop İlkesi:</b> Görevi kabul etmek (Accept) asla hedef dala otomatik yayınlama yapmaz. "
            "Yayınlama işlemi (Publish), bağımsız preflight doğrulaması ve açık operatör onayı gerektirir.",
            self,
        )
        notice.setStyleSheet("background-color: #161e2e; color: #94a3b8; padding: 6px 10px; border-radius: 4px; font-size: 11px;")
        layout.addWidget(notice)

        # 3. PR & Review Panel embedded
        layout.addWidget(self.pr_panel, 1)

    def set_review_actions_enabled(self, is_review_pending: bool, task_id: Optional[str] = None) -> None:
        self.btn_accept.setEnabled(is_review_pending)
        self.btn_rework.setEnabled(is_review_pending)
        self.btn_reject.setEnabled(is_review_pending)
        self.btn_publish.setEnabled(bool(task_id))
        if task_id:
            status_text = "REVIEW_PENDING (Onay Bekliyor)" if is_review_pending else "Tamamlandı / İncelendi"
            self.lbl_review_info.setText(f"Görev: <b>{task_id}</b> ({status_text})")
        else:
            self.lbl_review_info.setText("Görev Seçimi: Bekleniyor")
