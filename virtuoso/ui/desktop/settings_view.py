"""Settings and System Diagnostics view for Virtuoso Desktop V2."""

import time
from typing import Any, Dict, Optional
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .api_client import DesktopApiClient, ApiError, DaemonConnectionError


class SettingsView(QWidget):
    """Studio Settings View managing daemon connection, polling rates, and diagnostics."""

    refresh_interval_changed = Signal(int)
    reconnect_requested = Signal(str, Optional[str])

    def __init__(self, api_client: DesktopApiClient, refresh_interval_ms: int = 5000, parent=None) -> None:
        super().__init__(parent)
        self.client = api_client
        self.refresh_interval_ms = refresh_interval_ms
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(16)

        title = QLabel("<h2 style='margin:0; color:#f8fafc;'>⚙️ Sistem ve Daemon Ayarları</h2>", self)
        layout.addWidget(title)

        # 1. Connection Group
        conn_group = QGroupBox("DAEMON BAĞLANTI YAPILANDIRMASI", self)
        conn_layout = QFormLayout(conn_group)
        conn_layout.setSpacing(10)

        self.server_url_input = QLineEdit(self.client.base_url, self)
        conn_layout.addRow("Web Ağ Geçidi URL:", self.server_url_input)

        self.socket_path_input = QLineEdit(self.client.socket_path or "", self)
        self.socket_path_input.setPlaceholderText("Örn: /run/user/1000/virtuoso.sock (UDS için)")
        conn_layout.addRow("Unix Domain Socket (UDS):", self.socket_path_input)

        btn_test_layout = QHBoxLayout()
        self.btn_test_conn = QPushButton("⚡ Bağlantıyı Sına (Ping)", self)
        self.btn_test_conn.clicked.connect(self._test_connection)
        btn_test_layout.addWidget(self.btn_test_conn)

        self.lbl_ping_result = QLabel("", self)
        btn_test_layout.addWidget(self.lbl_ping_result)
        btn_test_layout.addStretch()

        conn_layout.addRow("", btn_test_layout)
        layout.addWidget(conn_group)

        # 2. Polling Group
        poll_group = QGroupBox("PERİYODİK GÜNCELLEME (POLLING)", self)
        poll_layout = QFormLayout(poll_group)
        poll_layout.setSpacing(10)

        self.spin_interval = QSpinBox(self)
        self.spin_interval.setRange(1000, 60000)
        self.spin_interval.setSingleStep(1000)
        self.spin_interval.setValue(self.refresh_interval_ms)
        self.spin_interval.setSuffix(" ms")
        poll_layout.addRow("Yenileme Aralığı:", self.spin_interval)

        self.btn_save_interval = QPushButton("Aralığı Uygula", self)
        self.btn_save_interval.setMaximumWidth(140)
        self.btn_save_interval.clicked.connect(self._apply_interval)
        poll_layout.addRow("", self.btn_save_interval)

        layout.addWidget(poll_group)

        # 3. System Diagnostics Group
        diag_group = QGroupBox("SİSTEM VE SERVİS TEŞHİS BİLGİLERİ", self)
        diag_layout = QVBoxLayout(diag_group)

        self.lbl_diagnostics = QLabel(
            "Teşhis verileri yükleniyor...",
            self
        )
        self.lbl_diagnostics.setWordWrap(True)
        self.lbl_diagnostics.setStyleSheet("background-color: #161e2e; padding: 12px; border-radius: 6px; color: #cbd5e1; font-family: Monospace;")
        diag_layout.addWidget(self.lbl_diagnostics)

        layout.addWidget(diag_group)
        layout.addStretch()

    def _test_connection(self) -> None:
        self.lbl_ping_result.setText("Sınanıyor...")
        self.lbl_ping_result.setStyleSheet("color: #38bdf8;")

        t0 = time.time()
        try:
            health = self.client.health()
            elapsed_ms = (time.time() - t0) * 1000
            self.lbl_ping_result.setText(f"✓ Başarılı ({elapsed_ms:.1f} ms) — {health.get('status', 'ok')}")
            self.lbl_ping_result.setStyleSheet("color: #10b981; font-weight: bold;")
        except Exception as err:
            self.lbl_ping_result.setText(f"✕ Hata: {err}")
            self.lbl_ping_result.setStyleSheet("color: #ef4444; font-weight: bold;")

    def _apply_interval(self) -> None:
        val = self.spin_interval.value()
        self.refresh_interval_ms = val
        self.refresh_interval_changed.emit(val)
        QMessageBox.information(self, "Ayar Güncellendi", f"Yenileme sıklığı {val} ms olarak ayarlandı.")

    def update_diagnostics(
        self,
        health: Optional[Dict[str, Any]] = None,
        supervisor: Optional[Dict[str, Any]] = None,
        outbox: Optional[Dict[str, Any]] = None,
    ) -> None:
        lines = [
            "=== VIRTUOSO STUDIO V2 SİSTEM DURUMU ===",
            f"İstemci: Virtuoso Desktop Shell V2 (PySide6 M1b/M2)",
            f"Bağlantı Türü: {'Unix Domain Socket' if self.client.is_uds else 'TCP HTTP'}",
            f"Hedef: {self.client.socket_path if self.client.is_uds else self.client.base_url}",
        ]

        if health:
            lines.append(f"Daemon Durumu: {health.get('status', 'ok')}")
            lines.append(f"Yetkili Principal: {health.get('principal', 'unknown')}")

        if supervisor:
            lines.append(f"Supervisor Durumu: {supervisor.get('state', 'unknown')}")
            lines.append(f"Supervisor PID: {supervisor.get('pid', '-')}")
            lines.append(f"Aktif Görev ID: {supervisor.get('active_task_id') or 'Yok'}")
            lines.append(f"Kira Bitiş Zamanı: {supervisor.get('lease_expires_at') or '-'}")

        if outbox:
            h = outbox.get("health", {})
            lines.append(f"Outbox Bekleyen Olaylar: {h.get('pending_events', 0)}")
            lines.append(f"Outbox Başarısız Gönderim: {h.get('failed_deliveries', 0)}")

        self.lbl_diagnostics.setText("\n".join(lines))
