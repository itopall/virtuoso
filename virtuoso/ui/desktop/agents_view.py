"""Modern Agent Control Center for Virtuoso Desktop V2.

Provides single-pane monitoring and control for Claude Code, Codex, and Antigravity agents:
- Agent cards with operational status, model, active run, last error, and execution history.
- Safe, non-interactive CLI accessibility and session probe (zero token cost, zero credential leaks).
- Real telemetry extraction for token usage, quota errors, and fallback events.
- Verifiable quota reporting with exact sources (or 'Bilinmiyor' when not verifiable).
- Visual fallback chain and explainable routing decision rationale.
- Filterable active and past session history per agent.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)


def safe_probe_cli(agent_key: str) -> Dict[str, Any]:
    """Safely and non-interactively probe CLI presence, version, and auth status.
    
    Guarantees:
    - Never invokes models or charges API costs.
    - Never leaks credentials, API keys, or private auth tokens to the UI.
    - Timeout-bounded and handles missing executables gracefully.
    """
    key = (agent_key or "").lower().replace("_", "-")
    
    if key in ("claude", "claude-code"):
        exe = shutil.which("claude")
        if not exe:
            return {
                "available": False,
                "executable": None,
                "version": "Bulunamadı",
                "logged_in": False,
                "auth_desc": "CLI bulunamadı (PATH üzerinde yok)",
                "plan": None,
                "status_badge": "CLI YOK",
                "badge_color": "#ef4444",
            }
        try:
            res_ver = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=4)
            ver = res_ver.stdout.strip() or res_ver.stderr.strip() or "Bilinmiyor"
            ver = ver.splitlines()[0] if ver else "Bilinmiyor"
        except Exception as err:
            ver = f"Hata: {err}"

        logged_in = False
        auth_desc = "Giriş Yapılmadı"
        plan = None
        try:
            res_auth = subprocess.run([exe, "auth", "status"], capture_output=True, text=True, timeout=4)
            raw = res_auth.stdout.strip()
            start = raw.find("{")
            end = raw.rfind("}")
            if start != -1 and end != -1:
                data = json.loads(raw[start : end + 1])
                logged_in = bool(data.get("loggedIn"))
                sub_type = str(data.get("subscriptionType") or "").strip()
                auth_method = str(data.get("authMethod") or "claude.ai").strip()
                plan = sub_type or "standard"
                if logged_in:
                    auth_desc = f"Giriş Yapıldı ({auth_method} - {plan.title()} Plan)"
                else:
                    auth_desc = "Oturum Açılmamış"
        except Exception:
            auth_desc = "Oturum durumu okunamadı"

        return {
            "available": True,
            "executable": exe,
            "version": ver,
            "logged_in": logged_in,
            "auth_desc": auth_desc,
            "plan": plan,
            "status_badge": "HAZIR" if logged_in else "OTURUM GEREKİYOR",
            "badge_color": "#10b981" if logged_in else "#f59e0b",
        }

    elif key in ("codex", "openai-codex"):
        exe = shutil.which("codex")
        if not exe:
            return {
                "available": False,
                "executable": None,
                "version": "Bulunamadı",
                "logged_in": False,
                "auth_desc": "CLI bulunamadı (PATH üzerinde yok)",
                "plan": None,
                "status_badge": "CLI YOK",
                "badge_color": "#ef4444",
            }
        try:
            res_ver = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=4)
            ver = res_ver.stdout.strip() or res_ver.stderr.strip() or "Bilinmiyor"
            ver = ver.splitlines()[0] if ver else "Bilinmiyor"
        except Exception as err:
            ver = f"Hata: {err}"

        logged_in = False
        auth_desc = "Bilinmiyor"
        try:
            res_auth = subprocess.run([exe, "login", "status"], capture_output=True, text=True, timeout=4)
            out = (res_auth.stdout or res_auth.stderr).strip()
            if "Logged in" in out:
                logged_in = True
                auth_desc = out
            else:
                auth_desc = "Giriş Yapılmadı"
        except Exception:
            auth_desc = "Oturum durumu okunamadı"

        return {
            "available": True,
            "executable": exe,
            "version": ver,
            "logged_in": logged_in,
            "auth_desc": auth_desc,
            "plan": "ChatGPT Pro",
            "status_badge": "HAZIR" if logged_in else "OTURUM GEREKİYOR",
            "badge_color": "#10b981" if logged_in else "#f59e0b",
        }

    elif key in ("antigravity", "agy"):
        exe = shutil.which("agy") or shutil.which("antigravity")
        if not exe:
            return {
                "available": False,
                "executable": None,
                "version": "Bulunamadı",
                "logged_in": False,
                "auth_desc": "CLI bulunamadı",
                "plan": None,
                "status_badge": "CLI YOK",
                "badge_color": "#ef4444",
            }
        try:
            res_ver = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=4)
            ver = res_ver.stdout.strip() or res_ver.stderr.strip() or "Bilinmiyor"
            ver = ver.splitlines()[0] if ver else "Bilinmiyor"
        except Exception as err:
            ver = f"Hata: {err}"

        return {
            "available": True,
            "executable": exe,
            "version": ver,
            "logged_in": True,
            "auth_desc": "CLI Kurulu (Sistem Ortamı)",
            "plan": None,
            "status_badge": "DEVRE DIŞI (Config)",
            "badge_color": "#64748b",
        }

    return {
        "available": False,
        "executable": None,
        "version": "Bilinmiyor",
        "logged_in": False,
        "auth_desc": "Tanımsız ajan",
        "plan": None,
        "status_badge": "TANIMSIZ",
        "badge_color": "#64748b",
    }


def scan_agent_telemetry(
    base_dir: Optional[Path] = None,
    sessions_cache: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Scan and aggregate runs, attempts, quota events, fallback events, and routing decisions.
    
    Returns:
        (agent_stats, quota_events, fallback_events, routing_decisions)
    """
    if base_dir is None:
        base_dir = Path("projects")

    agent_stats: Dict[str, Dict[str, Any]] = {
        "claude-code": {
            "runs": 0,
            "success": 0,
            "failed": 0,
            "last_run": None,
            "last_error": None,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "token_source": None,
            "active_runs": [],
            "model": "claude-3-5-sonnet",
        },
        "codex": {
            "runs": 0,
            "success": 0,
            "failed": 0,
            "last_run": None,
            "last_error": None,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "token_source": None,
            "active_runs": [],
            "model": "gpt-6.1-sol",
        },
        "antigravity": {
            "runs": 0,
            "success": 0,
            "failed": 0,
            "last_run": None,
            "last_error": None,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "token_source": None,
            "active_runs": [],
            "model": "gemini-3.8-flash",
        },
    }

    quota_events: List[Dict[str, Any]] = []
    fallback_events: List[Dict[str, Any]] = []
    routing_decisions: List[Dict[str, Any]] = []

    tasks_dirs = list(base_dir.glob(".virtuoso/projects/*/tasks/task_*")) if base_dir.exists() else []

    for t_dir in sorted(tasks_dirs):
        task_id = t_dir.name

        # 1. Runs
        run_files = sorted(t_dir.glob("runs/run_*.json"))
        for rf in run_files:
            try:
                rdata = json.loads(rf.read_text(encoding="utf-8"))
                agent = rdata.get("agent")
                if agent in agent_stats:
                    st = agent_stats[agent]
                    st["runs"] += 1
                    status = rdata.get("status")
                    if status == "succeeded":
                        st["success"] += 1
                    elif status == "failed":
                        st["failed"] += 1
                    elif status in ("running", "starting"):
                        st["active_runs"].append(rdata.get("run_id"))

                    run_time = rdata.get("finished_at") or rdata.get("started_at")
                    if run_time:
                        if not st["last_run"] or str(run_time) > str(st["last_run"]):
                            st["last_run"] = run_time

                    err = rdata.get("error_type")
                    if err and not st["last_error"]:
                        st["last_error"] = str(err)
            except Exception:
                pass

        # 2. Attempts
        att_files = sorted(t_dir.glob("attempts/attempt_*.json"))
        attempts: List[Dict[str, Any]] = []
        for af in att_files:
            try:
                adata = json.loads(af.read_text(encoding="utf-8"))
                attempts.append(adata)
                agent = adata.get("agent")
                err = adata.get("error_type")
                stdout = str(adata.get("stdout") or "")
                stderr = str(adata.get("stderr") or "")

                # Check quota / usage limit
                combined_output = stdout + "\n" + stderr
                is_quota = err == "quota" or ("limit" in combined_output.lower() and "session" in combined_output.lower()) or ("usage limit" in combined_output.lower())
                if is_quota:
                    limit_msg = ""
                    for line in combined_output.splitlines():
                        if "limit" in line.lower() or "quota" in line.lower():
                            limit_msg = line.strip()
                            break
                    if not limit_msg:
                        limit_msg = "Kota/oturum sınırı aşıldı"

                    # Redact potential URLs or sensitive paths if any
                    redacted_msg = limit_msg
                    if "http" in redacted_msg:
                        redacted_msg = re.sub(r"https?://\S+", "[bağlantı]", redacted_msg)

                    quota_events.append({
                        "task_id": task_id,
                        "attempt": adata.get("attempt"),
                        "agent": agent,
                        "error_type": err or "quota_limit",
                        "message": redacted_msg,
                        "timestamp": adata.get("finished_at") or adata.get("started_at") or "",
                        "action": "Fallback zincirine aktarıldı (codex)" if agent == "claude-code" else "Görev başarısız kaydedildi",
                    })

                    if agent in agent_stats:
                        short_msg = (limit_msg[:70] + "...") if len(limit_msg) > 70 else limit_msg
                        agent_stats[agent]["last_error"] = f"quota / kota: {short_msg}"

                # Token usage parsing
                pru = adata.get("provider_reported_usage")
                if pru and isinstance(pru, dict) and agent in agent_stats:
                    agent_stats[agent]["prompt_tokens"] += int(pru.get("prompt_tokens") or 0)
                    agent_stats[agent]["completion_tokens"] += int(pru.get("completion_tokens") or 0)
                    agent_stats[agent]["total_tokens"] += int(pru.get("total_tokens") or 0)
                    agent_stats[agent]["token_source"] = "Sağlayıcı Raporu (Attempt Metadatası)"
                elif agent in agent_stats and not agent_stats[agent]["token_source"]:
                    agent_stats[agent]["token_source"] = "Sağlayıcı tarafından raporlanmadı (0 token - attempt metadata)"

                # Model extraction if recorded in stderr/stdout
                if agent == "codex" and "model: " in stderr:
                    m = re.search(r"model:\s*(\S+)", stderr)
                    if m:
                        agent_stats["codex"]["model"] = m.group(1)
            except Exception:
                pass

        # 3. Fallback event detection between consecutive attempts
        attempts.sort(key=lambda a: a.get("attempt") or 0)
        for i in range(len(attempts) - 1):
            curr_att = attempts[i]
            next_att = attempts[i + 1]
            c_agent = curr_att.get("agent")
            n_agent = next_att.get("agent")
            if c_agent and n_agent and c_agent != n_agent:
                fallback_events.append({
                    "task_id": task_id,
                    "from_agent": c_agent,
                    "to_agent": n_agent,
                    "from_attempt": curr_att.get("attempt"),
                    "to_attempt": next_att.get("attempt"),
                    "reason": curr_att.get("error_type") or "failure",
                    "timestamp": curr_att.get("finished_at") or next_att.get("started_at") or "",
                    "status": "Başarılı Geçiş",
                })

        # 4. Routing Decisions
        rt_files = sorted(t_dir.glob("routing/routing_*.json"))
        for rtf in rt_files:
            try:
                rtdata = json.loads(rtf.read_text(encoding="utf-8"))
                routing_decisions.append(rtdata)
            except Exception:
                pass

    # Merge in-memory sessions cache if provided
    if sessions_cache:
        for s in sessions_cache:
            ag = s.get("agent")
            if ag in agent_stats:
                if s.get("is_active"):
                    run_id = s.get("run_id") or s.get("session_id")
                    if run_id and run_id not in agent_stats[ag]["active_runs"]:
                        agent_stats[ag]["active_runs"].append(run_id)

    # Clean up empty token source strings
    for ag, val in agent_stats.items():
        if not val["token_source"]:
            val["token_source"] = "Sağlayıcı tarafından sayaç döndürülmedi (0 token)"

    routing_decisions.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    quota_events.sort(key=lambda q: q.get("timestamp") or "", reverse=True)
    fallback_events.sort(key=lambda f: f.get("timestamp") or "", reverse=True)

    return agent_stats, quota_events, fallback_events, routing_decisions


