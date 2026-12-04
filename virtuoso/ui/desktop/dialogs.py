"""Dialogs for Virtuoso Desktop: Rework and Protected Publish."""

import html
import os
from typing import Optional
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.core.delegation import DelegationLimits
from virtuoso.core.task_redaction import redact_task_text

from .api_client import (
    ATTACHMENT_READ_LIMIT_BYTES,
    GOAL_DESCRIPTION_MAX_CHARS,
    GOAL_TITLE_MAX_CHARS,
    ISSUE_RESOLVE_REASON_MAX_CHARS,
    ApiError,
    DaemonConnectionError,
    DesktopApiClient,
)


class ReworkDialog(QDialog):
    """Dialog for requesting rework with a mandatory human reason."""

    def __init__(self, task_id: str, parent=None) -> None:
        super().__init__(parent)
        self.task_id = task_id
        self.setWindowTitle(f"Yeniden Çalışma İste (Rework) - {task_id}")
        self.setMinimumWidth(450)
        self.setMinimumHeight(250)

        layout = QVBoxLayout(self)

        info_label = QLabel(
            f"<b>Görev:</b> {task_id}<br>"
            "Lütfen ajanın yeniden çalışırken dikkate alması gereken gerekçe ve direktifleri giriniz:"
        )
        layout.addWidget(info_label)

        self.reason_text = QPlainTextEdit(self)
        self.reason_text.setPlaceholderText("Örn: Doğrulama testleri eksik, stock.py içinde validation kontrolü eklenmeli...")
        layout.addWidget(self.reason_text)

        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        button_box.button(QDialogButtonBox.Ok).setText("Rework Talebini Gönder")
        button_box.button(QDialogButtonBox.Cancel).setText("İptal")
        button_box.accepted.connect(self._validate_and_accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def _validate_and_accept(self) -> None:
        reason = self.reason_text.toPlainText().strip()
        if not reason:
            QMessageBox.warning(
                self,
                "Eksik Gerekçe",
                "Yeniden çalışma talebi göndermek için geçerli bir gerekçe belirtmelisiniz."
            )
            return
        self.accept()

    def get_reason(self) -> str:
        return self.reason_text.toPlainText().strip()


PLAN_REJECT_REASON_MAX_CHARS = 2000
"""The daemon keeps at most this many characters of a plan decision reason."""


class PlanRejectDialog(QDialog):
    """Reject a generated plan with a mandatory reason (#88).

    The decision is final for this plan: the daemon refuses a second decision
    on the same plan.
    """

    def __init__(self, plan_id: str, goal_id: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Planı Reddet - {plan_id}")
        self.setMinimumWidth(450)
        layout = QVBoxLayout(self)
        info = QLabel(
            f"<b>Plan:</b> {html.escape(plan_id)}<br><b>Hedef:</b> {html.escape(goal_id)}<br><br>"
            "Reddedilen plan onaylanamaz ve aktive edilemez; bu plan için verilen karar "
            "geri alınamaz. Reddetme gerekçesini yazın:",
            self,
        )
        info.setWordWrap(True)
        layout.addWidget(info)
        self.reason_text = QPlainTextEdit(self)
        self.reason_text.setPlaceholderText(
            f"Gerekçe (zorunlu, en fazla {PLAN_REJECT_REASON_MAX_CHARS} karakter)"
        )
        layout.addWidget(self.reason_text)
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        button_box.button(QDialogButtonBox.Ok).setText("Planı Reddet")
        button_box.button(QDialogButtonBox.Cancel).setText("İptal")
        button_box.accepted.connect(self._validate_and_accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def _validate_and_accept(self) -> None:
        reason = self.reason_text.toPlainText().strip()
        if not reason:
            QMessageBox.warning(self, "Eksik Gerekçe", "Planı reddetmek için bir gerekçe yazmalısınız.")
            return
        if len(reason) > PLAN_REJECT_REASON_MAX_CHARS:
            QMessageBox.warning(
                self,
                "Gerekçe Çok Uzun",
                f"Gerekçe en fazla {PLAN_REJECT_REASON_MAX_CHARS} karakter olabilir "
                f"(şu an {len(reason)}).",
            )
            return
        self.accept()

    def get_reason(self) -> str:
        return self.reason_text.toPlainText().strip()


DELEGATION_REASON_MAX_CHARS = 2000
"""The daemon keeps at most this many characters of a delegation decision reason."""

_DELEGATION_LIMITS = DelegationLimits()
DELEGATION_EDIT_TEXT_LIMITS = {
    "title": _DELEGATION_LIMITS.max_title_chars,
    "description": _DELEGATION_LIMITS.max_description_chars,
    "reason": _DELEGATION_LIMITS.max_reason_chars,
}
"""The daemon's own limits for a modified delegation's text fields."""
DELEGATION_EDIT_LISTS = (
    "required_capabilities", "preferred_capabilities", "preferred_roles", "expected_artifact_types",
)
_DELEGATION_FIELD_LABELS = {
    "title": "Başlık",
    "description": "Açıklama",
    "reason": "Öneri gerekçesi",
    "required_capabilities": "Gerekli yetenekler",
    "preferred_capabilities": "Tercih edilen yetenekler",
    "preferred_roles": "Tercih edilen roller",
    "expected_artifact_types": "Beklenen artifact türleri",
}


def _split_names(text: str) -> list:
    return [part.strip() for part in text.split(",") if part.strip()]


class DelegationDecisionDialog(QDialog):
    """Approve, modify-and-approve or reject one proposed delegation (#88).

    ``proposals`` are ``(delegation_id, label)`` pairs of delegations still
    waiting for a decision. ``editable`` maps a delegation id to the daemon's
    redacted, bounded proposal fields; without them a proposal can only be
    approved or rejected as is. Rejection needs a reason; approval creates the
    specialist support task.
    """

    def __init__(self, proposals, parent=None, editable=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Delegasyon Kararı")
        self.setMinimumWidth(520)
        self._editable = {k: v for k, v in (editable or {}).items() if isinstance(v, dict)}
        layout = QVBoxLayout(self)
        info = QLabel(
            "Onay, öneriden bir uzman destek görevi oluşturur; yönlendirme ve yürütme ayrıca işler. "
            "Kararı aynı delegasyon için değiştiremezsiniz.",
            self,
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        form = QFormLayout()
        self.proposal_combo = QComboBox(self)
        for delegation_id, label in proposals:
            self.proposal_combo.addItem(label, delegation_id)
        form.addRow("Delegasyon:", self.proposal_combo)

        decision_row = QHBoxLayout()
        self.approve_radio = QRadioButton("Onayla", self)
        self.modify_radio = QRadioButton("Değiştirerek onayla", self)
        self.reject_radio = QRadioButton("Reddet", self)
        self.approve_radio.setChecked(True)
        decision_row.addWidget(self.approve_radio)
        decision_row.addWidget(self.modify_radio)
        decision_row.addWidget(self.reject_radio)
        decision_row.addStretch()
        form.addRow("Karar:", decision_row)

        self.allow_parent_check = QCheckBox("Üst görevin ajanı da uzman olarak seçilebilsin", self)
        # The theme draws disabled boxes like enabled ones; locked on rejection, it must look so.
        self.allow_parent_check.setStyleSheet("QCheckBox:disabled { color: #64748b; }")
        self.allow_parent_check.setToolTip(
            "Varsayılan olarak uzman, üst görevi yürüten ajandan farklı seçilir. "
            "Proje politikası bunu zorunlu tutuyorsa bu seçenek etkisizdir."
        )
        form.addRow("", self.allow_parent_check)

        self.reason_text = QPlainTextEdit(self)
        self.reason_text.setPlaceholderText(
            f"Karar gerekçesi (redde zorunlu, en fazla {DELEGATION_REASON_MAX_CHARS} karakter)"
        )
        self.reason_text.setMaximumHeight(100)
        form.addRow("Karar gerekçesi:", self.reason_text)
        layout.addLayout(form)

        # Fields of the Web "Modify & Approve" form; only changed ones are sent.
        self.edit_panel = QWidget(self)
        edit_form = QFormLayout(self.edit_panel)
        edit_form.setContentsMargins(0, 0, 0, 0)
        self.altered_label = QLabel(self.edit_panel)
        self.altered_label.setTextFormat(Qt.PlainText)
        self.altered_label.setWordWrap(True)
        self.altered_label.setStyleSheet("color: #f59e0b;")
        edit_form.addRow(self.altered_label)
        self.edit_title = QLineEdit(self.edit_panel)
        self.edit_title.setMaxLength(DELEGATION_EDIT_TEXT_LIMITS["title"])
        self.edit_description = QPlainTextEdit(self.edit_panel)
        self.edit_description.setMaximumHeight(140)
        self.edit_reason = QPlainTextEdit(self.edit_panel)
        self.edit_reason.setMaximumHeight(80)
        self.edit_fields = {
            "title": self.edit_title,
            "description": self.edit_description,
            "reason": self.edit_reason,
        }
        for name in DELEGATION_EDIT_LISTS:
            field = QLineEdit(self.edit_panel)
            field.setPlaceholderText("virgülle ayrılmış")
            self.edit_fields[name] = field
        for name, widget in self.edit_fields.items():
            edit_form.addRow(f"{_DELEGATION_FIELD_LABELS[name]}:", widget)
        layout.addWidget(self.edit_panel)

        self.proposal_combo.currentIndexChanged.connect(self._load_editable)
        self.approve_radio.toggled.connect(self._sync_decision)
        self.modify_radio.toggled.connect(self._sync_decision)
        self.reject_radio.toggled.connect(self._sync_decision)
        self._load_editable()

        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        button_box.button(QDialogButtonBox.Ok).setText("Kararı Gönder")
        button_box.button(QDialogButtonBox.Cancel).setText("İptal")
        button_box.accepted.connect(self._validate_and_accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def _current_editable(self) -> Optional[dict]:
        return self._editable.get(self.selected_delegation_id())

    def _load_editable(self) -> None:
        """Fill the edit fields with the selected proposal as the daemon showed it."""
        values = self._current_editable() or {}
        for name, widget in self.edit_fields.items():
            if name in DELEGATION_EDIT_LISTS:
                raw = values.get(name)
                text = ", ".join(str(x) for x in raw) if isinstance(raw, list) else ""
            else:
                text = str(values.get(name) or "")
            if isinstance(widget, QPlainTextEdit):
                widget.setPlainText(text)
            else:
                widget.setText(text)
        altered = [
            _DELEGATION_FIELD_LABELS[name]
            for name in values.get("altered_fields") or []
            if name in _DELEGATION_FIELD_LABELS
        ]
        self.altered_label.setText(
            "Redakte edilmiş veya kısaltılmış: "
            + ", ".join(altered)
            + ". Bu alanı değiştirirseniz özgün metnin yerine burada gördüğünüz metin kaydedilir."
            if altered
            else ""
        )
        self.altered_label.setVisible(bool(altered))
        if values:
            self.modify_radio.setEnabled(True)
        else:
            if self.modify_radio.isChecked():
                self.approve_radio.setChecked(True)
            self.modify_radio.setEnabled(False)
        self._sync_decision()

    def _sync_decision(self) -> None:
        rejecting = self.reject_radio.isChecked()
        if rejecting:
            self.allow_parent_check.setChecked(False)
        self.allow_parent_check.setEnabled(not rejecting)
        self.edit_panel.setVisible(self.modify_radio.isChecked())

    def decision(self) -> str:
        if self.reject_radio.isChecked():
            return "rejected"
        return "modified" if self.modify_radio.isChecked() else "approved"

    def selected_delegation_id(self) -> str:
        return str(self.proposal_combo.currentData() or "")

    def get_reason(self) -> str:
        return self.reason_text.toPlainText().strip()

    def allow_parent_agent(self) -> bool:
        return self.decision() != "rejected" and self.allow_parent_check.isChecked()

    def _field_value(self, name: str):
        widget = self.edit_fields[name]
        text = widget.toPlainText() if isinstance(widget, QPlainTextEdit) else widget.text()
        return _split_names(text) if name in DELEGATION_EDIT_LISTS else text.strip()

    def modified_fields(self) -> dict:
        """Proposal fields the operator changed, in the Web form's JSON shape."""
        original = self._current_editable() or {}
        changed = {}
        for name in self.edit_fields:
            value = self._field_value(name)
            before = original.get(name)
            if name in DELEGATION_EDIT_LISTS:
                before = [str(x) for x in before] if isinstance(before, list) else []
            else:
                before = str(before or "").strip()
            if value != before:
                changed[name] = value
        return changed

    def _modified_problem(self) -> Optional[str]:
        changed = self.modified_fields()
        if not changed:
            return "Değiştirerek onay için en az bir alanı değiştirin ya da doğrudan onaylayın."
        for name, limit in DELEGATION_EDIT_TEXT_LIMITS.items():
            if name not in changed:
                continue
            if not changed[name]:
                return f"{_DELEGATION_FIELD_LABELS[name]} boş olamaz."
            if len(changed[name]) > limit:
                return (
                    f"{_DELEGATION_FIELD_LABELS[name]} en fazla {limit} karakter olabilir "
                    f"(şu an {len(changed[name])})."
                )
        return None

    def _validate_and_accept(self) -> None:
        reason = self.get_reason()
        if not self.selected_delegation_id():
            QMessageBox.warning(self, "Delegasyon Yok", "Karar bekleyen bir delegasyon seçin.")
            return
        if self.decision() == "rejected" and not reason:
            QMessageBox.warning(self, "Eksik Gerekçe", "Delegasyonu reddetmek için bir gerekçe yazmalısınız.")
            return
        if len(reason) > DELEGATION_REASON_MAX_CHARS:
            QMessageBox.warning(
                self,
                "Gerekçe Çok Uzun",
                f"Gerekçe en fazla {DELEGATION_REASON_MAX_CHARS} karakter olabilir (şu an {len(reason)}).",
            )
            return
        if self.decision() == "modified":
            problem = self._modified_problem()
            if problem:
                QMessageBox.warning(self, "Değişiklik Geçersiz", problem)
                return
        self.accept()


ARTIFACT_REASON_MAX_CHARS = 2000
_ARTIFACT_DECIDED = {"accepted", "rejected"}


def artifact_accept_block(artifact: dict) -> Optional[str]:
    """Why an artifact cannot be accepted (the daemon refuses it), or ``None``."""
    if not artifact.get("fresh"):
        return "Artifact güncel değil: kaynağı değişti, kabul edilemez."
    if artifact.get("derived_status") != "validated":
        return "Artifact doğrulanmadı; yalnızca reddedilebilir."
    return None


def artifact_content_text(artifact: dict) -> str:
    """Plain-text view of one artifact for the operator to read before deciding."""
    lines = [
        f"Tür: {artifact.get('artifact_type') or '-'} · durum: {artifact.get('derived_status') or '-'}"
        f" · güncel: {'evet' if artifact.get('fresh') else 'hayır'} · ajan: {artifact.get('source_agent') or '-'}",
        "",
        f"Başlık: {artifact.get('title') or '-'}",
        "",
        "Özet:",
        str(artifact.get("summary") or "-"),
    ]
    payload = artifact.get("payload") if isinstance(artifact.get("payload"), dict) else {}
    for key, value in payload.items():
        lines.extend(["", f"{key}:"])
        if isinstance(value, list):
            lines.extend(f"  - {item}" for item in value) if value else lines.append("  (boş)")
        else:
            lines.append(f"  {value}")
    return "\n".join(lines)


class ArtifactDecisionDialog(QDialog):
    """Accept or reject one undecided artifact after reading it (#88 P1-2).

    ``artifacts`` are artifact views (``/artifacts.json``) each tagged with
    ``task_id`` (the specialist task that produced it).
    """

    def __init__(self, artifacts, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Artifact Kararı")
        self.setMinimumWidth(560)
        self.artifacts = [a for a in artifacts if a.get("derived_status") not in _ARTIFACT_DECIDED]
        layout = QVBoxLayout(self)
        info = QLabel(
            "Artifact'lar yetki vermeyen, incelenmiş başvuru verisidir. Kabul edilen artifact üst göreve "
            "devam ederken aktarılabilir; karar aynı artifact için değiştirilemez.",
            self,
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        form = QFormLayout()
        self.artifact_combo = QComboBox(self)
        for artifact in self.artifacts:
            self.artifact_combo.addItem(
                f"{artifact.get('title') or artifact.get('artifact_id')} · {artifact.get('artifact_type') or '-'}",
                artifact.get("artifact_id"),
            )
        form.addRow("Artifact:", self.artifact_combo)
        layout.addLayout(form)

        self.content_view = QPlainTextEdit(self)
        self.content_view.setReadOnly(True)
        self.content_view.setMinimumHeight(220)
        layout.addWidget(self.content_view)

        decision_row = QHBoxLayout()
        self.accept_radio = QRadioButton("Kabul et", self)
        self.reject_radio = QRadioButton("Reddet", self)
        # The theme draws disabled controls like enabled ones; a blocked acceptance must look so.
        self.accept_radio.setStyleSheet("QRadioButton:disabled { color: #64748b; }")
        decision_row.addWidget(self.accept_radio)
        decision_row.addWidget(self.reject_radio)
        self.lbl_block = QLabel("", self)
        self.lbl_block.setWordWrap(True)
        self.lbl_block.setStyleSheet("color: #fbbf24; font-size: 11px;")
        decision_row.addWidget(self.lbl_block, 1)
        layout.addLayout(decision_row)

        self.reason_text = QPlainTextEdit(self)
        self.reason_text.setPlaceholderText(
            f"Gerekçe (redde zorunlu, en fazla {ARTIFACT_REASON_MAX_CHARS} karakter)"
        )
        self.reason_text.setMaximumHeight(90)
        layout.addWidget(self.reason_text)

        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        button_box.button(QDialogButtonBox.Ok).setText("Kararı Gönder")
        button_box.button(QDialogButtonBox.Cancel).setText("İptal")
        button_box.accepted.connect(self._validate_and_accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

        self.artifact_combo.currentIndexChanged.connect(self._sync_artifact)
        self._sync_artifact()

    def current_artifact(self) -> dict:
        index = self.artifact_combo.currentIndex()
        return self.artifacts[index] if 0 <= index < len(self.artifacts) else {}

    def _sync_artifact(self) -> None:
        artifact = self.current_artifact()
        self.content_view.setPlainText(artifact_content_text(artifact) if artifact else "")
        block = artifact_accept_block(artifact) if artifact else "Karar bekleyen artifact yok."
        self.accept_radio.setEnabled(block is None)
        self.lbl_block.setText(block or "")
        if block is not None:
            self.reject_radio.setChecked(True)
        elif not self.reject_radio.isChecked():
            self.accept_radio.setChecked(True)

    def decision(self) -> str:
        return "accepted" if self.accept_radio.isChecked() else "rejected"

    def selected_artifact(self) -> tuple:
        artifact = self.current_artifact()
        return str(artifact.get("task_id") or ""), str(artifact.get("artifact_id") or "")

    def get_reason(self) -> str:
        return self.reason_text.toPlainText().strip()

    def _validate_and_accept(self) -> None:
        reason = self.get_reason()
        if not self.current_artifact():
            QMessageBox.warning(self, "Artifact Yok", "Karar bekleyen bir artifact yok.")
            return
        if self.decision() == "rejected" and not reason:
            QMessageBox.warning(self, "Eksik Gerekçe", "Artifact'ı reddetmek için bir gerekçe yazmalısınız.")
            return
        if len(reason) > ARTIFACT_REASON_MAX_CHARS:
            QMessageBox.warning(
                self,
                "Gerekçe Çok Uzun",
                f"Gerekçe en fazla {ARTIFACT_REASON_MAX_CHARS} karakter olabilir (şu an {len(reason)}).",
            )
            return
        self.accept()


CONTINUATION_INSTRUCTION_MAX_CHARS = 4000
"""DelegationLimits.max_continuation_instruction_chars; the daemon refuses longer text."""


class ContinuationDialog(QDialog):
    """Continue the parent task with accepted specialist artifacts (#88 P1-2).

    ``choices`` are ``(delegation_id, label, [(artifact_id, label), ...])`` for
    delegations whose specialist was accepted and has fresh accepted artifacts.
    """

    def __init__(self, choices, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Üst Görevi Devam Ettir")
        self.setMinimumWidth(500)
        self.choices = list(choices)
        layout = QVBoxLayout(self)
        info = QLabel(
            "Seçilen kabul edilmiş artifact'lar üst göreve aktarılır ve üst görev yeni bir "
            "denemeyle yeniden kuyruğa alınır. Artifact'lar başvuru verisidir, yetki vermez.",
            self,
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        form = QFormLayout()
        self.delegation_combo = QComboBox(self)
        for delegation_id, label, _ in self.choices:
            self.delegation_combo.addItem(label, delegation_id)
        form.addRow("Delegasyon:", self.delegation_combo)

        self.artifact_box = QWidget(self)
        self.artifact_layout = QVBoxLayout(self.artifact_box)
        self.artifact_layout.setContentsMargins(0, 0, 0, 0)
        self.artifact_checks: list = []
        form.addRow("Artifact'lar:", self.artifact_box)

        self.instruction_text = QPlainTextEdit(self)
        self.instruction_text.setPlaceholderText(
            f"Talimat (isteğe bağlı, en fazla {CONTINUATION_INSTRUCTION_MAX_CHARS} karakter): "
            "üst görevin ajanı bu artifact'larla ne yapmalı?"
        )
        self.instruction_text.setMaximumHeight(120)
        form.addRow("Talimat:", self.instruction_text)

        self.carry_check = QCheckBox("Üst görevin kaynak denemesindeki snapshot'ı taşı", self)
        self.carry_check.setToolTip(
            "İşaretlenirse üst görevin onaylı snapshot'ı yeni denemenin worktree'sine tek bir "
            "commit olarak aktarılır; işaretlenmezse yeni deneme kanonik tabandan başlar."
        )
        form.addRow("", self.carry_check)
        layout.addLayout(form)

        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        button_box.button(QDialogButtonBox.Ok).setText("Devam Ettir")
        button_box.button(QDialogButtonBox.Cancel).setText("İptal")
        button_box.accepted.connect(self._validate_and_accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

        self.delegation_combo.currentIndexChanged.connect(self._sync_artifacts)
        self._sync_artifacts()

    def _sync_artifacts(self) -> None:
        for box in self.artifact_checks:
            self.artifact_layout.removeWidget(box)
            box.deleteLater()
        self.artifact_checks = []
        index = self.delegation_combo.currentIndex()
        artifacts = self.choices[index][2] if 0 <= index < len(self.choices) else []
        for artifact_id, label in artifacts:
            box = QCheckBox(label, self.artifact_box)
            box.setChecked(True)
            box.setProperty("artifact_id", artifact_id)
            self.artifact_layout.addWidget(box)
            self.artifact_checks.append(box)

    def selected_delegation_id(self) -> str:
        return str(self.delegation_combo.currentData() or "")

    def selected_artifact_ids(self) -> list:
        return [str(box.property("artifact_id")) for box in self.artifact_checks if box.isChecked()]

    def get_instruction(self) -> str:
        return self.instruction_text.toPlainText().strip()

    def carry_source_snapshot(self) -> bool:
        return self.carry_check.isChecked()

    def _validate_and_accept(self) -> None:
        if not self.selected_delegation_id() or not self.selected_artifact_ids():
            QMessageBox.warning(self, "Artifact Seçilmedi", "Devam için en az bir kabul edilmiş artifact seçin.")
            return
        instruction = self.get_instruction()
        if len(instruction) > CONTINUATION_INSTRUCTION_MAX_CHARS:
            QMessageBox.warning(
                self,
                "Talimat Çok Uzun",
                f"Talimat en fazla {CONTINUATION_INSTRUCTION_MAX_CHARS} karakter olabilir (şu an {len(instruction)}).",
            )
            return
        self.accept()


ACCEPT_REASON_MAX_CHARS = 2000
"""Same limit the daemon enforces on review reasons (HTTP 400 above it)."""


class AcceptDialog(QDialog):
    """Confirmation dialog for accepting a task with an optional human reason (#61).

    The reason may be left empty. It is never pre-filled (for example with an
    advisory summary), so an operator who accepts without typing records no
    reason rather than someone else's words.
    """

    def __init__(self, task_id: str, parent=None) -> None:
        super().__init__(parent)
        self.task_id = task_id
        self.setWindowTitle(f"Görevi Kabul Et - {task_id}")
        self.setMinimumWidth(450)
        self.setMinimumHeight(250)

        layout = QVBoxLayout(self)

        info_label = QLabel(
            f"<b>Görev:</b> {html.escape(task_id)}<br>"
            "Görev kabul edilsin mi? İsterseniz kararın gerekçesini yazabilirsiniz (isteğe bağlı).<br>"
            "<i>Not: Bu işlem ASLA otomatik yayınlama yapmaz.</i>"
        )
        layout.addWidget(info_label)

        self.reason_text = QPlainTextEdit(self)
        self.reason_text.setPlaceholderText(
            f"Gerekçe (isteğe bağlı, en fazla {ACCEPT_REASON_MAX_CHARS} karakter)"
        )
        layout.addWidget(self.reason_text)

        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        button_box.button(QDialogButtonBox.Ok).setText("Kabul Et")
        button_box.button(QDialogButtonBox.Cancel).setText("İptal")
        button_box.accepted.connect(self._validate_and_accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def _validate_and_accept(self) -> None:
        reason = self.reason_text.toPlainText().strip()
        if len(reason) > ACCEPT_REASON_MAX_CHARS:
            QMessageBox.warning(
                self,
                "Gerekçe Çok Uzun",
                f"Gerekçe en fazla {ACCEPT_REASON_MAX_CHARS} karakter olabilir "
                f"(şu an {len(reason)}).",
            )
            return
        self.accept()

    def get_reason(self) -> Optional[str]:
        """Return the stripped reason, or ``None`` when left blank."""
        return self.reason_text.toPlainText().strip() or None


class PublishDialog(QDialog):
    """Isolated, protected publish dialog requiring preflight and explicit operator confirmation."""

    def __init__(
        self,
        api_client: DesktopApiClient,
        project: str,
        task_id: str,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.client = api_client
        self.project = project
        self.task_id = task_id
        self.publish_id: Optional[str] = None
        self.preflight_passed: bool = False
        self.preflight_target_branch: Optional[str] = None

        self.setWindowTitle(f"Korumalı Yayınlama (Publish) - {project} / {task_id}")
        self.setMinimumWidth(550)
        self.setMinimumHeight(400)

        layout = QVBoxLayout(self)

        notice = QLabel(
            "<div style='background-color: #fff3cd; color: #856404; padding: 10px; border-radius: 4px;'>"
            "<b>⚠️ Korumalı İşlem Uyarısı:</b><br>"
            "Görevi kabul etmek (Accept) <u>asla</u> otomatik yayınlama yapmaz.<br>"
            "Yayınlama işlemi hedef dalı doğrudan etkilediğinden, ön doğrulama (preflight) ve "
            "açık onay gerektirir.</div>"
        )
        layout.addWidget(notice)

        form_layout = QFormLayout()
        self.target_branch_input = QLineEdit("master", self)
        self.target_branch_input.textChanged.connect(self._on_target_branch_changed)
        form_layout.addRow("Hedef Dal (Target Branch):", self.target_branch_input)
        layout.addLayout(form_layout)

        # Preflight Section
        preflight_layout = QHBoxLayout()
        self.preflight_btn = QPushButton("1. Ön Kontrolü Çalıştır (Preflight)", self)
        self.preflight_btn.clicked.connect(self._run_preflight)
        preflight_layout.addWidget(self.preflight_btn)
        layout.addLayout(preflight_layout)

        self.preflight_status = QPlainTextEdit(self)
        self.preflight_status.setReadOnly(True)
        self.preflight_status.setPlaceholderText("Preflight çalıştırıldığında doğrulama sonuçları burada görünecektir...")
        self.preflight_status.setMaximumHeight(120)
        layout.addWidget(self.preflight_status)

        # Explicit Operator Checkbox
        self.confirm_checkbox = QCheckBox(
            "Bu görevin ve ilişkili değişikliklerin hedef dala yayınlanmasını açıkça onaylıyorum.",
            self
        )
        self.confirm_checkbox.toggled.connect(self._update_publish_button_state)
        layout.addWidget(self.confirm_checkbox)

        # Publish execution button
        self.publish_btn = QPushButton("2. Değişiklikleri Yayınla (Execute Publish)", self)
        self.publish_btn.setEnabled(False)
        self.publish_btn.setStyleSheet("QPushButton:enabled { background-color: #28a745; color: white; font-weight: bold; }")
        self.publish_btn.clicked.connect(self._execute_publish)
        layout.addWidget(self.publish_btn)

        # Cancel / Close
        cancel_btn = QPushButton("Kapat", self)
        cancel_btn.clicked.connect(self.reject)
        layout.addWidget(cancel_btn)

    def _on_target_branch_changed(self) -> None:
        """Hedef dal değiştiğinde önceki preflight kanıtını ve publish_id'yi derhal geçersiz kıl."""
        if self.publish_id is not None or self.preflight_passed:
            self.publish_id = None
            self.preflight_passed = False
            self.preflight_target_branch = None
            self.preflight_status.setPlainText(
                "⚠️ Hedef dal değiştirildi. Yayınlama yapabilmek için lütfen yeniden preflight çalıştırın."
            )
            self._update_publish_button_state()

    def _run_preflight(self) -> None:
        # Preflight işlem başında publish_id ve başarı kanıtını derhal sıfırla
        self.publish_id = None
        self.preflight_passed = False
        self.preflight_target_branch = None
        self._update_publish_button_state()

        target_branch = self.target_branch_input.text().strip() or None
        self.preflight_status.setPlainText("Teklif oluşturuluyor ve preflight kontrolleri yapılıyor...")
        self.preflight_btn.setEnabled(False)

        try:
            proposal = self.client.create_publish_proposal(self.project, self.task_id, target_branch)
            candidate_id = proposal.get("publish_id")
            if not candidate_id:
                raise ValueError("Sunucu publish_id döndürmedi.")

            preflight_res = self.client.preflight_publish(self.project, self.task_id, candidate_id)
            raw_status = preflight_res.get("status") if isinstance(preflight_res, dict) else None
            status = raw_status.strip() if isinstance(raw_status, str) and raw_status.strip() else "unknown"
            # Fail-closed: only canonical PublishStatus.READY enables publish.
            passed = status == "ready"
            raw_details = preflight_res.get("preflight_result") if isinstance(preflight_res, dict) else None
            details = raw_details if isinstance(raw_details, dict) else {}
            failure_reason = preflight_res.get("failure_reason") if isinstance(preflight_res, dict) else None
            validation_id = preflight_res.get("integration_validation_id") if isinstance(preflight_res, dict) else None

            summary_lines = [
                f"Teklif ID: {candidate_id}",
                f"Durum: {status}",
                f"Preflight Başarılı: {'EVET' if passed else 'HAYIR'}",
                f"Hedef Dal: {target_branch or 'default'}",
            ]
            if validation_id:
                summary_lines.append(f"Doğrulama ID: {validation_id}")
            if failure_reason:
                summary_lines.append(f"Hata Sebebi: {failure_reason}")
            summary_lines.append(f"Detaylar: {details}")
            self.preflight_status.setPlainText("\n".join(summary_lines) + "\n")

            if passed:
                self.publish_id = candidate_id
                self.preflight_passed = True
                self.preflight_target_branch = target_branch
            else:
                self.publish_id = None
                self.preflight_passed = False
                self.preflight_target_branch = None
                status_messages = {
                    "proposed": "Preflight henüz tamamlanmadı (proposed).",
                    "preflight_running": "Preflight hâlâ çalışıyor (preflight_running).",
                    "conflicted": "Hedef dal ile çakışma tespit edildi (conflicted).",
                    "validation_failed": "Entegrasyon doğrulaması başarısız oldu (validation_failed).",
                    "failed": "Preflight başarısız oldu (failed).",
                    "authorized": "Bu publish teklifi zaten yetkilendirilmiş (authorized).",
                    "published": "Bu publish teklifi zaten yayınlanmış (published).",
                    "cancelled": "Bu publish teklifi iptal edilmiş (cancelled).",
                }
                reason_text = status_messages.get(
                    status,
                    f"Bilinmeyen veya eksik preflight durumu: {status}.",
                )
                warning_parts = [reason_text]
                if failure_reason:
                    warning_parts.append(f"Sebep: {failure_reason}")
                if details:
                    warning_parts.append(f"Detaylar: {details}")
                QMessageBox.warning(
                    self,
                    "Preflight Başarısız",
                    "\n".join(warning_parts),
                )
        except (ApiError, DaemonConnectionError, ValueError, Exception) as err:
            self.publish_id = None
            self.preflight_passed = False
            self.preflight_target_branch = None
            self.preflight_status.setPlainText(f"Preflight hatası: {err}")
            QMessageBox.critical(self, "Preflight Hatası", f"Ön kontrol başarısız oldu:\n{err}")
        finally:
            self.preflight_btn.setEnabled(True)
            self._update_publish_button_state()

    def _update_publish_button_state(self) -> None:
        current_branch = self.target_branch_input.text().strip() or None
        is_branch_matched = (current_branch == self.preflight_target_branch)
        can_publish = bool(self.publish_id) and self.preflight_passed and is_branch_matched and self.confirm_checkbox.isChecked()
        self.publish_btn.setEnabled(can_publish)

    def _execute_publish(self) -> None:
        current_branch = self.target_branch_input.text().strip() or None
        # GUI invariant doğrulaması: publish_id, başarılı preflight ve dal eşleşmesi zorunludur
        if not self.publish_id or not self.preflight_passed or current_branch != self.preflight_target_branch:
            QMessageBox.warning(
                self,
                "Ön Kontrol Gerekli",
                "Yayınlama işlemi için geçerli hedef dal ile başarılı bir preflight tamamlanmış olmalıdır."
            )
            return

        if not self.confirm_checkbox.isChecked():
            QMessageBox.warning(self, "Onay Gerekli", "Lütfen yayınlama onay kutusunu işaretleyin.")
            return

        confirm = QMessageBox.question(
            self,
            "Kesin Yayınlama Onayı",
            f"Görev '{self.task_id}' kalıcı olarak hedef dala ({current_branch or 'default'}) yayınlanacaktır. Devam edilsin mi?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if confirm != QMessageBox.Yes:
            return

        try:
            result = self.client.execute_publish(self.project, self.task_id, self.publish_id)
            result_status = result.get("status") if isinstance(result, dict) else None
            if result_status == "published":
                QMessageBox.information(
                    self,
                    "Yayınlama Başarılı",
                    f"Yayınlama başarıyla tamamlandı!\nSonuç: {result_status}",
                )
                self.accept()
            else:
                failure_reason = result.get("failure_reason") if isinstance(result, dict) else None
                detail = f"Durum: {result_status or 'unknown'}"
                if failure_reason:
                    detail += f"\nSebep: {failure_reason}"
                QMessageBox.critical(
                    self,
                    "Yayınlama Başarısız",
                    f"Yayınlama tamamlanamadı.\n{detail}",
                )
        except (ApiError, DaemonConnectionError, Exception) as err:
            QMessageBox.critical(self, "Yayınlama Hatası", f"Yayınlama işlemi başarısız:\n{err}")


def _latest(items):
    live = [item for item in items if isinstance(item, dict) and item.get("status") != "cancelled"]
    return max(live, key=lambda item: str(item.get("created_at") or "")) if live else None


def remote_next_step(view: dict, publish_id: str) -> dict:
    """The one remote delivery step the daemon would accept next for ``publish_id``.

    Returns ``step`` (None when there is nothing to do), ``subject_id``, a
    button ``label``, ``enabled``, a ``tip`` and ``outward`` (the step writes
    to the remote: push of the exact commit or PR creation).
    """
    view = view if isinstance(view, dict) else {}
    can = view.get("can") if isinstance(view.get("can"), dict) else {}

    def step(name, subject, label, allowed, tip, outward=False):
        return {"step": name if allowed else None, "subject_id": subject, "label": label,
                "enabled": bool(allowed), "tip": tip, "outward": outward}

    def idle(label, tip):
        return {"step": None, "subject_id": "", "label": label, "enabled": False,
                "tip": tip, "outward": False}

    if not view.get("enabled"):
        return idle("Remote teslim kapalı", "Remote delivery daemon ayarlarında devre dışı.")
    deliveries = [d for d in view.get("deliveries") or [] if d.get("source_publish_id") == publish_id]
    delivery = _latest(deliveries)
    if delivery is None:
        return step("propose_delivery", publish_id, "1. Teslim Önerisi Oluştur", can.get("propose"),
                    "Yalnızca yerel öneri kaydı oluşturur; remote'a dokunmaz.")
    delivery_id = str(delivery.get("delivery_id") or "")
    status = str(delivery.get("status") or "")
    if status in {"proposed", "failed"}:
        return step("preflight_delivery", delivery_id, "2. Remote Preflight", can.get("preflight"),
                    "Remote dalları okur (ls-remote); yazma yapmaz.")
    if status == "ready":
        return step("deliver", delivery_id, "3. Commit'i Remote'a Push Et", can.get("deliver"),
                    "Yalnızca bu commit'i ayrılmış virtuoso/ dalına push eder; force yok.",
                    outward=True)
    if status in {"checking", "authorized"}:
        return idle("İşlem sürüyor", f"Teslim durumu: {status}. Yenileyip tekrar bakın.")
    if status != "pushed":
        return idle("Adım yok", f"Teslim durumu: {status or 'bilinmiyor'}.")
    if not view.get("github_pr_enabled"):
        return idle("PR kapalı", "GitHub PR entegrasyonu devre dışı.")
    prs = [p for p in view.get("pull_requests") or [] if p.get("delivery_id") == delivery_id]
    pr = _latest(prs)
    if pr is None:
        return step("propose_pr", delivery_id, "4. PR Önerisi Oluştur", can.get("pr_propose"),
                    "Yalnızca yerel PR önerisi oluşturur.")
    pr_id = str(pr.get("pr_record_id") or "")
    pr_status = str(pr.get("status") or "")
    if pr_status in {"proposed", "failed"}:
        return step("preflight_pr", pr_id, "5. PR Preflight", can.get("pr_propose"),
                    "Sağlayıcıyı ve mevcut PR'ı kontrol eder; PR açmaz.")
    if pr_status == "ready":
        return step("create_pr", pr_id, "6. PR'ı GitHub'da Oluştur", can.get("pr_create"),
                    "GitHub'da PR açar. Merge yapılmaz.", outward=True)
    if pr_status == "created":
        return idle("PR oluşturuldu", str(pr.get("remote_pr_url") or "PR remote'ta açık."))
    return idle("İşlem sürüyor", f"PR durumu: {pr_status or 'bilinmiyor'}.")


# RemoteDeliveryService.cancel_delivery / cancel_pull_request accept only these.
REMOTE_LOCALLY_CANCELLABLE = frozenset({"proposed", "ready"})


def remote_cancel_target(view: dict, publish_id: str) -> Optional[dict]:
    """The local proposal of ``publish_id`` the daemon would let this principal cancel.

    Returns ``kind`` (``delivery`` or ``pr``), ``subject_id`` and a ``label``,
    or None. Mirrors the Web gate: delivery needs ``can.propose``, PR
    ``can.pr_propose``; only ``proposed`` / ``ready`` records qualify.
    """
    view = view if isinstance(view, dict) else {}
    can = view.get("can") if isinstance(view.get("can"), dict) else {}
    delivery = _latest([d for d in view.get("deliveries") or []
                        if isinstance(d, dict) and d.get("source_publish_id") == publish_id])
    if delivery is None:
        return None
    delivery_id = str(delivery.get("delivery_id") or "")
    if delivery.get("status") in REMOTE_LOCALLY_CANCELLABLE:
        if can.get("propose") and delivery_id:
            return {"kind": "delivery", "subject_id": delivery_id,
                    "label": f"teslim önerisi {delivery_id}"}
        return None
    pr = _latest([p for p in view.get("pull_requests") or []
                  if isinstance(p, dict) and p.get("delivery_id") == delivery_id])
    pr_id = str((pr or {}).get("pr_record_id") or "")
    if pr and pr.get("status") in REMOTE_LOCALLY_CANCELLABLE and can.get("pr_propose") and pr_id:
        return {"kind": "pr", "subject_id": pr_id, "label": f"PR önerisi {pr_id}"}
    return None


class RemoteCancelDialog(QDialog):
    """Ask for the mandatory reason before cancelling a local remote proposal."""

    def __init__(self, label: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Yerel Öneriyi İptal Et")
        layout = QVBoxLayout(self)
        info = QLabel(
            f"İptal edilecek: {label}\n\nRemote'a dokunulmaz; yalnızca yerel öneri kaydı "
            "iptal edilir ve geri alınamaz. Gerekirse yeni öneri oluşturulur.",
            self,
        )
        info.setTextFormat(Qt.PlainText)
        info.setWordWrap(True)
        layout.addWidget(info)
        self.reason_input = QPlainTextEdit(self)
        self.reason_input.setPlaceholderText("İptal gerekçesi (zorunlu)")
        layout.addWidget(self.reason_input)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel, self)
        self.confirm_btn = buttons.addButton("İptal Et", QDialogButtonBox.AcceptRole)
        self.confirm_btn.setEnabled(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.reason_input.textChanged.connect(self._sync)

    def get_reason(self) -> str:
        return self.reason_input.toPlainText().strip()

    def _valid(self) -> bool:
        return 0 < len(self.get_reason()) <= DesktopApiClient.REMOTE_CANCEL_REASON_MAX_CHARS

    def _sync(self) -> None:
        self.confirm_btn.setEnabled(self._valid())

    def accept(self) -> None:
        if self._valid():
            super().accept()


class RemoteDeliveryDialog(QDialog):
    """Step-by-step remote delivery and PR creation for one published task (#88 P2-1).

    The dialog never calls the daemon: it asks for one step through
    ``step_requested`` and the main window runs it in a worker, then hands the
    new state back with ``set_state``.
    """

    step_requested = Signal(str, str)
    # kind ("delivery" / "pr"), subject id, operator reason
    cancel_requested = Signal(str, str, str)

    def __init__(self, project: str, task_id: str, publish_id: str, view: dict, parent=None) -> None:
        super().__init__(parent)
        self.project, self.task_id, self.publish_id = project, task_id, publish_id
        self.next_step: dict = {}
        self.cancel_target: Optional[dict] = None
        self._busy = False
        self.setWindowTitle(f"Remote Teslim ve PR - {project} / {task_id}")
        self.setMinimumWidth(620)
        layout = QVBoxLayout(self)
        notice = QLabel(
            "Adımlar sırayla ve tek tek çalışır. <b>Push</b> ve <b>PR oluşturma</b> remote'a yazar; "
            "her biri ayrı onay ister. Virtuoso merge yapmaz.", self,
        )
        notice.setWordWrap(True)
        notice.setStyleSheet("background-color: #fff3cd; color: #664d03; padding: 8px; border-radius: 4px;")
        layout.addWidget(notice)

        self.summary = QPlainTextEdit(self)
        self.summary.setReadOnly(True)
        self.summary.setMinimumHeight(150)
        layout.addWidget(self.summary)

        self.confirm_outward = QCheckBox(
            "Bu adımın remote'a yazacağını (push / PR açma) biliyorum ve onaylıyorum.", self
        )
        self.confirm_outward.setStyleSheet("QCheckBox:disabled { color: #64748b; }")
        self.confirm_outward.toggled.connect(self._apply)
        layout.addWidget(self.confirm_outward)

        row = QHBoxLayout()
        self.btn_step = QPushButton("", self)
        self.btn_step.setStyleSheet("QPushButton:disabled { color: #64748b; }")
        self.btn_step.clicked.connect(self._on_step_clicked)
        row.addWidget(self.btn_step, 1)
        self.btn_cancel_proposal = QPushButton("Yerel Öneriyi İptal Et…", self)
        self.btn_cancel_proposal.clicked.connect(self._on_cancel_clicked)
        row.addWidget(self.btn_cancel_proposal)
        close_btn = QPushButton("Kapat", self)
        close_btn.clicked.connect(self.reject)
        row.addWidget(close_btn)
        layout.addLayout(row)
        self.set_state(view)

    def set_state(self, view: dict) -> None:
        view = view if isinstance(view, dict) else {}
        self.next_step = remote_next_step(view, self.publish_id)
        self.cancel_target = remote_cancel_target(view, self.publish_id)
        lines = [f"Publish: {self.publish_id}"]
        delivery = _latest([d for d in view.get("deliveries") or []
                            if d.get("source_publish_id") == self.publish_id])
        if delivery:
            lines += [
                f"Teslim: {delivery.get('delivery_id')} · durum {delivery.get('status')}",
                f"Remote: {delivery.get('remote_name')} {delivery.get('remote_url') or ''}".rstrip(),
                f"Dal: {delivery.get('remote_branch')} → {delivery.get('target_branch')}",
                f"Commit: {str(delivery.get('source_commit') or '-')[:12]}"
                f" · ayrılma: {delivery.get('divergence') or '-'}",
            ]
            if delivery.get("failure_reason"):
                lines.append(f"Teslim hatası: {delivery.get('failure_reason')}")
            pr = _latest([p for p in view.get("pull_requests") or []
                          if p.get("delivery_id") == delivery.get("delivery_id")])
            if pr:
                lines.append(f"PR: {pr.get('pr_record_id')} · durum {pr.get('status')}"
                             f" · {pr.get('remote_pr_url') or 'henüz remote yok'}")
                if pr.get("failure_reason"):
                    lines.append(f"PR hatası: {pr.get('failure_reason')}")
        else:
            lines.append("Henüz teslim kaydı yok.")
        lines.append(f"Sonraki adım: {self.next_step['label']} — {self.next_step['tip']}")
        self.summary.setPlainText("\n".join(lines))
        self.confirm_outward.setChecked(False)
        self._apply()

    def set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self._apply()

    def _apply(self) -> None:
        outward = bool(self.next_step.get("outward"))
        self.confirm_outward.setEnabled(outward and not self._busy)
        enabled = bool(self.next_step.get("enabled")) and not self._busy
        if outward and not self.confirm_outward.isChecked():
            enabled = False
        self.btn_step.setText("Çalışıyor..." if self._busy else str(self.next_step.get("label") or ""))
        self.btn_step.setEnabled(enabled)
        self.btn_step.setToolTip(str(self.next_step.get("tip") or ""))
        target = self.cancel_target
        self.btn_cancel_proposal.setEnabled(target is not None and not self._busy)
        self.btn_cancel_proposal.setToolTip(
            f"Yerel {target['label']} iptal edilir; remote'a dokunulmaz."
            if target else "İptal edilebilir (proposed/ready) yerel öneri yok veya yetki yok."
        )

    def _on_cancel_clicked(self) -> None:
        target = self.cancel_target
        if self._busy or target is None:
            return
        dialog = RemoteCancelDialog(str(target["label"]), self)
        try:
            accepted = dialog.exec() == QDialog.Accepted
            reason = dialog.get_reason()
        finally:
            dialog.deleteLater()
        if accepted and reason and self.cancel_target == target:
            self.cancel_requested.emit(str(target["kind"]), str(target["subject_id"]), reason)

    def _on_step_clicked(self) -> None:
        current = dict(self.next_step)
        if self._busy or not current.get("enabled") or not current.get("step"):
            return
        if current.get("outward"):
            if not self.confirm_outward.isChecked():
                return
            answer = QMessageBox.question(
                self, "Remote'a Yazma Onayı",
                f"{current['label']}\n\n{current['tip']}\n\nBu işlem remote'ta görünür ve geri alınması "
                "elle yapılır. Devam edilsin mi?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
        self.step_requested.emit(str(current["step"]), str(current["subject_id"]))


# Registry keys from config/agents.json; the daemon rejects any other name.
TASK_AGENT_CHOICES = (
    ("codex", "Codex (Kod Değişikliği)"),
    ("claude-code", "Claude Code (Kod & Mimari Analiz)"),
    ("antigravity", "Antigravity (Orkestrasyon)"),
)
# Same capability as Telegram /analyze (#45): a zero-diff run completes
# instead of failing with no_required_changes.
READ_ONLY_TASK_CAPABILITY = AgentTaskCapability.RESEARCH_PERFORM.value


TARGET_SYNC_RELATIONS = {
    "synchronized": "Yerel dal remote ile aynı; güncellenecek bir şey yok.",
    "behind": "Yerel dal geride; remote'a fast-forward edilebilir.",
    "local_ahead": "Yerel dalda remote'ta olmayan commit'ler var; güncellenecek bir şey yok.",
    "diverged": "AYRILMA: yerel dal ile remote farklı geçmişlere sahip. Fast-forward mümkün değil; "
                "Virtuoso birleştirme yapmaz, durumu elle çözmeniz gerekir.",
    "unknown": "İlişki belirlenemedi; işlem yapılmaz.",
}


class TargetSyncDialog(QDialog):
    """Preview of a fast-forward-only target branch update and its confirmation (#88 P2-1)."""

    def __init__(self, project: str, state: dict, parent=None) -> None:
        super().__init__(parent)
        self.state = dict(state or {})
        self.setWindowTitle("Hedef Dalı Güncelle (ff-only)")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)

        relation = str(self.state.get("relation") or "unknown")
        clean = bool(self.state.get("clean"))
        self.can_apply = bool(self.state.get("can_fast_forward")) and relation == "behind" and clean
        form = QFormLayout()
        rows = (
            ("Proje:", project),
            ("Dal:", str(self.state.get("branch") or "-")),
            ("Remote:", str(self.state.get("remote_name") or "-")),
            ("Yerel HEAD:", str(self.state.get("local_head") or "-")[:12]),
            ("Remote HEAD:", str(self.state.get("remote_head") or "-")[:12]),
            ("Çalışma ağacı:", "temiz" if clean else "KİRLİ (commit'lenmemiş/izlenmeyen dosya var)"),
        )
        for title, value in rows:
            label = QLabel(value, self)
            label.setTextFormat(Qt.PlainText)
            form.addRow(title, label)
        layout.addLayout(form)

        message = TARGET_SYNC_RELATIONS.get(relation, TARGET_SYNC_RELATIONS["unknown"])
        if relation == "behind" and not clean:
            message += " Çalışma ağacı temiz olmadığı için işlem reddedilir."
        self.lbl_relation = QLabel(message, self)
        self.lbl_relation.setWordWrap(True)
        danger = relation in {"diverged", "unknown"} or (relation == "behind" and not clean)
        self.lbl_relation.setStyleSheet(
            "padding: 6px; border-radius: 4px; font-weight: bold; "
            + ("background-color: #f8d7da; color: #842029;" if danger
               else "background-color: #d1e7dd; color: #0f5132;" if self.can_apply
               else "background-color: #e2e3e5; color: #41464b;")
        )
        layout.addWidget(self.lbl_relation)

        warning = QLabel(
            "Onaylarsanız daemon remote'u yeniden fetch eder; yerel ve remote HEAD bu pencerede "
            "görünenle aynıysa <b>yalnızca</b> <code>git merge --ff-only</code> çalıştırır. "
            "Merge commit, rebase veya push yapılmaz. İşlem canonical çalışma ağacını değiştirir.",
            self,
        )
        warning.setWordWrap(True)
        layout.addWidget(warning)

        buttons = QDialogButtonBox(QDialogButtonBox.Cancel, self)
        self.btn_apply = buttons.addButton("Fast-forward Et", QDialogButtonBox.AcceptRole)
        self.btn_apply.setEnabled(self.can_apply)
        self.btn_apply.setStyleSheet("QPushButton:disabled { color: #64748b; }")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def expected_heads(self) -> tuple:
        return str(self.state.get("local_head") or ""), str(self.state.get("remote_head") or "")


CLEANUP_ACTION_LABELS = {
    "remove_task_worktree": "Görev worktree'sini sil",
    "remove_integration_worktree": "Entegrasyon worktree'sini sil",
    "delete_task_branch": "Görev dalını sil",
}


def format_bytes(value) -> str:
    try:
        size = float(value or 0)
    except (TypeError, ValueError):
        size = 0.0
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return "0 B"  # pragma: no cover - the loop always returns


def _cleanup_action_line(action: dict) -> str:
    kind = CLEANUP_ACTION_LABELS.get(str(action.get("action_type")), str(action.get("action_type") or "?"))
    line = f"• {kind}: {action.get('path') or '-'}"
    if action.get("branch"):
        line += f" (dal: {action.get('branch')})"
    line += f" · görev {action.get('task_id') or '-'} · {action.get('category') or '-'}"
    if action.get("status") and action.get("status") != "pending":
        line += f" · {action.get('status')}"
    if action.get("result_reason"):
        line += f" · {action.get('result_reason')}"
    return line


def cleanup_plan_text(plan: dict) -> str:
    """Plain-text summary of one cleanup plan from ``/cleanup/{p}/state.json``."""
    plan = plan if isinstance(plan, dict) else {}
    lines = [
        f"Plan: {plan.get('plan_id') or '-'} · durum {plan.get('status') or '?'}",
        f"Oluşturan: {plan.get('created_by') or '-'} · {plan.get('created_at') or '-'}",
        f"Eylem: {int(plan.get('action_count') or 0)} · tahmini kazanç "
        f"{format_bytes(plan.get('estimated_reclaim_bytes'))}",
    ]
    if plan.get("authorized_by"):
        lines.append(f"Yetkilendiren: {plan.get('authorized_by')}")
    if plan.get("executed_at"):
        lines.append(f"Çalıştırıldı: {plan.get('executed_at')} · gerçek kazanç "
                     f"{format_bytes(plan.get('actual_reclaim_bytes'))}")
    if plan.get("failure_reason"):
        lines.append(f"Hata: {plan.get('failure_reason')}")
    actions = plan.get("actions") if isinstance(plan.get("actions"), list) else []
    if actions:
        lines.append("")
        lines.extend(_cleanup_action_line(item) for item in actions if isinstance(item, dict))
    warnings = plan.get("warnings") if isinstance(plan.get("warnings"), list) else []
    if warnings:
        lines.append("")
        lines.append("Uyarılar:")
        lines.extend(f"- {item}" for item in warnings)
    return "\n".join(lines)


class CleanupExecuteConfirmDialog(QDialog):
    """Separate, explicit confirmation before a cleanup plan deletes anything (#88 P2-3)."""

    def __init__(self, project: str, plan: dict, parent=None) -> None:
        super().__init__(parent)
        self.plan = dict(plan or {})
        self.setWindowTitle(f"Temizliği Çalıştır - {project}")
        self.setMinimumWidth(640)
        layout = QVBoxLayout(self)
        warning = QLabel(
            "<b>GERİ ALINAMAZ İŞLEM.</b> Aşağıdaki worktree dizinleri diskten silinir ve listelenen "
            "dallar silinir. Daemon her eylemi çalıştırmadan önce yeniden denetler; plan "
            "eskimişse hiçbir şey silinmeden reddedilir.",
            self,
        )
        warning.setWordWrap(True)
        warning.setStyleSheet(
            "background-color: #f8d7da; color: #842029; padding: 8px; border-radius: 4px;"
        )
        layout.addWidget(warning)

        self.details = QPlainTextEdit(self)
        self.details.setReadOnly(True)
        self.details.setMinimumHeight(180)
        self.details.setPlainText(cleanup_plan_text(self.plan))
        layout.addWidget(self.details)

        self.confirm = QCheckBox(
            f"{int(self.plan.get('action_count') or 0)} eylemin geri alınamaz olduğunu anlıyorum "
            "ve bu planın çalıştırılmasını onaylıyorum.",
            self,
        )
        self.confirm.toggled.connect(self._apply)
        layout.addWidget(self.confirm)

        buttons = QDialogButtonBox(QDialogButtonBox.Cancel, self)
        self.btn_execute = buttons.addButton("Kalıcı Olarak Sil", QDialogButtonBox.AcceptRole)
        self.btn_execute.setStyleSheet("QPushButton:disabled { color: #64748b; }")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._apply()

    def _apply(self) -> None:
        self.btn_execute.setEnabled(
            bool(self.plan.get("can_execute")) and self.confirm.isChecked()
        )

    def _on_accept(self) -> None:
        if self.btn_execute.isEnabled():
            self.accept()


class CleanupDialog(QDialog):
    """Cleanup candidates and plans of one project, plan creation and execution (#88 P2-3).

    The dialog never calls the daemon: it asks through signals and the main
    window runs each request in a worker, then hands the new state back with
    ``set_state``. Buttons follow the daemon's ``can`` flags; the daemon decides.
    """

    plan_requested = Signal()
    execute_requested = Signal(str)
    refresh_requested = Signal()

    CANDIDATE_COLUMNS = ("Kaynak", "Eylem", "Kategori", "Uygun", "Neden", "Yaş (gün)", "Alan")

    def __init__(self, project: str, state: dict, parent=None) -> None:
        super().__init__(parent)
        self.project = project
        self.state: dict = {}
        self._busy = False
        self.setWindowTitle(f"Worktree Temizliği - {project}")
        self.setMinimumSize(820, 560)
        layout = QVBoxLayout(self)
        notice = QLabel(
            "Plan oluşturmak hiçbir şey silmez; yalnızca uygun adayları kaydeder. "
            "Çalıştırma ayrı pencerede açık onay ister ve geri alınamaz.",
            self,
        )
        notice.setWordWrap(True)
        notice.setStyleSheet("background-color: #fff3cd; color: #664d03; padding: 8px; border-radius: 4px;")
        layout.addWidget(notice)

        self.lbl_summary = QLabel("", self)
        self.lbl_summary.setTextFormat(Qt.PlainText)
        self.lbl_summary.setWordWrap(True)
        layout.addWidget(self.lbl_summary)

        self.candidates = QTableWidget(0, len(self.CANDIDATE_COLUMNS), self)
        self.candidates.setHorizontalHeaderLabels(list(self.CANDIDATE_COLUMNS))
        self.candidates.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.candidates.setSelectionMode(QAbstractItemView.NoSelection)
        self.candidates.verticalHeader().setVisible(False)
        self.candidates.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.candidates, 2)

        plans_row = QHBoxLayout()
        self.plans = QListWidget(self)
        self.plans.currentRowChanged.connect(self._on_plan_selected)
        plans_row.addWidget(self.plans, 1)
        self.plan_details = QPlainTextEdit(self)
        self.plan_details.setReadOnly(True)
        plans_row.addWidget(self.plan_details, 2)
        layout.addLayout(plans_row, 2)

        row = QHBoxLayout()
        self.btn_plan = QPushButton("Temizlik Planı Oluştur", self)
        self.btn_plan.clicked.connect(self._on_plan_clicked)
        row.addWidget(self.btn_plan)
        self.btn_execute = QPushButton("Seçili Planı Çalıştır…", self)
        self.btn_execute.setStyleSheet("QPushButton:enabled { color: #b02a37; font-weight: bold; }"
                                       " QPushButton:disabled { color: #64748b; }")
        self.btn_execute.clicked.connect(self._on_execute_clicked)
        row.addWidget(self.btn_execute)
        row.addStretch(1)
        self.btn_refresh = QPushButton("Yenile", self)
        self.btn_refresh.clicked.connect(self._on_refresh_clicked)
        row.addWidget(self.btn_refresh)
        close_btn = QPushButton("Kapat", self)
        close_btn.clicked.connect(self.reject)
        row.addWidget(close_btn)
        layout.addLayout(row)
        self.set_state(state)

    def _can(self) -> dict:
        can = self.state.get("can")
        return can if isinstance(can, dict) else {}

    def _candidate_list(self) -> list:
        items = self.state.get("candidates")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def _plan_list(self) -> list:
        items = self.state.get("plans")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def set_state(self, state: dict) -> None:
        # Keep the operator's plan selection across a refresh.
        selected = self.selected_plan_id()
        self.state = dict(state) if isinstance(state, dict) else {}
        candidates = self._candidate_list()
        eligible = sum(1 for item in candidates if item.get("eligible"))
        total = int(self.state.get("candidate_count") or len(candidates))
        summary = (f"Aday: {total} (uygun: {eligible}) · Plan: "
                   f"{int(self.state.get('plan_count') or len(self._plan_list()))}")
        if len(candidates) < total:
            summary += f" · ilk {len(candidates)} aday gösteriliyor"
        issues = self.state.get("issues") if isinstance(self.state.get("issues"), list) else []
        if issues:
            summary += f" · okunamayan plan kaydı: {int(self.state.get('issue_count') or len(issues))}"
            summary += "\n" + "\n".join(str(item) for item in issues[:5])
        self.lbl_summary.setText(summary)

        self.candidates.setRowCount(len(candidates))
        for row, item in enumerate(candidates):
            values = (
                str(item.get("resource_id") or "-"),
                CLEANUP_ACTION_LABELS.get(str(item.get("action_type")), str(item.get("action_type") or "-")),
                str(item.get("category") or "-"),
                "evet" if item.get("eligible") else "hayır",
                str(item.get("reason") or "-"),
                f"{int(item.get('age_seconds') or 0) / 86400:.1f}",
                format_bytes(item.get("estimated_reclaim_bytes")),
            )
            for column, value in enumerate(values):
                cell = QTableWidgetItem(value)
                cell.setToolTip(str(item.get("path") or ""))
                self.candidates.setItem(row, column, cell)
        self.candidates.resizeColumnsToContents()

        self.plans.blockSignals(True)
        self.plans.clear()
        for plan in self._plan_list():
            self.plans.addItem(
                f"{plan.get('status') or '?'} · {int(plan.get('action_count') or 0)} eylem · "
                f"{plan.get('created_at') or '-'}"
            )
        self.plans.blockSignals(False)
        ids = [str(plan.get("plan_id") or "") for plan in self._plan_list()]
        self.plans.setCurrentRow(ids.index(selected) if selected in ids else (0 if ids else -1))
        self._on_plan_selected(self.plans.currentRow())

    def selected_plan(self) -> Optional[dict]:
        plans = self._plan_list()
        row = self.plans.currentRow()
        return plans[row] if 0 <= row < len(plans) else None

    def selected_plan_id(self) -> str:
        plan = self.selected_plan()
        return str(plan.get("plan_id") or "") if plan else ""

    def set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self._apply()

    def _on_plan_selected(self, _row: int) -> None:
        plan = self.selected_plan()
        self.plan_details.setPlainText(cleanup_plan_text(plan) if plan else "Henüz temizlik planı yok.")
        self._apply()

    def _apply(self) -> None:
        can = self._can()
        eligible = any(item.get("eligible") for item in self._candidate_list())
        self.btn_plan.setEnabled(bool(can.get("plan")) and eligible and not self._busy)
        self.btn_plan.setToolTip(
            "Bu kullanıcının cleanup.plan yetkisi yok." if not can.get("plan")
            else "Uygun aday yok." if not eligible
            else "Uygun adaylardan plan kaydı oluşturur; hiçbir şey silmez."
        )
        plan = self.selected_plan()
        executable = bool(plan and plan.get("can_execute"))
        self.btn_execute.setEnabled(executable and not self._busy)
        self.btn_execute.setToolTip(
            "Bu kullanıcının cleanup.execute yetkisi yok." if not can.get("execute")
            else "Seçili plan çalıştırılabilir durumda değil." if not executable
            else "Ayrı onay penceresi açar."
        )
        self.btn_refresh.setEnabled(not self._busy)

    def _on_plan_clicked(self) -> None:
        if self.btn_plan.isEnabled():
            self.plan_requested.emit()

    def _on_refresh_clicked(self) -> None:
        if not self._busy:
            self.refresh_requested.emit()

    def _on_execute_clicked(self) -> None:
        plan = self.selected_plan()
        if self._busy or not plan or not plan.get("can_execute"):
            return
        confirm = CleanupExecuteConfirmDialog(self.project, plan, self)
        try:
            accepted = confirm.exec() == QDialog.Accepted
        finally:
            confirm.deleteLater()
        if accepted:
            self.execute_requested.emit(str(plan.get("plan_id") or ""))


TASK_ATTACHMENT_NONE = "Ek yok"
TASK_ATTACHMENT_FILTER = "Tüm dosyalar (*);;Görseller (*.png *.jpg *.jpeg *.gif *.webp *.bmp)"


def attachment_size_text(size: int) -> str:
    """Human-readable size of an attachment."""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.1f} MiB"


# Read-only routing previews (#88): the daemon routes from declared metadata,
# never task prose; text is still redacted and bounded before it is shown.
ROUTING_PREVIEW_MAX_CANDIDATES = 10
ROUTING_PREVIEW_NAME_CHARS = 120
ROUTING_PREVIEW_REASON_CHARS = 300
ROUTING_PREVIEW_ERROR_CHARS = 500
ROUTING_PREVIEW_EMPTY = "Seçimi görmek için \"Yönlendirmeyi Önizle\"ye basın."
ROUTING_PREVIEW_STALE = "Girdiler değişti; önizlemeyi yenileyin."
ROUTING_PREVIEW_NEEDS_PROJECT = (
    "Önizleme için mevcut bir proje seçin; yeni proje görev gönderilince oluşur."
)
REVIEWER_PREVIEW_EMPTY = "Seçilecek reviewer'ı görmek için \"Reviewer Seçimini Önizle\"ye basın."
REVIEWER_PREVIEW_STALE = "Reviewer değişti; önizlemeyi yenileyin."
REVIEWER_PREVIEW_PENDING = "Önizleme alınıyor…"


def _preview_value(value, limit: int = ROUTING_PREVIEW_NAME_CHARS) -> str:
    text = redact_task_text("" if value is None else str(value)) or ""
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text or "-"


def _preview_candidates(candidates, name_key: str) -> list:
    rows = [item for item in candidates or [] if isinstance(item, dict)]
    lines = ["Adaylar:"] if rows else []
    for item in rows[:ROUTING_PREVIEW_MAX_CANDIDATES]:
        state = "uygun" if item.get("eligible") else "uygun değil"
        lines.append(
            f"- {_preview_value(item.get(name_key))} · {state}"
            f" · puan {_preview_value(item.get('score'))}"
            f" · {_preview_value(item.get('reason'), ROUTING_PREVIEW_REASON_CHARS)}"
        )
    if len(rows) > ROUTING_PREVIEW_MAX_CANDIDATES:
        lines.append(f"(+{len(rows) - ROUTING_PREVIEW_MAX_CANDIDATES} aday gösterilmiyor)")
    return lines


def routing_preview_text(preview: dict) -> str:
    """Plain text of GET /routing/{p}/preview: who would be picked, and why."""
    routing = preview.get("routing") if isinstance(preview.get("routing"), dict) else {}
    selected = routing.get("selected_agent")
    lines = [
        f"Seçilecek ajan: {_preview_value(selected) if selected else 'yok (uygun ajan bulunamadı)'}",
        f"Mod: {_preview_value(routing.get('mode'))}",
        f"Gerekçe: {_preview_value(routing.get('reason'), ROUTING_PREVIEW_REASON_CHARS)}",
    ]
    lines += _preview_candidates(routing.get("candidate_scores"), "agent")
    lines.append("Önizleme kaydedilmez; görev gönderildiğinde daemon yeniden yönlendirir.")
    return "\n".join(lines)


def reviewer_preview_text(preview: dict) -> str:
    """Plain text of GET /reviewer-routing/{p}/{id}/preview."""
    selected = preview.get("selected_reviewer")
    lines = [
        f"Seçilecek reviewer: {_preview_value(selected) if selected else 'yok (uygun reviewer bulunamadı)'}",
        f"Mod: {_preview_value(preview.get('mode'))}"
        f" · uygulayan ajan: {_preview_value(preview.get('implementing_agent'))}",
        f"Gerekçe: {_preview_value(preview.get('reason'), ROUTING_PREVIEW_REASON_CHARS)}",
    ]
    lines += _preview_candidates(preview.get("candidate_scores"), "reviewer")
    lines.append(
        "Önizleme kaydedilmez ve yalnız proje politikasındaki hariç tutmaları uygular; "
        "\"Hariç tut\" alanı çalıştırmada ayrıca eklenir."
    )
    return "\n".join(lines)


def preview_error_text(error) -> str:
    """Redacted, bounded reason a preview failed (ApiError detail when present)."""
    reason = error.detail if isinstance(error, ApiError) and error.detail else error
    return f"Önizleme alınamadı: {_preview_value(reason, ROUTING_PREVIEW_ERROR_CHARS)}"


class CreateTaskDialog(QDialog):
    """Modern Task Creation Dialog for Virtuoso Desktop V2."""

    def __init__(
        self,
        api_client: DesktopApiClient,
        projects: Optional[list] = None,
        default_project: Optional[str] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.client = api_client
        self.created_task: Optional[dict] = None
        self.projects = list(projects or [])
        self.default_project = default_project

        self.setWindowTitle("Yeni Görev Oluştur — Virtuoso Studio")
        self.setMinimumWidth(540)
        self.setMinimumHeight(440)

        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        header_lbl = QLabel(
            "<h3 style='margin:0; color:#38bdf8;'>🎼 Yeni Görev Orkestrasyonu</h3>"
            "<p style='margin:4px 0 0; color:#94a3b8; font-size:12px;'>"
            "Ajanlara atanacak yeni bir görev oluşturun ve parametreleri belirleyin."
            "</p>"
        )
        layout.addWidget(header_lbl)

        form = QFormLayout()
        form.setSpacing(10)

        # 1. Project selection / entry
        self.project_combo = QComboBox(self)
        self.project_combo.setEditable(True)
        self.project_combo.addItem("Yeni Proje (otomatik)", "")
        for p in self.projects:
            self.project_combo.addItem(f"📁 {p}", p)

        if self.default_project and self.default_project in self.projects:
            idx = self.project_combo.findData(self.default_project)
            if idx >= 0:
                self.project_combo.setCurrentIndex(idx)
        self.project_combo.setToolTip(
            "Listeden bir proje seçin ya da yeni projenin adını yazın "
            "(küçük harf, rakam ve tire). Boş bırakılırsa ad görev açıklamasından türetilir."
        )

        form.addRow("Proje:", self.project_combo)

        # 2. Agent selection
        self.agent_combo = QComboBox(self)
        self.agent_combo.addItem("Auto (Deterministik Yönlendirme)", "auto")
        for key, label in TASK_AGENT_CHOICES:
            self.agent_combo.addItem(label, key)
        form.addRow("Hedef Ajan:", self.agent_combo)

        # Agents automatic routing must not pick; the chosen agent cannot be excluded.
        excluded_row = QHBoxLayout()
        excluded_row.setSpacing(12)
        self.excluded_checks = {}
        for key, label in TASK_AGENT_CHOICES:
            box = QCheckBox(label.split(" (")[0], self)
            box.setToolTip(f"Yönlendirme '{key}' ajanını seçmesin")
            # The theme draws disabled boxes like enabled ones; the chosen agent must look unavailable.
            box.setStyleSheet("QCheckBox:disabled { color: #64748b; }")
            self.excluded_checks[key] = box
            excluded_row.addWidget(box)
        excluded_row.addStretch()
        form.addRow("Hariç Tutulan Ajanlar:", excluded_row)
        self.agent_combo.currentIndexChanged.connect(self._sync_excluded_agents)

        # 3. Description (Prompt)
        self.desc_input = QPlainTextEdit(self)
        self.desc_input.setPlaceholderText(
            "Görev talimatını ve kabul kriterlerini detaylı olarak açıklayın...\n"
            "Örn: calc.py içine multiply ve divide fonksiyonlarını ekle, sıfıra bölme testlerini yaz."
        )
        self.desc_input.setMinimumHeight(140)
        form.addRow("Görev Açıklaması *:", self.desc_input)

        # 4. Advanced capabilities (Optional)
        self.req_caps_input = QLineEdit(self)
        # Locked by the read-only preset: shown dimmed so it does not look editable.
        self.req_caps_input.setStyleSheet("QLineEdit[readOnly=\"true\"] { color: #94a3b8; background-color: #111827; }")
        self.req_caps_input.setPlaceholderText("Örn: code.modify, test.write")
        form.addRow("Gerekli Yetenekler:", self.req_caps_input)

        self.pref_caps_input = QLineEdit(self)
        self.pref_caps_input.setPlaceholderText("Örn: fast.execution")
        form.addRow("Tercih Edilen Yetenekler:", self.pref_caps_input)

        self.read_only_check = QCheckBox("Salt okuma analizi (kod değişikliği beklenmez)", self)
        self.read_only_check.setToolTip(
            f"Gerekli yetenek '{READ_ONLY_TASK_CAPABILITY}' olur; değişiklik üretmeyen çalıştırma "
            "başarılı sayılır ve sonuç salt okuma raporu olarak görünür (Telegram /analyze ile aynı)."
        )
        self.read_only_check.toggled.connect(self._sync_read_only)
        form.addRow("", self.read_only_check)

        # 5. One file or image, sent like the Web form's "Dosya" field.
        self.attachment_path: Optional[str] = None
        attachment_row = QHBoxLayout()
        self.attachment_label = QLabel(TASK_ATTACHMENT_NONE, self)
        self.attachment_label.setTextFormat(Qt.PlainText)
        self.attachment_label.setWordWrap(True)
        self.attach_btn = QPushButton("Dosya Seç…", self)
        self.attach_btn.clicked.connect(self._choose_attachment)
        self.clear_attachment_btn = QPushButton("Kaldır", self)
        self.clear_attachment_btn.clicked.connect(lambda: self.set_attachment(None))
        self.clear_attachment_btn.setEnabled(False)
        attachment_row.addWidget(self.attachment_label, 1)
        attachment_row.addWidget(self.attach_btn)
        attachment_row.addWidget(self.clear_attachment_btn)
        form.addRow("Ek Dosya/Görsel:", attachment_row)

        layout.addLayout(form)

        # 6. Read-only routing preview: which agent the daemon would pick now.
        preview_row = QHBoxLayout()
        self.preview_btn = QPushButton("Yönlendirmeyi Önizle", self)
        self.preview_btn.setToolTip("Görevi göndermeden hangi ajanın seçileceğini gösterir; hiçbir şey kaydedilmez.")
        self.preview_btn.clicked.connect(self.preview_routing)
        preview_row.addWidget(self.preview_btn)
        preview_row.addStretch()
        layout.addLayout(preview_row)
        self.routing_preview = QPlainTextEdit(self)
        self.routing_preview.setReadOnly(True)
        self.routing_preview.setMaximumHeight(140)
        self.routing_preview.setPlainText(ROUTING_PREVIEW_EMPTY)
        layout.addWidget(self.routing_preview)
        self._preview_shown = False
        self.project_combo.currentTextChanged.connect(self._mark_preview_stale)
        self.agent_combo.currentIndexChanged.connect(self._mark_preview_stale)
        self.req_caps_input.textChanged.connect(self._mark_preview_stale)
        self.pref_caps_input.textChanged.connect(self._mark_preview_stale)
        for box in self.excluded_checks.values():
            box.toggled.connect(self._mark_preview_stale)

        # Buttons
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        self.submit_btn = button_box.button(QDialogButtonBox.Ok)
        self.submit_btn.setText("Görevi Başlat (Submit)")
        self.submit_btn.setStyleSheet("background-color: #0284c7; color: white; font-weight: bold; padding: 6px 16px;")
        button_box.button(QDialogButtonBox.Cancel).setText("İptal")
        button_box.accepted.connect(self._validate_and_submit)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def _sync_excluded_agents(self) -> None:
        selected = self.agent_combo.currentData()
        for key, box in self.excluded_checks.items():
            if key == selected:
                box.setChecked(False)
            box.setEnabled(key != selected)

    def _sync_read_only(self, checked: bool) -> None:
        if checked:
            self._typed_required_caps = self.req_caps_input.text()
            self.req_caps_input.setText(READ_ONLY_TASK_CAPABILITY)
        else:
            self.req_caps_input.setText(getattr(self, "_typed_required_caps", ""))
        self.req_caps_input.setReadOnly(checked)

    def _choose_attachment(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Göreve Dosya veya Görsel Ekle", "", TASK_ATTACHMENT_FILTER)
        if path:
            self.set_attachment(path)

    def set_attachment(self, path: Optional[str]) -> bool:
        """Select one attachment (``None`` clears it); refuses what cannot be sent."""
        if not path:
            self.attachment_path = None
            self.attachment_label.setText(TASK_ATTACHMENT_NONE)
            self.clear_attachment_btn.setEnabled(False)
            return True
        try:
            size = os.path.getsize(path)
        except OSError as err:
            QMessageBox.warning(self, "Ek Okunamadı", f"Dosya okunamadı:\n{redact_task_text(str(err))}")
            return False
        if not os.path.isfile(path):
            QMessageBox.warning(self, "Ek Geçersiz", "Yalnızca tek bir dosya eklenebilir.")
            return False
        if size > ATTACHMENT_READ_LIMIT_BYTES:
            QMessageBox.warning(
                self,
                "Ek Çok Büyük",
                f"Dosya {ATTACHMENT_READ_LIMIT_BYTES // (1024 * 1024)} MiB sınırını aşıyor.",
            )
            return False
        self.attachment_path = path
        self.attachment_label.setText(
            f"{os.path.basename(path)} ({attachment_size_text(size)}) · "
            "sınırı daemon belirler (varsayılan 10 MiB)"
        )
        self.clear_attachment_btn.setEnabled(True)
        return True

    def selected_excluded_agents(self) -> str:
        return ",".join(key for key, box in self.excluded_checks.items() if box.isChecked())

    def selected_project(self) -> Optional[str]:
        """The chosen or typed project; ``None`` asks the daemon to create one."""
        selected_data = self.project_combo.currentData()
        current_text = self.project_combo.currentText().replace("📁 ", "").strip()
        return selected_data if selected_data else (current_text if current_text and current_text != "Yeni Proje (otomatik)" else None)

    def selected_required_capabilities(self) -> str:
        return (
            READ_ONLY_TASK_CAPABILITY
            if self.read_only_check.isChecked()
            else self.req_caps_input.text().strip()
        )

    def _mark_preview_stale(self, *_args) -> None:
        if self._preview_shown:
            self.routing_preview.setPlainText(ROUTING_PREVIEW_STALE)
            self._preview_shown = False

    def preview_routing(self) -> None:
        """Ask the daemon which agent it would pick; read-only, nothing is sent."""
        project = self.selected_project()
        if not project:
            self.routing_preview.setPlainText(ROUTING_PREVIEW_NEEDS_PROJECT)
            self._preview_shown = False
            return
        try:
            result = self.client.preview_routing(
                project,
                agent=self.agent_combo.currentData() or "auto",
                required_capabilities=self.selected_required_capabilities(),
                preferred_capabilities=self.pref_caps_input.text().strip(),
                excluded_agents=self.selected_excluded_agents(),
            )
        except (ApiError, DaemonConnectionError, Exception) as err:
            self.routing_preview.setPlainText(preview_error_text(err))
            self._preview_shown = False
            return
        self.routing_preview.setPlainText(routing_preview_text(result if isinstance(result, dict) else {}))
        self._preview_shown = True

    def _validate_and_submit(self) -> None:
        desc = self.desc_input.toPlainText().strip()
        if not desc:
            QMessageBox.warning(self, "Eksik Açıklama", "Lütfen görev açıklamasını giriniz.")
            return

        proj = self.selected_project()
        agent = self.agent_combo.currentData() or "auto"
        req_caps = self.selected_required_capabilities()
        pref_caps = self.pref_caps_input.text().strip()
        excluded = self.selected_excluded_agents()
        if self.excluded_checks and len(excluded.split(",")) == len(self.excluded_checks) and agent == "auto":
            QMessageBox.warning(
                self, "Ajan Kalmadı", "Otomatik yönlendirme için en az bir ajanı hariç tutmayın."
            )
            return

        self.submit_btn.setEnabled(False)
        self.submit_btn.setText("Gönderiliyor...")

        submission = dict(
            description=desc,
            project=proj,
            agent=agent,
            required_capabilities=req_caps,
            preferred_capabilities=pref_caps,
            excluded_agents=excluded,
        )
        if proj and proj not in self.projects:
            # A typed name that is not a listed project asks the daemon to
            # create a project under that name (#179); it validates the name.
            submission["project"] = None
            submission["new_project"] = proj
        if self.attachment_path:
            submission["attachment_path"] = self.attachment_path
        try:
            res = self.client.submit_task(**submission)
            self.created_task = res
            task_id = res.get("task_id", "yeni görev")
            target_proj = res.get("project", proj or "otomatik")
            QMessageBox.information(
                self,
                "Görev Oluşturuldu",
                f"Görev başarıyla orkestrasyona iletildi!\n\nGörev ID: {task_id}\nProje: {target_proj}"
            )
            self.accept()
        except (ApiError, DaemonConnectionError, Exception) as err:
            # A refusal from the daemon (e.g. a project that is not a Git
            # repository, #44) carries a readable reason; show it as is.
            reason = err.detail if isinstance(err, ApiError) and err.detail else err
            if isinstance(err, ApiError) and err.status_code == 413:
                reason = "Ek dosya daemon'un yükleme sınırını aşıyor."
            QMessageBox.critical(
                self, "Görev Oluşturma Hatası", f"Görev iletilemedi:\n{redact_task_text(str(reason))}"
            )
            self.submit_btn.setEnabled(True)
            self.submit_btn.setText("Görevi Başlat (Submit)")



class CreateGoalDialog(QDialog):
    """Create a goal for a project (#88 P1-3).

    A goal holds no plan or task yet: a planner has to generate a proposal,
    which then still needs a decision and activation.
    """

    def __init__(self, project: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Yeni Hedef - {project}")
        self.setMinimumWidth(520)
        layout = QVBoxLayout(self)
        info = QLabel(
            f"Proje: {project}\n\nHedef, plan üretilene kadar görev oluşturmaz. "
            "Başlık ve açıklama planlayıcıya aynen iletilir; kimlik bilgisi yazmayın.",
            self,
        )
        info.setTextFormat(Qt.PlainText)
        info.setWordWrap(True)
        layout.addWidget(info)
        form = QFormLayout()
        self.title_edit = QLineEdit(self)
        self.title_edit.setMaxLength(GOAL_TITLE_MAX_CHARS)
        self.title_edit.setPlaceholderText(f"Kısa başlık (en fazla {GOAL_TITLE_MAX_CHARS} karakter)")
        form.addRow("Başlık:", self.title_edit)
        self.description_edit = QPlainTextEdit(self)
        self.description_edit.setPlaceholderText(
            f"Ne yapılmalı, kabul ölçütleri ve sınırlar (en fazla {GOAL_DESCRIPTION_MAX_CHARS} karakter)"
        )
        form.addRow("Açıklama:", self.description_edit)
        layout.addLayout(form)
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        button_box.button(QDialogButtonBox.Ok).setText("Hedefi Oluştur")
        button_box.button(QDialogButtonBox.Cancel).setText("İptal")
        button_box.accepted.connect(self._validate_and_accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def _validate_and_accept(self) -> None:
        title, description = self.get_values()
        if not title or not description:
            QMessageBox.warning(self, "Eksik Bilgi", "Hedef için başlık ve açıklama zorunludur.")
            return
        if len(description) > GOAL_DESCRIPTION_MAX_CHARS:
            QMessageBox.warning(
                self,
                "Açıklama Çok Uzun",
                f"Açıklama en fazla {GOAL_DESCRIPTION_MAX_CHARS} karakter olabilir (şu an {len(description)}).",
            )
            return
        self.accept()

    def get_values(self) -> tuple:
        return self.title_edit.text().strip(), self.description_edit.toPlainText().strip()


class GeneratePlanDialog(QDialog):
    """Pick a planner for a plan or replan proposal (#88 P1-3).

    The result is advisory: it creates no task and still needs a decision.
    ``context`` is plain text naming the goal (and the replan reason).
    """

    def __init__(self, context: str, planners, parent=None, *, replan: bool = False) -> None:
        super().__init__(parent)
        self.setWindowTitle("Revizyon Planı Üret" if replan else "Plan Üret")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        info = QLabel(
            f"{context}\n\nPlanlayıcı ajan çalıştırılır ve birkaç dakika sürebilir. "
            "Sonuç yalnızca bir tekliftir: görev oluşturmaz, onay ve aktivasyon ayrıca gerekir."
            + ("\nDaemon yeni teklifi kaynak sürümle karşılaştırır." if replan else ""),
            self,
        )
        info.setTextFormat(Qt.PlainText)
        info.setWordWrap(True)
        layout.addWidget(info)
        form = QFormLayout()
        self.planner_combo = QComboBox(self)
        for name in planners:
            self.planner_combo.addItem(str(name), str(name))
        form.addRow("Planlayıcı:", self.planner_combo)
        layout.addLayout(form)
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        button_box.button(QDialogButtonBox.Ok).setText("Planı Üret")
        button_box.button(QDialogButtonBox.Cancel).setText("İptal")
        button_box.button(QDialogButtonBox.Ok).setEnabled(self.planner_combo.count() > 0)
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def get_planner(self) -> str:
        return str(self.planner_combo.currentData() or "")


class PlanExecutionConfirmDialog(QDialog):
    """Confirm activating or cancelling a plan version (#88 P1-3).

    Both are final: activation turns the nodes into tasks, cancellation blocks
    the plan's waiting tasks and closes the goal. The button stays disabled
    until the operator ticks that they understand it cannot be undone.
    """

    TEXTS = {
        "activate": (
            "Plan Sürümünü Aktive Et",
            "Sürümü Aktive Et",
            "Onaylı DAG'ın düğümleri göreve dönüştürülür ve sırası gelen görevler kuyruğa girer. "
            "Bu sürüm bir revizyonsa önceki sürümün bekleyen görevleri engellenir ve o sürümün "
            "yerini bu sürüm alır. Önceki sürümde çalışan veya inceleme bekleyen düğüm varsa "
            "daemon aktivasyonu reddeder.",
        ),
        "cancel": (
            "Planı İptal Et",
            "Planı İptal Et",
            "Planın kuyruktaki ve engelli görevleri plan_cancelled gerekçesiyle engellenir, "
            "hedef iptal edilir. Çalışan, iptal bekleyen veya yeniden denemeyi bekleyen düğüm "
            "varsa daemon iptali reddeder; tamamlanmış görevler etkilenmez.",
        ),
        "publish": (
            "Planı Publish Et",
            "Hedef Dala Merge Et",
            "Preflight'tan geçmiş plan entegrasyonu hedef dala merge edilir. Hedef dal "
            "preflight'tan sonra ilerlediyse daemon reddeder; yeniden preflight gerekir.",
        ),
    }

    def __init__(self, action: str, context: str, parent=None) -> None:
        super().__init__(parent)
        title, button, warning = self.TEXTS[action]
        self.setWindowTitle(title)
        self.setMinimumWidth(500)
        layout = QVBoxLayout(self)
        info = QLabel(f"{context}\n\n{warning}", self)
        info.setTextFormat(Qt.PlainText)
        info.setWordWrap(True)
        layout.addWidget(info)
        alert = QLabel("Bu işlem geri alınamaz.", self)
        alert.setTextFormat(Qt.PlainText)
        alert.setStyleSheet("color: #f87171; font-weight: 600;")
        layout.addWidget(alert)
        self.confirm_check = QCheckBox("Bu işlemin geri alınamayacağını anlıyorum", self)
        self.confirm_check.setStyleSheet("QCheckBox:disabled { color: #64748b; }")
        layout.addWidget(self.confirm_check)
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        self.ok_button = button_box.button(QDialogButtonBox.Ok)
        self.ok_button.setText(button)
        self.ok_button.setEnabled(False)
        button_box.button(QDialogButtonBox.Cancel).setText("Vazgeç")
        self.confirm_check.toggled.connect(self.ok_button.setEnabled)
        button_box.accepted.connect(self._accept_if_confirmed)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def _accept_if_confirmed(self) -> None:
        if self.confirm_check.isChecked():
            self.accept()


class CreatePlanIntegrationDialog(QDialog):
    """Compose a completed plan version for publishing (#88 P1-3).

    Nothing is merged yet: the daemon builds an integration workspace from the
    nodes' accepted snapshots; validation, a publish proposal, preflight and
    publish follow as separate steps.
    """

    def __init__(self, context: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Plan Entegrasyonu Oluştur")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        info = QLabel(
            f"{context}\n\nKabul edilmiş düğüm snapshot'ları tek bir entegrasyon çalışma alanında "
            "birleştirilir; hedef dala henüz bir şey yazılmaz. Bu hedefin önceki sürümlere ait "
            "entegrasyonları geçersiz sayılır.",
            self,
        )
        info.setTextFormat(Qt.PlainText)
        info.setWordWrap(True)
        layout.addWidget(info)
        form = QFormLayout()
        self.branch_edit = QLineEdit(self)
        self.branch_edit.setMaxLength(255)
        self.branch_edit.setPlaceholderText("Boş bırakılırsa daemon'un varsayılan hedef dalı")
        form.addRow("Hedef dal:", self.branch_edit)
        layout.addLayout(form)
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        button_box.button(QDialogButtonBox.Ok).setText("Entegrasyonu Oluştur")
        button_box.button(QDialogButtonBox.Cancel).setText("İptal")
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def get_target_branch(self) -> str:
        return self.branch_edit.text().strip()


ISSUE_TYPE_HINTS = {
    "event_delivery": "Outbox teslimatı bekliyor; olay yeniden denenince kaybolur.",
}


def runtime_issue_text(issue: dict) -> str:
    """Plain-text details of one runtime issue from ``/issues.json``."""
    issue = issue if isinstance(issue, dict) else {}
    record_type = str(issue.get("record_type") or "")
    lines = [
        f"Sorun: {issue.get('issue_id') or '-'}",
        f"Proje: {issue.get('project') or '-'} · tür {record_type or '-'}",
        f"Kayıt: {issue.get('path') or '-'}",
        f"İlk görülme: {issue.get('first_seen_at') or '-'} · son görülme: {issue.get('last_seen_at') or '-'}",
        "",
        f"Hata: {issue.get('error') or '-'}",
    ]
    if issue.get("resolved"):
        lines += ["", f"Çözüldü: {issue.get('resolved_at') or '-'} · {issue.get('resolved_by') or '-'}",
                  f"Gerekçe: {issue.get('resolution_reason') or '-'}"]
    if record_type.startswith("artifact_"):
        lines += ["", "Artifact karantinası kendi onay akışını kullanır (Web: /issues/artifacts)."]
    elif record_type in ISSUE_TYPE_HINTS:
        lines += ["", ISSUE_TYPE_HINTS[record_type]]
    return "\n".join(lines)


class IssueResolveDialog(QDialog):
    """Required reason for marking a runtime issue resolved (ADR 0033)."""

    def __init__(self, issue: dict, parent=None) -> None:
        super().__init__(parent)
        self.issue = dict(issue or {})
        self.setWindowTitle("Sorunu Çözüldü Olarak İşaretle")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        info = QLabel(
            "Kayıt silinmez; çözüldü olarak işaretlenir ve denetim olayı yazılır. "
            "Aynı sorun yeniden oluşursa kayıt tekrar açılır. Gerekçe zorunludur.",
            self,
        )
        info.setWordWrap(True)
        layout.addWidget(info)
        summary = QLabel(
            f"{self.issue.get('project') or '-'} · {self.issue.get('record_type') or '-'}", self
        )
        summary.setTextFormat(Qt.PlainText)
        layout.addWidget(summary)
        self.reason_text = QPlainTextEdit(self)
        self.reason_text.setPlaceholderText(
            f"Gerekçe (zorunlu, en fazla {ISSUE_RESOLVE_REASON_MAX_CHARS} karakter)"
        )
        self.reason_text.textChanged.connect(self._apply)
        layout.addWidget(self.reason_text)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel, self)
        self.btn_resolve = buttons.addButton("Çözüldü Olarak İşaretle", QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._apply()

    def get_reason(self) -> str:
        return self.reason_text.toPlainText().strip()

    def _apply(self) -> None:
        reason = self.get_reason()
        self.btn_resolve.setEnabled(0 < len(reason) <= ISSUE_RESOLVE_REASON_MAX_CHARS)

    def _on_accept(self) -> None:
        if self.btn_resolve.isEnabled():
            self.accept()


class IssuesDialog(QDialog):
    """Runtime issues (``/issues``) with an optional resolve step (#88 P2-3).

    The dialog never calls the daemon: it asks through signals and the main
    window runs each request in a worker, then hands the new state back with
    ``set_state``. The resolve button follows the daemon's ``can_resolve``.
    """

    resolve_requested = Signal(str, str)
    refresh_requested = Signal()

    COLUMNS = ("Son görülme", "Proje", "Tür", "Durum", "Hata")

    def __init__(self, state: dict, parent=None) -> None:
        super().__init__(parent)
        self.state: dict = {}
        self._busy = False
        self._rows: list = []
        self.setWindowTitle("Çalışma Zamanı Sorunları")
        self.setMinimumSize(860, 560)
        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        self.lbl_summary = QLabel("", self)
        self.lbl_summary.setTextFormat(Qt.PlainText)
        top.addWidget(self.lbl_summary, 1)
        self.show_resolved = QCheckBox("Çözülenleri göster", self)
        self.show_resolved.toggled.connect(lambda _checked: self._render())
        top.addWidget(self.show_resolved)
        layout.addLayout(top)

        self.table = QTableWidget(0, len(self.COLUMNS), self)
        self.table.setHorizontalHeaderLabels(list(self.COLUMNS))
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        layout.addWidget(self.table, 3)

        self.details = QPlainTextEdit(self)
        self.details.setReadOnly(True)
        layout.addWidget(self.details, 2)

        row = QHBoxLayout()
        self.btn_resolve = QPushButton("Çözüldü Olarak İşaretle…", self)
        self.btn_resolve.setStyleSheet("QPushButton:disabled { color: #64748b; }")
        self.btn_resolve.clicked.connect(self._on_resolve_clicked)
        row.addWidget(self.btn_resolve)
        row.addStretch(1)
        self.btn_refresh = QPushButton("Yenile", self)
        self.btn_refresh.clicked.connect(self._on_refresh_clicked)
        row.addWidget(self.btn_refresh)
        close_btn = QPushButton("Kapat", self)
        close_btn.clicked.connect(self.reject)
        row.addWidget(close_btn)
        layout.addLayout(row)
        self.set_state(state)

    def _issues(self) -> list:
        items = self.state.get("issues")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def set_state(self, state: dict) -> None:
        self.state = dict(state) if isinstance(state, dict) else {}
        issues = self._issues()
        total = int(self.state.get("count") or len(issues))
        open_count = int(self.state.get("open_count") or sum(1 for i in issues if not i.get("resolved")))
        summary = f"Toplam: {total} · açık: {open_count}"
        if len(issues) < total:
            summary += f" · en yeni {len(issues)} kayıt gösteriliyor"
        if not self.state.get("can_resolve"):
            summary += " · çözme yetkiniz yok (quarantine.acknowledge)"
        self.lbl_summary.setText(summary)
        self._render()

    def _render(self) -> None:
        selected = self.selected_issue_id()
        show_resolved = self.show_resolved.isChecked()
        self._rows = [item for item in self._issues() if show_resolved or not item.get("resolved")]
        self.table.blockSignals(True)
        self.table.clearSelection()
        self.table.setRowCount(len(self._rows))
        for row, item in enumerate(self._rows):
            values = (
                str(item.get("last_seen_at") or "-"),
                str(item.get("project") or "-"),
                str(item.get("record_type") or "-"),
                "çözüldü" if item.get("resolved") else "açık",
                str(item.get("error") or "-").replace("\n", " ")[:200],
            )
            for column, value in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(value))
        self.table.resizeColumnsToContents()
        ids = [str(item.get("issue_id") or "") for item in self._rows]
        if selected in ids:
            self.table.selectRow(ids.index(selected))
        elif ids:
            self.table.selectRow(0)
        self.table.blockSignals(False)
        self._on_selection_changed()

    def selected_issue(self) -> Optional[dict]:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        row = rows[0].row() if rows else -1
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def selected_issue_id(self) -> str:
        issue = self.selected_issue() if self._rows else None
        return str(issue.get("issue_id") or "") if issue else ""

    def set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self._apply()

    def _on_selection_changed(self) -> None:
        issue = self.selected_issue()
        if issue:
            self.details.setPlainText(runtime_issue_text(issue))
        else:
            self.details.setPlainText(
                "Gösterilecek kayıt yok." if self.show_resolved.isChecked()
                else "Açık çalışma zamanı sorunu yok."
            )
        self._apply()

    def _apply(self) -> None:
        issue = self.selected_issue()
        allowed = bool(issue and issue.get("can_resolve"))
        self.btn_resolve.setEnabled(allowed and not self._busy)
        if not self.state.get("can_resolve"):
            tip = "Bu kullanıcının quarantine.acknowledge yetkisi yok."
        elif not allowed:
            tip = "Seçili kayıt buradan çözülemez (çözülmüş, artifact karantinası veya outbox)."
        else:
            tip = "Gerekçe isteyen ayrı pencere açar."
        self.btn_resolve.setToolTip(tip)
        self.btn_refresh.setEnabled(not self._busy)

    def _on_refresh_clicked(self) -> None:
        if not self._busy:
            self.refresh_requested.emit()

    def _on_resolve_clicked(self) -> None:
        issue = self.selected_issue()
        if self._busy or not issue or not issue.get("can_resolve"):
            return
        dialog = IssueResolveDialog(issue, self)
        try:
            accepted = dialog.exec() == QDialog.Accepted
            reason = dialog.get_reason()
        finally:
            dialog.deleteLater()
        if accepted and reason:
            self.resolve_requested.emit(str(issue.get("issue_id") or ""), reason)


# Gate reasons from GET /tasks/{p}/{id}/advisory-reviews.json (#88).
ADVISORY_BLOCKED_TEXT = {
    "permission_denied": "Bu kullanıcının review.advisory.run yetkisi yok.",
    "review_not_pending": "Advisory review yalnız inceleme bekleyen görevde çalışır.",
    "snapshot_required": "Önce çalışma alanının snapshot commit'i alınmalı.",
    "no_reviewers": "Daemon'da tanımlı reviewer yok.",
}
ADVISORY_DEFAULT_REVIEWER = "Varsayılan (daemon seçer)"


def advisory_review_text(view: dict) -> str:
    """Plain text of the daemon's redacted, bounded advisory evidence."""
    lines = []
    for item in view.get("suggestions") or []:
        if not isinstance(item, dict):
            continue
        state = "güncel" if item.get("fresh") else str(item.get("effective_status") or "-")
        lines.append(
            f"[{item.get('reviewer') or '-'}] {item.get('verdict') or '-'}"
            f" · güven %{float(item.get('confidence') or 0.0) * 100:.0f}"
            f" · {state} · snapshot {item.get('snapshot_commit') or '-'}"
        )
        for text in (item.get("summary"), item.get("failure_reason")):
            if text:
                lines.append(f"  {text}")
        for finding in item.get("findings") or []:
            if isinstance(finding, dict):
                line = finding.get("line_start")
                place = f"{finding.get('file') or '-'}:{line if line is not None else '-'}"
                lines.append(
                    f"  - {finding.get('severity') or '-'} {place}: "
                    f"{finding.get('title') or '-'} — {finding.get('message') or ''}"
                )
        hidden = int(item.get("finding_count") or 0) - len(item.get("findings") or [])
        if hidden > 0:
            lines.append(f"  (+{hidden} bulgu gösterilmiyor)")
        lines.append("")
    total = int(view.get("suggestion_count") or 0)
    shown = len(view.get("suggestions") or [])
    if total > shown:
        lines.append(f"Yalnız son {shown} kayıt gösteriliyor (toplam {total}).")
    return "\n".join(lines).strip() or "Henüz advisory review kaydı yok."


class AdvisoryReviewDialog(QDialog):
    """Show advisory evidence and ask to run a new advisory review (#88).

    The daemon's ``can_run`` enables the run button; the daemon still decides.
    The result is advisory only: Accept / Rework / Reject stays separate.
    ``preview_requested`` carries the requested reviewer ("auto" for the
    default); the caller answers with ``set_preview`` / ``set_preview_error``.
    """

    preview_requested = Signal(str)

    def __init__(self, task_id: str, view: dict, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Advisory İnceleme - {task_id}")
        self.resize(640, 480)
        layout = QVBoxLayout(self)
        note = QLabel(
            "Sonuç yalnızca tavsiyedir; Kabul / Rework / Ret kararı ayrı kalır.", self
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        self.evidence = QPlainTextEdit(self)
        self.evidence.setReadOnly(True)
        self.evidence.setPlainText(advisory_review_text(view))
        layout.addWidget(self.evidence, 1)

        form = QFormLayout()
        self.reviewer_combo = QComboBox(self)
        self.reviewer_combo.addItem(ADVISORY_DEFAULT_REVIEWER, "")
        for name in view.get("reviewers") or []:
            self.reviewer_combo.addItem(str(name), str(name))
        form.addRow("Reviewer:", self.reviewer_combo)
        self.excluded_edit = QLineEdit(self)
        self.excluded_edit.setPlaceholderText("İsteğe bağlı, virgülle ayrılmış reviewer adları")
        form.addRow("Hariç tut:", self.excluded_edit)
        layout.addLayout(form)

        self.can_run = bool(view.get("can_run"))
        reason = str(view.get("blocked_reason") or "")
        self.blocked_label = QLabel(
            ADVISORY_BLOCKED_TEXT.get(reason, "Daemon advisory review çalıştırmaya izin vermiyor."),
            self,
        )
        self.blocked_label.setTextFormat(Qt.PlainText)
        self.blocked_label.setWordWrap(True)
        self.blocked_label.setVisible(not self.can_run)
        layout.addWidget(self.blocked_label)
        for widget in (self.reviewer_combo, self.excluded_edit):
            widget.setEnabled(self.can_run)

        # Read-only reviewer preview; the daemon needs the review snapshot.
        preview_row = QHBoxLayout()
        self.preview_btn = QPushButton("Reviewer Seçimini Önizle", self)
        self.preview_btn.setToolTip("Hangi reviewer'ın seçileceğini gösterir; hiçbir şey kaydedilmez.")
        self.preview_btn.setEnabled(reason != "snapshot_required")
        self.preview_btn.clicked.connect(self._on_preview_clicked)
        preview_row.addWidget(self.preview_btn)
        preview_row.addStretch()
        layout.addLayout(preview_row)
        self.preview_output = QPlainTextEdit(self)
        self.preview_output.setReadOnly(True)
        self.preview_output.setMaximumHeight(120)
        self.preview_output.setPlainText(
            REVIEWER_PREVIEW_EMPTY if self.preview_btn.isEnabled() else ADVISORY_BLOCKED_TEXT["snapshot_required"]
        )
        layout.addWidget(self.preview_output)
        self.reviewer_combo.currentIndexChanged.connect(self._mark_preview_stale)

        buttons = QDialogButtonBox(QDialogButtonBox.Close, self)
        self.run_btn = buttons.addButton("Advisory Review Çalıştır", QDialogButtonBox.AcceptRole)
        self.run_btn.setEnabled(self.can_run)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self) -> None:
        if self.can_run:
            super().accept()

    def selected_reviewer(self) -> Optional[str]:
        return str(self.reviewer_combo.currentData() or "") or None

    def _on_preview_clicked(self) -> None:
        self.preview_btn.setEnabled(False)
        self.preview_output.setPlainText(REVIEWER_PREVIEW_PENDING)
        self.preview_requested.emit(self.selected_reviewer() or "auto")

    def _mark_preview_stale(self, *_args) -> None:
        if self.preview_output.toPlainText() not in (REVIEWER_PREVIEW_EMPTY, REVIEWER_PREVIEW_PENDING):
            self.preview_output.setPlainText(REVIEWER_PREVIEW_STALE)

    def set_preview(self, result) -> None:
        self.preview_output.setPlainText(reviewer_preview_text(result if isinstance(result, dict) else {}))
        self.preview_btn.setEnabled(True)

    def set_preview_error(self, message) -> None:
        self.preview_output.setPlainText(preview_error_text(message))
        self.preview_btn.setEnabled(True)

    def excluded_reviewers(self) -> list[str]:
        return [name.strip() for name in self.excluded_edit.text().split(",") if name.strip()]
