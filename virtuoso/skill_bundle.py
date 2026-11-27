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


# Path-free reason codes recorded in evidence (never free text).
REASON_CONFIG_INVALID = "config_invalid"
REASON_BUNDLE_MISSING = "bundle_missing"
REASON_BUNDLE_INVALID = "bundle_invalid"
REASON_CONTENT_REJECTED = "content_rejected"
REASON_SKILL_NOT_IN_BUNDLE = "skill_not_in_bundle"
REASON_PROFILE_UNSUPPORTED = "profile_unsupported"
REASON_BOX_REQUIRED = "box_required"
REASON_MOUNT_POINT_FAILED = "mount_point_failed"
REASON_HOME_UNAVAILABLE = "home_unavailable"
REASON_BOX_UNAVAILABLE = "box_unavailable"
REASON_RUNTIME_UNSUPPORTED = "runtime_unsupported"
REASON_ENFORCEMENT_UNVERIFIED = "enforcement_unverified"
REASON_CLI_VERSION_UNTESTED = "cli_version_untested"
# Refusals that mean "this agent cannot be given skills safely", decided
# before its process starts; they fail as SKILL_AGENT_UNVERIFIED, which a
# configuration may route to a verified agent (fallback_on). Any other
# refusal is the bundle's own and stays skill_bundle_unavailable.
SKILL_AGENT_REASONS = (REASON_ENFORCEMENT_UNVERIFIED, REASON_CLI_VERSION_UNTESTED)
SKILL_AGENT_UNVERIFIED = "skill_agent_unverified"
# Error type of a run that called a skill it was not given: rejected, and
# never a fallback trigger whatever the agent's fallback_on lists.
SKILL_POLICY_VIOLATION = "skill_policy_violation"
REASON_CODES = (
    REASON_RUNTIME_UNSUPPORTED, REASON_ENFORCEMENT_UNVERIFIED, REASON_CLI_VERSION_UNTESTED,
    REASON_CONFIG_INVALID, REASON_BUNDLE_MISSING, REASON_BUNDLE_INVALID,
    REASON_CONTENT_REJECTED, REASON_SKILL_NOT_IN_BUNDLE, REASON_PROFILE_UNSUPPORTED,
    REASON_BOX_REQUIRED, REASON_MOUNT_POINT_FAILED, REASON_HOME_UNAVAILABLE,
    REASON_BOX_UNAVAILABLE,
)

# Written over the run home's .claude/settings.json whenever the skill
# bundle is required: no shell from skill content, none of Claude's own
# bundled or MCP-provided skills, so only the delivered skills exist. These
# keys are restrictive in Claude Code: a project setting cannot loosen them.
# Built-in plugins switched off in skill runs (Phase 24D.5): only plugins
# that provide skills and carry no security or privacy duty. The protected
# ones are never listed here (a test keeps the two sets apart).
CLAUDE_DISABLED_PLUGINS = ("cc-plugin-plugin-authoring@builtin",)
CLAUDE_PROTECTED_PLUGINS = (
    "cc-plugin-sec-default@builtin", "cc-plugin-privacy@builtin",
    "cc-plugin-hipaa-default@builtin", "cc-plugin-telemetry@builtin",
)
# Skills Claude Code 2.1.332 offers from its built-in plugins
# (Phase 24D.2/24D.4 init lists). Claude auto-allows a prompt skill that
# declares nothing beyond its text, with no rule, so --allowedTools alone
# does not stop them; deny rules are checked first. The list is per CLI
# version: an unknown skill is caught only afterwards (skill_use.unexpected).
CLAUDE_DENIED_SKILLS = ("design", "doctor", "plugin-authoring")
# Claude Code versions whose built-in skills and permission order were
# checked live (Phase 24D.4/24D.6). Any other version gets no skills: its
# built-in skill list may differ from CLAUDE_DENIED_SKILLS (Phase 24E).
CLAUDE_SKILL_TESTED_VERSIONS = ("2.1.332",)
_CLAUDE_VERSION = re.compile(r"^(\d+\.\d+\.\d+) \(Claude Code\)$")


def claude_version_tested(version_line: Optional[str]) -> bool:
    """Whether the ``claude --version`` line names a tested version; an
    unparsable or missing line is untested."""
    match = _CLAUDE_VERSION.fullmatch((version_line or "").strip())
    return bool(match) and match.group(1) in CLAUDE_SKILL_TESTED_VERSIONS