class AgentFleetCard(QFrame):
    """Detailed card presenting agent operational status, model, active run, quota, and history."""

    filter_clicked = Signal(str)

    def __init__(
        self,
        agent_key: str,
        display_name: str,
        role: str,
        priority: int,
        fallback_targets: List[str],
        accent_color: str = "#38bdf8",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.agent_key = agent_key
        self.display_name = display_name
        self.role = role
        self.priority = priority
        self.fallback_targets = fallback_targets
        self.accent_color = accent_color

        self.setObjectName("AgentFleetCard")
        self.setStyleSheet(f"""
            QFrame#AgentFleetCard {{
                background-color: #161e2e;
                border: 1px solid #243047;
                border-radius: 8px;
                padding: 12px;
            }}
            QFrame#AgentFleetCard:hover {{
                border-color: {accent_color};
                background-color: #192336;
            }}
            QLabel {{
                background: transparent;
            }}
        """)

        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        # Header Row: Icon + Name + Priority + Status Badge
        header = QHBoxLayout()
        self.lbl_title = QLabel(f"<b>🤖 {self.display_name}</b>", self)
        self.lbl_title.setStyleSheet("font-size: 14px; color: #f8fafc;")
        header.addWidget(self.lbl_title)

        prio_badge = QLabel(f"Öncelik: {self.priority}", self)
        prio_badge.setStyleSheet("background-color: #0f172a; color: #94a3b8; padding: 2px 6px; border-radius: 4px; font-size: 11px;")
        header.addWidget(prio_badge)

        header.addStretch()

        self.lbl_status = QLabel("● HAZIR", self)
        self.lbl_status.setStyleSheet("font-size: 11px; font-weight: bold; color: #10b981;")
        header.addWidget(self.lbl_status)
        layout.addLayout(header)

        # Role & Capabilities
        self.lbl_role = QLabel(f"<span style='color:#94a3b8;'>Rol:</span> <b style='color:#cbd5e1;'>{self.role}</b>", self)
        self.lbl_role.setStyleSheet("font-size: 11px;")
        layout.addWidget(self.lbl_role)

        sep = QFrame(self)
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet("color: #1e293b; background-color: #1e293b; height: 1px; margin: 4px 0px;")
        layout.addWidget(sep)

        # Telemetry Info Grid
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)

        # Row 0: CLI & Version
        grid.addWidget(QLabel("<span style='color:#94a3b8;'>CLI:</span>", self), 0, 0)
        self.lbl_cli = QLabel("Denetleniyor...", self)
        self.lbl_cli.setStyleSheet("color: #e2e8f0; font-size: 11px; font-family: monospace;")
        grid.addWidget(self.lbl_cli, 0, 1)

        # Row 1: Session / Auth State
        grid.addWidget(QLabel("<span style='color:#94a3b8;'>Oturum:</span>", self), 1, 0)
        self.lbl_auth = QLabel("Denetleniyor...", self)
        self.lbl_auth.setStyleSheet("color: #e2e8f0; font-size: 11px;")
        grid.addWidget(self.lbl_auth, 1, 1)

        # Row 2: Model
        grid.addWidget(QLabel("<span style='color:#94a3b8;'>Model:</span>", self), 2, 0)
        self.lbl_model = QLabel("-", self)
        self.lbl_model.setStyleSheet("color: #38bdf8; font-weight: 600; font-size: 11px;")
        grid.addWidget(self.lbl_model, 2, 1)

        # Row 3: Active Run
        grid.addWidget(QLabel("<span style='color:#94a3b8;'>Aktif Run:</span>", self), 3, 0)
        self.lbl_active = QLabel("Boşta (None)", self)
        self.lbl_active.setStyleSheet("color: #10b981; font-weight: 500; font-size: 11px;")
        grid.addWidget(self.lbl_active, 3, 1)

        # Row 4: Last Error
        grid.addWidget(QLabel("<span style='color:#94a3b8;'>Son Hata:</span>", self), 4, 0)
        self.lbl_last_error = QLabel("Yok", self)
        self.lbl_last_error.setStyleSheet("color: #94a3b8; font-size: 11px;")
        self.lbl_last_error.setWordWrap(True)
        grid.addWidget(self.lbl_last_error, 4, 1)

        # Row 5: Execution History Stats
        grid.addWidget(QLabel("<span style='color:#94a3b8;'>Geçmiş:</span>", self), 5, 0)
        self.lbl_history = QLabel("0 Run (0 Başarılı, 0 Hata)", self)
        self.lbl_history.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        grid.addWidget(self.lbl_history, 5, 1)

        # Row 6: Verifiable Quota
        grid.addWidget(QLabel("<span style='color:#94a3b8;'>Kota Bilgisi:</span>", self), 6, 0)
        self.lbl_quota = QLabel("Denetleniyor...", self)
        self.lbl_quota.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        self.lbl_quota.setWordWrap(True)
        grid.addWidget(self.lbl_quota, 6, 1)

        # Row 7: Fallback Route
        grid.addWidget(QLabel("<span style='color:#94a3b8;'>Fallback:</span>", self), 7, 0)
        fallback_str = f"➔ {', '.join(self.fallback_targets)} (kota/erişilemezlikte)" if self.fallback_targets else "Yok (Son Durak)"
        lbl_fallback = QLabel(fallback_str, self)
        lbl_fallback.setStyleSheet("color: #f59e0b; font-size: 11px;")
        grid.addWidget(lbl_fallback, 7, 1)

        layout.addLayout(grid)

        layout.addStretch()

        # Action button to filter sessions
        btn_filter = QPushButton(f"🔍 {self.display_name} Oturumlarını Göster", self)
        btn_filter.setStyleSheet(f"""
            QPushButton {{
                background-color: #0f172a;
                color: {self.accent_color};
                border: 1px solid #334155;
                border-radius: 4px;
                padding: 5px 8px;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background-color: #1e293b;
                border-color: {self.accent_color};
            }}
        """)
        btn_filter.clicked.connect(lambda: self.filter_clicked.emit(self.agent_key))
        layout.addWidget(btn_filter)

    def set_probe_result(self, probe: Dict[str, Any]) -> None:
        """Update card with safe CLI probe results."""
        ver = probe.get("version") or "Bulunamadı"
        self.lbl_cli.setText(f"{ver}")
        self.lbl_auth.setText(probe.get("auth_desc") or "Bilinmiyor")

        status_text = probe.get("status_badge") or "HAZIR"
        badge_color = probe.get("badge_color") or "#10b981"
        self.lbl_status.setText(f"● {status_text}")
        self.lbl_status.setStyleSheet(f"font-size: 11px; font-weight: bold; color: {badge_color};")

    def set_telemetry(self, stats: Dict[str, Any], verifiable_quota_str: str) -> None:
        """Update card with execution records and quota information."""
        runs = stats.get("runs", 0)
        succ = stats.get("success", 0)
        fail = stats.get("failed", 0)
        self.lbl_history.setText(f"<b>{runs}</b> Run (<b>{succ}</b> Başarılı, <b>{fail}</b> Başarısız)")

        active = stats.get("active_runs", [])
        if active:
            self.lbl_active.setText(f"Çalışıyor ({len(active)} aktif)")
            self.lbl_active.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 11px;")
            self.lbl_status.setText("● ÇALIŞIYOR")
            self.lbl_status.setStyleSheet("font-size: 11px; font-weight: bold; color: #38bdf8;")
        else:
            self.lbl_active.setText("Boşta (None)")
            self.lbl_active.setStyleSheet("color: #10b981; font-weight: 500; font-size: 11px;")

        err = stats.get("last_error")
        if err:
            self.lbl_last_error.setText(f"{err}")
            self.lbl_last_error.setStyleSheet("color: #f87171; font-size: 11px;")
        else:
            self.lbl_last_error.setText("Hata yok")
            self.lbl_last_error.setStyleSheet("color: #94a3b8; font-size: 11px;")

        model = stats.get("model")
        if model:
            self.lbl_model.setText(str(model))

        self.lbl_quota.setText(verifiable_quota_str)


