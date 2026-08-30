#!/usr/bin/env bash
set -euo pipefail

umask 0027

prefix=/opt/virtuoso
current_pointer=
config_dir=/etc/virtuoso
projects_root=/var/lib/virtuoso/projects
agent_runtime_root=/opt/virtuoso-agent-runtime
service_user=virtuoso
service_group=virtuoso
python_executable=python3
source_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
install_systemd=0
enable_service=0
start_service=0
check_prerequisites_only=0
stage_root=
venv_probe_root=

usage() {
  echo "Usage: install_pilot.sh [--prefix PATH] [--current-pointer PATH] [--config-dir PATH] [--projects-root PATH] [--agent-runtime-root PATH] [--service-user USER] [--service-group GROUP] [--python PATH] [--source PATH] [--check-prerequisites-only] [--install-systemd] [--enable] [--start]"
}

fail() {
  echo "Pilot installation refused: $*" >&2
  exit 2
}

cleanup() {
  if [[ -n $venv_probe_root && -d $venv_probe_root ]]; then
    rm -rf -- "$venv_probe_root"
  fi
  if [[ -n $stage_root && -d $stage_root ]]; then
    case "$stage_root" in
      */.virtuoso-install.*) rm -rf -- "$stage_root" ;;
      *) echo "Refusing to remove unexpected staging path: $stage_root" >&2 ;;
    esac
  fi
}
trap cleanup EXIT

while (($#)); do
  case "$1" in
    --prefix) prefix=$2; shift 2 ;;
    --current-pointer) current_pointer=$2; shift 2 ;;
    --config-dir) config_dir=$2; shift 2 ;;
    --projects-root) projects_root=$2; shift 2 ;;
    --agent-runtime-root) agent_runtime_root=$2; shift 2 ;;
    --service-user) service_user=$2; shift 2 ;;
    --service-group) service_group=$2; shift 2 ;;
    --python) python_executable=$2; shift 2 ;;
    --source) source_root=$2; shift 2 ;;
    --check-prerequisites-only) check_prerequisites_only=1; shift ;;
    --install-systemd) install_systemd=1; shift ;;
    --enable) enable_service=1; shift ;;
    --start) start_service=1; shift ;;
    --help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done

if [[ -z $current_pointer ]]; then current_pointer="${prefix}-current"; fi

if [[ $enable_service == 1 || $start_service == 1 ]] && [[ $install_systemd != 1 ]]; then
  fail "--enable/--start require --install-systemd"
