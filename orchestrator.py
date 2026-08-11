#!/usr/bin/env python3
"""
Cross-Platform Agent Orchestrator
Windows 11 ve Linux Ubuntu Uyumlu
"""

import json
import os
import platform
import subprocess
from abc import ABC, abstractmethod
from datetime import datetime, timezone

# ==========================================
# 1. PLATFORM TESPİTİ VE AYARLAR
# ==========================================
SYSTEM_OS = platform.system()  # 'Windows' veya 'Linux'
IS_WINDOWS = SYSTEM_OS == "Windows"
IS_LINUX = SYSTEM_OS == "Linux"

# İşletim sistemine göre CLI çalıştırıcı komutları
PYTHON_CMD = "python" if IS_WINDOWS else "python3"


def get_cli_command(tool_name: str) -> str:
    """İşletim sistemine özel CLI yürütülebilir dosya adını döner."""
    if IS_WINDOWS:
        mapping = {
            "claude-code": "claude.cmd",
            "antigravity": "agy.exe",
            "codex": "codex.exe",
        }
    else:  # Linux / Ubuntu
        mapping = {
            "claude-code": "claude",
            "antigravity": "agy",  # Antigravity CLI komutu agy olarak güncellendi
            "codex": "codex",
        }
    return mapping.get(tool_name, tool_name)


# ==========================================
# 2. ORTAK HAFIZA YÖNETİCİSİ (.ai/ MANAGER)
# ==========================================
class MemoryManager:
    """Bir projenin kalıcı ``.ai`` hafıza katmanını yönetir."""

    def __init__(self, project_path: str = "."):
        self.project_path = os.path.abspath(project_path)
        self.ai_dir = os.path.join(self.project_path, ".ai")
        self.decisions_dir = os.path.join(self.ai_dir, "decisions")
        self.assets_dir = os.path.join(self.ai_dir, "assets")
        self.tasks_dir = os.path.join(self.ai_dir, "tasks")
        self._ensure_structure()

    def _ensure_structure(self):
        for directory in (
            self.decisions_dir,
            self.tasks_dir,
            self.assets_dir,
        ):
            os.makedirs(directory, exist_ok=True)

        project_name = os.path.basename(self.project_path) or "project"
        today = datetime.now().strftime("%Y-%m-%d")
        templates = {
            "CONTEXT.md": (
                f"# {project_name} - Proje Bağlamı\n\n"
                f"## Amaç\n\n{project_name} projesinin amaç ve kapsamı burada tutulur.\n\n"
                "## Mevcut Durum\n\n- **Durum:** Yeni Başlatıldı\n"
                f"- **Oluşturulma Tarihi:** {today}\n\n"
                "## Modüller ve Bileşenler\n\nHenüz tanımlanmadı.\n"
            ),
            "conventions.md": (
                "# Geliştirme Kuralları\n\n"
                "## Kod Standartları\n\n"
                "- Okunabilir, test edilebilir ve küçük değişiklikler yapın.\n"
                "- Projenin mevcut biçimlendirme ve adlandırma kurallarını izleyin.\n"
                "- Değişikliklerle birlikte ilgili testleri güncelleyin.\n\n"
                "## Commit Kuralları\n\n"
                "- Her commit tek bir mantıksal değişiklik içermelidir.\n"
                "- Açıklayıcı ve emir kipinde commit mesajları kullanın.\n"
                "- Gizli bilgi, üretilmiş dosya veya gereksiz çıktıları commit etmeyin.\n"
            ),
            "handoff.md": (
                "# Ajan Devir Teslimi\n\n"
                "## Son Yapılan İşler\n\nHenüz tamamlanan bir iş yok.\n\n"
                "## Devir Notları\n\nYeni görev için proje bağlamını ve kuralları inceleyin.\n"
            ),
        }
        for filename, content in templates.items():
            path = os.path.join(self.ai_dir, filename)
            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8") as file_handle:
                    file_handle.write(content)

        log_file = os.path.join(self.ai_dir, "log.jsonl")
        if not os.path.exists(log_file):
            payload = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event": "PROJECT_INIT",
            }
            with open(log_file, "w", encoding="utf-8") as file_handle:
                file_handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def log_action(self, agent_name: str, action: str, status: str):
        log_file = os.path.join(self.ai_dir, "log.jsonl")
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "os": SYSTEM_OS,
            "agent": agent_name,
            "action": action,
            "status": status,
        }
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def update_handoff(self, agent_name: str, summary: str):
        handoff_file = os.path.join(self.ai_dir, "handoff.md")
        content = f"\n\n## [{datetime.now().strftime('%Y-%m-%d %H:%M')}] [{SYSTEM_OS}] {agent_name}\n{summary}\n"
        with open(handoff_file, "a", encoding="utf-8") as f:
            f.write(content)


# ==========================================
# 3. BASE ADAPTER & FALLBACK MEKANİZMASI
# ==========================================
class QuotaExceededException(Exception):
    pass


