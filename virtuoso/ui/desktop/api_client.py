"""HTTP and Unix Domain Socket (UDS) API Client for Virtuoso Desktop."""

import http.client
import json
import mimetypes
import os
import socket
import urllib.parse
import uuid
from typing import Any, Dict, List, Optional, Tuple


GOAL_TITLE_MAX_CHARS = 300
GOAL_DESCRIPTION_MAX_CHARS = 32000
"""The daemon refuses longer goal titles and descriptions (``PlanService.create_goal``)."""

# The daemon keeps at most this much of a runtime issue resolution reason (ADR 0033).
ISSUE_RESOLVE_REASON_MAX_CHARS = 2000

ADVISORY_REVIEW_TIMEOUT_SECONDS = 330.0
"""The reviewer runs inside the request; a reviewer timeout is at most 300 s."""

PLAN_GENERATION_TIMEOUT_SECONDS = 900.0
"""Plan generation runs the planner (and critic) inside the request."""

PLAN_PUBLISH_TIMEOUT_SECONDS = 900.0
"""Plan integration, validation, preflight and publish run git and checks inside the request."""


ATTACHMENT_READ_LIMIT_BYTES = 64 * 1024 * 1024
"""The desktop never reads a bigger task attachment into memory.

The daemon's own upload limit (``max_upload_bytes``, 10 MiB by default) is
smaller and decides; it refuses a larger file with HTTP 413.
"""

UPLOAD_TIMEOUT_SECONDS = 120.0
"""A task with an attachment sends the whole file inside the request."""

# One uploaded file: (file name, content, media type).
UploadFile = Tuple[str, bytes, str]


def read_attachment(path: str) -> UploadFile:
    """Read one task attachment for ``POST /upload`` within the desktop's read limit."""
    name = os.path.basename(path)
    if not name:
        raise ValueError("Ek dosyanın adı yok.")
    with open(path, "rb") as handle:
        content = handle.read(ATTACHMENT_READ_LIMIT_BYTES + 1)
    if len(content) > ATTACHMENT_READ_LIMIT_BYTES:
        raise ValueError(
            f"Ek dosya {ATTACHMENT_READ_LIMIT_BYTES // (1024 * 1024)} MiB sınırını aşıyor."
        )
    media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return name, content, media_type


def _header_value(text: str) -> str:
    """A form-data header value: quotes and line breaks cannot end the header."""
    return "".join("_" if ch in '"\\\r\n' else ch for ch in text)


def multipart_body(data: Dict[str, Any], files: Dict[str, UploadFile]) -> Tuple[bytes, str]:
    """``multipart/form-data`` body and content type for form fields plus files."""
    boundary = f"virtuoso-{uuid.uuid4().hex}"
    parts: List[bytes] = []
    for key, value in data.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{_header_value(str(key))}"\r\n\r\n'.encode("utf-8")
            + str(value).encode("utf-8")
            + b"\r\n"
        )
    for key, (name, content, media_type) in files.items():
        parts.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{_header_value(str(key))}"; '
                f'filename="{_header_value(name)}"\r\nContent-Type: {_header_value(media_type)}\r\n\r\n'
            ).encode("utf-8")
            + content
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class DaemonConnectionError(Exception):
    """Raised when the desktop client cannot establish communication with the daemon."""
    pass


class ApiError(Exception):
    """Raised when the daemon returns an HTTP error status code."""
    def __init__(self, status_code: int, detail: str, payload: Optional[dict] = None) -> None:
        super().__init__(f"API error ({status_code}): {detail}")
        self.status_code = status_code
        self.detail = detail
        self.payload = payload or {}


class UDSHTTPConnection(http.client.HTTPConnection):
    """HTTP Connection over a Unix Domain Socket."""
    def __init__(self, socket_path: str, timeout: float = 10.0):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


