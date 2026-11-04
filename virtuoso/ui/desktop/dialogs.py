"""Dialogs for Virtuoso Desktop: Rework and Protected Publish."""

from typing import Optional
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from .api_client import DesktopApiClient, ApiError, DaemonConnectionError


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
            status = preflight_res.get("status", "unknown")
            passed = bool(preflight_res.get("preflight_passed", False))
            details = preflight_res.get("preflight_details", {})

            summary = (
                f"Teklif ID: {candidate_id}\n"
                f"Durum: {status}\n"
                f"Preflight Başarılı: {'EVET' if passed else 'HAYIR'}\n"
                f"Hedef Dal: {target_branch or 'default'}\n"
                f"Detaylar: {details}\n"
            )
            self.preflight_status.setPlainText(summary)

            if passed:
                self.publish_id = candidate_id
                self.preflight_passed = True
                self.preflight_target_branch = target_branch
            else:
                self.publish_id = None
                self.preflight_passed = False
                self.preflight_target_branch = None
                QMessageBox.warning(
                    self,
                    "Preflight Başarısız",
                    f"Ön kontrol geçilemedi ({status}). Yayınlama yapılamaz:\n{details}"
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
            QMessageBox.information(
                self,
                "Yayınlama Başarılı",
                f"Yayınlama başarıyla tamamlandı!\nSonuç: {result.get('status', 'succeeded')}"
            )
            self.accept()
        except (ApiError, DaemonConnectionError, Exception) as err:
            QMessageBox.critical(self, "Yayınlama Hatası", f"Yayınlama işlemi başarısız:\n{err}")