fi
for path in "$prefix" "$current_pointer" "$config_dir" "$projects_root" "$agent_runtime_root"; do
  [[ $path = /* && $path != / ]] || fail "installation roots must be non-root absolute paths: $path"
done
for path in "$config_dir" "$projects_root" "$agent_runtime_root"; do
  [[ ! -L $path ]] || fail "installation root symlink is not allowed: $path"
done
if [[ $install_systemd == 1 ]] && {
  [[ $prefix != /opt/virtuoso ]] || [[ $current_pointer != /opt/virtuoso-current ]] || [[ $config_dir != /etc/virtuoso ]];
}; then
  fail "the packaged systemd unit supports only --prefix /opt/virtuoso and --config-dir /etc/virtuoso"
fi
if [[ -e $current_pointer || -L $current_pointer ]]; then
  fail "current release pointer already exists at $current_pointer; use the explicit release lifecycle"
fi
if [[ -e $prefix || -L $prefix ]]; then
  if [[ -f $prefix/INSTALLATION.json ]]; then
    fail "an installed Virtuoso already exists at $prefix; reinstall and upgrade are explicit future workflows"
  fi
  fail "an incomplete or unmanaged prefix exists at $prefix; inspect it and move it aside or remove it explicitly before retrying"
fi
if [[ -e $projects_root/.virtuoso/pilot/deployment.json ]]; then
  fail "deployment identity exists without an installed prefix; inspect this incomplete installation before retrying"
fi
for command in git tar install mktemp mkdir mv rm chown chmod find getent ln; do
  command -v "$command" >/dev/null 2>&1 || fail "required executable is missing: $command"
done
if [[ $install_systemd == 1 ]]; then
  command -v systemctl >/dev/null 2>&1 || fail "required executable is missing: systemctl"
fi
command -v "$python_executable" >/dev/null 2>&1 || fail "Python executable is missing: $python_executable"
"$python_executable" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' \
  || fail "Python 3.10 or newer is required"

# Ubuntu can ship Python without ensurepip-backed venv support. Probe the exact
# operation before creating the prefix, configuration, or runtime directories.
venv_probe_root=$(mktemp -d "${TMPDIR:-/tmp}/virtuoso-venv-probe.XXXXXX")
if ! "$python_executable" -m venv "$venv_probe_root/venv" >/dev/null 2>&1; then
  version=$("$python_executable" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || echo 3)
  echo "Python venv creation failed before any installation state was committed." >&2
  echo "On Ubuntu, install the matching package (for example: sudo apt-get install python${version}-venv) and retry." >&2
  exit 3
fi
"$venv_probe_root/venv/bin/python" -m pip --version >/dev/null 2>&1 \
  || fail "the probed virtual environment has no usable pip"
rm -rf -- "$venv_probe_root"
venv_probe_root=

if [[ $check_prerequisites_only == 1 ]]; then
  echo "Pilot installation prerequisites: PASS"
  exit 0
fi

[[ ${EUID:-$(id -u)} -eq 0 ]] || fail "run the installer as root; the service itself remains non-root"
service_user_record=$(getent passwd "$service_user") || fail "service user does not exist: $service_user"
service_group_record=$(getent group "$service_group") || fail "service group does not exist: $service_group"
IFS=: read -r _ _ service_uid _ <<< "$service_user_record"
IFS=: read -r _ _ service_gid _ <<< "$service_group_record"
[[ $service_uid != 0 ]] || fail "service user must be non-root"
[[ $service_gid != 0 ]] || fail "service group must be dedicated and non-root"
[[ -d $source_root/.git ]] || fail "source is not a Git working tree: $source_root"
revision=$(git -C "$source_root" rev-parse HEAD)
prefix_parent=$(dirname "$prefix")
[[ -d $prefix_parent ]] || fail "install prefix parent does not exist: $prefix_parent"

stage_root=$(mktemp -d "$prefix_parent/.virtuoso-install.XXXXXX")
payload=$stage_root/payload
mkdir -p "$payload/app"
archive=$stage_root/source.tar
git -C "$source_root" archive --format=tar --output="$archive" "$revision"
tar -xf "$archive" -C "$payload/app"
"$python_executable" -m venv "$payload/venv"
"$payload/venv/bin/python" -m pip install \
  --disable-pip-version-check \
  --requirement "$payload/app/requirements.txt"

mkdir -p "$stage_root/rendered" "$stage_root/identity"
if [[ $install_systemd == 1 ]]; then
  "$payload/venv/bin/python" "$payload/app/scripts/render_pilot_release_trust.py" \
    --source "$source_root" \
    --revision "$revision" \
    --output "$stage_root/rendered/release-trust.json" \
    --archive-output "$stage_root/rendered/release-$revision.tar"
fi
"$payload/venv/bin/python" "$payload/app/scripts/render_pilot_install_config.py" \
  --prefix "$prefix" \
  --current-pointer "$current_pointer" \
  --config-dir "$config_dir" \
  --projects-root "$projects_root" \
  --agent-runtime-root "$agent_runtime_root" \
  --env-template "$payload/app/config/pilot.env.example" \
  --agent-template "$payload/app/config/agents.pilot.example.json" \
  --validation-template "$payload/app/config/validation.pilot.example.json" \
  --env-output "$stage_root/rendered/virtuoso.env" \
  --agent-output "$stage_root/rendered/agents.json" \
  --validation-output "$stage_root/rendered/validation.json"
"$payload/venv/bin/python" "$payload/app/scripts/write_deployment_identity.py" \
  --projects-root "$stage_root/identity" \
  --revision "$revision" \
  --build-file "$payload/app/BUILD.json"
install -m 0644 "$payload/app/BUILD.json" "$payload/INSTALLATION.json"

# venv Python resolves its moved prefix correctly. Rewrite only generated bin
# text launchers so their shebang/activation paths point at the committed prefix.
"$python_executable" "$payload/app/scripts/relocate_pilot_venv.py" \
  --venv "$payload/venv" --from-prefix "$payload/venv" --to-prefix "$prefix/venv"
"$python_executable" "$payload/app/scripts/normalize_pilot_venv_permissions.py" \
  --venv "$payload/venv" --owner root --group "$service_group"

# Privileged, runtime-readable configuration. Existing files are never
# overwritten, but their deliberate root:service-group read contract is restored.
install -d -o root -g "$service_group" -m 0750 "$config_dir"
for name in analyzers.json planners.json retention.json reviewers.json; do
  target=$config_dir/$name
  [[ ! -L $target ]] || fail "configuration symlink is not allowed: $target"
  if [[ ! -e $target ]]; then
    install -o root -g "$service_group" -m 0640 "$payload/app/config/$name" "$target"
  else
    chown root:"$service_group" "$target"
    chmod 0640 "$target"
  fi
done
for rendered_name in agents.json validation.json virtuoso.env; do
  target=$config_dir/$rendered_name
  [[ ! -L $target ]] || fail "configuration symlink is not allowed: $target"
  if [[ ! -e $target ]]; then
    install -o root -g "$service_group" -m 0640 "$stage_root/rendered/$rendered_name" "$target"
  else
    chown root:"$service_group" "$target"
    chmod 0640 "$target"
  fi
done
active_authorization=$config_dir/authorization.pilot.json
[[ ! -L $active_authorization ]] || fail "configuration symlink is not allowed: $active_authorization"
if [[ ! -e $active_authorization ]]; then
  install -o root -g "$service_group" -m 0640 \
    "$payload/app/config/authorization.pilot.example.json" "$active_authorization"
else
  chown root:"$service_group" "$active_authorization"
  chmod 0640 "$active_authorization"
fi
# Mutable state belongs only to the service account. Do not recursively chown
# project repositories or unrelated host trees.
install -d -o "$service_user" -g "$service_group" -m 0750 "$projects_root"
install -d -o "$service_user" -g "$service_group" -m 0700 \
  "$(dirname "$projects_root")/service-home"
install -d -o "$service_user" -g "$service_group" -m 0700 \
  "$projects_root/.virtuoso" \
  "$projects_root/.virtuoso/worktrees" \
  "$projects_root/.virtuoso/integration"
# Pilot release metadata is intentionally service-group-readable: privileged
# release lifecycle writes publish its directories as 0750 and records as 0640.
install -d -o "$service_user" -g "$service_group" -m 0750 \
  "$projects_root/.virtuoso/pilot"
install -o "$service_user" -g "$service_group" -m 0600 \
  "$stage_root/identity/.virtuoso/pilot/deployment.json" \
  "$projects_root/.virtuoso/pilot/deployment.json"

# Agent binaries are externally provisioned, root-managed and read-only to the
# service. The installer never searches developer homes or copies credentials.
install -d -o root -g root -m 0755 "$agent_runtime_root" "$agent_runtime_root/bin"

chown root:root "$payload" "$payload/INSTALLATION.json"
chmod 0755 "$payload"
chmod 0644 "$payload/INSTALLATION.json"
find "$payload/app" -type d -exec chown root:root {} + -exec chmod 0755 {} +
find "$payload/app" -type f -exec chown root:root {} + -exec chmod go-w {} +
mv "$payload" "$prefix"
pointer_tmp="$(dirname "$current_pointer")/.${current_pointer##*/}.$$"
ln -s "$prefix" "$pointer_tmp"
mv -T "$pointer_tmp" "$current_pointer"

if [[ $install_systemd == 1 ]]; then
  release_trust=$config_dir/release-trust.json
  release_trust_root=/var/lib/virtuoso/release-trust
  release_trust_parent=/var/lib/virtuoso
  release_archive=$release_trust_root/$revision.tar
  [[ ! -L $release_trust ]] || fail "release trust policy symlink is not allowed: $release_trust"
  [[ ! -e $release_trust ]] || fail "release trust policy already exists; preserve and review it explicitly"
  [[ ! -L $release_trust_parent ]] || fail "release trust parent symlink is not allowed: $release_trust_parent"
  [[ ! -L $release_trust_root ]] || fail "release trust archive root symlink is not allowed: $release_trust_root"
  # The service owns mutable children, never the namespace containing root trust.
  install -d -o root -g root -m 0755 "$release_trust_parent"
  install -d -o root -g root -m 0700 "$release_trust_root"
  [[ ! -e $release_archive && ! -L $release_archive ]] || fail "release trust archive already exists; preserve and review it explicitly"
  install -o root -g root -m 0400 \
    "$stage_root/rendered/release-$revision.tar" \
    "$release_archive"
  install -o root -g root -m 0600 \
    "$stage_root/rendered/release-trust.json" "$release_trust"
  install -o root -g root -m 0644 \
    "$prefix/app/deploy/systemd/virtuoso.service" \
    /etc/systemd/system/virtuoso.service
  install -o root -g root -m 0755 \
    "$prefix/app/deploy/virtuoso-pilot" \
    /usr/local/sbin/virtuoso-pilot
  systemctl daemon-reload
fi
if [[ $enable_service == 1 ]]; then systemctl enable virtuoso.service; fi
if [[ $start_service == 1 ]]; then systemctl start virtuoso.service; fi

echo "Installed Virtuoso revision $revision."
echo "Customize $active_authorization and provision or disable agents before running service-user preflight."
echo "The service was not enabled or started unless explicitly requested."