CLAUDE_SKILL_SETTINGS = {
    "disableSkillShellExecution": True,
    "disableBundledSkills": True,
    "disableDirectMcpSkills": True,
    "enabledPlugins": {plugin: False for plugin in CLAUDE_DISABLED_PLUGINS},
}

# Skill directories a CLI also reads from its working directory; inside the
# box they are covered by an empty read-only tmpfs when the bundle is required.
WORKSPACE_SKILL_DIRS = (".claude/skills", ".agents/skills", ".codex/skills")

# Frontmatter keys that would widen what a loaded skill may do.
FORBIDDEN_FRONTMATTER = ("allowed-tools", "hooks")
# Inline shell in skill text (Claude's ``!`command` `` dynamic context).
_INLINE_SHELL = re.compile(rb"!`")
_FRONTMATTER_KEY = re.compile(rb"^([A-Za-z0-9_-]+)\s*:", re.MULTILINE)


class SkillBundleError(RuntimeError):
    """A bundle or skill configuration cannot be used; with ``required`` the
    agent must not start. ``code`` is the path-free reason for evidence."""

    def __init__(self, message: str, code: str = REASON_BUNDLE_INVALID) -> None:
        super().__init__(message)
        self.code = code if code in REASON_CODES else REASON_BUNDLE_INVALID


def check_skill_text(relative: str, data: bytes) -> None:
    """Refuse markdown that grants tools or runs shell when loaded: the
    frontmatter keys ``allowed-tools``/``hooks`` and inline ``!`cmd` ``."""
    if not relative.lower().endswith(".md"):
        return
    if _INLINE_SHELL.search(data):
        raise SkillBundleError(f"inline shell in {relative}", REASON_CONTENT_REJECTED)
    if data.startswith(b"---"):
        end = data.find(b"\n---", 3)
        header = data[3:end] if end >= 0 else data
        for match in _FRONTMATTER_KEY.finditer(header):
            if match.group(1).decode("ascii").lower() in FORBIDDEN_FRONTMATTER:
                raise SkillBundleError(
                    f"forbidden frontmatter key {match.group(1).decode()} in {relative}",
                    REASON_CONTENT_REJECTED,
                )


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
                content = handle.read(MAX_FILE_BYTES + 1)
            check_skill_text(_check_relative(relative), content)
            files[relative] = content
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
    # Open, verified skill directories (verify_bundle ``hold``); the caller
    # closes them.
    descriptors: Mapping[str, int] = field(default_factory=dict)

    def close(self) -> None:
        _close_all(self.descriptors.values())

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


def _hash_tree(root_fd: int, *, skip: Tuple[str, ...] = ()) -> Tuple[Dict[str, str], List[str]]:
    """(relative file -> sha256, relative directories) below ``root_fd``,
    walked by descriptor without following a link; every entry must be a
    sealed directory or regular file owned by this user, markdown must pass
    ``check_skill_text``. ``skip`` names top-level files left out."""
    files: Dict[str, str] = {}
    directories: List[str] = []
    total = 0
    for directory, dirnames, filenames, fd in os.fwalk(".", dir_fd=root_fd, follow_symlinks=False):
        base = PurePosixPath(directory)
        _check_sealed(os.fstat(fd), f"{directory}/")
        for name in dirnames:
            status = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(status.st_mode):
                raise SkillBundleError(f"unexpected entry in bundle: {base / name}")
            directories.append(str(base / name))
        for name in filenames:
            relative = str(base / name)
            if relative in skip:
                continue
            status = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(status.st_mode):
                raise SkillBundleError(f"link or special file in bundle: {relative}")
            data = _read_regular(fd, name, MAX_FILE_BYTES)
            total += len(data)
            if total > MAX_BUNDLE_BYTES:
                raise SkillBundleError("bundle is larger than allowed")
            check_skill_text(relative, data)
            files[relative] = _sha256(data)
    return files, directories


def _compare(expected: Mapping[str, str], files: Mapping[str, str], directories: Sequence[str]) -> None:
    extra = sorted(set(files) - set(expected))
    if extra:
        raise SkillBundleError(f"file not in manifest: {extra[:3]}")
    missing = sorted(set(expected) - set(files))
    if missing:
        raise SkillBundleError(f"bundle is missing files: {missing[:3]}")
    changed = sorted(k for k, digest in expected.items() if files[k] != digest)
    if changed:
        raise SkillBundleError(f"bundle file hash mismatch: {changed[:3]}")
    needed = {str(parent) for key in expected for parent in PurePosixPath(key).parents if str(parent) != "."}
    unexpected = sorted(set(directories) - needed)
    if unexpected:
        raise SkillBundleError(f"directory not in manifest: {unexpected[:3]}")


