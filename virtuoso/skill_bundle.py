"""Read-only, content-addressed skill bundles for agent runs (ADR 0030).

A bundle is an immutable directory ``<store>/<bundle-id>/`` holding
``manifest.json`` and ``skills/<name>/...``. ``bundle-id`` is the SHA-256 of
the canonical manifest body, so the name of the directory pins every byte in
it. ``build_bundle`` creates one from operator-chosen skill directories;
``verify_bundle`` re-hashes it before every run that receives skills.

A run never sees the store. ``SkillBundlePolicy.prepare`` verifies the active
bundle, picks at most one Primary and one Helper skill for the task from the
routing table (first route whose capability the task requires; no route = no
skill), and returns read-only binds of only those skill directories into the
run home. The agent box (virtuoso/agent_box.py) mounts them with
``--ro-bind``; with the box off there is no delivery at all.

Nothing in a bundle is executed by Virtuoso and no permission follows from
it: files are ``0444``, directories ``0555``, executable bits are stripped.
Hooks, plugins, MCP servers, memory and settings are never part of a bundle.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SKILL_BUNDLE_OFF = "off"
SKILL_BUNDLE_REQUIRED = "required"
SKILL_BUNDLE_MODES = (SKILL_BUNDLE_OFF, SKILL_BUNDLE_REQUIRED)

BUNDLE_SCHEMA_VERSION = 1
CONFIG_SCHEMA_VERSION = 1
SKILL_EVIDENCE_SCHEMA_VERSION = 1
MANIFEST = "manifest.json"
SKILLS = "skills"
SKILL_ENTRY = "SKILL.md"

MAX_FILE_BYTES = 1024 * 1024
MAX_FILES_PER_SKILL = 256
MAX_BUNDLE_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_CONFIG_BYTES = 256 * 1024

_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

# Skills a boxed run must never receive: they need subagents, the network or
# GitHub, create branches/worktrees, or reach memory. A configuration that
# allows one of them is refused.
DENIED_SKILLS = frozenset({
    "chief-of-staff", "claude-handoff", "code-review", "dispatching-parallel-agents",
    "do", "finishing-a-development-branch", "handoff", "mem-search", "research",
    "requesting-code-review", "subagent-driven-development", "using-git-worktrees",
    "backup-setup", "owner-goals", "request-progress", "smart-explore",
})

# Pairs that cover the same job; the global routing rules never load both.
OVERLAPPING_SKILLS = (
    frozenset({"diagnosing-bugs", "systematic-debugging"}),
    frozenset({"tdd", "test-driven-development"}),
    frozenset({"writing-for-agents", "writing-skills"}),
    frozenset({"codebase-design", "change-impact"}),
    frozenset({"grill-me", "grilling"}),
)

# Where each CLI home profile (virtuoso.agent_home.PROFILES) reads skills,
# relative to the run home. A profile without an entry cannot receive skills.
SKILL_TARGETS: Mapping[str, Tuple[str, ...]] = {
    "claude": (".claude/skills",),
    "codex": (".codex/skills", ".agents/skills"),
}


class SkillBundleError(RuntimeError):
    """A bundle or skill configuration cannot be used; with ``required`` the
    agent must not start."""


# --- hashing and manifest ---------------------------------------------------

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def manifest_body(skills: Mapping[str, Mapping[str, object]]) -> Dict[str, object]:
    return {"schema_version": BUNDLE_SCHEMA_VERSION, "skills": skills}


def bundle_id_for(body: Mapping[str, object]) -> str:
    return _sha256(_canonical(body))


def _check_name(name: str, what: str = "skill") -> str:
    if not isinstance(name, str) or not _NAME.match(name):
        raise SkillBundleError(f"invalid {what} name: {name!r}")
    return name


def _check_relative(relative: str) -> str:
    pure = PurePosixPath(relative)
    if (
        not isinstance(relative, str) or not pure.parts or pure.is_absolute()
        or any(part in ("", ".", "..") for part in pure.parts) or str(pure) != relative
    ):
        raise SkillBundleError(f"invalid file path in skill: {relative!r}")
    return relative


# --- build -------------------------------------------------------------------

def _collect_skill(root: Path) -> Dict[str, bytes]:
    """Regular files of one skill directory by relative path. A symlink is
    followed only when it resolves to a regular file inside ``root``; any
    other link, special file or oversize content is refused."""
    root = Path(os.path.realpath(root))
    if not root.is_dir():
        raise SkillBundleError(f"skill source is not a directory: {root.name}")
    files: Dict[str, bytes] = {}
    total = 0
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(directory)
        for name in list(dirnames):
            if (current / name).is_symlink():
                raise SkillBundleError(f"directory symlink in skill {root.name}: {name}")
            if name in ("__pycache__", ".git"):
                dirnames.remove(name)
        for name in filenames:
            path = current / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                target = Path(os.path.realpath(path))
                if root not in target.parents:
                    raise SkillBundleError(f"symlink escapes skill {root.name}: {relative}")
                path = target
            status = os.stat(path, follow_symlinks=False)
            if not stat.S_ISREG(status.st_mode):
                raise SkillBundleError(f"not a regular file in skill {root.name}: {relative}")
            if status.st_size > MAX_FILE_BYTES:
                raise SkillBundleError(f"file too large in skill {root.name}: {relative}")
            total += status.st_size
            if total > MAX_BUNDLE_BYTES:
                raise SkillBundleError(f"skill {root.name} is larger than a bundle allows")
            with open(path, "rb") as handle:
                files[_check_relative(relative)] = handle.read(MAX_FILE_BYTES + 1)
            if len(files) > MAX_FILES_PER_SKILL:
                raise SkillBundleError(f"skill {root.name} has too many files")
    if SKILL_ENTRY not in files:
        raise SkillBundleError(f"skill {root.name} has no {SKILL_ENTRY}")
    return files


def _seal(path: Path) -> None:
    """Files 0444, directories 0555, children before parents."""
    for directory, dirnames, filenames in os.walk(path, topdown=False):
        for name in filenames:
            os.chmod(os.path.join(directory, name), 0o444, follow_symlinks=False)
        for name in dirnames:
            os.chmod(os.path.join(directory, name), 0o555, follow_symlinks=False)
    os.chmod(path, 0o555)


def _unseal_and_remove(path: Path) -> None:
    if not os.path.lexists(path):
        return
    for directory, dirnames, _ in os.walk(path):
        os.chmod(directory, 0o700)
        for name in dirnames:
            child = os.path.join(directory, name)
            if not os.path.islink(child):
                os.chmod(child, 0o700)
    shutil.rmtree(path, ignore_errors=True)


def build_bundle(
    store: Path,
    sources: Mapping[str, Path],
    provenance: Optional[Mapping[str, Mapping[str, str]]] = None,
) -> str:
    """Copy ``sources`` (skill name -> directory) into a new sealed bundle in
    ``store`` and return its id. Building the same content again returns the
    existing bundle's id after verifying it."""
    if not sources:
        raise SkillBundleError("a bundle needs at least one skill")
    store = Path(store)
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    provenance = provenance or {}
    collected = {_check_name(name): _collect_skill(Path(path)) for name, path in sources.items()}
    skills: Dict[str, Dict[str, object]] = {}
    for name, files in sorted(collected.items()):
        source = dict(provenance.get(name, {}))
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in source.items()):
            raise SkillBundleError(f"provenance of {name} must map strings to strings")
        skills[name] = {
            "files": {relative: _sha256(content) for relative, content in sorted(files.items())},
            "source": source,
        }
    body = manifest_body(skills)
    bundle_id = bundle_id_for(body)
    final = store / bundle_id
    if os.path.lexists(final):
        verify_bundle(store, bundle_id)
        return bundle_id
    staging = store / f".staging-{uuid.uuid4().hex}"
    try:
        (staging / SKILLS).mkdir(mode=0o700, parents=True)
        for name, files in collected.items():
            for relative, content in files.items():
                target = staging / SKILLS / name / relative
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with open(target, "xb") as handle:
                    handle.write(content)
        manifest = {**body, "bundle_id": bundle_id}
        (staging / MANIFEST).write_bytes(json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n")
        _seal(staging)
        os.rename(staging, final)
    except BaseException:
        _unseal_and_remove(staging)
        raise
    verify_bundle(store, bundle_id)
    return bundle_id


# --- verify ------------------------------------------------------------------

@dataclass(frozen=True)
class BundleManifest:
    bundle_id: str
    path: Path
    skills: Mapping[str, Mapping[str, str]]  # name -> relative file -> sha256

    def skill_path(self, name: str) -> Path:
        return self.path / SKILLS / name


def _read_regular(directory_fd: int, name: str, limit: int) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        descriptor = os.open(name, flags, dir_fd=directory_fd)
    except OSError as error:
        raise SkillBundleError(f"cannot open {name} without following a link") from error
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            raise SkillBundleError(f"{name} is not a regular file")
        if status.st_size > limit:
            raise SkillBundleError(f"{name} is too large")
        _check_sealed(status, name)
        data = b""
        while len(data) <= limit:
            chunk = os.read(descriptor, limit + 1 - len(data))
            if not chunk:
                break
            data += chunk
        if len(data) > limit:
            raise SkillBundleError(f"{name} is too large")
        return data
    finally:
        os.close(descriptor)


def _check_sealed(status: os.stat_result, name: str) -> None:
    if status.st_uid != os.geteuid():
        raise SkillBundleError(f"{name} is not owned by the Virtuoso user")
    if stat.S_IMODE(status.st_mode) & 0o222:
        raise SkillBundleError(f"{name} is writable")
    if stat.S_ISREG(status.st_mode) and stat.S_IMODE(status.st_mode) & 0o111:
        raise SkillBundleError(f"{name} is executable")


def _parse_manifest(data: bytes, bundle_id: str) -> Dict[str, Dict[str, str]]:
    try:
        manifest = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise SkillBundleError("bundle manifest is not valid JSON") from error
    if not isinstance(manifest, dict) or set(manifest) != {"schema_version", "skills", "bundle_id"}:
        raise SkillBundleError("bundle manifest has an unexpected shape")
    if manifest["schema_version"] != BUNDLE_SCHEMA_VERSION:
        raise SkillBundleError("bundle manifest schema version is not supported")
    if manifest["bundle_id"] != bundle_id:
        raise SkillBundleError("bundle manifest id does not match the bundle directory")
    skills = manifest["skills"]
    if not isinstance(skills, dict) or not skills:
        raise SkillBundleError("bundle manifest lists no skills")
    body = {k: v for k, v in manifest.items() if k != "bundle_id"}
    if bundle_id_for(body) != bundle_id:
        raise SkillBundleError("bundle manifest hash does not match the bundle id")
    result: Dict[str, Dict[str, str]] = {}
    for name, entry in skills.items():
        _check_name(name)
        if not isinstance(entry, dict) or set(entry) != {"files", "source"}:
            raise SkillBundleError(f"manifest entry of {name} has an unexpected shape")
        files = entry["files"]
        if not isinstance(files, dict) or SKILL_ENTRY not in files:
            raise SkillBundleError(f"manifest entry of {name} lists no {SKILL_ENTRY}")
        for relative, digest in files.items():
            _check_relative(relative)
            if not isinstance(digest, str) or not _HEX64.match(digest):
                raise SkillBundleError(f"manifest digest of {name}/{relative} is invalid")
        result[name] = dict(files)
    return result


def verify_bundle(store: Path, bundle_id: str) -> BundleManifest:
    """Re-hash bundle ``bundle_id`` in ``store``: the manifest must hash to
    the id, the tree must hold exactly the listed files (no link, no special
    file, no extra entry), each with its listed digest, every entry owned by
    this user and not writable. Raises SkillBundleError otherwise."""
    if not isinstance(bundle_id, str) or not _HEX64.match(bundle_id):
        raise SkillBundleError("bundle id must be 64 lowercase hex characters")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        store_fd = os.open(os.fspath(store), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as error:
        raise SkillBundleError("skill bundle store is not available") from error
    try:
        try:
            bundle_fd = os.open(bundle_id, directory_flags, dir_fd=store_fd)
        except OSError as error:
            raise SkillBundleError("active skill bundle is missing or is a link") from error
    finally:
        os.close(store_fd)
    try:
        _check_sealed(os.fstat(bundle_fd), "bundle directory")
        skills = _parse_manifest(_read_regular(bundle_fd, MANIFEST, MAX_MANIFEST_BYTES), bundle_id)
        expected = {f"{SKILLS}/{name}/{rel}": digest for name, files in skills.items() for rel, digest in files.items()}
        seen: Dict[str, str] = {}
        total = 0
        for directory, dirnames, filenames, fd in os.fwalk(".", dir_fd=bundle_fd, follow_symlinks=False):
            base = PurePosixPath(directory)
            _check_sealed(os.fstat(fd), f"{directory}/")
            for name in dirnames:
                status = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISDIR(status.st_mode):
                    raise SkillBundleError(f"unexpected entry in bundle: {base / name}")
            for name in filenames:
                relative = str(base / name)
                relative = relative[2:] if relative.startswith("./") else relative
                if relative == MANIFEST:
                    continue
                status = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(status.st_mode):
                    raise SkillBundleError(f"link or special file in bundle: {relative}")
                if relative not in expected:
                    raise SkillBundleError(f"file not in manifest: {relative}")
                data = _read_regular(fd, name, MAX_FILE_BYTES)
                total += len(data)
                if total > MAX_BUNDLE_BYTES:
                    raise SkillBundleError("bundle is larger than allowed")
                seen[relative] = _sha256(data)
        missing = sorted(set(expected) - set(seen))
        if missing:
            raise SkillBundleError(f"bundle is missing files: {missing[:3]}")
        changed = sorted(k for k, digest in expected.items() if seen[k] != digest)
        if changed:
            raise SkillBundleError(f"bundle file hash mismatch: {changed[:3]}")
    finally:
        os.close(bundle_fd)
    return BundleManifest(bundle_id, Path(store) / bundle_id, skills)


# --- configuration and routing -------------------------------------------------

@dataclass(frozen=True)
class SkillRoute:
    capability: str
    primary: str
    helper: Optional[str] = None


@dataclass(frozen=True)
class SkillConfig:
    active_bundle: str
    allow: Tuple[str, ...]
    routes: Tuple[SkillRoute, ...]


def parse_skill_config(payload: object, *, capabilities: Iterable[str]) -> SkillConfig:
    """Validate a ``config/skills.json`` payload. ``capabilities`` are the
    known task capability values a route may name."""
    known = set(capabilities)
    if not isinstance(payload, dict):
        raise SkillBundleError("skill config must be a JSON object")
    unknown = set(payload) - {"schema_version", "active_bundle", "allow", "routes"}
    if unknown:
        raise SkillBundleError(f"skill config has unknown keys: {sorted(unknown)}")
    if payload.get("schema_version") != CONFIG_SCHEMA_VERSION:
        raise SkillBundleError("skill config schema_version must be 1")
    active = payload.get("active_bundle")
    if not isinstance(active, str) or not _HEX64.match(active):
        raise SkillBundleError("skill config active_bundle must be a bundle id")
    allow_raw = payload.get("allow")
    if not isinstance(allow_raw, list):
        raise SkillBundleError("skill config allow must be a list")
    allow = tuple(_check_name(item) for item in allow_raw)
    if len(set(allow)) != len(allow):
        raise SkillBundleError("skill config allow lists a skill twice")
    denied = sorted(set(allow) & DENIED_SKILLS)
    if denied:
        raise SkillBundleError(f"skill config allows skills a boxed run must not receive: {denied}")
    routes_raw = payload.get("routes", [])
    if not isinstance(routes_raw, list):
        raise SkillBundleError("skill config routes must be a list")
    routes: List[SkillRoute] = []
    seen_capabilities = set()
    for entry in routes_raw:
        if not isinstance(entry, dict) or set(entry) - {"capability", "primary", "helper"}:
            raise SkillBundleError("each route has capability, primary and optional helper")
        capability, primary, helper = entry.get("capability"), entry.get("primary"), entry.get("helper")
        if capability not in known:
            raise SkillBundleError(f"route names an unknown capability: {capability!r}")
        if capability in seen_capabilities:
            raise SkillBundleError(f"two routes for capability {capability}")
        seen_capabilities.add(capability)
        if not isinstance(primary, str) or primary not in allow:
            raise SkillBundleError(f"route {capability}: primary must be one allowed skill")
        if helper is not None and (not isinstance(helper, str) or helper not in allow):
            raise SkillBundleError(f"route {capability}: helper must be one allowed skill or null")
        if helper == primary:
            raise SkillBundleError(f"route {capability}: helper repeats the primary")
        if helper is not None and frozenset({primary, helper}) in OVERLAPPING_SKILLS:
            raise SkillBundleError(f"route {capability}: {primary} and {helper} overlap")
        routes.append(SkillRoute(capability, primary, helper))
    return SkillConfig(active, allow, tuple(routes))


def load_skill_config(path: Path, *, capabilities: Iterable[str]) -> SkillConfig:
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError as error:
        raise SkillBundleError("skill config is not readable") from error
    if len(data) > MAX_CONFIG_BYTES:
        raise SkillBundleError("skill config is too large")
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise SkillBundleError("skill config is not valid JSON") from error
    return parse_skill_config(payload, capabilities=capabilities)


def select_route(config: SkillConfig, task_capabilities: Sequence[str]) -> Optional[SkillRoute]:
    """The first route whose capability the task requires; None (no skill)
    when none matches, e.g. a plain ``code.modify`` task."""
    required = set(task_capabilities)
    for route in config.routes:
        if route.capability in required:
            return route
    return None


# --- delivery ----------------------------------------------------------------

@dataclass(frozen=True)
class SkillDelivery:
    """What one run receives: read-only binds (bundle skill directory ->
    path relative to the run home) and the matching evidence."""

    bundle_id: str
    route: Optional[SkillRoute]
    binds: Tuple[Tuple[Path, str], ...] = ()

    @property
    def skills(self) -> Tuple[str, ...]:
        if self.route is None:
            return ()
        return (self.route.primary,) + ((self.route.helper,) if self.route.helper else ())

    def prompt_instruction(self) -> str:
        if self.route is None:
            return ""
        helper = (
            f" and `{self.route.helper}` as the Helper skill" if self.route.helper else ""
        )
        return (
            f"\n\nSkill routing for this attempt: use `{self.route.primary}` as the Primary "
            f"skill{helper}. They are read-only reference; no other skill is available "
            "and no skill grants extra permission."
        )

    def evidence(self, *, skill_tool: bool) -> Dict[str, object]:
        return skill_evidence(
            SKILL_BUNDLE_REQUIRED, "delivered" if self.route else "none_selected",
            bundle_id=self.bundle_id,
            route=self.route.capability if self.route else None,
            primary=self.route.primary if self.route else None,
            helper=self.route.helper if self.route else None,
            delivered=self.skills,
            skill_tool=skill_tool,
        )


def skill_evidence(
    mode: str, status: str, *, bundle_id: Optional[str] = None, route: Optional[str] = None,
    primary: Optional[str] = None, helper: Optional[str] = None,
    delivered: Sequence[str] = (), skill_tool: bool = False, reason: Optional[str] = None,
) -> Dict[str, object]:
    """Path-free record of the skill decision for one execution."""
    return {
        "schema_version": SKILL_EVIDENCE_SCHEMA_VERSION,
        "mode": mode,
        "status": status,
        "bundle_id": bundle_id,
        "route": route,
        "primary": primary,
        "helper": helper,
        "delivered": list(delivered),
        "skill_tool": skill_tool,
        "reason": reason,
    }


@dataclass
class SkillBundlePolicy:
    """Settings.agent_skill_bundle turned into a delivery per run.

    ``off``: ``prepare`` returns None and runs are exactly as before.
    ``required``: the configuration is read once here; every run re-verifies
    the active bundle. Any problem raises SkillBundleError and the agent must
    not start (no fallback to a run without the bundle)."""

    mode: str = SKILL_BUNDLE_OFF
    store: Optional[Path] = None
    config: Optional[SkillConfig] = None
    config_error: Optional[str] = None
    targets: Mapping[str, Tuple[str, ...]] = field(default_factory=lambda: dict(SKILL_TARGETS))

    def __post_init__(self) -> None:
        if self.mode not in SKILL_BUNDLE_MODES:
            raise ValueError(f"skill bundle must be 'required' or 'off', got {self.mode!r}")

    @classmethod
    def from_settings(cls, settings) -> "SkillBundlePolicy":
        mode = getattr(settings, "agent_skill_bundle", SKILL_BUNDLE_OFF)
        if mode != SKILL_BUNDLE_REQUIRED:
            return cls(SKILL_BUNDLE_OFF)
        from virtuoso.agents.capabilities import AgentTaskCapability

        config, error = None, None
        try:
            config = load_skill_config(
                Path(settings.agent_skill_config),
                capabilities=(item.value for item in AgentTaskCapability),
            )
        except SkillBundleError as failure:
            error = str(failure)
        return cls(mode, store=Path(settings.agent_skill_bundle_root), config=config, config_error=error)

    @property
    def required(self) -> bool:
        return self.mode == SKILL_BUNDLE_REQUIRED

    def prepare(self, task_capabilities: Sequence[str], profile: Optional[str]) -> Optional[SkillDelivery]:
        if not self.required:
            return None
        if self.config is None or self.store is None:
            raise SkillBundleError(self.config_error or "skill bundle configuration is missing")
        manifest = verify_bundle(self.store, self.config.active_bundle)
        missing = sorted(set(self.config.allow) - set(manifest.skills))
        if missing:
            raise SkillBundleError(f"allowed skills are not in the active bundle: {missing}")
        route = select_route(self.config, task_capabilities)
        if route is None:
            return SkillDelivery(manifest.bundle_id, None)
        targets = self.targets.get(profile or "", ())
        if not targets:
            raise SkillBundleError(f"agent profile {profile!r} cannot receive skills")
        delivery = SkillDelivery(manifest.bundle_id, route)
        binds = tuple(
            (manifest.skill_path(name), f"{target}/{name}")
            for name in delivery.skills
            for target in targets
        )
        return SkillDelivery(manifest.bundle_id, route, binds)


def off() -> SkillBundlePolicy:
    return SkillBundlePolicy(SKILL_BUNDLE_OFF)


__all__ = [
    "BundleManifest", "DENIED_SKILLS", "OVERLAPPING_SKILLS", "SKILL_BUNDLE_MODES",
    "SKILL_BUNDLE_OFF", "SKILL_BUNDLE_REQUIRED", "SKILL_TARGETS", "SkillBundleError",
    "SkillBundlePolicy", "SkillConfig", "SkillDelivery", "SkillRoute", "build_bundle",
    "bundle_id_for", "load_skill_config", "off", "parse_skill_config", "select_route",
    "skill_evidence", "verify_bundle",
]