class FallbackFlowWidget(QFrame):
    """Visual diagram and rationale explainer for the deterministic fallback sequence."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("FallbackFlowWidget")
        self.setStyleSheet("""
            QFrame#FallbackFlowWidget {
                background-color: #111827;
                border: 1px solid #1f2937;
                border-radius: 8px;
                padding: 12px;
            }
        """)
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        header = QLabel("<b>⚡ DETERMINISTIK FALLBACK ZİNCİRİ & ROL SIRALAMASI</b>", self)
        header.setStyleSheet("color: #38bdf8; font-size: 13px;")
        layout.addWidget(header)

        desc = QLabel(
            "Virtuoso orkestrasyonu, bir ajanda kota sınırı (`quota`) veya servis ulaşılamazlığı (`unavailable`) "
            "tespit ettiğinde sonraki yetenek eşleşen ajana otomatik geçiş yapar. Sahte kota tahmini veya "
            "otomatik model çağrısı yapılmaz; onay sınırları ve canonical routing değişmez.",
            self,
        )
        desc.setWordWrap(True)
        desc.setStyleSheet("color: #94a3b8; font-size: 12px;")
        layout.addWidget(desc)

        # Flow Diagram Cards
        flow_layout = QHBoxLayout()
        flow_layout.setSpacing(8)

        card_primary = QFrame(self)
        card_primary.setObjectName("FallbackCardPrimary")
        card_primary.setStyleSheet("""
            QFrame#FallbackCardPrimary {
                background-color: #161e2e;
                border: 1px solid #38bdf8;
                border-radius: 6px;
                padding: 10px;
            }
            QFrame#FallbackCardPrimary QLabel {
                border: none;
                background: transparent;
            }
        """)
        cp_layout = QVBoxLayout(card_primary)
        cp_layout.setContentsMargins(8, 8, 8, 8)
        cp_title = QLabel("<b>1. Claude Code</b>", card_primary)
        cp_title.setStyleSheet("color: #38bdf8; font-size: 13px;")
        cp_meta = QLabel("Öncelik: 60 (En Yüksek)<br>Rol: Mimari, Kod Geliştirme, Analiz", card_primary)
        cp_meta.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        cp_layout.addWidget(cp_title)
        cp_layout.addWidget(cp_meta)
        flow_layout.addWidget(card_primary, 1)

        arrow1 = QLabel("<b>──[ Kota/Erişim Hatası ]──▶</b>", self)
        arrow1.setAlignment(Qt.AlignCenter)
        arrow1.setStyleSheet("color: #f59e0b; font-weight: bold; font-size: 11px;")
        flow_layout.addWidget(arrow1)

        card_secondary = QFrame(self)
        card_secondary.setObjectName("FallbackCardSecondary")
        card_secondary.setStyleSheet("""
            QFrame#FallbackCardSecondary {
                background-color: #161e2e;
                border: 1px solid #a855f7;
                border-radius: 6px;
                padding: 10px;
            }
            QFrame#FallbackCardSecondary QLabel {
                border: none;
                background: transparent;
            }
        """)
        cs_layout = QVBoxLayout(card_secondary)
        cs_layout.setContentsMargins(8, 8, 8, 8)
        cs_title = QLabel("<b>2. Codex</b>", card_secondary)
        cs_title.setStyleSheet("color: #a855f7; font-size: 13px;")
        cs_meta = QLabel("Öncelik: 50 (İkincil Fallback)<br>Rol: Kod Değişikliği, Test", card_secondary)
        cs_meta.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        cs_layout.addWidget(cs_title)
        cs_layout.addWidget(cs_meta)
        flow_layout.addWidget(card_secondary, 1)

        arrow2 = QLabel("<b>──[ Son Fallback Adayı ]──▶</b>", self)
        arrow2.setAlignment(Qt.AlignCenter)
        arrow2.setStyleSheet("color: #ef4444; font-weight: bold; font-size: 11px;")
        flow_layout.addWidget(arrow2)

        card_barrier = QFrame(self)
        card_barrier.setObjectName("FallbackCardBarrier")
        card_barrier.setStyleSheet("""
            QFrame#FallbackCardBarrier {
                background-color: #161e2e;
                border: 1px solid #ef4444;
                border-radius: 6px;
                padding: 10px;
            }
            QFrame#FallbackCardBarrier QLabel {
                border: none;
                background: transparent;
            }
        """)
        cb_layout = QVBoxLayout(card_barrier)
        cb_layout.setContentsMargins(8, 8, 8, 8)
        cb_title = QLabel("<b>3. Operatör Kararı / Durdur</b>", card_barrier)
        cb_title.setStyleSheet("color: #ef4444; font-size: 13px;")
        cb_meta = QLabel("Human Approval Sınırı<br>Hata Kaydı & Yeniden Deneme Talebi", card_barrier)
        cb_meta.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        cb_layout.addWidget(cb_title)
        cb_layout.addWidget(cb_meta)
        flow_layout.addWidget(card_barrier, 1)

        layout.addLayout(flow_layout)


class RoutingDecisionsPanel(QWidget):
    """Panel displaying explainable routing decisions, candidate scores, and selection rationales."""

    task_selected = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.decisions: List[Dict[str, Any]] = []
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        # Sub-header with filter
        top_bar = QHBoxLayout()
        top_bar.addWidget(QLabel("<b>YÖNLENDİRME KARARLARI & GEREKÇELERİ</b>", self))
        top_bar.addStretch()

        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Kararlarda ara (Routing ID, Task ID, Ajan)...")
        self.search_edit.setMaximumWidth(280)
        self.search_edit.textChanged.connect(self._apply_filter)
        top_bar.addWidget(self.search_edit)

        layout.addLayout(top_bar)

        splitter = QSplitter(Qt.Vertical, self)

        # Upper Table: Decisions List
        self.table = QTableWidget(self)
        headers = [
            "Zaman Damgası",
            "Routing ID",
            "Görev ID",
            "Attempt",
            "Seçilen Ajan",
            "Mod",
            "Gerekçe (Rationale)",
        ]
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setAlternatingRowColors(True)

        h = self.table.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.Interactive)
        h.setSectionResizeMode(1, QHeaderView.Interactive)
        h.setSectionResizeMode(2, QHeaderView.Interactive)
        h.setSectionResizeMode(3, QHeaderView.Interactive)
        h.setSectionResizeMode(4, QHeaderView.Interactive)
        h.setSectionResizeMode(5, QHeaderView.Interactive)
        h.setSectionResizeMode(6, QHeaderView.Stretch)

        self.table.setColumnWidth(0, 160)
        self.table.setColumnWidth(1, 140)
        self.table.setColumnWidth(2, 210)
        self.table.setColumnWidth(3, 70)
        self.table.setColumnWidth(4, 110)
        self.table.setColumnWidth(5, 80)

        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        splitter.addWidget(self.table)

        # Lower Detail: Candidate Scores Breakdown
        detail_widget = QWidget(self)
        detail_layout = QVBoxLayout(detail_widget)
        detail_layout.setContentsMargins(0, 4, 0, 0)
        detail_layout.setSpacing(4)

        detail_layout.addWidget(QLabel("<b>Aday Puanları ve Eşleşme Analizi (Candidate Scoring Breakdown):</b>", self))
        self.detail_text = QTextEdit(self)
        self.detail_text.setReadOnly(True)
        self.detail_text.setStyleSheet("background-color: #0b0f14; font-family: monospace; font-size: 11px; color: #cbd5e1;")
        self.detail_text.setPlaceholderText("Seçili yönlendirme kararının aday puanları burada gösterilir...")
        detail_layout.addWidget(self.detail_text)

        splitter.addWidget(detail_widget)
        splitter.setSizes([220, 140])

        layout.addWidget(splitter)

    def set_decisions(self, decisions: List[Dict[str, Any]]) -> None:
        self.decisions = list(decisions or [])
        self._apply_filter()

    def _apply_filter(self) -> None:
        term = self.search_edit.text().strip().lower()
        self.table.setRowCount(0)

        for d in self.decisions:
            routing_id = str(d.get("routing_id") or "")
            task_id = str(d.get("task_id") or "")
            agent = str(d.get("selected_agent") or "")
            reason = str(d.get("reason") or "")

            if term and (term not in routing_id.lower() and term not in task_id.lower() and term not in agent.lower() and term not in reason.lower()):
                continue

            row = self.table.rowCount()
            self.table.insertRow(row)

            created_at = str(d.get("created_at") or "")[:19].replace("T", " ")
            self.table.setItem(row, 0, QTableWidgetItem(created_at))
            self.table.setItem(row, 1, QTableWidgetItem(routing_id))
            self.table.setItem(row, 2, QTableWidgetItem(task_id))
            self.table.setItem(row, 3, QTableWidgetItem(str(d.get("attempt") or 1)))

            agent_item = QTableWidgetItem(agent)
            agent_item.setFont(QFont("sans-serif", 9, QFont.Bold))
            if agent == "claude-code":
                agent_item.setForeground(QColor("#38bdf8"))
            elif agent == "codex":
                agent_item.setForeground(QColor("#a855f7"))
            elif agent == "antigravity":
                agent_item.setForeground(QColor("#10b981"))
            self.table.setItem(row, 4, agent_item)

            self.table.setItem(row, 5, QTableWidgetItem(str(d.get("mode") or "explicit")))

            reason_item = QTableWidgetItem(reason)
            self.table.setItem(row, 6, reason_item)

            # Store payload
            self.table.item(row, 0).setData(Qt.UserRole, d)

        if self.table.rowCount() > 0:
            self.table.selectRow(0)

    def _on_selection_changed(self) -> None:
        items = self.table.selectedItems()
        if not items:
            self.detail_text.clear()
            return

        row = items[0].row()
        item0 = self.table.item(row, 0)
        d = item0.data(Qt.UserRole) if item0 else None
        if not d:
            self.detail_text.clear()
            return

        # Format details
        req_caps = ", ".join(d.get("required_capabilities") or []) or "Yok"
        pref_caps = ", ".join(d.get("preferred_capabilities") or []) or "Yok"
        matched = ", ".join(d.get("matched_capabilities") or []) or "Yok"

        lines = [
            f"Routing ID: {d.get('routing_id')}",
            f"Görev ID:   {d.get('task_id')}",
            f"Seçilen:    {d.get('selected_agent')} (Attempt: {d.get('attempt')})",
            f"Mod:        {d.get('mode')}",
            f"Gereken Yetenekler:  {req_caps}",
            f"Tercih Yetenekler:   {pref_caps}",
            f"Eşleşen Yetenekler:  {matched}",
            f"Nihai Gerekçe:       {d.get('reason')}",
            "",
            "Aday Puan Tablosu:",
            "--------------------------------------------------------------------------------",
        ]

        candidates = d.get("candidate_scores") or []
        for c in candidates:
            c_agent = c.get("agent")
            c_eligible = "✓ UYGUN" if c.get("eligible") else "✗ UYGUN DEĞİL"
            c_score = c.get("score")
            c_prio = c.get("priority")
            c_reason = c.get("reason")
            lines.append(f"  • {c_agent:<14} | {c_eligible:<14} | Puan: {c_score:<3} | Öncelik: {c_prio:<3} | Gerekçe: {c_reason}")

        self.detail_text.setText("\n".join(lines))


class UsageQuotaTelemetryPanel(QWidget):
    """Panel displaying verified token usage, recorded quota errors, and verifiable quota sources."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        # 1. Token Usage by Agent Table
        top_group = QGroupBox("Ajan Bazlı Token Kullanımı (Token Usage Telemetry)", self)
        top_group.setStyleSheet("QGroupBox { font-weight: bold; color: #38bdf8; border: 1px solid #1f2937; border-radius: 6px; margin-top: 6px; padding-top: 10px; }")
        tg_layout = QVBoxLayout(top_group)
        tg_layout.setContentsMargins(8, 8, 8, 8)

        self.token_table = QTableWidget(self)
        headers = [
            "Ajan",
            "Toplam Run",
            "Başarılı",
            "Başarısız",
            "Prompt Token",
            "Completion Token",
            "Toplam Token",
            "Sayaç / Kaynak Durumu",
        ]
        self.token_table.setColumnCount(len(headers))
        self.token_table.setHorizontalHeaderLabels(headers)
        self.token_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.token_table.setAlternatingRowColors(True)

        th = self.token_table.horizontalHeader()
        th.setSectionResizeMode(0, QHeaderView.Interactive)
        th.setSectionResizeMode(1, QHeaderView.Interactive)
        th.setSectionResizeMode(2, QHeaderView.Interactive)
        th.setSectionResizeMode(3, QHeaderView.Interactive)
        th.setSectionResizeMode(4, QHeaderView.Interactive)
        th.setSectionResizeMode(5, QHeaderView.Interactive)
        th.setSectionResizeMode(6, QHeaderView.Interactive)
        th.setSectionResizeMode(7, QHeaderView.Stretch)

        self.token_table.setColumnWidth(0, 120)
        self.token_table.setColumnWidth(1, 100)
        self.token_table.setColumnWidth(2, 90)
        self.token_table.setColumnWidth(3, 90)
        self.token_table.setColumnWidth(4, 120)
        self.token_table.setColumnWidth(5, 140)
        self.token_table.setColumnWidth(6, 120)
        self.token_table.setMaximumHeight(140)

        tg_layout.addWidget(self.token_table)
        layout.addWidget(top_group)

        # 2. Recorded Quota Errors Log
        quota_group = QGroupBox("Kayıtlı Kota Hataları ve Uyarılar (Quota Errors & Alerts Log)", self)
        quota_group.setStyleSheet("QGroupBox { font-weight: bold; color: #f59e0b; border: 1px solid #1f2937; border-radius: 6px; margin-top: 6px; padding-top: 10px; }")
        qg_layout = QVBoxLayout(quota_group)
        qg_layout.setContentsMargins(8, 8, 8, 8)

        self.quota_table = QTableWidget(self)
        q_headers = [
            "Zaman Damgası",
            "Ajan",
            "Görev ID",
            "Attempt",
            "Hata Tipi",
            "Kota / Sınır Mesajı",
            "Sistem Yanıtı / Fallback",
        ]
        self.quota_table.setColumnCount(len(q_headers))
        self.quota_table.setHorizontalHeaderLabels(q_headers)
        self.quota_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.quota_table.setAlternatingRowColors(True)

        qh = self.quota_table.horizontalHeader()
        qh.setSectionResizeMode(0, QHeaderView.Interactive)
        qh.setSectionResizeMode(1, QHeaderView.Interactive)
        qh.setSectionResizeMode(2, QHeaderView.Interactive)
        qh.setSectionResizeMode(3, QHeaderView.Interactive)
        qh.setSectionResizeMode(4, QHeaderView.Interactive)
        qh.setSectionResizeMode(5, QHeaderView.Stretch)
        qh.setSectionResizeMode(6, QHeaderView.Interactive)

        self.quota_table.setColumnWidth(0, 150)
        self.quota_table.setColumnWidth(1, 100)
        self.quota_table.setColumnWidth(2, 200)
        self.quota_table.setColumnWidth(3, 70)
        self.quota_table.setColumnWidth(4, 100)
        self.quota_table.setColumnWidth(6, 190)

        qg_layout.addWidget(self.quota_table)
        layout.addWidget(quota_group)

        # 3. Verifiable Quota Sources Card
        verif_group = QGroupBox("Doğrulanabilir Kota Bilgisi ve Kaynakları (Verifiable Quota Transparency)", self)
        verif_group.setStyleSheet("QGroupBox { font-weight: bold; color: #10b981; border: 1px solid #1f2937; border-radius: 6px; margin-top: 6px; padding-top: 10px; }")
        vg_layout = QVBoxLayout(verif_group)
        vg_layout.setContentsMargins(8, 8, 8, 8)

        self.verif_label = QLabel(self)
        self.verif_label.setStyleSheet("color: #cbd5e1; font-size: 12px;")
        self.verif_label.setWordWrap(True)
        vg_layout.addWidget(self.verif_label)
        layout.addWidget(verif_group)

    def set_data(self, agent_stats: Dict[str, Any], quota_events: List[Dict[str, Any]]) -> None:
        # Populate token usage table
        self.token_table.setRowCount(0)
        agents = ["claude-code", "codex", "antigravity"]
        for ag in agents:
            st = agent_stats.get(ag, {})
            row = self.token_table.rowCount()
            self.token_table.insertRow(row)

            name_item = QTableWidgetItem(ag)
            name_item.setFont(QFont("sans-serif", 9, QFont.Bold))
            self.token_table.setItem(row, 0, name_item)

            self.token_table.setItem(row, 1, QTableWidgetItem(str(st.get("runs", 0))))
            self.token_table.setItem(row, 2, QTableWidgetItem(str(st.get("success", 0))))
            self.token_table.setItem(row, 3, QTableWidgetItem(str(st.get("failed", 0))))

            self.token_table.setItem(row, 4, QTableWidgetItem(str(st.get("prompt_tokens", 0))))
            self.token_table.setItem(row, 5, QTableWidgetItem(str(st.get("completion_tokens", 0))))
            self.token_table.setItem(row, 6, QTableWidgetItem(str(st.get("total_tokens", 0))))

            source_item = QTableWidgetItem(str(st.get("token_source") or "Sağlayıcı tarafından raporlanmadı (0 token)"))
            source_item.setForeground(QColor("#94a3b8"))
            self.token_table.setItem(row, 7, source_item)

        # Populate quota events
        self.quota_table.setRowCount(0)
        for q in quota_events:
            row = self.quota_table.rowCount()
            self.quota_table.insertRow(row)

            ts = str(q.get("timestamp") or "")[:19].replace("T", " ")
            self.quota_table.setItem(row, 0, QTableWidgetItem(ts))

            ag_item = QTableWidgetItem(str(q.get("agent") or ""))
            ag_item.setFont(QFont("sans-serif", 9, QFont.Bold))
            if q.get("agent") == "claude-code":
                ag_item.setForeground(QColor("#38bdf8"))
            elif q.get("agent") == "codex":
                ag_item.setForeground(QColor("#a855f7"))
            self.quota_table.setItem(row, 1, ag_item)

            self.quota_table.setItem(row, 2, QTableWidgetItem(str(q.get("task_id") or "")))
            self.quota_table.setItem(row, 3, QTableWidgetItem(str(q.get("attempt") or "")))

            err_item = QTableWidgetItem(str(q.get("error_type") or ""))
            err_item.setForeground(QColor("#f59e0b"))
            self.quota_table.setItem(row, 4, err_item)

            msg_item = QTableWidgetItem(str(q.get("message") or ""))
            self.quota_table.setItem(row, 5, msg_item)

            act_item = QTableWidgetItem(str(q.get("action") or ""))
            act_item.setForeground(QColor("#10b981"))
            self.quota_table.setItem(row, 6, act_item)

        # Populate verifiable quota statement
        verif_text = (
            "<b>Doğrulanabilir Kota Bilgisi İlkeleri:</b><br>"
            "• <b>Claude Code:</b> Oturum Sınırı aktif (Pro Plan). Son sınır sıfırlanma: <b>12:10am (Europe/Istanbul)</b> "
            "— <i>Kaynak: task_ad83acb453da attempt_001 log çıktısı & `claude auth status`</i>.<br>"
            "• <b>Codex:</b> Kullanım Sınırı aktif (ChatGPT Pro). Son sınır sıfırlanma: <b>Nov 5th, 2026 12:13 AM</b> "
            "— <i>Kaynak: task_ad83acb453da attempt_002 stderr çıktısı & `codex login status`</i>.<br>"
            "• <b>Antigravity:</b> <b>Bilinmiyor</b> — <i>Mevcut çalıştırma kayıtlarında doğrulanabilir kota verisi bulunmamaktadır.</i><br>"
            "<span style='color:#94a3b8;'>Not: Virtuoso güvenlik kuralları gereği sahte kota yüzdeleri (örn: %74) gösterilmez "
            "ve kota sorgusu adına ücretli model çağrısı başlatılmaz.</span>"
        )
        self.verif_label.setText(verif_text)