def _open_dir(name: str, dir_fd: int) -> int:
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError as error:
        raise SkillBundleError(f"{name} is missing or is a link", REASON_BUNDLE_MISSING) from error


def _close_all(descriptors: Iterable[int]) -> None:
    for descriptor in descriptors:
        try:
            os.close(descriptor)
        except OSError:
            pass


def verify_bundle(
    store: Path, bundle_id: str, *, hold: Sequence[str] = (),
) -> BundleManifest:
    """Re-hash bundle ``bundle_id`` in ``store``: the manifest must hash to
    the id, the tree must hold exactly the listed files and their directories
    (no link, no special file, no extra entry), each with its listed digest,
    every entry owned by this user and not writable, markdown free of tool
    grants and inline shell. Raises SkillBundleError otherwise.

    ``hold`` names skills whose directories stay open: each is verified again
    through its own descriptor, which is what the box then binds
    (``--ro-bind-fd``), so a path swapped after this check is never bound.
    The caller closes ``BundleManifest.descriptors``."""
    if not isinstance(bundle_id, str) or not _HEX64.match(bundle_id):
        raise SkillBundleError("bundle id must be 64 lowercase hex characters", REASON_BUNDLE_MISSING)
    try:
        store_fd = os.open(os.fspath(store), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as error:
        raise SkillBundleError("skill bundle store is not available", REASON_BUNDLE_MISSING) from error
    try:
        try:
            bundle_fd = os.open(
                bundle_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=store_fd,
            )
        except OSError as error:
            raise SkillBundleError("active skill bundle is missing or is a link", REASON_BUNDLE_MISSING) from error
    finally:
        os.close(store_fd)
    held: Dict[str, int] = {}
    try:
        _check_sealed(os.fstat(bundle_fd), "bundle directory")
        skills = _parse_manifest(_read_regular(bundle_fd, MANIFEST, MAX_MANIFEST_BYTES), bundle_id)
        unknown = sorted(set(hold) - set(skills))
        if unknown:
            raise SkillBundleError(f"skills not in the bundle: {unknown}", REASON_SKILL_NOT_IN_BUNDLE)
        # Held directories are opened before the walk: what is hashed below
        # through them is exactly what gets bound.
        skills_fd = _open_dir(SKILLS, bundle_fd)
        try:
            for name in hold:
                held[name] = _open_dir(name, skills_fd)
        finally:
            os.close(skills_fd)
        expected = {
            f"{SKILLS}/{name}/{rel}": digest for name, files in skills.items() for rel, digest in files.items()
        }
        files, directories = _hash_tree(bundle_fd, skip=(MANIFEST,))
        _compare(expected, files, directories)
        for name, fd in held.items():
            own_files, own_directories = _hash_tree(fd)
            _compare(skills[name], own_files, own_directories)
    except BaseException:
        _close_all(held.values())
        raise
    finally:
        os.close(bundle_fd)
    return BundleManifest(bundle_id, Path(store) / bundle_id, skills, dict(held))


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


def _read_owned_file(path: Path, limit: int, what: str, code: str) -> bytes:
    """``path`` when it is a regular file reached without following a link
    in its last component, owned by this user, not writable by group or
    others, in a directory owned by this user or root that others cannot
    write; at most ``limit`` bytes."""
    path = Path(path)
    try:
        parent = os.stat(path.parent)
    except OSError as error:
        raise SkillBundleError(f"{what} directory is not available", code) from error
    if parent.st_uid not in (os.geteuid(), 0) or stat.S_IMODE(parent.st_mode) & 0o002:
        raise SkillBundleError(f"{what} directory is writable by others or foreign-owned", code)
    try:
        descriptor = os.open(os.fspath(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as error:
        raise SkillBundleError(f"{what} is not readable or is a link", code) from error
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            raise SkillBundleError(f"{what} is not a regular file", code)
        if status.st_uid != os.geteuid():
            raise SkillBundleError(f"{what} is not owned by the Virtuoso user", code)
        if stat.S_IMODE(status.st_mode) & 0o022:
            raise SkillBundleError(f"{what} is writable by group or others", code)
        data = b""
        while len(data) <= limit:
            chunk = os.read(descriptor, limit + 1 - len(data))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(descriptor)
    if len(data) > limit:
        raise SkillBundleError(f"{what} is too large", code)
    return data


def load_skill_config(path: Path, *, capabilities: Iterable[str]) -> SkillConfig:
    """Read and validate the skill configuration. The file must be the
    operator's own (see ``_read_owned_file``): whoever can write it chooses
    the active bundle and the routes."""
    data = _read_owned_file(Path(path), MAX_CONFIG_BYTES, "skill config", REASON_CONFIG_INVALID)
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise SkillBundleError("skill config is not valid JSON", REASON_CONFIG_INVALID) from error
    try:
        return parse_skill_config(payload, capabilities=capabilities)
    except SkillBundleError as error:
        raise SkillBundleError(str(error), REASON_CONFIG_INVALID) from error


def config_payload(config: SkillConfig) -> Dict[str, object]:
    return {
        "schema_version": CONFIG_SCHEMA_VERSION,
        "active_bundle": config.active_bundle,
        "allow": list(config.allow),
        "routes": [
            {"capability": route.capability, "primary": route.primary, "helper": route.helper}
            for route in config.routes
        ],
    }


def select_route(config: SkillConfig, task_capabilities: Sequence[str]) -> Optional[SkillRoute]:
    """The first route whose capability the task requires; None (no skill)
    when none matches, e.g. a plain ``code.modify`` task."""
    required = set(task_capabilities)
    for route in config.routes:
        if route.capability in required:
            return route
    return None


# --- activation journal and rollback ------------------------------------------

ACTIVATION_JOURNAL = "activations.jsonl"
MAX_JOURNAL_BYTES = 1024 * 1024
_LABEL = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")


def read_journal(store: Path) -> List[Dict[str, object]]:
    """The activation journal of ``store`` (oldest first); empty when none
    has been written. A journal that is a link, foreign-owned, writable by
    others or malformed raises SkillBundleError."""
    path = Path(store) / ACTIVATION_JOURNAL
    if not os.path.lexists(path):
        return []
    data = _read_owned_file(path, MAX_JOURNAL_BYTES, "activation journal", REASON_CONFIG_INVALID)
    entries = []
    for line in data.decode("utf-8", "strict").splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError as error:
            raise SkillBundleError("activation journal is malformed", REASON_CONFIG_INVALID) from error
        if not isinstance(entry, dict) or entry.get("schema_version") != 1:
            raise SkillBundleError("activation journal entry is malformed", REASON_CONFIG_INVALID)
        entries.append(entry)
    return entries


def _append_journal(store: Path, entry: Mapping[str, object]) -> None:
    path = Path(store) / ACTIVATION_JOURNAL
    descriptor = os.open(
        os.fspath(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
    )
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode) or status.st_uid != os.geteuid() or stat.S_IMODE(status.st_mode) & 0o022:
            raise SkillBundleError("activation journal is not a private regular file", REASON_CONFIG_INVALID)
        os.write(descriptor, (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8"))
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_config_atomically(path: Path, payload: Mapping[str, object]) -> None:
    path = Path(path)
    if os.path.islink(path):
        raise SkillBundleError("skill config is a link", REASON_CONFIG_INVALID)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    descriptor = os.open(
        os.fspath(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True).encode("utf-8") + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def activate_bundle(
    config_path: Path, store: Path, bundle_id: str, *, capabilities: Iterable[str],
    label: str = "operator", action: str = "activate", now: Optional[str] = None,
) -> Dict[str, object]:
    """Point the skill configuration at ``bundle_id`` after verifying the
    bundle and that it holds every allowed skill; rewrite the configuration
    atomically (0600) and append a journal entry. Takes effect when the
    service next reads its configuration (restart). Returns the entry."""
    if action not in ("activate", "rollback"):
        raise ValueError("action must be activate or rollback")
    if not _LABEL.match(label):
        raise SkillBundleError("activation label must be a short lowercase word", REASON_CONFIG_INVALID)
    known = tuple(capabilities)
    current = load_skill_config(config_path, capabilities=known)
    manifest = verify_bundle(store, bundle_id)
    missing = sorted(set(current.allow) - set(manifest.skills))
    if missing:
        raise SkillBundleError(f"allowed skills are not in bundle {bundle_id[:12]}: {missing}", REASON_SKILL_NOT_IN_BUNDLE)
    updated = SkillConfig(bundle_id, current.allow, current.routes)
    parse_skill_config(config_payload(updated), capabilities=known)
    from datetime import datetime, timezone

    entry = {
        "schema_version": 1,
        "at": now or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "action": action,
        "previous": current.active_bundle,
        "active": bundle_id,
        "uid": os.geteuid(),
        "label": label,
    }
    _write_config_atomically(Path(config_path), config_payload(updated))
    _append_journal(store, entry)
    return entry


def rollback_bundle(
    config_path: Path, store: Path, *, capabilities: Iterable[str], label: str = "rollback",
    now: Optional[str] = None,
) -> Dict[str, object]:
    """Re-activate the bundle that was active before the current one, as the
    journal records it; the previous bundle is verified again first."""
    known = tuple(capabilities)
    current = load_skill_config(config_path, capabilities=known)
    for entry in reversed(read_journal(store)):
        if entry.get("active") == current.active_bundle and isinstance(entry.get("previous"), str):
            previous = str(entry["previous"])
            if previous == current.active_bundle:
                continue
            return activate_bundle(
                config_path, store, previous, capabilities=known, label=label, action="rollback", now=now,
            )
    raise SkillBundleError("the journal records no earlier bundle for the active one", REASON_CONFIG_INVALID)


def preflight(
    mode: str, *, box_required: bool, config_path: Optional[Path], store: Optional[Path],
    capabilities: Iterable[str],
) -> Dict[str, object]:
    """Host preflight of the skill bundle: ``ok`` and a list of checks with
    reason codes (no paths). ``off`` is always ok. Journal drift (the active
    bundle not being the last journalled activation) is a warning."""
    checks: List[Dict[str, object]] = []
    warnings: List[str] = []
    if mode != SKILL_BUNDLE_REQUIRED:
        return {"ok": True, "mode": mode, "checks": checks, "warnings": warnings}

    def record(name: str, failure: Optional[str]) -> bool:
        checks.append({"check": name, "ok": failure is None, "reason": failure})
        return failure is None

    record("box_required", None if box_required else REASON_BOX_REQUIRED)
    config = None
    try:
        config = load_skill_config(Path(config_path or ""), capabilities=capabilities)
        record("config", None)
    except SkillBundleError as error:
        record("config", error.code)
    if store is not None and config is not None:
        try:
            status = os.stat(store)
            safe = status.st_uid == os.geteuid() and not stat.S_IMODE(status.st_mode) & 0o022
            record("store", None if safe else REASON_BUNDLE_INVALID)
        except OSError:
            record("store", REASON_BUNDLE_MISSING)
        try:
            manifest = verify_bundle(store, config.active_bundle)
            record("bundle", None)
            missing = set(config.allow) - set(manifest.skills)
            record("allow_in_bundle", REASON_SKILL_NOT_IN_BUNDLE if missing else None)
        except SkillBundleError as error:
            record("bundle", error.code)
        if Path(os.path.realpath(store)) == Path("/tmp") or Path("/tmp") in Path(os.path.realpath(store)).parents:
            # Run homes live beside the store under the projects root; Codex
            # cannot run commands there (skill runs refuse: runtime_unsupported).
            warnings.append("codex_runtime_tmp")
        try:
            journal = read_journal(store)
            if not journal or journal[-1].get("active") != config.active_bundle:
                warnings.append("activation_unjournaled")
        except SkillBundleError as error:
            record("journal", error.code)
    return {"ok": all(item["ok"] for item in checks), "mode": mode, "checks": checks, "warnings": warnings}


# --- observed use ------------------------------------------------------------

MAX_OBSERVED_LINES = 20000
MAX_OBSERVED_LINE_BYTES = 1024 * 1024


def skill_use(status: str, *, source: Optional[str] = None, invoked: Sequence[str] = (), unexpected: int = 0) -> Dict[str, object]:
    return {
        "schema_version": 1, "trust": "agent_output", "source": source, "status": status,
        "invoked": list(invoked), "unexpected": unexpected,
    }


def observe_claude_stream(
    stdout: str, delivered: Sequence[str], *, offered_allowed: Optional[Sequence[str]] = None
) -> Tuple[str, Dict[str, object]]:
    """(the final result text, observed skill use) from ``claude
    --output-format stream-json`` output. Only ``Skill`` tool calls are
    counted: names of delivered skills are kept, anything else only counted
    (``unexpected``). With ``offered_allowed`` the init event's skill list is
    checked too (Phase 24E): each offered skill that is neither delivered
    nor in ``offered_allowed`` (the denied built-ins) counts as unexpected,
    whether or not it was called. A stream without an init skill list adds
    nothing (calls are still counted). The stream itself is not kept: the
    caller stores the final result text in place of it. Output that holds no
    stream event is returned unchanged with status ``unparsed``."""
    invoked: List[str] = []
    unexpected = 0
    tolerated = set(delivered) | set(offered_allowed or ())
    result_text: Optional[str] = None
    last_text: Optional[str] = None
    parsed = 0
    for index, line in enumerate(stdout.splitlines()):
        if index >= MAX_OBSERVED_LINES:
            break
        if len(line) > MAX_OBSERVED_LINE_BYTES or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        parsed += 1
        kind = event.get("type")
        if kind == "result" and isinstance(event.get("result"), str):
            result_text = event["result"]
        if (
            offered_allowed is not None and kind == "system"
            and event.get("subtype") == "init" and isinstance(event.get("skills"), list)
        ):
            for item in event["skills"]:
                name = item.get("name") if isinstance(item, dict) else item
                if not isinstance(name, str) or name.lstrip("/").strip() not in tolerated:
                    unexpected += 1
        if kind != "assistant":
            continue
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        texts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                texts.append(block["text"])
            if block.get("type") == "tool_use" and block.get("name") == "Skill":
                arguments = block.get("input") if isinstance(block.get("input"), dict) else {}
                name = next(
                    (arguments[key] for key in ("skill", "command", "name") if isinstance(arguments.get(key), str)),
                    None,
                )
                name = name.lstrip("/").strip() if name else None
                if name in delivered:
                    if name not in invoked:
                        invoked.append(name)
                else:
                    unexpected += 1
        if texts:
            last_text = "\n".join(texts)
    if parsed == 0:
        return stdout, skill_use("unparsed", source="claude-stream-json")
    status = "observed" if invoked else "not_observed"
    final = result_text if result_text is not None else (last_text or "")
    return final, skill_use(status, source="claude-stream-json", invoked=invoked, unexpected=unexpected)


_SKILL_PATH = re.compile(r"(?:^|/)skills/([a-z0-9][a-z0-9-]{0,63})/SKILL\.md")


def observe_codex_json(stdout: str, delivered: Sequence[str]) -> Tuple[str, Dict[str, object]]:
    """(the final agent message, observed skill use) from ``codex exec
    --json`` JSONL. Codex lists skills in its catalog and reads a skill's
    ``SKILL.md`` with a command: a completed ``command_execution`` whose
    command names ``skills/<delivered>/SKILL.md`` counts as use of that
    skill, one naming any other ``skills/<name>/SKILL.md`` as unexpected.
    Commands, their output and the reasoning are not kept. Output with no
    event is returned unchanged with status ``unparsed``."""
    invoked: List[str] = []
    unexpected = 0
    final: Optional[str] = None
    parsed = 0
    for index, line in enumerate(stdout.splitlines()):
        if index >= MAX_OBSERVED_LINES:
            break
        if len(line) > MAX_OBSERVED_LINE_BYTES or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            continue
        parsed += 1
        if event["type"] != "item.completed" or not isinstance(event.get("item"), dict):
            continue
        item = event["item"]
        kind = item.get("type")
        if kind == "agent_message" and isinstance(item.get("text"), str):
            final = item["text"]
        if kind == "command_execution" and isinstance(item.get("command"), str):
            for name in _SKILL_PATH.findall(item["command"]):
                if name in delivered:
                    if name not in invoked:
                        invoked.append(name)
                else:
                    unexpected += 1
    if parsed == 0:
        return stdout, skill_use("unparsed", source="codex-json")
    status = "observed" if invoked else "not_observed"
    return final or "", skill_use(status, source="codex-json", invoked=invoked, unexpected=unexpected)


# --- delivery ----------------------------------------------------------------

@dataclass(frozen=True)
class SkillBind:
    """One skill directory bound read-only at ``target`` (relative to the run
    home) through ``fd``, an open descriptor of the verified directory."""

    name: str
    source: Path
    target: str
    fd: int


@dataclass(frozen=True)
class SkillDelivery:
    """What one run receives and the matching evidence.

    ``roots`` (relative to the run home) become empty read-only tmpfs mounts
    in the box; ``binds`` are the only entries inside them. The run owns the
    descriptors of ``binds`` and calls ``close`` when it ends."""

    bundle_id: str
    route: Optional[SkillRoute]
    binds: Tuple[SkillBind, ...] = ()
    roots: Tuple[str, ...] = ()

    @property
    def skills(self) -> Tuple[str, ...]:
        if self.route is None:
            return ()
        return (self.route.primary,) + ((self.route.helper,) if self.route.helper else ())

    def close(self) -> None:
        _close_all(bind.fd for bind in self.binds)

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

    @staticmethod
    def preflight_for(settings) -> Dict[str, object]:
        from virtuoso.agents.capabilities import AgentTaskCapability

        mode = getattr(settings, "agent_skill_bundle", SKILL_BUNDLE_OFF)
        return preflight(
            mode,
            box_required=getattr(settings, "agent_box", "off") == "required",
            config_path=getattr(settings, "agent_skill_config", None),
            store=Path(settings.agent_skill_bundle_root) if mode == SKILL_BUNDLE_REQUIRED else None,
            capabilities=[item.value for item in AgentTaskCapability],
        )

    def prepare(self, task_capabilities: Sequence[str], profile: Optional[str]) -> Optional[SkillDelivery]:
        if not self.required:
            return None
        if self.config is None or self.store is None:
            raise SkillBundleError(
                self.config_error or "skill bundle configuration is missing", REASON_CONFIG_INVALID,
            )
        route = select_route(self.config, task_capabilities)
        roots = tuple(self.targets.get(profile or "", ()))
        if route is not None and not roots:
            raise SkillBundleError(f"agent profile {profile!r} cannot receive skills", REASON_PROFILE_UNSUPPORTED)
        names = () if route is None else (route.primary,) + ((route.helper,) if route.helper else ())
        manifest = verify_bundle(self.store, self.config.active_bundle, hold=names)
        binds: List[SkillBind] = []
        try:
            missing = sorted(set(self.config.allow) - set(manifest.skills))
            if missing:
                raise SkillBundleError(
                    f"allowed skills are not in the active bundle: {missing}", REASON_SKILL_NOT_IN_BUNDLE,
                )
            for name in names:
                for index, root in enumerate(roots):
                    # One descriptor per mount; bwrap may close what it used.
                    fd = manifest.descriptors[name] if index == 0 else os.dup(manifest.descriptors[name])
                    binds.append(SkillBind(name, manifest.skill_path(name), f"{root}/{name}", fd))
        except BaseException:
            manifest.close()
            _close_all(bind.fd for bind in binds if bind.fd not in manifest.descriptors.values())
            raise
        return SkillDelivery(manifest.bundle_id, route, tuple(binds), roots)


def off() -> SkillBundlePolicy:
    return SkillBundlePolicy(SKILL_BUNDLE_OFF)


__all__ = [
    "BundleManifest", "CLAUDE_DENIED_SKILLS", "CLAUDE_DISABLED_PLUGINS", "CLAUDE_PROTECTED_PLUGINS", "CLAUDE_SKILL_SETTINGS", "DENIED_SKILLS", "REASON_CODES", "OVERLAPPING_SKILLS", "SKILL_POLICY_VIOLATION",
    "CLAUDE_SKILL_TESTED_VERSIONS", "SKILL_AGENT_REASONS", "SKILL_AGENT_UNVERIFIED", "claude_version_tested", "SKILL_BUNDLE_MODES",
    "SKILL_BUNDLE_OFF", "SKILL_BUNDLE_REQUIRED", "SKILL_TARGETS", "SkillBundleError",
    "SkillBind", "SkillBundlePolicy", "SkillConfig", "SkillDelivery", "SkillRoute",
    "WORKSPACE_SKILL_DIRS", "build_bundle", "check_skill_text",
    "ACTIVATION_JOURNAL", "activate_bundle", "bundle_id_for", "config_payload", "load_skill_config",
    "observe_claude_stream", "observe_codex_json", "preflight", "read_journal", "rollback_bundle", "skill_use", "off", "parse_skill_config", "select_route",
    "skill_evidence", "verify_bundle",
]