class DesktopApiClient:
    """Client for Virtuoso daemon web gateway via TCP HTTP or UDS socket."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        socket_path: Optional[str] = None,
        timeout: float = 10.0,
    ) -> None:
        self.timeout = timeout
        self.reconfigure(base_url, socket_path)

    def reconfigure(self, base_url: str, socket_path: Optional[str] = None) -> None:
        """Point this client at another daemon address in place.

        Views share one client object, so changing it here moves every view
        to the new address at once (Settings → reconnect, #113).
        """
        self.socket_path = socket_path or None
        self.is_https = False
        if socket_path:
            self.base_url = f"unix://{socket_path}"
            self.is_uds = True
            self.host = "localhost"
            self.port = 80
        else:
            self.is_uds = False
            self.base_url = base_url.rstrip("/")
            parsed = urllib.parse.urlparse(self.base_url)
            self.host = parsed.hostname or "127.0.0.1"
            self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
            self.is_https = parsed.scheme == "https"

    def _get_connection(self) -> http.client.HTTPConnection:
        try:
            if self.is_uds and self.socket_path:
                return UDSHTTPConnection(self.socket_path, timeout=self.timeout)
            if hasattr(self, "is_https") and self.is_https:
                return http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout)
            return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        except OSError as err:
            target = self.socket_path if self.is_uds else self.base_url
            raise DaemonConnectionError(
                f"Virtuoso daemon servisine bağlanılamadı ({target}): {err}. "
                "Lütfen daemon/servisin çalıştığından emin olun (start_system.sh veya server.py)."
            ) from err

    def request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        json_body: Optional[Any] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        files: Optional[Dict[str, UploadFile]] = None,
    ) -> Any:
        conn = self._get_connection()
        if timeout is not None:
            # Both connection types read ``timeout`` when they connect.
            conn.timeout = timeout
        req_headers = dict(headers or {})
        query = urllib.parse.urlencode(params) if params else ""
        request_path = f"{path}?{query}" if query else path

        body = None
        if files:
            body, content_type = multipart_body(data or {}, files)
            req_headers.setdefault("Content-Type", content_type)
        elif data is not None:
            body = urllib.parse.urlencode(data).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")

        try:
            conn.request(method, request_path, body=body, headers=req_headers)
            response = conn.getresponse()
            raw = response.read().decode("utf-8", errors="replace")
        except (http.client.HTTPException, OSError) as err:
            target = self.socket_path if self.is_uds else self.base_url
            raise DaemonConnectionError(
                f"Virtuoso daemon bağlantı hatası ({target}): {err}. "
                "Servis kapalı veya yanıt vermiyor olabilir. Lütfen start_system.sh veya server.py ile servisi başlatın."
            ) from err
        finally:
            conn.close()

        status = response.status
        if status >= 400:
            detail = raw
            payload = {}
            try:
                payload = json.loads(raw)
                detail = payload.get("detail", raw)
            except Exception:
                pass
            raise ApiError(status_code=status, detail=detail, payload=payload)

        try:
            return json.loads(raw)
        except Exception:
            return raw

    def health(self) -> Dict[str, Any]:
        """Check daemon health status."""
        return self.request("GET", "/health")

    def list_projects(self) -> List[str]:
        """Fetch list of accessible project slugs."""
        res = self.request("GET", "/projects")
        if isinstance(res, dict) and "projects" in res:
            return res["projects"]
        return []

    def list_tasks(self, project: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetch tasks, optionally filtered by project."""
        params = {"project": project} if project else None
        res = self.request("GET", "/tasks", params=params)
        if isinstance(res, dict) and "tasks" in res:
            return res["tasks"]
        return []

    def get_task(self, project: str, task_id: str) -> Dict[str, Any]:
        """Fetch full details of a specific task."""
        return self.request("GET", f"/tasks/{project}/{task_id}")

    def get_task_logs(self, project: str, task_id: str, tail: int = 1000) -> Dict[str, Any]:
        """Fetch formatted and redacted logs for a task."""
        return self.request("GET", f"/tasks/{project}/{task_id}/logs", params={"tail": tail})

    def get_task_replay(self, project: str, task_id: str, attempt: int) -> Dict[str, Any]:
        """Fetch execution replay JSON for a specific task attempt."""
        return self.request("GET", f"/tasks/{project}/{task_id}/attempts/{attempt}/replay.json")

    def get_project_dag(self, project: str, goal_id: Optional[str] = None) -> Dict[str, Any]:
        """Fetch project dependency graph (DAG) from backend."""
        params = {"goal_id": goal_id} if goal_id else None
        return self.request("GET", f"/projects/{project}/dag", params=params)

    def list_sessions(
        self,
        project: Optional[str] = None,
        task_id: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """Fetch canonical agent sessions, optionally filtered by project or task."""
        params: Dict[str, Any] = {"limit": limit, "offset": offset}
        if project:
            params["project"] = project
        if task_id:
            params["task_id"] = task_id
        res = self.request("GET", "/sessions", params=params)
        if isinstance(res, dict):
            return res
        return {"sessions": [], "total": 0, "limit": limit, "offset": offset}

    def get_agent_telemetry(self) -> Dict[str, Any]:
        """Fetch redacted agent fleet telemetry (runs, quota, fallback, routing) (#91)."""
        res = self.request("GET", "/agents/telemetry")
        return res if isinstance(res, dict) else {}

    def probe_agent(self, agent: str) -> Dict[str, Any]:
        """Run the daemon-side CLI presence/login probe for one agent (#91)."""
        res = self.request("GET", f"/agents/{urllib.parse.quote(agent, safe='')}/probe")
        return res if isinstance(res, dict) else {}

    def list_workspaces(
        self,
        project: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch canonical isolated workspace / worktree records."""
        params: Dict[str, Any] = {}
        if project:
            params["project"] = project
        if task_id:
            params["task_id"] = task_id
        res = self.request("GET", "/workspaces", params=params or None)
        if isinstance(res, dict) and "workspaces" in res:
            return res["workspaces"]
        return []

    def get_workspace_diff(self, project: str, workspace_id: str) -> str:
        """Fetch unified git diff for a workspace via the structured JSON endpoint."""
        res = self.request("GET", f"/workspaces/{project}/{workspace_id}/diff.json")
        if isinstance(res, dict):
            patch = str(res.get("patch") or "")
            if res.get("truncated"):
                return f"{patch}\n\n[DIFF TRUNCATED]"
            return patch
        return str(res)

    def get_project_prs_and_reviews(
        self,
        project: str,
        task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetch GitHub pull request records and canonical review history."""
        params = {"task_id": task_id} if task_id else None
        res = self.request("GET", f"/projects/{project}/pull-requests", params=params)
        if isinstance(res, dict):
            return res
        return {
            "project": project,
            "provider_status": {"available": False, "reason": "invalid_response"},
            "pull_requests": [],
            "reviews": [],
        }

    def get_remote_delivery_state(self, project: str, publish_id: Optional[str] = None) -> Dict[str, Any]:
        """Bounded remote delivery / PR records and the allowed steps (#88 P2-1)."""
        params = {"publish_id": publish_id} if publish_id else None
        res = self.request(
            "GET", f"/remote/{urllib.parse.quote(project, safe='')}/state.json", params=params
        )
        return res if isinstance(res, dict) else {}

    def get_cleanup_state(self, project: str) -> Dict[str, Any]:
        """Bounded cleanup candidates, plans and the allowed actions (#88 P2-3)."""
        res = self.request("GET", f"/cleanup/{urllib.parse.quote(project, safe='')}/state.json")
        return res if isinstance(res, dict) else {}

    def create_cleanup_plan(self, project: str) -> Dict[str, Any]:
        """Record a cleanup plan from the currently eligible candidates; deletes nothing."""
        res = self.request("POST", f"/cleanup/{urllib.parse.quote(project, safe='')}/plans", data={})
        return res if isinstance(res, dict) else {}

    def execute_cleanup_plan(self, project: str, plan_id: str) -> Dict[str, Any]:
        """Run one cleanup plan; the daemon re-checks every action before removing it."""
        if not plan_id:
            raise ValueError("cleanup plan id is required")
        res = self.request(
            "POST",
            f"/cleanup/{urllib.parse.quote(project, safe='')}/plans/"
            f"{urllib.parse.quote(plan_id, safe='')}/execute",
            data={},
        )
        return res if isinstance(res, dict) else {}

    def get_runtime_issues(self) -> Dict[str, Any]:
        """Bounded, redacted runtime issues and the resolve right (#88 P2-3)."""
        res = self.request("GET", "/issues.json")
        return res if isinstance(res, dict) else {}

    def resolve_runtime_issue(self, issue_id: str, reason: str) -> Dict[str, Any]:
        """Mark one runtime issue resolved (ADR 0033); the record is kept and reopens on recurrence."""
        reason = (reason or "").strip()
        if not issue_id or not reason:
            raise ValueError("issue id and a resolution reason are required")
        if len(reason) > ISSUE_RESOLVE_REASON_MAX_CHARS:
            raise ValueError("resolution reason is too long")
        res = self.request(
            "POST", f"/issues/{urllib.parse.quote(issue_id, safe='')}/resolve", data={"reason": reason}
        )
        return res if isinstance(res, dict) else {}

    # step -> (path template, form data); {p} project, {s} subject id.
    _REMOTE_STEPS = {
        "propose_delivery": ("/remote/{p}/deliveries", None),
        "preflight_delivery": ("/remote/{p}/deliveries/{s}/preflight", {}),
        "deliver": ("/remote/{p}/deliveries/{s}/push", {"confirm": "push_exact_commit"}),
        "propose_pr": ("/remote/{p}/deliveries/{s}/pull-requests", {}),
        "preflight_pr": ("/remote/{p}/pull-requests/{s}/preflight", {}),
        "create_pr": ("/remote/{p}/pull-requests/{s}/create", {"confirm": "create_pull_request"}),
    }

    def run_remote_step(self, project: str, step: str, subject_id: str) -> Dict[str, Any]:
        """Run one remote delivery step and return only the record's status fields.

        ``deliver`` (push of the exact commit) and ``create_pr`` reach the
        remote; their confirmation values are sent only for those two steps.
        ``propose_delivery`` takes the publish id, the PR steps the PR record
        id and the others the delivery id.
        """
        if step not in self._REMOTE_STEPS or not subject_id:
            raise ValueError("Bilinmeyen remote teslim adımı.")
        template, data = self._REMOTE_STEPS[step]
        path = template.format(
            p=urllib.parse.quote(project, safe=""), s=urllib.parse.quote(subject_id, safe="")
        )
        if data is None:
            data = {"subject_type": "task_publish", "source_publish_id": subject_id}
        res = self.request("POST", path, data=dict(data))
        record = res if isinstance(res, dict) else {}
        return {
            "status": str(record.get("status") or "unknown"),
            "failure_reason": record.get("failure_reason"),
            "remote_pr_url": record.get("remote_pr_url"),
        }

    # RemoteDeliveryService._cancel_reason refuses a blank or longer reason.
    REMOTE_CANCEL_REASON_MAX_CHARS = 2000
    _REMOTE_CANCEL_PATHS = {
        "delivery": "/remote/{p}/deliveries/{s}/cancel",
        "pr": "/remote/{p}/pull-requests/{s}/cancel",
    }

    def cancel_remote_record(
        self, project: str, kind: str, subject_id: str, reason: str
    ) -> Dict[str, Any]:
        """Cancel a local remote delivery or PR proposal (``proposed`` / ``ready``).

        Nothing reaches the remote; the daemon records the cancellation and
        refuses one that is no longer locally cancellable.
        """
        if kind not in self._REMOTE_CANCEL_PATHS or not subject_id:
            raise ValueError("Bilinmeyen remote iptal kaydı.")
        text = (reason or "").strip()
        if not text or len(text) > self.REMOTE_CANCEL_REASON_MAX_CHARS:
            raise ValueError(
                f"İptal gerekçesi 1-{self.REMOTE_CANCEL_REASON_MAX_CHARS} karakter olmalı."
            )
        path = self._REMOTE_CANCEL_PATHS[kind].format(
            p=urllib.parse.quote(project, safe=""), s=urllib.parse.quote(subject_id, safe="")
        )
        res = self.request("POST", path, data={"reason": text})
        record = res if isinstance(res, dict) else {}
        return {"status": str(record.get("status") or "unknown")}

    def preview_target_sync(self, project: str) -> Dict[str, Any]:
        """Fetch and compare the project's checked-out target branch (#88 P2-1).

        The daemon changes only the remote-tracking ref; nothing is merged.
        """
        res = self.request(
            "POST", f"/projects/{urllib.parse.quote(project, safe='')}/sync-target/preview", data={}
        )
        return res if isinstance(res, dict) else {}

    def sync_target(
        self, project: str, expected_local_head: str, expected_remote_head: str
    ) -> Dict[str, Any]:
        """Fast-forward the target branch to the remote head the operator saw (#88 P2-1)."""
        if not expected_local_head or not expected_remote_head:
            raise ValueError("Hedef dal güncellemesi için önce önizleme gerekir.")
        res = self.request(
            "POST",
            f"/projects/{urllib.parse.quote(project, safe='')}/sync-target",
            data={
                "confirm": "fast_forward_target",
                "expected_local_head": expected_local_head,
                "expected_remote_head": expected_remote_head,
            },
        )
        return res if isinstance(res, dict) else {}

    def refresh_pull_request(self, project: str, pr_record_id: str) -> Dict[str, Any]:
        """Read the remote PR state and CI checks again from the provider (#88 P2-1).

        Only a few status fields of the updated record are returned; the
        daemon refuses a PR that has not been created on the remote (409).
        """
        res = self.request(
            "POST",
            f"/remote/{urllib.parse.quote(project, safe='')}/pull-requests/"
            f"{urllib.parse.quote(pr_record_id, safe='')}/refresh",
            data={},
        )
        record = res if isinstance(res, dict) else {}
        checks = record.get("checks")
        return {
            "pr_record_id": str(record.get("pr_record_id") or pr_record_id),
            "remote_state": str(record.get("remote_state") or "unknown"),
            "checks_state": str(record.get("checks_state") or "unknown"),
            "checks_count": len(checks) if isinstance(checks, list) else 0,
        }

    def accept_task(self, project: str, task_id: str, reason: Optional[str] = None) -> Dict[str, Any]:
        """Canonical review action: accept task with an optional human reason.

        Only a non-blank reason is sent. The daemon strips it, stores a blank
        one as ``None`` and rejects one over 2000 characters with HTTP 400.
        """
        data: Dict[str, Any] = {}
        if reason is not None and reason.strip():
            data["reason"] = reason.strip()
        return self.request("POST", f"/tasks/{project}/{task_id}/accept", data=data)

    def rework_task(self, project: str, task_id: str, reason: str) -> Dict[str, Any]:
        """Canonical review action: request rework with mandatory reason."""
        if not reason or not reason.strip():
            raise ValueError("Rework gerekçesi zorunludur.")
        return self.request("POST", f"/tasks/{project}/{task_id}/rework", data={"reason": reason.strip()})

    def reject_task(self, project: str, task_id: str, reason: str) -> Dict[str, Any]:
        """Canonical review action: reject task with mandatory reason."""
        if not reason or not reason.strip():
            raise ValueError("Red gerekçesi zorunludur.")
        return self.request("POST", f"/tasks/{project}/{task_id}/reject", data={"reason": reason.strip()})

    def get_advisory_reviews(self, project: str, task_id: str) -> Dict[str, Any]:
        """Bounded, redacted advisory review evidence and the daemon's run gate."""
        return self.request("GET", f"/tasks/{project}/{task_id}/advisory-reviews.json")

    def run_advisory_review(
        self,
        project: str,
        task_id: str,
        reviewer_name: Optional[str] = None,
        excluded_reviewers: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Generate immutable advisory evidence for the review snapshot.

        The result is advisory only; the human accept/rework/reject decision
        stays separate. The daemon checks permission, policy and snapshot.
        """
        data: Dict[str, Any] = {
            "excluded_reviewers": ",".join(
                name.strip() for name in (excluded_reviewers or []) if name.strip()
            ),
        }
        if reviewer_name and reviewer_name.strip():
            data["reviewer_name"] = reviewer_name.strip()
        return self.request(
            "POST", f"/tasks/{project}/{task_id}/advisory-reviews",
            data=data, timeout=ADVISORY_REVIEW_TIMEOUT_SECONDS,
        )

    def preview_routing(
        self,
        project: str,
        agent: str = "auto",
        required_capabilities: str = "",
        preferred_capabilities: str = "",
        excluded_agents: str = "",
    ) -> Dict[str, Any]:
        """Read-only: the agent routing would pick now for these inputs.

        Nothing is persisted; the daemon routes again when the task is sent.
        """
        return self.request(
            "GET",
            f"/routing/{urllib.parse.quote(project, safe='')}/preview",
            params={
                "agent": agent or "auto",
                "required_capabilities": required_capabilities,
                "preferred_capabilities": preferred_capabilities,
                "excluded_agents": excluded_agents,
            },
        )

    def preview_reviewer_routing(
        self, project: str, task_id: str, requested_reviewer: Optional[str] = None
    ) -> Dict[str, Any]:
        """Read-only: the advisory reviewer routing would pick for the snapshot.

        Uses the project's reviewer policy only; nothing is persisted.
        """
        return self.request(
            "GET",
            f"/reviewer-routing/{urllib.parse.quote(project, safe='')}/"
            f"{urllib.parse.quote(task_id, safe='')}/preview",
            params={"requested_reviewer": (requested_reviewer or "").strip() or "auto"},
        )

    def snapshot_workspace(self, project: str, workspace_id: str) -> Dict[str, Any]:
        """Review: freeze a validated workspace as an immutable snapshot commit."""
        return self.request("POST", f"/workspaces/{project}/{workspace_id}/snapshot", data={})

    def revalidate_workspace(self, project: str, workspace_id: str) -> Dict[str, Any]:
        """Review: rerun the validation pipeline on a pending review's workspace."""
        return self.request("POST", f"/workspaces/{project}/{workspace_id}/revalidate", data={})

    def cancel_task(self, project: str, task_id: str) -> Dict[str, Any]:
        """Task lifecycle: request cancellation of a running task."""
        return self.request("POST", f"/tasks/{project}/{task_id}/cancel", data={})

    def retry_task(self, project: str, task_id: str) -> Dict[str, Any]:
        """Task lifecycle: requeue a failed or blocked task."""
        return self.request("POST", f"/tasks/{project}/{task_id}/retry", data={})

    def resume_task(self, project: str, task_id: str) -> Dict[str, Any]:
        """Task lifecycle: requeue a blocked or cancelled task."""
        return self.request("POST", f"/tasks/{project}/{task_id}/resume", data={})

    def approve_plan(
        self,
        project: str,
        goal_id: str,
        plan_id: str,
        reason: str = "Approved via Virtuoso Desktop",
        *,
        high_impact_acknowledged: bool = False,
    ) -> Dict[str, Any]:
        """Plan decision: approve plan.

        ``high_impact_acknowledged`` is sent only after the operator explicitly
        accepted that the replan changes already-accepted nodes; the daemon
        refuses such a replan without it (409).
        """
        data = {"reason": reason}
        if high_impact_acknowledged:
            data["high_impact_acknowledged"] = "true"
        return self.request(
            "POST",
            f"/goals/{project}/{goal_id}/plans/{plan_id}/approved",
            data=data,
        )

    def reject_plan(self, project: str, goal_id: str, plan_id: str, reason: str) -> Dict[str, Any]:
        """Plan decision: reject a generated plan with a mandatory reason."""
        if not reason or not reason.strip():
            raise ValueError("Plan red gerekçesi zorunludur.")
        return self.request(
            "POST",
            f"/goals/{project}/{goal_id}/plans/{plan_id}/rejected",
            data={"reason": reason.strip()},
        )

    def get_task_delegations(self, project: str, task_id: str) -> Dict[str, Any]:
        """Bounded, redacted delegation summary of a parent task (#88 P1-2)."""
        return self.request("GET", f"/tasks/{project}/{task_id}/delegations.json")

    def decide_delegation(
        self,
        project: str,
        task_id: str,
        delegation_id: str,
        decision: str,
        reason: str = "",
        *,
        allow_parent_agent: bool = False,
        modified: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Approve, modify-and-approve or reject a delegation proposal (#88).

        ``allow_parent_agent`` is sent only when the operator ticked it; the
        project policy may still exclude the parent agent. ``modified`` holds
        the proposal fields the operator changed; it is sent as the Web form's
        ``modified_output`` JSON and the daemon validates every field.
        """
        if decision not in {"approved", "rejected", "modified"}:
            raise ValueError("Delegasyon kararı approved, modified veya rejected olmalı.")
        if decision == "rejected" and not reason.strip():
            raise ValueError("Delegasyon reddi için gerekçe zorunludur.")
        if decision == "modified" and not modified:
            raise ValueError("Değiştirerek onay için en az bir alan değişmeli.")
        data = {"reason": reason.strip()}
        if decision == "modified":
            data["modified_output"] = json.dumps(modified, ensure_ascii=False, sort_keys=True)
        if decision != "rejected" and allow_parent_agent:
            data["allow_parent_agent"] = "true"
        return self.request(
            "POST",
            f"/tasks/{project}/{task_id}/delegations/{delegation_id}/{decision}",
            data=data,
        )

    def list_goals(self, project: str) -> Dict[str, Any]:
        """Bounded goal list of one project (#88 P1-3)."""
        return self.request("GET", f"/projects/{project}/goals.json")

    def get_goal_summary(self, project: str, goal_id: str) -> Dict[str, Any]:
        """Bounded, redacted plan lifecycle summary of one goal (#88 P1-3)."""
        return self.request("GET", f"/goals/{project}/{goal_id}/summary.json")

    def create_goal(self, project: str, title: str, description: str) -> Dict[str, Any]:
        """Create a goal; no plan or task is made until a plan is generated (#88 P1-3)."""
        title, description = title.strip(), description.strip()
        if not title or len(title) > GOAL_TITLE_MAX_CHARS:
            raise ValueError(f"Hedef başlığı zorunlu ve en fazla {GOAL_TITLE_MAX_CHARS} karakter olmalı.")
        if not description or len(description) > GOAL_DESCRIPTION_MAX_CHARS:
            raise ValueError(f"Hedef açıklaması zorunlu ve en fazla {GOAL_DESCRIPTION_MAX_CHARS} karakter olmalı.")
        return self.request(
            "POST", "/goals", data={"project": project, "title": title, "description": description}
        )

    def generate_plan(self, project: str, goal_id: str, planner_name: str) -> Dict[str, Any]:
        """Run a planner for the goal; the daemon waits for it, so allow it time."""
        return self.request(
            "POST",
            f"/goals/{project}/{goal_id}/plans",
            data={"planner_name": planner_name},
            timeout=PLAN_GENERATION_TIMEOUT_SECONDS,
        )

    def generate_replan(
        self, project: str, goal_id: str, request_id: str, planner_name: str
    ) -> Dict[str, Any]:
        """Run a planner for a replan request; the daemon also compares it with its source."""
        return self.request(
            "POST",
            f"/goals/{project}/{goal_id}/replans/{request_id}/plans",
            data={"planner_name": planner_name},
            timeout=PLAN_GENERATION_TIMEOUT_SECONDS,
        )

    def activate_plan(self, project: str, goal_id: str, version_id: str) -> Dict[str, Any]:
        """Materialize an approved plan version's nodes as tasks (operator only)."""
        return self.request("POST", f"/goals/{project}/{goal_id}/versions/{version_id}/activate")

    def cancel_plan(self, project: str, goal_id: str, version_id: str) -> Dict[str, Any]:
        """Cancel a plan version; the daemon refuses while nodes are running (operator only)."""
        return self.request("POST", f"/goals/{project}/{goal_id}/versions/{version_id}/cancel")

    def create_plan_integration(
        self, project: str, goal_id: str, version_id: str, target_branch: str = ""
    ) -> Dict[str, Any]:
        """Compose a completed plan version's accepted snapshots in one workspace."""
        data = {"target_branch": target_branch.strip()} if target_branch.strip() else {}
        return self.request(
            "POST", f"/goals/{project}/{goal_id}/versions/{version_id}/integrations",
            data=data, timeout=PLAN_PUBLISH_TIMEOUT_SECONDS,
        )

    def validate_plan_integration(self, project: str, goal_id: str, integration_id: str) -> Dict[str, Any]:
        return self.request(
            "POST", f"/goals/{project}/{goal_id}/integrations/{integration_id}/validate",
            timeout=PLAN_PUBLISH_TIMEOUT_SECONDS,
        )

    def create_plan_publish(self, project: str, goal_id: str, integration_id: str) -> Dict[str, Any]:
        return self.request(
            "POST", f"/goals/{project}/{goal_id}/integrations/{integration_id}/publishes",
            timeout=PLAN_PUBLISH_TIMEOUT_SECONDS,
        )

    def preflight_plan_publish(self, project: str, goal_id: str, publish_id: str) -> Dict[str, Any]:
        return self.request(
            "POST", f"/goals/{project}/{goal_id}/plan-publishes/{publish_id}/preflight",
            timeout=PLAN_PUBLISH_TIMEOUT_SECONDS,
        )

    def publish_plan(self, project: str, goal_id: str, publish_id: str) -> Dict[str, Any]:
        """Merge a preflighted plan publish into its target branch (cannot be undone)."""
        return self.request(
            "POST", f"/goals/{project}/{goal_id}/plan-publishes/{publish_id}/publish",
            timeout=PLAN_PUBLISH_TIMEOUT_SECONDS,
        )

    def get_task_artifacts(self, project: str, task_id: str) -> Dict[str, Any]:
        """Bounded, redacted artifact contents of a task (#88 P1-2)."""
        return self.request("GET", f"/tasks/{project}/{task_id}/artifacts.json")

    def decide_artifact(
        self, project: str, task_id: str, artifact_id: str, decision: str, reason: str = ""
    ) -> Dict[str, Any]:
        """Accept or reject one artifact of a (specialist) task."""
        if decision not in {"accepted", "rejected"}:
            raise ValueError("Artifact kararı accepted veya rejected olmalı.")
        if decision == "rejected" and not reason.strip():
            raise ValueError("Artifact reddi için gerekçe zorunludur.")
        return self.request(
            "POST",
            f"/tasks/{project}/{task_id}/artifacts/{artifact_id}/{decision}",
            data={"reason": reason.strip()},
        )

    def continue_parent(
        self,
        project: str,
        task_id: str,
        delegation_id: str,
        artifact_ids: List[str],
        instruction: Optional[str] = None,
        *,
        carry_source_snapshot: bool = False,
    ) -> Dict[str, Any]:
        """Continue the parent task with accepted specialist artifacts (#88 P1-2).

        An empty instruction is left out, so the daemon keeps the legacy
        continuation; the snapshot flag is sent only when ticked.
        """
        ids = [str(item) for item in dict.fromkeys(artifact_ids) if str(item)]
        if not ids:
            raise ValueError("Devam için en az bir kabul edilmiş artifact seçilmeli.")
        data = {"artifact_ids": ",".join(ids)}
        text = (instruction or "").strip()
        if text:
            data["instruction"] = text
        if carry_source_snapshot:
            data["carry_source_snapshot"] = "1"
        return self.request(
            "POST",
            f"/tasks/{project}/{task_id}/delegations/{delegation_id}/continuations",
            data=data,
        )

    def request_replan(
        self,
        project: str,
        goal_id: str,
        version_id: str,
        reason: str,
    ) -> Dict[str, Any]:
        """Plan decision: request replanning with reason."""
        if not reason or not reason.strip():
            raise ValueError("Revizyon gerekçesi zorunludur.")
        return self.request(
            "POST",
            f"/goals/{project}/{goal_id}/versions/{version_id}/replans",
            data={"reason": reason.strip()},
        )

    def create_publish_proposal(
        self,
        project: str,
        task_id: str,
        target_branch: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a publish proposal for a task."""
        data = {}
        if target_branch:
            data["target_branch"] = target_branch
        return self.request("POST", f"/tasks/{project}/{task_id}/publishes", data=data)

    def preflight_publish(
        self,
        project: str,
        task_id: str,
        publish_id: str,
    ) -> Dict[str, Any]:
        """Run preflight check on a publish proposal."""
        return self.request("POST", f"/publishes/{project}/{task_id}/{publish_id}/preflight", data={})

    def execute_publish(
        self,
        project: str,
        task_id: str,
        publish_id: str,
    ) -> Dict[str, Any]:
        """Execute publish with explicit approval."""
        return self.request("POST", f"/publishes/{project}/{task_id}/{publish_id}/publish", data={})

    def cancel_publish(self, project: str, task_id: str, publish_id: str) -> Dict[str, Any]:
        """Cancel a publish proposal; the daemon refuses an authorized or published one."""
        return self.request("POST", f"/publishes/{project}/{task_id}/{publish_id}/cancel", data={})

    def get_supervisor(self) -> Dict[str, Any]:
        """Fetch supervisor health and active runtime state."""
        return self.request("GET", "/supervisor")

    def get_operations_policy(self) -> Dict[str, Any]:
        """Fetch the agent policy baseline and deployment profile (ADR 0032)."""
        return self.request("GET", "/operations/policy")

    def get_operations_release(self) -> Dict[str, Any]:
        """Fetch the installed release and how far the source checkout is ahead (#189)."""
        return self.request("GET", "/operations/release")

    def get_outbox(self, project: Optional[str] = None) -> Dict[str, Any]:
        """Fetch outbox health and event queue status."""
        params = {"project": project} if project else None
        return self.request("GET", "/outbox", params=params)

    def submit_task(
        self,
        description: str,
        project: Optional[str] = None,
        agent: str = "auto",
        required_capabilities: str = "",
        preferred_capabilities: str = "",
        excluded_agents: str = "",
        attachment_path: Optional[str] = None,
        new_project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Submit a new task to Virtuoso orchestration.

        ``attachment_path`` adds one file or image as the Web form's ``file``
        field (multipart); the daemon applies its own size limit.
        ``new_project`` names a project the daemon creates for this task
        (#179); it is sent instead of ``project``, and the daemon validates
        the name and refuses one that already exists.
        """
        data: Dict[str, Any] = {
            "description": description.strip(),
            "agent": agent.strip() or "auto",
        }
        if new_project and new_project.strip():
            data["new_project"] = new_project.strip()
        elif project and project.strip():
            data["selected_project"] = project.strip()
        if required_capabilities:
            data["required_capabilities"] = required_capabilities.strip()
        if preferred_capabilities:
            data["preferred_capabilities"] = preferred_capabilities.strip()
        if excluded_agents:
            data["excluded_agents"] = excluded_agents.strip()
        if attachment_path:
            return self.request(
                "POST", "/upload", data=data,
                files={"file": read_attachment(attachment_path)},
                timeout=UPLOAD_TIMEOUT_SECONDS,
            )
        return self.request("POST", "/upload", data=data)

