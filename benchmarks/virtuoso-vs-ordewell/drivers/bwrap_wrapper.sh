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
WORKDIR="/workspace"
EXTRA_RO_DIRS=()

usage() {
  cat >&2 <<'EOF'
Usage: bwrap_wrapper.sh --workspace <dir> [--ro-workspace] [--egress-sock <sock>] [--auth-file <file>] [--ro-dir <dir>] [--workdir <dir>] -- <command...>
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

WORKSPACE_ABS="$(cd "$WORKSPACE" && pwd -P)"

if [[ -n "$EGRESS_SOCK" && ! -S "$EGRESS_SOCK" ]]; then
  echo "BLOCKED_EGRESS_NOT_WIRED: required egress AF_UNIX socket not found: $EGRESS_SOCK" >&2
  exit 126
fi

if [[ -n "$AUTH_FILE" && ! -f "$AUTH_FILE" ]]; then
  echo "BLOCKED: required auth file not found: $AUTH_FILE" >&2
  exit 126
fi

BWRAP_ARGS=(
  --clearenv
  --setenv PATH "/usr/local/bin:/usr/bin:/bin"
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

BWRAP_ARGS+=(--chdir "$WORKDIR")

HOST_HOME_ABS=""
if [[ -n "${HOME:-}" && -d "${HOME:-}" ]]; then
  HOST_HOME_ABS="$(cd "$HOME" && pwd -P)"
fi

for ro_dir in "${EXTRA_RO_DIRS[@]}"; do
  if [[ ! -d "$ro_dir" ]]; then
    echo "BLOCKED: extra --ro-dir does not exist: $ro_dir" >&2
    exit 126
  fi
  ro_abs="$(cd "$ro_dir" && pwd -P)"
  case "$ro_abs" in
    /|/home|/tmp|/var|/run|/etc)
      echo "BLOCKED: forbidden broad --ro-dir mount: $ro_abs" >&2
      exit 126
      ;;
  esac
  if [[ -n "$HOST_HOME_ABS" && "$ro_abs" == "$HOST_HOME_ABS" ]]; then
    echo "BLOCKED: forbidden host home --ro-dir mount: $ro_abs" >&2
    exit 126
  fi
  BWRAP_ARGS+=(--ro-bind "$ro_abs" "$ro_abs")
done

if [[ -n "$AUTH_FILE" ]]; then
  AUTH_DIR="$(cd "$(dirname "$AUTH_FILE")" && pwd -P)"
  AUTH_ABS="$AUTH_DIR/$(basename "$AUTH_FILE")"
  BWRAP_ARGS+=(--dir /run/auth --ro-bind "$AUTH_ABS" /run/auth/agent-auth.json)
  BWRAP_ARGS+=(--setenv VIRTUOSO_SANDBOX_AUTH_FILE /run/auth/agent-auth.json)
fi

if [[ -n "$EGRESS_SOCK" ]]; then
  BRIDGE_SCRIPT="$SCRIPT_DIR/allowlist_proxy.py"
  BRIDGE_PYTHON="$(command -v python3 || true)"
  if [[ ! -f "$BRIDGE_SCRIPT" || -z "$BRIDGE_PYTHON" ]]; then
    echo "BLOCKED_EGRESS_NOT_WIRED: allowlist_proxy.py or python3 unavailable for egress bridge" >&2
    exit 126
  fi
  EGRESS_DIR="$(cd "$(dirname "$EGRESS_SOCK")" && pwd -P)"
  EGRESS_ABS="$EGRESS_DIR/$(basename "$EGRESS_SOCK")"
  BWRAP_ARGS+=(--bind "$EGRESS_ABS" /run/egress.sock)
  BWRAP_ARGS+=(--ro-bind "$BRIDGE_SCRIPT" /run/egress_bridge.py)
  BWRAP_ARGS+=(--setenv VIRTUOSO_EGRESS_SOCK /run/egress.sock)
  exec bwrap "${BWRAP_ARGS[@]}" -- "$BRIDGE_PYTHON" -B /run/egress_bridge.py --bridge-unix /run/egress.sock -- "$@"
fi

exec bwrap "${BWRAP_ARGS[@]}" -- "$@"
