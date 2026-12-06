"""Agent fleet telemetry and safe CLI probe, served by the daemon API (#91).

The desktop Agent Control Center used to read ``attempt_*.json`` (raw
stdout/stderr) straight from a relative ``projects`` directory and to run CLI
probes with ``subprocess.run`` on the Qt UI thread. Both now live here and are
reached only through the authorized daemon API, so every text value that can
carry agent output is redacted before it leaves the core (redact first, then
bound: #72).
"""

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

from virtuoso.core.redaction import ContextRedactor
from virtuoso.core.task_redaction import redact_task_text

AGENT_KEYS = ("claude-code", "codex", "antigravity")
PROBE_TIMEOUT_SECONDS = 4
PROBE_TEXT_MAX_CHARS = 200
QUOTA_SHORT_MAX_CHARS = 70

_DEFAULT_MODELS = {
    "claude-code": "claude-3-5-sonnet",
    "codex": "gpt-6.1-sol",
    "antigravity": "gemini-3.8-flash",
}
_NO_TOKEN_SOURCE = {
    "claude-code": "Veri yok (Sağlayıcı token sayacı döndürmedi)",
    "codex": "Veri yok (Sağlayıcı token sayacı döndürmedi)",
    "antigravity": "Veri yok (Kayıt yok)",
}


@dataclass(frozen=True)
class TaskTelemetryInput:
    """Plain records of one task, already loaded through the stores."""

    task_id: str
    project: str
    runs: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    attempts: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    routing: Sequence[Mapping[str, Any]] = field(default_factory=tuple)


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _redact(value: Any, redactor: Optional[ContextRedactor]) -> str:
    return redact_task_text(str(value), redactor=redactor) or ""


def _bounded(value: str, limit: int) -> str:
    return (value[:limit] + "...") if len(value) > limit else value


def empty_agent_stats() -> Dict[str, Dict[str, Any]]:
    return {
        agent: {
            "runs": 0,
            "success": 0,
            "failed": 0,
            "last_run": None,
            "last_error": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "has_token_data": False,
            "token_source": _NO_TOKEN_SOURCE[agent],
            "active_runs": [],
            "model": _DEFAULT_MODELS[agent],
            "past_quota_event": None,
        }
        for agent in AGENT_KEYS
    }


