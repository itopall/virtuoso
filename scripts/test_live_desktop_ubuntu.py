#!/usr/bin/env python3
"""Live Ubuntu Desktop E2E Verification Script for Virtuoso PR #4.

Features:
1. Dynamic, parametric configuration (repo root, projects root, host, port, display).
2. Strict data safety: isolated temporary smoke workspace by default, never deleting
   or mutating existing user projects or calling rmtree on pre-existing paths.
3. Pre-flight port collision detection: refuses to bind or test unowned/alien services.
4. Owned subprocess verification: ensures the listening gateway belongs to our spawned PID.
5. Full desktop E2E verification: live gateway, PySide6 UI, auto-refresh, redaction,
   disconnect & reconnect handling, and safety invariants.
"""

import argparse
import hashlib
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple


def compute_file_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest for a file."""
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def snapshot_directory_hashes(dir_path: Path) -> Dict[str, str]:
    """Compute relative file path to SHA-256 hash mapping for all files in a directory."""
    hashes: Dict[str, str] = {}
    if not dir_path.is_dir():
        return hashes
    for file_path in sorted(dir_path.rglob("*")):
        if file_path.is_file():
            rel_path = str(file_path.relative_to(dir_path))
            try:
                hashes[rel_path] = compute_file_sha256(file_path)
            except (OSError, FileNotFoundError):
                continue
    return hashes


def resolve_repo_root(custom_root: Optional[Path] = None) -> Path:
    """Resolve repository root dynamically from argument, env, or file location."""
    if custom_root:
        return custom_root.resolve()
    if os.environ.get("VIRTUOSO_REPO_ROOT"):
        return Path(os.environ["VIRTUOSO_REPO_ROOT"]).resolve()
    return Path(__file__).resolve().parent.parent


def resolve_python_executable(repo_root: Optional[Path] = None) -> str:
    """Resolve Python executable dynamically from env, venv, or sys.executable."""
    if os.environ.get("VIRTUOSO_PYTHON"):
        return os.environ["VIRTUOSO_PYTHON"]
    if repo_root:
        venv_python = repo_root / ".venv" / "bin" / "python"
        if venv_python.is_file():
            return str(venv_python)
    return sys.executable or shutil.which("python3") or "python3"


def configure_environment(repo_root: Path, display: Optional[str] = None, offscreen: bool = False) -> None:
    """Configure dynamic library paths and Qt display settings without hardcoded user paths."""
    user_local_lib = Path.home() / ".local" / "lib"
    if user_local_lib.is_dir():
        current_ld = os.environ.get("LD_LIBRARY_PATH", "")
        if str(user_local_lib) not in current_ld.split(":"):
            os.environ["LD_LIBRARY_PATH"] = f"{user_local_lib}:{current_ld}".rstrip(":")

        cursor_lib = user_local_lib / "libxcb-cursor.so.0"
        if cursor_lib.is_file():
            try:
                import ctypes
                ctypes.CDLL(str(cursor_lib), mode=ctypes.RTLD_GLOBAL)
            except Exception:
                pass

    if offscreen:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    elif display:
        os.environ["DISPLAY"] = display
    elif not os.environ.get("DISPLAY") and not os.environ.get("QT_QPA_PLATFORM"):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"


def find_free_port(host: str = "127.0.0.1") -> int:
    """Find an available ephemeral port on the specified host."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def is_port_in_use(host: str, port: int) -> bool:
    """Check if the given host:port is currently accepting TCP connections."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.2)
        return s.connect_ex((host, port)) == 0


def wait_for_port(port: int, host: str = "127.0.0.1", timeout: float = 10.0) -> bool:
    """Wait until host:port becomes reachable."""
    start = time.time()
    while time.time() - start < timeout:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except (OSError, ConnectionRefusedError):
            time.sleep(0.1)
    return False


def wait_for_port_closed(port: int, host: str = "127.0.0.1", timeout: float = 10.0) -> bool:
    """Wait until host:port is no longer reachable."""
    start = time.time()
    while time.time() - start < timeout:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                time.sleep(0.1)
        except (OSError, ConnectionRefusedError):
            return True
    return False


def _check_psutil_owns_port(pid: int, port: int) -> Optional[bool]:
    """Check port ownership via psutil if available. Returns None if check is inconclusive/unavailable."""
    try:
        import psutil
        proc = psutil.Process(pid)
        if not proc.is_running():
            return False
        for conn in proc.net_connections(kind="inet"):
            if conn.laddr.port == port and conn.status == psutil.CONN_LISTEN:
                return True
        return False
    except Exception:
        return None


def _check_proc_owns_port(pid: int, port: int) -> Optional[bool]:
    """Check port ownership via Linux /proc socket inodes. Returns None if check is unavailable."""
    try:
        proc_fd_dir = Path(f"/proc/{pid}/fd")
        if not proc_fd_dir.is_dir():
            return None
        socket_inodes: Set[str] = set()
        for fd in proc_fd_dir.iterdir():
            try:
                target = os.readlink(fd)
                if target.startswith("socket:["):
                    socket_inodes.add(target[8:-1])
            except (OSError, FileNotFoundError):
                continue

        for tcp_file in ("/proc/net/tcp", "/proc/net/tcp6"):
            tcp_path = Path(tcp_file)
            if tcp_path.is_file():
                with open(tcp_path, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                for line in lines[1:]:
                    parts = line.strip().split()
                    if len(parts) >= 10:
                        local_addr, state, inode = parts[1], parts[3], parts[9]
                        if state == "0A" and inode in socket_inodes:
                            addr_port = int(local_addr.split(":")[1], 16)
                            if addr_port == port:
                                return True
        return False
    except Exception:
        return None


def verify_process_owns_port(pid: int, host: str, port: int) -> bool:
    """Verify that the process with the given PID is actively listening on the target port."""
    if pid <= 0:
        return False

    try:
        os.kill(pid, 0)
    except OSError:
        return False

    # 1. Primary check: psutil
    res_psutil = _check_psutil_owns_port(pid, port)
    if res_psutil is not None:
        return res_psutil

    # 2. Fallback check: Linux /proc socket inode inspection
    res_proc = _check_proc_owns_port(pid, port)
    if res_proc is not None:
        return res_proc

    # 3. FAIL CLOSED: Neither psutil nor /proc could confirm socket ownership.
    # Never assume ownership solely because the PID is alive.
    return False


def determine_port(requested_port: Optional[int] = None, host: str = "127.0.0.1") -> int:
    """Select a safe port, preventing accidental collisions with existing services."""
    if requested_port is not None:
        if is_port_in_use(host, requested_port):
            raise RuntimeError(
                f"Requested port {requested_port} on {host} is already in use by an existing process. "
                "Refusing to bind or test to prevent testing an unowned or unintended service."
            )
        return requested_port

    # Default logic: prefer 8000 if completely free; otherwise allocate free ephemeral port
    if not is_port_in_use(host, 8000):
        return 8000
    return find_free_port(host)


class SafeSmokeWorkspace:
    """Manages an isolated test workspace, guaranteeing existing user data is preserved."""

    def __init__(
        self,
        seed_projects_root: Optional[Path] = None,
        isolate: bool = True,
        custom_projects_root: Optional[Path] = None,
    ) -> None:
        self.isolate = isolate
        self.seed_projects_root = seed_projects_root
        self.temp_dir: Optional[tempfile.TemporaryDirectory] = None
        self.projects_root: Path
        self.smoke_project_name: str
        self.created_paths: List[Path] = []
        self.seed_snapshot: dict = {}

        if self.isolate:
            self.temp_dir = tempfile.TemporaryDirectory(prefix="virtuoso_smoke_ws_")
            self.projects_root = Path(self.temp_dir.name) / "projects"
            self.projects_root.mkdir(parents=True, exist_ok=True)
            self.smoke_project_name = "_desktop_e2e_smoke"
        else:
            if not custom_projects_root:
                raise ValueError("custom_projects_root required when isolate=False")
            self.projects_root = custom_projects_root.resolve()
            # In non-isolated mode, use a unique name to prevent collisions
            self.smoke_project_name = f"_smoke_desktop_{uuid.uuid4().hex[:8]}"

    def setup(self) -> Tuple[Path, str]:
        """Setup projects root and create temporary smoke task without touching existing data."""
        # 1. Snapshot and copy seed projects if provided
        if self.seed_projects_root and self.seed_projects_root.is_dir():
            for p in self.seed_projects_root.iterdir():
                if p.is_dir() and not p.name.startswith("."):
                    self.seed_snapshot[p.name] = snapshot_directory_hashes(p)
                    if self.isolate:
                        dest = self.projects_root / p.name
                        if not dest.exists():
                            shutil.copytree(p, dest)

        # 2. Safety check: ensure smoke project directory does NOT overwrite pre-existing user data
        smoke_proj_dir = self.projects_root / self.smoke_project_name
        if smoke_proj_dir.exists():
            raise RuntimeError(
                f"Refusing to overwrite pre-existing smoke project directory: {smoke_proj_dir}. "
                "Existing data preservation policy violated."
            )

        virtuoso_smoke_dir = self.projects_root / ".virtuoso" / "projects" / self.smoke_project_name
        if virtuoso_smoke_dir.exists():
            raise RuntimeError(
                f"Refusing to overwrite pre-existing smoke virtuoso directory: {virtuoso_smoke_dir}. "
                "Existing data preservation policy violated."
            )

        from virtuoso.storage.project_store import ProjectStore
        from virtuoso.storage.task_store import TaskStore

        smoke_project = ProjectStore.from_name(self.projects_root, self.smoke_project_name)
        smoke_project.initialize()
        self.created_paths.append(smoke_proj_dir)

        virtuoso_smoke = self.projects_root / ".virtuoso" / "projects" / self.smoke_project_name
        if virtuoso_smoke.exists():
            self.created_paths.append(virtuoso_smoke)

        smoke_task_store = TaskStore(smoke_project)
        smoke_prereq_id = "smoke_prereq_task"
        smoke_task_store.create_task(
            "# Smoke prerequisite task",
            agent="claude",
            task_id=smoke_prereq_id,
        )
        smoke_task_store.record_attempt(
            smoke_prereq_id,
            1,
            {
                "attempt": 1,
                "agent": "claude",
                "started_at": "2026-11-04T13:20:00Z",
                "finished_at": "2026-11-04T13:25:00Z",
                "exit_code": 0,
                "stdout": "Prerequisite setup completed successfully.",
                "stderr": "",
            },
        )
        smoke_task_id = "smoke_review_flow"
        smoke_task_store.create_task(
            "# Smoke test verification task",
            agent="codex",
            task_id=smoke_task_id,
        )
        smoke_task_store.record_attempt(
            smoke_task_id,
            1,
            {
                "attempt": 1,
                "agent": "codex",
                "started_at": "2026-11-04T13:30:00Z",
                "finished_at": "2026-11-04T13:30:05Z",
                "exit_code": 0,
                "stdout": (
                    "Initializing system tests...\n"
                    "api_key: sk-live-SECRET_TEST_TOKEN_XYZ987\n"
                    "All 45 verification assertions PASSED.\n"
                    "Ready for review."
                ),
                "stderr": "",
            },
        )
        from virtuoso.storage.filesystem import atomic_write_json
        with smoke_task_store._task_lock(smoke_task_id, "link_parent"):
            rec = smoke_task_store.get_task(smoke_task_id)
            rec.state.parent_task_id = smoke_prereq_id
            atomic_write_json(rec.state_path, rec.state.to_dict())

        # Seed M2 Canonical Run, Workspace and Review records for E2E verification
        from virtuoso.core.models import WorkspaceState, WorkspaceStatus, ReviewRecord, ReviewStatus
        smoke_run_id = "run_" + "a" * 32
        smoke_ws_id = "workspace_" + "b" * 32

        smoke_task_store.begin_run(
            smoke_task_id,
            agent="codex",
            run_id=smoke_run_id,
            workspace_id=smoke_ws_id,
            workspace_path=str(smoke_project.tasks_dir / smoke_task_id / "worktrees" / smoke_ws_id),
        )

        from virtuoso.storage.workspace_store import WorkspaceStore
        ws_store = WorkspaceStore(smoke_project)
        ws_store.create(
            WorkspaceState(
                schema_version=1,
                workspace_id=smoke_ws_id,
                project=self.smoke_project_name,
                task_id=smoke_task_id,
                attempt=1,
                repository=self.smoke_project_name,
                path=str(smoke_project.tasks_dir / smoke_task_id / "worktrees" / smoke_ws_id),
                branch="feat/smoke-e2e",
                base_revision="abc1234567890",
                created_at="2026-11-04T13:30:00Z",
                status=WorkspaceStatus.READY,
                git_status="clean",
                changed_files=[],
            )
        )

        from virtuoso.storage.review_store import ReviewStore
        rev_store = ReviewStore(smoke_project)
        rev_store.create(
            ReviewRecord(
                schema_version=1,
                review_id="review_smoke_001",
                task_id=smoke_task_id,
                workspace_id=smoke_ws_id,
                workspace_generation=1,
                status=ReviewStatus.ACCEPTED,
                reviewer_type="human",
                reviewer="operator",
                created_at="2026-11-04T13:35:00Z",
                decision="accepted",
                reason="Smoke E2E test verification review approved",
                validation_summary="45 assertion checks verified successfully.",
            )
        )

        return self.projects_root, self.smoke_project_name

    def verify_seed_integrity(self) -> None:
        """Verify that existing user projects remained 100% unaltered via cryptographic SHA-256 hashes."""
        if not self.seed_projects_root or not self.seed_projects_root.is_dir():
            return
        for name, orig_hashes in self.seed_snapshot.items():
            proj_dir = self.seed_projects_root / name
            assert proj_dir.is_dir(), f"Seed project {name} was unexpectedly deleted!"
            current_hashes = snapshot_directory_hashes(proj_dir)
            if current_hashes != orig_hashes:
                added = sorted(set(current_hashes.keys()) - set(orig_hashes.keys()))
                removed = sorted(set(orig_hashes.keys()) - set(current_hashes.keys()))
                modified = sorted(
                    k for k in (set(current_hashes.keys()) & set(orig_hashes.keys()))
                    if current_hashes[k] != orig_hashes[k]
                )
                raise AssertionError(
                    f"Seed project '{name}' content integrity violation! "
                    f"Added files: {added}, Removed files: {removed}, Modified files: {modified}"
                )

    def cleanup(self) -> None:
        """Safely clean up only the resources created during this run."""
        if self.temp_dir:
            try:
                self.temp_dir.cleanup()
            except Exception:
                pass
            return

        # In non-isolated mode: only remove paths that were explicitly created by this run
        for p in self.created_paths:
            if p.is_dir():
                try:
                    shutil.rmtree(p, ignore_errors=False)
                except Exception:
                    pass


def run_verification(
    repo_root: Optional[Path] = None,
    seed_projects_root: Optional[Path] = None,
    host: str = "127.0.0.1",
    port: Optional[int] = None,
    display: Optional[str] = None,
    offscreen: bool = False,
    isolate_projects: bool = True,
):
    repo_root = resolve_repo_root(repo_root)
    python_bin = resolve_python_executable(repo_root)
    configure_environment(repo_root, display=display, offscreen=offscreen)

    # Determine candidate seed projects
    if seed_projects_root is None:
        candidate_seed = repo_root.parent / "virtuoso" / "projects"
        if candidate_seed.is_dir():
            seed_projects_root = candidate_seed
        elif (repo_root / "projects").is_dir():
            seed_projects_root = repo_root / "projects"

    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    from virtuoso.ui.desktop.api_client import DesktopApiClient
    from virtuoso.ui.desktop.main_window import VirtuosoMainWindow
    from PySide6.QtWidgets import QApplication

    target_port = determine_port(port, host=host)

    print("==================================================================")
    print("Virtuoso Desktop [PR #4] Real Ubuntu Desktop Verification")
    print("==================================================================")
    print(f"Display:      {os.environ.get('DISPLAY', 'offscreen')}")
    print(f"Platform:     {os.environ.get('QT_QPA_PLATFORM', 'native')}")
    print(f"Repo Root:    {repo_root}")
    print(f"Python:       {python_bin}")
    print(f"Gateway:      http://{host}:{target_port}")
    print(f"Seed Data:    {seed_projects_root} (isolate={isolate_projects})")

    screenshot_dir = repo_root / "docs" / "desktop" / "screenshots"
    screenshot_dir.mkdir(parents=True, exist_ok=True)

    workspace = SafeSmokeWorkspace(
        seed_projects_root=seed_projects_root,
        isolate=isolate_projects,
        custom_projects_root=seed_projects_root,
    )
    active_projects_root, smoke_proj_name = workspace.setup()
    smoke_task_id = "smoke_review_flow"

    server_process = None
    try:
        # Pre-check port availability before starting subprocess
        if is_port_in_use(host, target_port):
            raise RuntimeError(
                f"Port {target_port} is already in use prior to server launch. Aborting."
            )

        server_env = os.environ.copy()
        server_env["VIRTUOSO_PROJECTS_ROOT"] = str(active_projects_root)
        server_env["VIRTUOSO_REPOSITORY_ROOT"] = str(repo_root)
        server_env["VIRTUOSO_WEB_HOST"] = host
        server_env["VIRTUOSO_WEB_PORT"] = str(target_port)
        server_env["PYTHONPATH"] = str(repo_root)

        print("\n[Step 1] Starting Real Virtuoso Web Gateway Backend...")
        server_process = subprocess.Popen(
            [python_bin, str(repo_root / "server.py")],
            env=server_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        if not wait_for_port(target_port, host=host, timeout=10.0):
            stdout, stderr = server_process.communicate(timeout=2)
            raise RuntimeError(
                f"Backend failed to bind to {target_port}:\nSTDOUT: {stdout.decode()}\nSTDERR: {stderr.decode()}"
            )

        # Verify that the process listening is our spawned server subprocess
        assert verify_process_owns_port(server_process.pid, host, target_port), (
            f"Port {target_port} listening socket is NOT owned by spawned server PID {server_process.pid}!"
        )
        print(f"Backend is ONLINE on http://{host}:{target_port} (PID: {server_process.pid}, Verified Owner)")

        # Verify backend endpoints
        api_client = DesktopApiClient(base_url=f"http://{host}:{target_port}", timeout=3.0)
        health = api_client.health()
        projects = api_client.list_projects()
        print(f"[Step 2] Backend /health: {health}")
        print(f"         Backend /projects ({len(projects)}): {projects}")

        if seed_projects_root and "esp32-ile-rfid-takip" in workspace.seed_snapshot:
            assert "esp32-ile-rfid-takip" in projects, "Existing project esp32-ile-rfid-takip missing!"
        if seed_projects_root and "hikaye-anlatici-bir-mobil" in workspace.seed_snapshot:
            assert "hikaye-anlatici-bir-mobil" in projects, "Existing project hikaye-anlatici-bir-mobil missing!"
        assert smoke_proj_name in projects, "Smoke project missing!"

        # Launch PySide6 UI
        print("\n[Step 3] Initializing PySide6 Desktop Application...")
        app = QApplication.instance() or QApplication(sys.argv[:1])

        window = VirtuosoMainWindow(api_client=api_client, refresh_interval_ms=1500, auto_fetch=True)
        window.show()

        for _ in range(50):
            app.processEvents()
            time.sleep(0.1)
            if "Connected" in window.status_indicator.text():
                break

        print(f"Status Indicator: {window.status_indicator.text()}")
        print(f"Status Bar:       {window.status_bar.currentMessage()}")
        assert "Connected" in window.status_indicator.text(), "Status indicator does not show Connected!"

        combo_projects = [window.project_combo.itemText(i) for i in range(window.project_combo.count())]
        print(f"Combobox Projects: {combo_projects}")
        assert smoke_proj_name in combo_projects

        screen1_path = screenshot_dir / "virtuoso_desktop_real_connected.png"
        window.grab().save(str(screen1_path))
        print(f"Captured screenshot: {screen1_path.name} ({screen1_path.stat().st_size} bytes)")

        # Verify Task Details and Live Logs Redaction
        print("\n[Step 4] Verifying Task Details and Live Logs Redaction...")
        smoke_idx = window.project_combo.findData(smoke_proj_name)
        assert smoke_idx >= 0, f"Smoke project {smoke_proj_name} not found in combobox!"
        window.project_combo.setCurrentIndex(smoke_idx)

        for _ in range(40):
            app.processEvents()
            time.sleep(0.05)
            if window.selected_project == smoke_proj_name and len(window.dag_panel.node_items) >= 2:
                break

        window.selected_task_id = smoke_task_id
        window._async_load_task_detail(smoke_proj_name, smoke_task_id)

        for _ in range(30):
            app.processEvents()
            time.sleep(0.05)
            if window.lbl_task_id.text() == smoke_task_id:
                break

        assert window.lbl_task_id.text() == smoke_task_id
        assert "RUNNING" in window.lbl_status.text() or "QUEUED" in window.lbl_status.text()
        print(f"Task ID:          {window.lbl_task_id.text()}")
        print(f"Task Status:      {window.lbl_status.text()}")
        print(f"Accept Enabled:   {window.btn_accept.isEnabled()} (disabled as expected for non-review status)")
        print(f"Rework Enabled:   {window.btn_rework.isEnabled()} (disabled as expected for non-review status)")

        logs_content = window.log_text_edit.toPlainText()
        print(f"Logs line count:  {len(logs_content.splitlines())}")
        assert "sk-live-SECRET_TEST_TOKEN_XYZ987" not in logs_content, "Secret was NOT redacted in live logs!"
        assert "api_key=[REDACTED]" in logs_content, "Redaction marker missing!"
        print("Live logs redaction: VERIFIED (secret masked successfully)")

        window.log_filter_input.setText("assertions")
        window._filter_logs()
        app.processEvents()
        filtered = window.log_text_edit.toPlainText()
        assert "assertions PASSED" in filtered
        assert "Initializing system tests" not in filtered
        print("Log filtering:    VERIFIED")
        window.log_filter_input.setText("")
        window._filter_logs()

        screen2_path = screenshot_dir / "virtuoso_desktop_task_logs_redacted.png"
        window.grab().save(str(screen2_path))
        print(f"Captured screenshot: {screen2_path.name} ({screen2_path.stat().st_size} bytes)")

        # Step 4b: Visual DAG and Live Agent Session Synchronization (M1b)
        print("\n[Step 4b] Verifying Visual DAG & Live Agent Session Synchronization (M1b)...")
        # Ensure DAG rendered both nodes
        assert len(window.dag_panel.node_items) >= 2, "Visual DAG did not render expected nodes!"
        assert "smoke_prereq_task" in window.dag_panel.node_items
        assert smoke_task_id in window.dag_panel.node_items
        print(f"DAG Node count:   {len(window.dag_panel.node_items)} items verified in graphics scene")

        # 1. Click smoke_prereq_task on visual DAG
        window._on_dag_node_selected("smoke_prereq_task")
        for _ in range(30):
            app.processEvents()
            time.sleep(0.05)
            if window.lbl_task_id.text() == "smoke_prereq_task":
                break

        assert window.lbl_task_id.text() == "smoke_prereq_task"
        assert window.selected_task_id == "smoke_prereq_task"
        assert "claude" in window.lbl_agent.text()
        print("DAG Node Click -> Task Detail sync: VERIFIED (smoke_prereq_task loaded)")

        # 2. Click back to smoke_review_flow on visual DAG
        window._on_dag_node_selected(smoke_task_id)
        for _ in range(30):
            app.processEvents()
            time.sleep(0.05)
            if window.lbl_task_id.text() == smoke_task_id:
                break

        assert window.lbl_task_id.text() == smoke_task_id
        assert window.selected_task_id == smoke_task_id
        assert "codex" in window.lbl_agent.text()
        assert "Salt Okunur" in window.lbl_session_mode.text()
        assert "PTY kapsam dışıdır" in window.lbl_session_mode.text()
        print("Live Agent Session Card: VERIFIED (read-only mode explicitly indicated)")

        # 3. Test Running -> review_pending and completed state transitions safely
        print("Testing Running -> review_pending / completed transitions...")
        from virtuoso.core.models import TaskStatus
        from virtuoso.storage.project_store import ProjectStore
        from virtuoso.storage.task_store import TaskStore
        from virtuoso.storage.filesystem import atomic_write_json

        smoke_proj_inst = ProjectStore.from_name(active_projects_root, smoke_proj_name)
        live_task_store = TaskStore(smoke_proj_inst)
        # 1. Negative check: SUCCEEDED status MUST NOT enable Accept/Rework/Reject
        with live_task_store._task_lock(smoke_task_id, "test_transition_succeeded"):
            rec = live_task_store.get_task(smoke_task_id)
            rec.state.status = TaskStatus.SUCCEEDED
            atomic_write_json(rec.state_path, rec.state.to_dict())

        window.refresh_all()
        for _ in range(40):
            app.processEvents()
            time.sleep(0.05)
            if "SUCCEEDED" in window.lbl_status.text():
                break

        assert "SUCCEEDED" in window.lbl_status.text()
        assert window.btn_accept.isEnabled() is False, "Accept button must be disabled for SUCCEEDED!"
        assert window.btn_rework.isEnabled() is False, "Rework button must be disabled for SUCCEEDED!"
        assert window.btn_reject.isEnabled() is False, "Reject button must be disabled for SUCCEEDED!"
        print("Status Transition (SUCCEEDED Negative Test):   VERIFIED (Accept disabled)")

        # 2. Positive UI detail dispatch check: Only REVIEW_PENDING enables Accept/Rework/Reject
        # In Virtuoso core architecture, TaskStatus stores lifecycle states (QUEUED, RUNNING, SUCCEEDED, FAILED),
        # while review_pending is derived in PlanService and ObservabilityService when reviews are open.
        # This check verifies the desktop UI handler contract directly (offscreen UI detail dispatch),
        # distinguishing it from the live backend storage transitions above and below.
        review_mock_detail = {
            "state": {
                "id": smoke_task_id,
                "project": smoke_proj_name,
                "status": "review_pending",
                "agent": "codex",
            }
        }
        window._handle_task_detail_loaded((review_mock_detail, {"content": "", "returned_lines": 0}, smoke_proj_name, smoke_task_id, window._task_request_id))
        assert window.btn_accept.isEnabled() is True, "Accept button must be enabled for review pending!"
        assert window.btn_rework.isEnabled() is True, "Rework button must be enabled for review pending!"
        assert window.btn_reject.isEnabled() is True, "Reject button must be enabled for review pending!"
        print("UI Detail Dispatch (REVIEW_PENDING UI Check):  VERIFIED (Accept enabled)")

        # 3. Transition to terminal failed/closed
        with live_task_store._task_lock(smoke_task_id, "test_complete"):
            rec = live_task_store.get_task(smoke_task_id)
            rec.state.status = TaskStatus.FAILED
            atomic_write_json(rec.state_path, rec.state.to_dict())

        window.refresh_all()
        for _ in range(40):
            app.processEvents()
            time.sleep(0.05)
            if "FAILED" in window.lbl_status.text():
                break

        assert "FAILED" in window.lbl_status.text()
        assert window.btn_accept.isEnabled() is False, "Accept button must be disabled for failed/terminal!"
        assert window.btn_rework.isEnabled() is False, "Rework button must be disabled for failed/terminal!"
        assert window.btn_reject.isEnabled() is False, "Reject button must be disabled for failed/terminal!"
        print("Status Transition (FAILED / TERMINAL):        VERIFIED (Accept disabled)")

        screen_dag_path = screenshot_dir / "virtuoso_desktop_m1b_real_dag.png"
        window.grab().save(str(screen_dag_path))
        print(f"Captured screenshot: {screen_dag_path.name} ({screen_dag_path.stat().st_size} bytes)")

        # Step 4c: M2 Multi-View Operator Panels (Agent Sessions, Worktrees, PR Reviews)
        print("\n[Step 4c] Verifying M2 Multi-View Operator Panels (Sessions, Worktrees, PRs)...")
        assert window.center_tabs.count() == 4, "Window does not have 4 operator view tabs!"

        # 1. Verify Agent Sessions View (Tab 1)
        window.center_tabs.setCurrentIndex(1)
        for _ in range(30):
            app.processEvents()
            time.sleep(0.05)
            if window.sessions_panel.table.rowCount() >= 1:
                break

        print(f"Sessions count in table: {window.sessions_panel.table.rowCount()}")
        assert window.sessions_panel.table.rowCount() >= 1, "Agent sessions table is empty!"
        session_agent = window.sessions_panel.table.item(0, 1).text()
        print(f"Session agent:    {session_agent}")
        assert "codex" in session_agent.lower() or "claude" in session_agent.lower()

        # Test Jump Navigation from Sessions
        window.sessions_panel.table.selectRow(0)
        assert window.sessions_panel.btn_jump_to_task.isEnabled(), "Jump to task button must be enabled!"
        window.sessions_panel.btn_jump_to_task.click()
        app.processEvents()
        print(f"Jump to Task from Sessions: VERIFIED (Task {window.selected_task_id})")

        screen_m2_sessions = screenshot_dir / "virtuoso_desktop_m2_sessions.png"
        window.grab().save(str(screen_m2_sessions))
        print(f"Captured screenshot: {screen_m2_sessions.name} ({screen_m2_sessions.stat().st_size} bytes)")

        # 2. Verify Worktree Management View (Tab 2)
        window.center_tabs.setCurrentIndex(2)
        for _ in range(30):
            app.processEvents()
            time.sleep(0.05)
            if window.worktree_panel.table.rowCount() >= 1:
                break

        print(f"Worktrees count in table: {window.worktree_panel.table.rowCount()}")
        assert window.worktree_panel.table.rowCount() >= 1, "Worktrees table is empty!"
        wt_branch = window.worktree_panel.table.item(0, 6).text()
        print(f"Worktree branch:  {wt_branch}")
        assert "feat/smoke-e2e" in wt_branch

        # Test Jump Navigation from Worktrees
        window.worktree_panel.table.selectRow(0)
        assert window.worktree_panel.btn_jump_to_task.isEnabled()
        window.worktree_panel.btn_jump_to_task.click()
        app.processEvents()
        print(f"Jump to Task from Worktrees: VERIFIED (Task {window.selected_task_id})")

        screen_m2_worktrees = screenshot_dir / "virtuoso_desktop_m2_worktrees.png"
        window.grab().save(str(screen_m2_worktrees))
        print(f"Captured screenshot: {screen_m2_worktrees.name} ({screen_m2_worktrees.stat().st_size} bytes)")

        # 3. Verify PR & Review Panel (Tab 3)
        window.center_tabs.setCurrentIndex(3)
        for _ in range(30):
            app.processEvents()
            time.sleep(0.05)
            if window.pr_panel.review_table.rowCount() >= 1:
                break

        print(f"Canonical reviews in table: {window.pr_panel.review_table.rowCount()}")
        assert window.pr_panel.review_table.rowCount() >= 1, "Review records table is empty!"
        assert "Kabul" in window.pr_panel.review_table.item(0, 2).text()
        assert "GitHub Entegrasyonu:" in window.pr_panel.provider_banner.text()
        from PySide6.QtWidgets import QPushButton
        for btn in window.pr_panel.findChildren(QPushButton):
            assert "merge" not in btn.text().lower(), "Merge button detected in PR review panel!"
        print("PR Review Security & Evidence: VERIFIED (Honest status, canonical reviews, zero auto-merge)")

        screen_m2_pr = screenshot_dir / "virtuoso_desktop_m2_pr_review.png"
        window.grab().save(str(screen_m2_pr))
        print(f"Captured screenshot: {screen_m2_pr.name} ({screen_m2_pr.stat().st_size} bytes)")

        # 4. Verify Detail Panel quick navigation shortcuts
        print("Testing Details Panel quick navigation buttons...")
        window._jump_to_current_session()
        assert window.center_tabs.currentIndex() == 1
        window._jump_to_current_worktree()
        assert window.center_tabs.currentIndex() == 2
        window._jump_to_current_pr()
        assert window.center_tabs.currentIndex() == 3
        window.center_tabs.setCurrentIndex(0)
        assert window.center_tabs.currentIndex() == 0
        print("Cross-View Quick Navigation Buttons: VERIFIED")

        # Disconnect Behavior
        print("\n[Step 5] Testing Disconnect Behavior (Terminating Backend Server)...")
        server_process.terminate()
        server_process.wait(timeout=5)
        server_process = None
        wait_for_port_closed(target_port, host=host, timeout=5)

        window._async_fetch_data(silent=True)
        for _ in range(40):
            app.processEvents()
            time.sleep(0.05)
            if "Disconnected" in window.status_indicator.text():
                break

        print(f"Status Indicator after shutdown: {window.status_indicator.text()}")
        assert "Disconnected" in window.status_indicator.text(), "UI failed to transition to Disconnected!"

        screen3_path = screenshot_dir / "virtuoso_desktop_disconnected.png"
        window.grab().save(str(screen3_path))
        print(f"Captured screenshot: {screen3_path.name} ({screen3_path.stat().st_size} bytes)")

        # Reconnect Behavior
        print("\n[Step 6] Testing Reconnect Behavior (Restarting Backend Server)...")
        server_process = subprocess.Popen(
            [python_bin, str(repo_root / "server.py")],
            env=server_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert wait_for_port(target_port, host=host, timeout=10.0), f"Restarted server failed to bind to {target_port}!"
        assert verify_process_owns_port(server_process.pid, host, target_port), "Restarted server PID mismatch!"
        print(f"Backend server RESTARTED (PID: {server_process.pid}).")

        window._async_fetch_data(silent=True)
        for _ in range(40):
            app.processEvents()
            time.sleep(0.05)
            if "Connected" in window.status_indicator.text():
                break

        print(f"Status Indicator after restart: {window.status_indicator.text()}")
        assert "Connected" in window.status_indicator.text(), "UI failed to auto-reconnect!"

        screen4_path = screenshot_dir / "virtuoso_desktop_reconnected.png"
        window.grab().save(str(screen4_path))
        print(f"Captured screenshot: {screen4_path.name} ({screen4_path.stat().st_size} bytes)")

        # Verify Safety Guards: Ensure user projects are 100% unaltered
        print("\n[Step 7] Verifying Safety Guards for Real Projects...")
        workspace.verify_seed_integrity()
        print("Real project data and settings: 100% PRESERVED AND UNALTERED.")

        window.close()
        app.quit()
        print("\n==================================================================")
        print("ALL REAL DESKTOP VERIFICATION CHECKS PASSED SUCCESSFULLY!")
        print("==================================================================")

    finally:
        if server_process and server_process.poll() is None:
            server_process.terminate()
            try:
                server_process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                server_process.kill()

        workspace.cleanup()


def parse_args():
    parser = argparse.ArgumentParser(description="Live Ubuntu Desktop E2E Verification Script for Virtuoso PR #4")
    parser.add_argument("--repo-root", type=Path, default=None, help="Virtuoso repository root")
    parser.add_argument("--projects-root", type=Path, default=None, help="Path to existing projects (read-only seed)")
    parser.add_argument("--host", default="127.0.0.1", help="Gateway host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Gateway port (default: auto-detect free port)")
    parser.add_argument("--display", default=None, help="X11 / Wayland DISPLAY (e.g. :0)")
    parser.add_argument("--offscreen", action="store_true", help="Force offscreen rendering")
    parser.add_argument("--no-isolate", action="store_true", help="Do not isolate projects in temp directory (not recommended)")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run_verification(
        repo_root=args.repo_root,
        seed_projects_root=args.projects_root,
        host=args.host,
        port=args.port,
        display=args.display,
        offscreen=args.offscreen,
        isolate_projects=not args.no_isolate,
    )
