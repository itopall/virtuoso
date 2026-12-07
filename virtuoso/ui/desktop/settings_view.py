"""Settings and System Diagnostics view for Virtuoso Desktop V2."""

import time
import urllib.parse
from typing import Any, Dict, Optional, Tuple
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from virtuoso.core.task_redaction import redact_task_text

from .api_client import DesktopApiClient

POLICY_UNKNOWN = "bilinmiyor"
_POLICY_VALUES = {
    "agent_policy_baseline": ("pilot", "desktop"),
    "deployment_profile": ("pilot", "desktop"),
    "agent_box": ("required", "off"),
}


def connection_target(url: str, socket_path: str) -> Tuple[str, Optional[str]]:
    """Validate the Settings inputs as ``(base_url, socket_path)``.

    A socket path wins over the URL (ADR 0034: a default desktop install
    listens on a Unix socket). Raises ``ValueError`` with a user message.
    """
    url = url.strip()
    socket_path = socket_path.strip()
    if socket_path:
        if not socket_path.startswith("/"):
            raise ValueError("Unix socket yolu mutlak olmalı (/ ile başlamalı).")
        return url, socket_path
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(
            "Socket yolu boşken adres http:// veya https:// ile başlamalı ve bir host içermeli."
        )
    return url, None


def _commit_text(value: Any, length: int = 12) -> str:
    """A commit id as shown: lowercase hex only, anything else reads as unknown."""
    if isinstance(value, str) and 7 <= len(value) <= 40 and all(c in "0123456789abcdef" for c in value):
        return value[:length]
    return POLICY_UNKNOWN