class BaseAgentAdapter(ABC):

    def __init__(
        self, name: str, memory: MemoryManager, fallback_agent: str = None
    ):
        self.name = name
        self.memory = memory
        self.fallback_agent = fallback_agent

    @abstractmethod
    def run_cli(self, task_file: str) -> subprocess.CompletedProcess:
        pass

    def execute(self, task_file: str, orchestrator) -> bool:
        try:
            print(f"--> [{self.name}] ({SYSTEM_OS}) Görev Başlatılıyor...")
            result = self.run_cli(task_file)

            # Çıktıda kota/limit kontrolü
            output = (result.stdout or "") + (result.stderr or "")
            if (
                "rate limit" in output.lower()
                or "quota" in output.lower()
                or result.returncode == 429
            ):
                raise QuotaExceededException("Kota/Limit aşıldı.")

            if result.returncode != 0:
                print(f"❌ [{self.name}] Hata Aldı: {result.stderr}")
                return False

            self.memory.log_action(
                self.name, f"Processed {task_file}", "SUCCESS"
            )
            return True

        except QuotaExceededException:
            print(
                f"⚠️ [{self.name}] Kotası Doldu! ({SYSTEM_OS}) - Otomatik Devir Yapılıyor..."
            )
            self.memory.update_handoff(
                self.name,
                "CRITICAL: Quota Limit Exceeded. Task halted and passed to fallback.",
            )
            orchestrator.commit_to_git(self.name, task_file)

            if self.fallback_agent:
                print(f"🔄 [{self.fallback_agent}] Ajanına Geçiliyor...")
                return orchestrator.run_task(self.fallback_agent, task_file)
            return False


# ==========================================
# 4. İŞLETİM SİSTEMİNE ÖZEL ADAPTER'LAR
# ==========================================
class ClaudeCodeAdapter(BaseAgentAdapter):

    def run_cli(self, task_file: str):
        cli = get_cli_command("claude-code")
        # Windows / Linux yol uyumluluğu
        safe_path = os.path.normpath(task_file)
        return subprocess.run(
            [cli, "--file", safe_path, "-p", "Gorevi uygula"],
            cwd=self.memory.project_path,
            capture_output=True, text=True, encoding="utf-8"
        )


class AntigravityAdapter(BaseAgentAdapter):

    def run_cli(self, task_file: str):
        cli = get_cli_command("antigravity")
        safe_path = os.path.normpath(task_file)
        return subprocess.run(
            [cli, "run", "--task", safe_path], cwd=self.memory.project_path,
            capture_output=True, text=True, encoding="utf-8"
        )

# --- Codex Adapter Eklemesi ---
class CodexAdapter(BaseAgentAdapter):

    def run_cli(self, task_file: str):
        cli = get_cli_command("codex")
        safe_path = os.path.normpath(task_file)
        return subprocess.run(
            [cli, "generate", "--spec", safe_path], cwd=self.memory.project_path,
            capture_output=True, text=True, encoding="utf-8"
        )


# ==========================================
# 5. AKILLI ORKESTRATÖR
# ==========================================
class AgentOrchestrator:

    def __init__(self, project_path: str = "."):
        self.memory = MemoryManager(project_path)
        self.registry = {}
        self._register_agents()

    def _register_agents(self):
        # Claude Code biterse Antigravity'e devreder
        self.registry["claude-code"] = ClaudeCodeAdapter(
            "Claude Code", self.memory, fallback_agent="antigravity"
        )
        self.registry["antigravity"] = AntigravityAdapter(
            "Antigravity", self.memory, fallback_agent=None
        )
        # --- Yeni Ajanı Kaydet ---
        self.registry["codex"] = CodexAdapter(
            "Codex", self.memory, fallback_agent=None
        )

    def run_task(self, agent_key: str, task_file: str) -> bool:
        if agent_key not in self.registry:
            print(f"❌ Geçersiz Ajan: {agent_key}")
            return False

        adapter = self.registry[agent_key]
        success = adapter.execute(task_file, self)

        if success:
            self.memory.update_handoff(
                adapter.name, f"`{task_file}` görevi tamamlandı."
            )
            self.commit_to_git(adapter.name, task_file)
        return success

    def commit_to_git(self, agent_name: str, task_file: str):
        try:
            subprocess.run(
                ["git", "add", ".ai/"], cwd=self.memory.project_path, check=True
            )
            msg = f"ai({agent_name})[{SYSTEM_OS}]: {os.path.basename(task_file)} işlendi"
            subprocess.run(
                ["git", "commit", "-m", msg],
                cwd=self.memory.project_path,
                check=True,
            )
            print(f"✔ [.ai/] Git katmanına commit edildi ({SYSTEM_OS}).")
        except Exception as e:
            print(f"Git commit uyarısı: {e}")



if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Cross-Platform AI Router & Orchestrator"
    )

    # --init-project parametresini isteğe bağlı (optional) olarak ekliyoruz
    parser.add_argument(
        "--init-project",
        nargs="?",
        const="new-project",
        help="Yeni proje için .ai/ yapısını sıfırdan kurar",
    )
    parser.add_argument(
        "--agent", help="Tetiklenecek ajan adı (claude-code, antigravity vb.)"
    )
    parser.add_argument(
        "--task", help="Çalıştırılacak task dosyasının yolu"
    )
    parser.add_argument(
        "--project", default=".", help="Projenin kök dizini"
    )

    args = parser.parse_args()
    orchestrator = AgentOrchestrator(args.project)

    # Eğer --init-project çağrıldıysa dizini kur ve çık
    if args.init_project:
        MemoryManager(args.project)
        print("✅ Proje için .ai/ altyapısı başarıyla kuruldu!")

    # Eğer --agent ve --task verildiyse normal görevi çalıştır
    elif args.agent and args.task:
        orchestrator.run_task(args.agent, args.task)
    else:
        print(
            "⚠️ Lütfen geçerli bir komut girin. Örn: python3 orchestrator.py --init-project veya --agent claude-code --task .ai/tasks/task_001.md"
        )