def aggregate_agent_telemetry(
    tasks: Iterable[TaskTelemetryInput],
    *,
    redactor: Optional[ContextRedactor] = None,
) -> Dict[str, Any]:
    """Aggregate runs, attempts and routing decisions into fleet telemetry.

    Raw ``stdout``/``stderr`` is only inspected here; what is returned holds
    redacted text only.
    """
    agent_stats = empty_agent_stats()
    quota_events: List[Dict[str, Any]] = []
    fallback_events: List[Dict[str, Any]] = []
    routing_decisions: List[Dict[str, Any]] = []

    for task in sorted(tasks, key=lambda item: (item.project, item.task_id)):
        for run in task.runs:
            agent = run.get("agent")
            if agent not in agent_stats:
                continue
            stats = agent_stats[agent]
            stats["runs"] += 1
            status = run.get("status")
            if status == "succeeded":
                stats["success"] += 1
            elif status == "failed":
                stats["failed"] += 1
            elif status in ("running", "starting"):
                stats["active_runs"].append(run.get("run_id"))
            run_time = run.get("finished_at") or run.get("started_at")
            if run_time and (not stats["last_run"] or str(run_time) > str(stats["last_run"])):
                stats["last_run"] = run_time
            error_type = run.get("error_type")
            if error_type and not stats["last_error"]:
                stats["last_error"] = _redact(error_type, redactor)

        attempts = sorted(task.attempts, key=lambda item: item.get("attempt") or 0)
        for attempt in attempts:
            agent = attempt.get("agent")
            error_type = attempt.get("error_type")
            stdout = str(attempt.get("stdout") or "")
            stderr = str(attempt.get("stderr") or "")
            combined = stdout + "\n" + stderr
            lowered = combined.lower()
            is_quota = (
                error_type == "quota"
                or ("limit" in lowered and "session" in lowered)
                or "usage limit" in lowered
            )
            if is_quota:
                limit_line = ""
                for line in combined.splitlines():
                    if "limit" in line.lower() or "quota" in line.lower():
                        limit_line = line.strip()
                        break
                message = (
                    _redact(re.sub(r"https?://\S+", "[bağlantı]", limit_line), redactor)
                    if limit_line
                    else "Kota/oturum sınırı aşıldı"
                )
                attempt_time = attempt.get("finished_at") or attempt.get("started_at") or ""
                quota_events.append({
                    "task_id": task.task_id,
                    "project": task.project,
                    "attempt": attempt.get("attempt"),
                    "agent": agent,
                    "error_type": error_type or "quota_limit",
                    "message": message,
                    "timestamp": attempt_time,
                    "action": (
                        "Fallback zincirine aktarıldı (codex)"
                        if agent == "claude-code"
                        else "Görev başarısız kaydedildi"
                    ),
                    "is_historical": True,
                })
                if agent in agent_stats:
                    short = _bounded(message, QUOTA_SHORT_MAX_CHARS)
                    date_prefix = str(attempt_time)[:10] if attempt_time else "Geçmiş"
                    agent_stats[agent]["last_error"] = f"quota / kota: {short}"
                    agent_stats[agent]["past_quota_event"] = f"Geçmiş kayıt ({date_prefix}): {short}"

            usage = attempt.get("provider_reported_usage")
            if isinstance(usage, dict) and usage and agent in agent_stats:
                stats = agent_stats[agent]
                stats["has_token_data"] = True
                for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    try:
                        value = int(usage.get(key) or 0)
                    except (TypeError, ValueError):
                        value = 0
                    stats[key] = (stats[key] or 0) + value
                stats["token_source"] = "Sağlayıcı Raporu (Attempt Metadatası)"

            if agent == "codex" and "model: " in stderr:
                match = re.search(r"model:\s*(\S+)", stderr)
                if match:
                    agent_stats["codex"]["model"] = _bounded(
                        _redact(match.group(1), redactor), PROBE_TEXT_MAX_CHARS
                    )

        for current, following in zip(attempts, attempts[1:]):
            from_agent = current.get("agent")
            to_agent = following.get("agent")
            if from_agent and to_agent and from_agent != to_agent:
                fallback_events.append({
                    "task_id": task.task_id,
                    "project": task.project,
                    "from_agent": from_agent,
                    "to_agent": to_agent,
                    "from_attempt": current.get("attempt"),
                    "to_attempt": following.get("attempt"),
                    "reason": _redact(current.get("error_type") or "failure", redactor),
                    "timestamp": current.get("finished_at") or following.get("started_at") or "",
                    "status": "Koşullu Geçiş Gerçekleşti",
                })

        for decision in task.routing:
            routing_decisions.append(dict(decision))

    routing_decisions.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    quota_events.sort(key=lambda item: item.get("timestamp") or "", reverse=True)
    fallback_events.sort(key=lambda item: item.get("timestamp") or "", reverse=True)
    return {
        "agent_stats": agent_stats,
        "quota_events": quota_events,
        "fallback_events": fallback_events,
        "routing_decisions": routing_decisions,
    }


Runner = Callable[..., Any]
Which = Callable[[str], Optional[str]]


def _missing(name: str, now: str, *, cli_status: str = "Bulunamadı (PATH üzerinde yok)") -> Dict[str, Any]:
    return {
        "available": False,
        "executable": None,
        "version": "Bulunamadı",
        "cli_status": cli_status,
        "logged_in": False,
        "auth_desc": "Giriş Yapılmamış",
        "auth_status": "Giriş Yapılmamış",
        "live_quota_status": "Bilinmiyor",
        "plan": None,
        "status_badge": "CLI EKSİK",
        "badge_color": "#ef4444",
        "last_check": now,
        "data_source": f"shutil.which('{name}')",
    }