def policy_display(policy: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Shown values for the policy rows; anything unexpected reads as unknown."""
    shown = {}
    for key, allowed in _POLICY_VALUES.items():
        value = policy.get(key) if isinstance(policy, dict) else None
        shown[key] = value if value in allowed else POLICY_UNKNOWN
    return shown


class SettingsView(QWidget):
    """Studio Settings View managing daemon connection, polling rates, and diagnostics."""

    refresh_interval_changed = Signal(int)
    # (base_url, socket_path); socket_path is "" for TCP: Qt signals carry str, not None.
    reconnect_requested = Signal(str, str)

    def __init__(self, api_client: DesktopApiClient, refresh_interval_ms: int = 5000, parent=None) -> None:
        super().__init__(parent)
        self.client = api_client
        self.refresh_interval_ms = refresh_interval_ms
        self._init_ui()

    def _init_ui(self) -> None:
        # The groups need ~900 px of height; on a 768 px screen a plain layout
        # squeezed every form row (#221), so the page scrolls vertically instead.
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        content = QWidget(self.scroll_area)
        self.scroll_area.setWidget(content)
        outer.addWidget(self.scroll_area)

        layout = QVBoxLayout(content)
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

        self.btn_reconnect = QPushButton("🔌 Bu Adrese Bağlan", self)
        self.btn_reconnect.setToolTip(
            "Girilen adresi sınar; yanıt verirse tüm görünümler yeni adrese geçer."
        )
        self.btn_reconnect.clicked.connect(self._request_reconnect)
        btn_test_layout.addWidget(self.btn_reconnect)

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

        # 3. Deployment profile and agent policy baseline (ADR 0032, #113)
        policy_group = QGroupBox("DAĞITIM PROFİLİ VE AJAN POLİTİKASI", self)
        policy_layout = QFormLayout(policy_group)
        policy_layout.setSpacing(10)
        self.lbl_policy_baseline = QLabel(POLICY_UNKNOWN, self)
        self.lbl_deployment_profile = QLabel(POLICY_UNKNOWN, self)
        self.lbl_agent_box = QLabel(POLICY_UNKNOWN, self)
        policy_layout.addRow("Politika tabanı:", self.lbl_policy_baseline)
        policy_layout.addRow("Dağıtım profili:", self.lbl_deployment_profile)
        policy_layout.addRow("Ajan kutusu:", self.lbl_agent_box)
        self.lbl_policy_note = QLabel("Daemon'dan henüz okunmadı.", self)
        self.lbl_policy_note.setWordWrap(True)
        self.lbl_policy_note.setStyleSheet("color: #94a3b8; font-size: 11px;")
        policy_layout.addRow("", self.lbl_policy_note)
        layout.addWidget(policy_group)

        # 4. Installed release (#189, read-only; upgrade stays in the CLI)
        release_group = QGroupBox("KURULU SÜRÜM", self)
        release_layout = QFormLayout(release_group)
        release_layout.setSpacing(10)
        self.lbl_release_version = QLabel(POLICY_UNKNOWN, self)
        self.lbl_release_previous = QLabel(POLICY_UNKNOWN, self)
        self.lbl_release_head = QLabel(POLICY_UNKNOWN, self)
        release_layout.addRow("Kurulu sürüm:", self.lbl_release_version)
        release_layout.addRow("Önceki sürüm:", self.lbl_release_previous)
        release_layout.addRow("Kaynak HEAD:", self.lbl_release_head)
        self.lbl_release_note = QLabel("Daemon'dan henüz okunmadı.", self)
        self.lbl_release_note.setWordWrap(True)
        self.lbl_release_note.setStyleSheet("color: #94a3b8; font-size: 11px;")
        release_layout.addRow("", self.lbl_release_note)
        layout.addWidget(release_group)

        # 5. System Diagnostics Group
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

    def _request_reconnect(self) -> None:
        try:
            base_url, socket_path = connection_target(
                self.server_url_input.text(), self.socket_path_input.text()
            )
        except ValueError as err:
            self.show_reconnect_result(False, str(err))
            return
        self.lbl_ping_result.setText("Bağlanılıyor...")
        self.lbl_ping_result.setStyleSheet("color: #38bdf8;")
        self.reconnect_requested.emit(base_url, socket_path or "")

    def show_reconnect_result(self, ok: bool, message: str) -> None:
        if ok:
            self.lbl_ping_result.setText(f"✓ Bağlandı: {message}")
            self.lbl_ping_result.setStyleSheet("color: #10b981; font-weight: bold;")
            self.server_url_input.setText(self.client.base_url)
            self.socket_path_input.setText(self.client.socket_path or "")
        else:
            text = redact_task_text(message) or "bilinmeyen hata"
            self.lbl_ping_result.setText(f"✕ Bağlanılamadı: {text[:300]}")
            self.lbl_ping_result.setStyleSheet("color: #ef4444; font-weight: bold;")

    def update_policy(self, policy: Optional[Dict[str, Any]]) -> None:
        shown = policy_display(policy)
        self.lbl_policy_baseline.setText(shown["agent_policy_baseline"])
        self.lbl_deployment_profile.setText(shown["deployment_profile"])
        self.lbl_agent_box.setText(shown["agent_box"])
        if not isinstance(policy, dict):
            self.lbl_policy_note.setText(
                "Daemon politika bilgisini döndürmedi (eski sürüm veya yetki yok)."
            )
        elif shown["agent_policy_baseline"] == "desktop":
            self.lbl_policy_note.setText(
                "Masaüstü kurulumu masaüstü politika tabanını bilerek kullanır (ADR 0032)."
            )
        else:
            self.lbl_policy_note.setText("")

    def update_release(self, release: Optional[Dict[str, Any]]) -> None:
        """Show the installed release; only commit ids and counts are rendered."""
        for label in (self.lbl_release_version, self.lbl_release_previous, self.lbl_release_head):
            label.setText(POLICY_UNKNOWN)
        self.lbl_release_note.setStyleSheet("color: #94a3b8; font-size: 11px;")
        if not isinstance(release, dict):
            self.lbl_release_note.setText("Daemon sürüm bilgisini döndürmedi.")
            return
        if release.get("error"):
            text = redact_task_text(str(release["error"])) or "bilinmeyen hata"
            self.lbl_release_note.setText(f"Sürüm okunamadı: {text[:200]}")
            return
        if not release.get("installed"):
            self.lbl_release_note.setText(
                "Kurulu release yok: daemon depodan çalışıyor (kurulum betiğiyle kurulmamış)."
            )
            return
        previous = release.get("previous")
        self.lbl_release_version.setText(_commit_text(release.get("version")))
        self.lbl_release_previous.setText(
            _commit_text(previous.get("version")) if isinstance(previous, dict) else "yok"
        )
        self.lbl_release_head.setText(_commit_text(release.get("source_head"), 12))
        behind = release.get("behind")
        count = release.get("commits_behind")
        if behind is True:
            suffix = f" ({count} commit)" if isinstance(count, int) else ""
            self.lbl_release_note.setText(
                f"⚠ Kurulu sürüm kaynak HEAD'in geride{suffix}. Yükseltme için "
                "scripts/install_desktop_user.py kullanın."
            )
            self.lbl_release_note.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: bold;")
        elif behind is False:
            self.lbl_release_note.setText("Kurulu sürüm kaynak HEAD ile güncel.")
        else:
            self.lbl_release_note.setText("Kaynak HEAD ile karşılaştırılamadı.")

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
            "İstemci: Virtuoso Desktop Shell V2 (PySide6 M1b/M2)",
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