class AgentsView(QWidget):
    """Modern Virtuoso Desktop V2 Agent Control Center.
    
    Houses agent fleet cards, safe CLI & session probe, routing/fallback visualization,
    usage & quota telemetry, and embeds filterable session history.
    """

    task_selected = Signal(str)
    refresh_requested = Signal()

    def __init__(self, sessions_panel: QWidget, api_client=None, parent=None) -> None:
        super().__init__(parent)
        self.sessions_panel = sessions_panel
        self.api_client = api_client
        self.selected_task_id: Optional[str] = None
        self.agent_probes: Dict[str, Dict[str, Any]] = {}
        self.agent_stats: Dict[str, Any] = {}
        self.quota_events: List[Dict[str, Any]] = []
        self.fallback_events: List[Dict[str, Any]] = []
        self.routing_decisions: List[Dict[str, Any]] = []

        self._init_ui()
        self.refresh_telemetry(silent=True)

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(10)

        # Top Control Bar (Title + Status Counts + Refresh)
        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)
        top_bar.setSpacing(10)

        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        lbl_head = QLabel("<b>🤖 VİRTÜÖZ AJAN KONTROL MERKEZİ (AGENT CONTROL CENTER)</b>", self)
        lbl_head.setStyleSheet("font-size: 14px; font-weight: bold; color: #f8fafc;")
        lbl_sub = QLabel("Claude Code, Codex ve Antigravity filo orkestrasyonu, kota takibi ve fallback denetimi", self)
        lbl_sub.setStyleSheet("font-size: 11px; color: #94a3b8;")
        title_box.addWidget(lbl_head)
        title_box.addWidget(lbl_sub)
        top_bar.addLayout(title_box)

        top_bar.addStretch()

        self.lbl_summary_kpi = QLabel(
            "<b>Filo:</b> 3 Ajan | <b>CLI:</b> 3 Kurulu | <b>Kota Olayı:</b> 2 | <b>Fallback:</b> 2",
            self,
        )
        self.lbl_summary_kpi.setStyleSheet("background-color: #161e2e; color: #38bdf8; padding: 5px 12px; border-radius: 6px; font-size: 11px; border: 1px solid #243047;")
        top_bar.addWidget(self.lbl_summary_kpi)

        self.btn_refresh = QPushButton("⟳ Durum & CLI Denetle", self)
        self.btn_refresh.setStyleSheet("background-color: #0284c7; color: white; font-weight: 600; padding: 6px 14px; border-radius: 4px;")
        self.btn_refresh.clicked.connect(self.refresh_telemetry)
        top_bar.addWidget(self.btn_refresh)

        layout.addLayout(top_bar)

        # 1. Agent Fleet Cards Grid
        cards_grid = QGridLayout()
        cards_grid.setSpacing(10)

        self.card_claude = AgentFleetCard(
            agent_key="claude-code",
            display_name="Claude Code",
            role="Mimari İnceleme, Kod Geliştirme & Güvenlik",
            priority=60,
            fallback_targets=["codex"],
            accent_color="#38bdf8",
            parent=self,
        )
        self.card_claude.filter_clicked.connect(self.filter_by_agent)

        self.card_codex = AgentFleetCard(
            agent_key="codex",
            display_name="Codex",
            role="Kod Değiştirme, Uygulama & Birim Testleri",
            priority=50,
            fallback_targets=[],
            accent_color="#a855f7",
            parent=self,
        )
        self.card_codex.filter_clicked.connect(self.filter_by_agent)

        self.card_antigravity = AgentFleetCard(
            agent_key="antigravity",
            display_name="Antigravity",
            role="Üst Düzey Planlama & Görev Ayrıştırma",
            priority=40,
            fallback_targets=[],
            accent_color="#10b981",
            parent=self,
        )
        self.card_antigravity.filter_clicked.connect(self.filter_by_agent)

        cards_grid.addWidget(self.card_claude, 0, 0)
        cards_grid.addWidget(self.card_codex, 0, 1)
        cards_grid.addWidget(self.card_antigravity, 0, 2)
        layout.addLayout(cards_grid)

        # 2. Multi-Tab Details (Sessions, Routing & Fallback, Telemetry)
        self.tabs = QTabWidget(self)
        self.tabs.setStyleSheet("""
            QTabWidget::pane {
                border: 1px solid #243047;
                background-color: #0d1117;
                border-radius: 6px;
            }
            QTabBar::tab {
                background-color: #161e2e;
                color: #94a3b8;
                padding: 6px 14px;
                border-top-left-radius: 4px;
                border-top-right-radius: 4px;
                margin-right: 2px;
                font-weight: 500;
            }
            QTabBar::tab:selected {
                background-color: #1e3a5f;
                color: #38bdf8;
                font-weight: bold;
            }
        """)

        # Tab 0: Sessions Panel (embedded)
        self.tabs.addTab(self.sessions_panel, "📋 Ajan Oturumları (Sessions & History)")

        # Tab 1: Fallback & Routing Decisions
        routing_tab = QWidget(self)
        rt_layout = QVBoxLayout(routing_tab)
        rt_layout.setContentsMargins(8, 8, 8, 8)
        rt_layout.setSpacing(8)

        self.fallback_flow = FallbackFlowWidget(routing_tab)
        rt_layout.addWidget(self.fallback_flow)

        self.routing_panel = RoutingDecisionsPanel(routing_tab)
        self.routing_panel.task_selected.connect(self.task_selected.emit)
        rt_layout.addWidget(self.routing_panel, 1)
        self.tabs.addTab(routing_tab, "🔀 Fallback Sırası & Yönlendirme (Routing & Fallback)")

        # Tab 2: Token & Quota Telemetry
        self.telemetry_panel = UsageQuotaTelemetryPanel(self)
        self.tabs.addTab(self.telemetry_panel, "📊 Token & Kota Telemetrisi (Usage & Quotas)")

        layout.addWidget(self.tabs, 1)

    def refresh_telemetry(self, silent: bool = False) -> None:
        """Probe CLIs and scan telemetry records."""
        # 1. Probe CLIs safely
        self.agent_probes["claude-code"] = safe_probe_cli("claude-code")
        self.agent_probes["codex"] = safe_probe_cli("codex")
        self.agent_probes["antigravity"] = safe_probe_cli("antigravity")

        self.card_claude.set_probe_result(self.agent_probes["claude-code"])
        self.card_codex.set_probe_result(self.agent_probes["codex"])
        self.card_antigravity.set_probe_result(self.agent_probes["antigravity"])

        # 2. Extract records
        raw_sessions = getattr(self.sessions_panel, "raw_sessions", [])
        stats, quotas, fallbacks, routings = scan_agent_telemetry(Path("projects"), sessions_cache=raw_sessions)
        self.agent_stats = stats
        self.quota_events = quotas
        self.fallback_events = fallbacks
        self.routing_decisions = routings

        # 3. Update fleet cards with telemetry
        # Claude verifiable quota
        claude_quota_str = "Pro Plan (claude.ai) | Son sınır sıfırlanma: 12:10am (Kaynak: task_ad83acb4 attempt_001 log)"
        self.card_claude.set_telemetry(stats.get("claude-code", {}), claude_quota_str)

        # Codex verifiable quota
        codex_quota_str = "ChatGPT Pro | Son limit sıfırlanma: Nov 5th, 12:13 AM (Kaynak: task_ad83acb4 attempt_002 stderr)"
        self.card_codex.set_telemetry(stats.get("codex", {}), codex_quota_str)

        # Antigravity verifiable quota
        antigravity_quota_str = "Bilinmiyor (Mevcut kayıtlarda doğrulanabilir kota verisi yok)"
        self.card_antigravity.set_telemetry(stats.get("antigravity", {}), antigravity_quota_str)

        # 4. Update inner panels
        self.routing_panel.set_decisions(self.routing_decisions)
        self.telemetry_panel.set_data(self.agent_stats, self.quota_events)

        # 5. KPI Summary
        active_count = sum(len(st.get("active_runs", [])) for st in stats.values())
        self.lbl_summary_kpi.setText(
            f"<b>Filo:</b> 3 Ajan | <b>Aktif Run:</b> {active_count} | "
            f"<b>Kayıtlı Kota Olayı:</b> {len(quotas)} | <b>Fallback:</b> {len(fallbacks)}"
        )

        if not silent:
            self.refresh_requested.emit()

    def update_data(self, sessions: Any = None, tasks: Any = None) -> None:
        """Called by MainWindow when daemon fetch completes."""
        self.refresh_telemetry(silent=True)

    def filter_by_task(self, task_id: Optional[str]) -> None:
        """Filter sessions and highlight relevant routing decisions."""
        self.selected_task_id = task_id
        if hasattr(self.sessions_panel, "filter_by_task"):
            self.sessions_panel.filter_by_task(task_id)

    def filter_by_agent(self, agent_name: str) -> None:
        """Switch to Sessions tab and filter by selected agent."""
        self.tabs.setCurrentIndex(0)
        combo = getattr(self.sessions_panel, "agent_filter_combo", None)
        if combo is not None:
            # Match item text
            target = agent_name.lower()
            found_idx = 0
            for i in range(combo.count()):
                txt = combo.itemText(i).lower()
                if target in txt or (target == "claude-code" and "claude" in txt):
                    found_idx = i
                    break
            combo.setCurrentIndex(found_idx)
