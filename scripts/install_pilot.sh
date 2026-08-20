#!/usr/bin/env bash
set -euo pipefail

prefix=/opt/virtuoso
config_dir=/etc/virtuoso
projects_root=/var/lib/virtuoso/projects
source_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
install_systemd=0
enable_service=0
start_service=0

usage() {
  echo "Usage: install_pilot.sh [--prefix PATH] [--config-dir PATH] [--projects-root PATH] [--source PATH] [--install-systemd] [--enable] [--start]"
}

while (($#)); do
  case "$1" in
    --prefix) prefix=$2; shift 2 ;;
    --config-dir) config_dir=$2; shift 2 ;;
    --projects-root) projects_root=$2; shift 2 ;;
    --source) source_root=$2; shift 2 ;;
    --install-systemd) install_systemd=1; shift ;;
    --enable) enable_service=1; shift ;;
    --start) start_service=1; shift ;;
    --help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done

if [[ $enable_service == 1 || $start_service == 1 ]] && [[ $install_systemd != 1 ]]; then
  echo "--enable/--start require --install-systemd" >&2
  exit 2
fi
if [[ -e $prefix ]] && [[ -n $(find "$prefix" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null) ]]; then
  echo "Install prefix must not contain an existing installation: $prefix" >&2
  exit 2
fi

revision=$(git -C "$source_root" rev-parse HEAD)
mkdir -p "$prefix" "$config_dir" "$projects_root" "$(dirname "$projects_root")/runtime"
archive=$(mktemp "${TMPDIR:-/tmp}/virtuoso-pilot.XXXXXX.tar")
trap 'rm -f "$archive"' EXIT
git -C "$source_root" archive --format=tar --output="$archive" "$revision"
mkdir -p "$prefix/app"
tar -xf "$archive" -C "$prefix/app"
python3 -m venv "$prefix/venv"
"$prefix/venv/bin/python" -m pip install --disable-pip-version-check --requirement "$prefix/app/requirements.txt"

for name in agents.json analyzers.json planners.json retention.json reviewers.json validation.json; do
  if [[ ! -e "$config_dir/$name" ]]; then
    install -m 0600 "$prefix/app/config/$name" "$config_dir/$name"
  fi
done
if [[ ! -e "$config_dir/authorization.json" ]]; then
  install -m 0600 "$prefix/app/config/authorization.pilot.example.json" "$config_dir/authorization.json"
fi
if [[ ! -e "$config_dir/virtuoso.env" ]]; then
  install -m 0600 "$prefix/app/config/pilot.env.example" "$config_dir/virtuoso.env"
fi
"$prefix/venv/bin/python" "$prefix/app/scripts/write_deployment_identity.py" \
  --projects-root "$projects_root" --revision "$revision" --build-file "$prefix/app/BUILD.json"

if [[ $install_systemd == 1 ]]; then
  install -m 0644 "$prefix/app/deploy/systemd/virtuoso.service" /etc/systemd/system/virtuoso.service
  systemctl daemon-reload
fi
if [[ $enable_service == 1 ]]; then systemctl enable virtuoso.service; fi
if [[ $start_service == 1 ]]; then systemctl start virtuoso.service; fi
echo "Installed Virtuoso revision $revision. Service was not enabled or started unless explicitly requested."
