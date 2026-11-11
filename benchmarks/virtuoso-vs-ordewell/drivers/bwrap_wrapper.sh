#!/usr/bin/env bash
set -euo pipefail

# Fail-closed Bubblewrap (bwrap) sandbox wrapper for V2 benchmark candidates.
# Masks /home, /tmp, /var, and /run; clears all host environment variables via
# --clearenv and sets only a strict minimal allowlist.
# Never falls back to unsandboxed execution.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
WORKSPACE=""
RO_WORKSPACE=0
EGRESS_SOCK=""
AUTH_FILE=""
CODEX_AUTH_FILE=""
CLAUDE_AUTH_FILE=""
WORKDIR="/workspace"
EXTRA_RO_DIRS=()

usage() {
  cat >&2 <<'EOF'
Usage: bwrap_wrapper.sh --workspace <dir> [--ro-workspace] [--egress-sock <sock>] [--auth-file <file>] [--codex-auth-file <file>] [--claude-auth-file <file>] [--ro-dir <dir>] [--workdir <dir>] -- <command...>
EOF
  exit 2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --workspace)
      [[ $# -ge 2 ]] || usage
      WORKSPACE="$2"
      shift 2
      ;;
    --ro-workspace)
      RO_WORKSPACE=1
      shift
      ;;
    --egress-sock)
      [[ $# -ge 2 ]] || usage
      EGRESS_SOCK="$2"
      shift 2
      ;;
    --auth-file)
      [[ $# -ge 2 ]] || usage
      AUTH_FILE="$2"
      shift 2
      ;;
    --codex-auth-file)
      [[ $# -ge 2 ]] || usage
      CODEX_AUTH_FILE="$2"
      shift 2
      ;;
    --claude-auth-file)
      [[ $# -ge 2 ]] || usage
      CLAUDE_AUTH_FILE="$2"
      shift 2
      ;;
    --ro-dir)
      [[ $# -ge 2 ]] || usage
      EXTRA_RO_DIRS+=("$2")
      shift 2
      ;;
    --workdir)
      [[ $# -ge 2 ]] || usage
      WORKDIR="$2"
      shift 2
      ;;
    --)
      shift
      break
      ;;
    *)
      echo "BLOCKED: unknown option: $1" >&2
      usage
      ;;
  esac
done

if [[ $# -eq 0 ]]; then
  echo "BLOCKED: missing command after --" >&2
  usage
fi

if ! command -v bwrap >/dev/null 2>&1; then
  echo "BLOCKED: bubblewrap (bwrap) is not installed; fail-closed abort" >&2
  exit 126
fi

if [[ -z "$WORKSPACE" || ! -d "$WORKSPACE" ]]; then
  echo "BLOCKED: valid --workspace directory is required" >&2
  exit 2
fi

if [[ "$WORKDIR" != "/workspace" && "$WORKDIR" != /workspace/* ]] || [[ "$WORKDIR" =~ (^|/)\.\.(/|$) ]] || [[ "$WORKDIR" == *$'\n'* || "$WORKDIR" == *$'\r'* || "$WORKDIR" == *'\'* ]]; then
  echo "BLOCKED: --workdir must be a canonical path inside /workspace without '..' segments: $WORKDIR" >&2
  exit 2
fi

WORKDIR_CANON="$(readlink -m -- "$WORKDIR" 2>/dev/null || true)"
if [[ -z "$WORKDIR_CANON" ]] || [[ "$WORKDIR_CANON" != "/workspace" && "$WORKDIR_CANON" != /workspace/* ]]; then
  echo "BLOCKED: --workdir canonical path escaped /workspace: $WORKDIR -> $WORKDIR_CANON" >&2
  exit 2
fi

WORKSPACE_ABS="$(readlink -f -- "$WORKSPACE" 2>/dev/null || true)"
if [[ -z "$WORKSPACE_ABS" || ! -d "$WORKSPACE_ABS" ]]; then
  echo "BLOCKED: valid canonical --workspace directory is required" >&2
  exit 126
fi

REL_WORKDIR="${WORKDIR_CANON#/workspace}"
if [[ -n "$REL_WORKDIR" && -e "$WORKSPACE_ABS$REL_WORKDIR" ]]; then
  WORKDIR_HOST_REAL="$(readlink -f -- "$WORKSPACE_ABS$REL_WORKDIR" 2>/dev/null || true)"
  if [[ -z "$WORKDIR_HOST_REAL" ]] || [[ "$WORKDIR_HOST_REAL" != "$WORKSPACE_ABS" && "$WORKDIR_HOST_REAL" != "$WORKSPACE_ABS/"* ]]; then
    echo "BLOCKED: --workdir resolves via symlink outside workspace: $WORKDIR -> $WORKDIR_HOST_REAL" >&2
    exit 126
  fi
fi

EGRESS_ABS=""
if [[ -n "$EGRESS_SOCK" ]]; then
  if [[ -L "$EGRESS_SOCK" ]]; then
    echo "BLOCKED_EGRESS_NOT_WIRED: egress socket path must not be a symlink: $EGRESS_SOCK" >&2
    exit 126
  fi
  EGRESS_ABS="$(readlink -f -- "$EGRESS_SOCK" 2>/dev/null || true)"
  if [[ -z "$EGRESS_ABS" || ! -S "$EGRESS_ABS" ]]; then
    echo "BLOCKED_EGRESS_NOT_WIRED: required egress AF_UNIX socket not found: $EGRESS_SOCK" >&2
    exit 126
  fi
fi

HOST_HOME_ABS=""
if [[ -n "${HOME:-}" && -d "${HOME:-}" ]]; then
  HOST_HOME_ABS="$(readlink -f -- "$HOME" 2>/dev/null || true)"
fi

is_forbidden_ro_dir() {
  local target="$1"
  case "$target" in
    /|/home|/tmp|/var|/run|/etc|/etc/*|/opt|/root|/root/*|/boot|/boot/*|/dev|/dev/*|/proc|/proc/*|/sys|/sys/*|/mnt|/media|/var/lib/virtuoso|/var/lib/virtuoso/*)
      return 0
      ;;
  esac
  if [[ "$WORKSPACE_ABS" == "$target" || "$WORKSPACE_ABS" == "$target/"* ]]; then
    return 0
  fi
  if [[ -n "$HOST_HOME_ABS" ]]; then
    case "$target" in
      "$HOST_HOME_ABS"|"$HOST_HOME_ABS/.ssh"|"$HOST_HOME_ABS/.ssh/"*|"$HOST_HOME_ABS/.codex"|"$HOST_HOME_ABS/.codex/"*|"$HOST_HOME_ABS/.claude"|"$HOST_HOME_ABS/.claude/"*|"$HOST_HOME_ABS/.gnupg"|"$HOST_HOME_ABS/.gnupg/"*|"$HOST_HOME_ABS/.aws"|"$HOST_HOME_ABS/.aws/"*|"$HOST_HOME_ABS/.kube"|"$HOST_HOME_ABS/.kube/"*|"$HOST_HOME_ABS/.docker"|"$HOST_HOME_ABS/.docker/"*)
        return 0
        ;;
    esac
  fi
  return 1
}

validate_isolated_auth_file() {
  local raw_auth="$1"
  if [[ -L "$raw_auth" ]]; then
    echo "BLOCKED: isolated auth file must not be a symlink: $raw_auth" >&2
    exit 126
  fi
  local auth_real
  auth_real="$(readlink -f -- "$raw_auth" 2>/dev/null || true)"
  if [[ -z "$auth_real" || ! -f "$auth_real" ]]; then
    echo "BLOCKED: required auth file not found: $raw_auth" >&2
    exit 126
  fi
  case "$auth_real" in
    /etc|/etc/*|/var/lib/virtuoso|/var/lib/virtuoso/*|/root|/root/*|/proc/*|/sys/*|/dev/*|/usr/*|/bin/*|/lib/*|/lib64/*|"$WORKSPACE_ABS"/*)
      echo "BLOCKED: isolated auth file in forbidden system or workspace path: $auth_real" >&2
      exit 126
      ;;
  esac
  if [[ -n "$HOST_HOME_ABS" ]]; then
    case "$auth_real" in
      "$HOST_HOME_ABS/.codex"|"$HOST_HOME_ABS/.codex/"*|"$HOST_HOME_ABS/.claude"|"$HOST_HOME_ABS/.claude/"*|"$HOST_HOME_ABS/.claude.json"|"$HOST_HOME_ABS/.ssh"|"$HOST_HOME_ABS/.ssh/"*|"$HOST_HOME_ABS/.gnupg"|"$HOST_HOME_ABS/.gnupg/"*|"$HOST_HOME_ABS/.aws"|"$HOST_HOME_ABS/.aws/"*|"$HOST_HOME_ABS/.netrc"|"$HOST_HOME_ABS/.npmrc"|"$HOST_HOME_ABS/.kube"|"$HOST_HOME_ABS/.kube/"*|"$HOST_HOME_ABS/.docker"|"$HOST_HOME_ABS/.docker/"*)
        echo "BLOCKED: isolated auth file must reside outside host credential locations: $auth_real" >&2
        exit 126
        ;;
    esac
  fi
  printf '%s' "$auth_real"
}

AUTH_ABS=""
if [[ -n "$AUTH_FILE" ]]; then
  AUTH_ABS="$(validate_isolated_auth_file "$AUTH_FILE")"
fi
CAUTH_ABS=""
if [[ -n "$CODEX_AUTH_FILE" ]]; then
  CAUTH_ABS="$(validate_isolated_auth_file "$CODEX_AUTH_FILE")"
fi
KAUTH_ABS=""
if [[ -n "$CLAUDE_AUTH_FILE" ]]; then
  KAUTH_ABS="$(validate_isolated_auth_file "$CLAUDE_AUTH_FILE")"
fi

SANDBOX_PATH="/usr/local/bin:/usr/bin:/bin"
RO_BIND_ARGS=()
SEEN_RO_DIRS=""

add_ro_dir_mount() {
  local raw_dir="$1"
  if [[ ! -d "$raw_dir" ]]; then
    echo "BLOCKED: extra --ro-dir does not exist: $raw_dir" >&2
    exit 126
  fi
  local ro_abs
  ro_abs="$(readlink -f -- "$raw_dir" 2>/dev/null || true)"
  if [[ -z "$ro_abs" || ! -d "$ro_abs" ]]; then
    echo "BLOCKED: invalid --ro-dir canonical path: $raw_dir" >&2
    exit 126
  fi
  if is_forbidden_ro_dir "$ro_abs"; then
    echo "BLOCKED: forbidden host, credential, or broad --ro-dir mount: $ro_abs" >&2
    exit 126
  fi
  case "$ro_abs" in
    /usr|/usr/*|/bin|/bin/*|/lib|/lib/*|/lib64|/lib64/*)
      return 0
      ;;
  esac
  case "$SEEN_RO_DIRS" in
    *"|${ro_abs}|"*)
      return 0
      ;;
  esac
  SEEN_RO_DIRS="${SEEN_RO_DIRS}|${ro_abs}|"
  RO_BIND_ARGS+=(--ro-bind "$ro_abs" "$ro_abs")
  if [[ -d "$ro_abs/bin" ]]; then
    SANDBOX_PATH="${ro_abs}/bin:${ro_abs}:${SANDBOX_PATH}"
  else
    SANDBOX_PATH="${ro_abs}:${SANDBOX_PATH}"
  fi
}

for ro_dir in "${EXTRA_RO_DIRS[@]}"; do
  add_ro_dir_mount "$ro_dir"
done

BRIDGE_SCRIPT=""
BRIDGE_PYTHON=""
if [[ -n "$EGRESS_SOCK" ]]; then
  BRIDGE_SCRIPT="$SCRIPT_DIR/allowlist_proxy.py"
  if [[ -x /usr/bin/python3 ]]; then
    BRIDGE_PYTHON="/usr/bin/python3"
  else
    BRIDGE_PYTHON="$(command -v python3 || true)"
  fi
  if [[ ! -f "$BRIDGE_SCRIPT" || -z "$BRIDGE_PYTHON" ]]; then
    echo "BLOCKED_EGRESS_NOT_WIRED: allowlist_proxy.py or python3 unavailable for egress bridge" >&2
    exit 126
  fi
  BRIDGE_PYTHON_REAL="$(readlink -f -- "$BRIDGE_PYTHON" 2>/dev/null || true)"
  if [[ -n "$BRIDGE_PYTHON_REAL" ]]; then
    BRIDGE_BIN_DIR="$(dirname "$BRIDGE_PYTHON_REAL")"
    if [[ "$(basename "$BRIDGE_BIN_DIR")" == "bin" && -d "$(dirname "$BRIDGE_BIN_DIR")/lib" ]]; then
      add_ro_dir_mount "$(dirname "$BRIDGE_BIN_DIR")"
    else
      add_ro_dir_mount "$BRIDGE_BIN_DIR"
    fi
  fi
fi

BWRAP_ARGS=(
  --clearenv
  --setenv PATH "$SANDBOX_PATH"
  --setenv LANG "C.UTF-8"
  --setenv LC_ALL "C.UTF-8"
  --setenv HOME "/tmp/sandbox-home"
  --setenv TMPDIR "/tmp"
  --setenv PYTHONDONTWRITEBYTECODE "1"
  --unshare-net
  --unshare-pid
  --unshare-ipc
  --die-with-parent
  --new-session
  --proc /proc
  --dev /dev
  --ro-bind /usr /usr
  --ro-bind /bin /bin
  --ro-bind /lib /lib
  --ro-bind-try /lib64 /lib64
  --ro-bind-try /etc/ssl /etc/ssl
  --ro-bind-try /etc/ca-certificates /etc/ca-certificates
  --ro-bind-try /etc/ld.so.cache /etc/ld.so.cache
  --ro-bind-try /etc/alternatives /etc/alternatives
  --ro-bind-try /etc/passwd /etc/passwd
  --ro-bind-try /etc/group /etc/group
  --ro-bind-try /etc/nsswitch.conf /etc/nsswitch.conf
  --tmpfs /tmp
  --dir /tmp/sandbox-home
  --tmpfs /home
  --tmpfs /var
  --tmpfs /run
  --dir /workspace
)

if [[ "$RO_WORKSPACE" -eq 1 ]]; then
  BWRAP_ARGS+=(--ro-bind "$WORKSPACE_ABS" /workspace)
else
  BWRAP_ARGS+=(--bind "$WORKSPACE_ABS" /workspace)
fi

BWRAP_ARGS+=(--chdir "$WORKDIR_CANON")

if [[ ${#RO_BIND_ARGS[@]} -gt 0 ]]; then
  BWRAP_ARGS+=("${RO_BIND_ARGS[@]}")
fi

if [[ -n "$AUTH_ABS" ]]; then
  BWRAP_ARGS+=(--dir /run/auth --ro-bind "$AUTH_ABS" /run/auth/agent-auth.json)
  BWRAP_ARGS+=(--setenv VIRTUOSO_SANDBOX_AUTH_FILE /run/auth/agent-auth.json)
fi

if [[ -n "$CAUTH_ABS" ]]; then
  BWRAP_ARGS+=(
    --dir /run/auth
    --ro-bind "$CAUTH_ABS" /run/auth/codex-auth.json
    --dir /tmp/sandbox-home/.codex
    --ro-bind "$CAUTH_ABS" /tmp/sandbox-home/.codex/auth.json
    --setenv CODEX_HOME /tmp/sandbox-home/.codex
    --setenv VIRTUOSO_SANDBOX_AUTH_FILE /run/auth/codex-auth.json
  )
fi

if [[ -n "$KAUTH_ABS" ]]; then
  BWRAP_ARGS+=(
    --dir /run/auth
    --ro-bind "$KAUTH_ABS" /run/auth/claude-auth.json
    --ro-bind "$KAUTH_ABS" /tmp/sandbox-home/.claude.json
    --setenv VIRTUOSO_SANDBOX_AUTH_FILE /run/auth/claude-auth.json
  )
fi

if [[ -n "$EGRESS_ABS" ]]; then
  BWRAP_ARGS+=(--bind "$EGRESS_ABS" /run/egress.sock)
  BWRAP_ARGS+=(--ro-bind "$BRIDGE_SCRIPT" /run/egress_bridge.py)
  BWRAP_ARGS+=(--setenv VIRTUOSO_EGRESS_SOCK /run/egress.sock)
  exec bwrap "${BWRAP_ARGS[@]}" -- "$BRIDGE_PYTHON" -B /run/egress_bridge.py --bridge-unix /run/egress.sock -- "$@"
fi

exec bwrap "${BWRAP_ARGS[@]}" -- "$@"