def _version(exe: str, run: Runner, redactor: Optional[ContextRedactor]) -> str:
    try:
        result = run([exe, "--version"], capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
        text = (result.stdout or "").strip() or (result.stderr or "").strip()
        text = text.splitlines()[0] if text else "Bilinmiyor"
    except Exception as error:
        text = f"Hata: {type(error).__name__}"
    return _bounded(_redact(text, redactor), PROBE_TEXT_MAX_CHARS)


def probe_agent_cli(
    agent_key: str,
    *,
    which: Which = shutil.which,
    run: Runner = subprocess.run,
    redactor: Optional[ContextRedactor] = None,
) -> Dict[str, Any]:
    """Probe CLI presence, version and login state without calling a model.

    Runs in the daemon process; bounded by ``PROBE_TIMEOUT_SECONDS`` per call.
    Every CLI-derived string is redacted and bounded before it is returned.
    """
    key = (agent_key or "").lower().replace("_", "-")
    now = _now_str()

    if key in ("claude", "claude-code"):
        exe = which("claude")
        if not exe:
            return _missing("claude", now)
        version = _version(exe, run, redactor)
        logged_in = False
        auth_desc = "Giriş Yapılmadı"
        plan = None
        try:
            result = run([exe, "auth", "status"], capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
            raw = (result.stdout or "").strip()
            start, end = raw.find("{"), raw.rfind("}")
            if start != -1 and end != -1:
                data = json.loads(raw[start : end + 1])
                logged_in = bool(data.get("loggedIn"))
                plan = _bounded(
                    _redact(str(data.get("subscriptionType") or "").strip() or "standard", redactor),
                    PROBE_TEXT_MAX_CHARS,
                )
                method = _bounded(
                    _redact(str(data.get("authMethod") or "claude.ai").strip(), redactor),
                    PROBE_TEXT_MAX_CHARS,
                )
                auth_desc = (
                    f"Giriş Yapıldı ({method} - {plan.title()} Plan)" if logged_in else "Oturum Açılmamış"
                )
        except Exception:
            auth_desc = "Oturum durumu okunamadı"
        return {
            "available": True,
            "executable": exe,
            "version": version,
            "cli_status": f"Kurulu ({version})",
            "logged_in": logged_in,
            "auth_desc": auth_desc,
            "auth_status": auth_desc,
            "live_quota_status": "Bilinmiyor (Aktif kota sorgusu yapılmadı - Sıfır maliyet)",
            "plan": plan,
            "status_badge": "CLI HAZIR (Oturum Açık)" if logged_in else "OTURUM GEREKİYOR",
            "badge_color": "#10b981" if logged_in else "#f59e0b",
            "last_check": now,
            "data_source": f"Yerel CLI ({exe} --version, auth status)",
        }

    if key in ("codex", "openai-codex"):
        exe = which("codex")
        if not exe:
            return _missing("codex", now)
        version = _version(exe, run, redactor)
        logged_in = False
        auth_desc = "Bilinmiyor"
        try:
            result = run([exe, "login", "status"], capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
            out = ((result.stdout or "") or (result.stderr or "")).strip()
            if "Logged in" in out:
                logged_in = True
                auth_desc = _bounded(_redact(out, redactor), PROBE_TEXT_MAX_CHARS)
            else:
                auth_desc = "Giriş Yapılmadı"
        except Exception:
            auth_desc = "Oturum durumu okunamadı"
        return {
            "available": True,
            "executable": exe,
            "version": version,
            "cli_status": f"Kurulu ({version})",
            "logged_in": logged_in,
            "auth_desc": auth_desc,
            "auth_status": auth_desc,
            "live_quota_status": "Bilinmiyor (Aktif kota sorgusu yapılmadı - Sıfır maliyet)",
            "plan": "ChatGPT Pro",
            "status_badge": "CLI HAZIR (Oturum Açık)" if logged_in else "OTURUM GEREKİYOR",
            "badge_color": "#10b981" if logged_in else "#f59e0b",
            "last_check": now,
            "data_source": f"Yerel CLI ({exe} --version, login status)",
        }

    if key in ("antigravity", "agy"):
        exe = which("agy") or which("antigravity")
        if not exe:
            return _missing("agy", now, cli_status="Bulunamadı")
        version = _version(exe, run, redactor)
        return {
            "available": True,
            "executable": exe,
            "version": version,
            "cli_status": f"Kurulu ({version})",
            "logged_in": True,
            "auth_desc": "CLI Kurulu (Sistem Ortamı)",
            "auth_status": "Sistem Ortamı Yetkisi",
            "live_quota_status": "Bilinmiyor (Veri yok)",
            "plan": None,
            # Enabled or not is the registry's answer (apply_registry_state);
            # the run-home overlay turns this off when no login reaches a run.
            "status_badge": "CLI HAZIR (Oturum Açık)",
            "badge_color": "#10b981",
            "last_check": now,
            "data_source": f"Yerel CLI ({exe} --version) & config/agents.json",
        }

    return {
        "available": False,
        "executable": None,
        "version": "Bilinmiyor",
        "cli_status": "Tanımsız",
        "logged_in": False,
        "auth_desc": "Tanımsız ajan",
        "auth_status": "Tanımsız",
        "live_quota_status": "Bilinmiyor",
        "plan": None,
        "status_badge": "TANIMSIZ",
        "badge_color": "#64748b",
        "last_check": now,
        "data_source": "Yok",
    }


# Probe key -> (run home profile, credential kind) of the CLIs whose run
# needs a login carried into its run home (virtuoso/agent_home.py).
RUN_HOME_LOGIN_PROFILES = {
    "claude": ("claude", "claude"),
    "claude-code": ("claude", "claude"),
    "codex": ("codex", "codex"),
    "openai-codex": ("codex", "codex"),
    # agy keeps the host login in the keyring too; runs need AGY_HOME (#207).
    "antigravity": ("agy", "agy"),
    "agy": ("agy", "agy"),
}


def apply_run_home_login(result: Dict[str, Any], agent_key: str, policy: Any) -> Dict[str, Any]:
    """With run homes on, a host login the run home cannot carry is no login.

    The host CLI may read a login from a keyring (Secret Service) that never
    reaches a run home or the agent box (#172). So when ``policy`` gives
    agents run homes, the probe reports logged in only when a run would get
    a login: a credential file at the persistent home or a configured login
    variable. Only names and file types are inspected, never values.
    """
    from virtuoso.agent_home import home_profile, login_source
    from virtuoso.agents.environment import AgentEnvironmentError

    key = (agent_key or "").lower().replace("_", "-")
    entry = RUN_HOME_LOGIN_PROFILES.get(key)
    if (
        entry is None
        or policy is None
        or not getattr(policy, "run_homes_root", None)
        or not result.get("available")
    ):
        return result
    profile_name, kind = entry
    profile = home_profile(profile_name)
    if profile is None or not profile.login_required:
        return result
    try:
        environment = policy.build_for_agent(kind, include_credentials=True)
    except AgentEnvironmentError:
        environment = None
    found = environment is not None and login_source(profile, environment) is not None
    updated = dict(result)
    updated["run_home_login"] = found
    if not found:
        description = (
            "Ajan için oturum yok: run home'a taşınacak kimlik dosyası veya "
            "yapılandırılmış kimlik değişkeni bulunamadı (keyring'deki oturum ajana taşınmaz)"
        )
        updated.update(
            logged_in=False,
            auth_desc=description,
            auth_status=description,
            status_badge="OTURUM GEREKİYOR (Ajan)",
            badge_color="#f59e0b",
        )
    return updated


DISABLED_BADGE = "DEVRE DIŞI (Config)"
_REGISTRY_KEYS = {
    "claude": "claude-code",
    "openai-codex": "codex",
    "agy": "antigravity",
}


def apply_registry_state(result: Dict[str, Any], agent_key: str, registry: Any) -> Dict[str, Any]:
    """An agent the active agent policy disables shows as disabled.

    The CLI probe only sees the executable and its login; whether Virtuoso
    routes to the agent is the registry's decision (config/agents.json under
    the policy upper bound). Unknown agents and a missing registry leave the
    probe as it is."""
    if registry is None:
        return result
    key = (agent_key or "").lower().replace("_", "-")
    key = _REGISTRY_KEYS.get(key, key)
    try:
        known = set(registry.keys(enabled_only=False))
        enabled = set(registry.keys(enabled_only=True))
    except Exception:
        return result
    if key not in known or key in enabled:
        return result
    return {**result, "status_badge": DISABLED_BADGE, "badge_color": "#64748b"}
