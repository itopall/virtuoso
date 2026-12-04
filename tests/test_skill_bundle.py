"""Read-only, version-pinned skill bundles for agent runs (ADR 0030).

Synthetic only: bundles, skills, agents and homes live in temporary
directories; the real-box test uses a fake agent CLI and a box without a
network."""

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from env_guards import require_bwrap

from virtuoso.agent_box import (
    NETWORK_NONE,
    AgentBoxPolicy,
    BoxAvailability,
    BoxSpec,
    BoxSpecError,
    MappedBind,
    bwrap_argv,
)
from virtuoso.agents.claude import ClaudeAdapter
from virtuoso.agents.codex import CodexAdapter
from virtuoso.agents.environment import AgentEnvironmentPolicy
from virtuoso.agents.registry import AgentConfigError, AgentDefinition, AgentRegistry
from virtuoso.configuration import ConfigurationError, Settings
from virtuoso.core.models import BoxEvidence, ExecutionResult, WorkspaceAccessPolicy
from virtuoso.process import ProcessRunner
from virtuoso.skill_bundle import (
    CLAUDE_SKILL_SETTINGS,
    SKILL_BUNDLE_REQUIRED,
    SkillBundleError,
    SkillBundlePolicy,
    SkillConfig,
    SkillRoute,
    build_bundle,
    load_skill_config,
    parse_skill_config,
    select_route,
    skill_evidence,
    verify_bundle,
)

CAPABILITIES = (
    "code.generate", "code.modify", "code.refactor", "code.debug", "test.write",
    "test.fix", "architecture.analyze", "documentation.write", "review.suggest",
    "research.perform", "shell.execute",
)


def make_skill(root: Path, name: str, body: str = "body", extra=None) -> Path:
    path = root / name
    (path / "references").mkdir(parents=True)
    (path / "SKILL.md").write_text(f"---\nname: {name}\n---\n{body}\n")
    (path / "references" / "notes.md").write_text(f"notes of {name}\n")
    for relative, content in (extra or {}).items():
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    return path


def make_writable(path: Path) -> None:
    for directory, dirnames, filenames in os.walk(path):
        os.chmod(directory, 0o700)
        for name in filenames:
            if not os.path.islink(os.path.join(directory, name)):
                os.chmod(os.path.join(directory, name), 0o600)


def reseal(path: Path) -> None:
    """Back to the bundle's own modes after a test tampered with it."""
    for directory, dirnames, filenames in os.walk(path, topdown=False):
        for name in filenames:
            if not os.path.islink(os.path.join(directory, name)):
                os.chmod(os.path.join(directory, name), 0o444)
        os.chmod(directory, 0o555)


def config_payload(bundle_id, **changes):
    payload = {
        "schema_version": 1,
        "active_bundle": bundle_id,
        "allow": ["diagnosing-bugs", "sensor-fusion", "codebase-design"],
        "routes": [
            {"capability": "code.debug", "primary": "diagnosing-bugs", "helper": "sensor-fusion"},
            {"capability": "architecture.analyze", "primary": "codebase-design"},
        ],
    }
    payload.update(changes)
    return payload


class TempCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.root = Path(directory.name).resolve()

        def cleanup():
            make_writable(self.root)
            directory.cleanup()

        self.addCleanup(cleanup)
        self.sources = self.root / "sources"
        self.store = self.root / "projects" / ".virtuoso" / "skill-bundles"
        self.skills = {
            name: make_skill(self.sources, name)
            for name in ("diagnosing-bugs", "sensor-fusion", "codebase-design", "impeccable")
        }

    def bundle(self):
        return build_bundle(self.store, self.skills, {"sensor-fusion": {"commit": "abc"}})


class BuildAndVerifyTests(TempCase):
    def test_bundle_is_content_addressed_sealed_and_rebuild_is_stable(self):
        os.chmod(self.skills["impeccable"] / "references" / "notes.md", 0o755)
        bundle_id = self.bundle()
        self.assertRegex(bundle_id, r"^[0-9a-f]{64}$")
        self.assertEqual(self.bundle(), bundle_id)
        path = self.store / bundle_id
        for directory, dirnames, filenames in os.walk(path):
            self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o555)
            for name in filenames:
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(directory, name)).st_mode), 0o444)
        manifest = verify_bundle(self.store, bundle_id)
        self.assertEqual(set(manifest.skills), set(self.skills))
        self.assertEqual(
            json.loads((path / "manifest.json").read_text())["skills"]["sensor-fusion"]["source"],
            {"commit": "abc"},
        )

    def test_changed_content_is_a_new_bundle(self):
        first = self.bundle()
        (self.skills["impeccable"] / "SKILL.md").write_text("changed")
        self.assertNotEqual(self.bundle(), first)

    def test_internal_symlink_is_copied_as_bytes(self):
        link = self.skills["impeccable"] / "alias.md"
        link.symlink_to("references/notes.md")
        bundle_id = self.bundle()
        copied = self.store / bundle_id / "skills" / "impeccable" / "alias.md"
        self.assertFalse(copied.is_symlink())
        self.assertEqual(copied.read_text(), "notes of impeccable\n")

    def test_symlink_escape_is_refused(self):
        outside = self.root / "outside-secret.txt"
        outside.write_text("SECRET")
        (self.skills["impeccable"] / "leak.md").symlink_to(outside)
        with self.assertRaisesRegex(SkillBundleError, "escapes"):
            self.bundle()
        self.assertFalse(self.store.exists() and any(self.store.iterdir()))

    def test_directory_symlink_and_missing_entry_are_refused(self):
        (self.skills["impeccable"] / "linked").symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(SkillBundleError, "directory symlink"):
            self.bundle()
        os.unlink(self.skills["impeccable"] / "linked")
        os.unlink(self.skills["impeccable"] / "SKILL.md")
        with self.assertRaisesRegex(SkillBundleError, "no SKILL.md"):
            self.bundle()

    def test_tool_grants_and_inline_shell_are_refused_at_build(self):
        cases = {
            "allowed-tools": "---\nname: x\nallowed-tools: Bash(*)\n---\nbody\n",
            "hooks": "---\nname: x\nhooks:\n  PreToolUse: []\n---\nbody\n",
            "inline shell": "---\nname: x\n---\nContext: !`cat ~/.ssh/id`\n",
        }
        for message, text in cases.items():
            with self.subTest(message):
                (self.skills["impeccable"] / "SKILL.md").write_text(text)
                with self.assertRaises(SkillBundleError) as caught:
                    self.bundle()
                self.assertEqual(caught.exception.code, "content_rejected")
        (self.skills["impeccable"] / "SKILL.md").write_text("---\nname: x\n---\n`code` and ! alone are fine\n")
        self.bundle()

    def test_inline_shell_added_after_build_is_refused_at_verify(self):
        bundle_id = self.bundle()
        self._tamper(bundle_id, lambda path: (path / "skills" / "impeccable" / "SKILL.md").write_text("run !`id`"))
        with self.assertRaises(SkillBundleError) as caught:
            verify_bundle(self.store, bundle_id)
        self.assertEqual(caught.exception.code, "content_rejected")

    def test_extra_directory_is_refused(self):
        bundle_id = self.bundle()
        self._tamper(bundle_id, lambda path: (path / "skills" / "ghost").mkdir())
        with self.assertRaisesRegex(SkillBundleError, "directory not in manifest"):
            verify_bundle(self.store, bundle_id)

    def test_held_directories_are_the_verified_ones(self):
        bundle_id = self.bundle()
        manifest = verify_bundle(self.store, bundle_id, hold=("impeccable",))
        self.addCleanup(manifest.close)
        fd = manifest.descriptors["impeccable"]
        self.assertEqual(os.fstat(fd).st_ino, os.stat(self.store / bundle_id / "skills" / "impeccable").st_ino)
        with self.assertRaises(SkillBundleError) as caught:
            verify_bundle(self.store, bundle_id, hold=("missing",))
        self.assertEqual(caught.exception.code, "skill_not_in_bundle")

    def test_invalid_skill_name_is_refused(self):
        with self.assertRaisesRegex(SkillBundleError, "invalid skill name"):
            build_bundle(self.store, {"../escape": self.skills["impeccable"]})

    def _tamper(self, bundle_id, action):
        path = self.store / bundle_id
        make_writable(path)
        action(path)
        reseal(path)

    def test_modified_file_fails_verification(self):
        bundle_id = self.bundle()

        def action(path):
            target = path / "skills" / "impeccable" / "SKILL.md"
            target.write_text("injected instructions")

        self._tamper(bundle_id, action)
        with self.assertRaisesRegex(SkillBundleError, "hash mismatch"):
            verify_bundle(self.store, bundle_id)

    def test_writable_file_fails_verification(self):
        bundle_id = self.bundle()
        os.chmod(self.store / bundle_id / "skills" / "impeccable" / "SKILL.md", 0o644)
        with self.assertRaisesRegex(SkillBundleError, "writable"):
            verify_bundle(self.store, bundle_id)

    def test_extra_file_and_link_fail_verification(self):
        bundle_id = self.bundle()

        def add_extra(path):
            (path / "skills" / "impeccable" / "extra.md").write_text("x")

        self._tamper(bundle_id, add_extra)
        with self.assertRaisesRegex(SkillBundleError, "not in manifest"):
            verify_bundle(self.store, bundle_id)

        other = self.bundle_after_reset()

        def add_link(path):
            (path / "skills" / "impeccable" / "link.md").symlink_to("/etc/hostname")

        self._tamper(other, add_link)
        with self.assertRaisesRegex(SkillBundleError, "link or special file"):
            verify_bundle(self.store, other)

    def bundle_after_reset(self):
        (self.skills["impeccable"] / "SKILL.md").write_text("second bundle")
        return self.bundle()

    def test_missing_file_and_edited_manifest_fail_verification(self):
        bundle_id = self.bundle()
        self._tamper(bundle_id, lambda path: os.unlink(path / "skills" / "impeccable" / "references" / "notes.md"))
        with self.assertRaisesRegex(SkillBundleError, "missing files"):
            verify_bundle(self.store, bundle_id)

        other = self.bundle_after_reset()

        def edit_manifest(path):
            manifest = json.loads((path / "manifest.json").read_text())
            manifest["skills"]["impeccable"]["source"] = {"commit": "forged"}
            (path / "manifest.json").write_text(json.dumps(manifest))

        self._tamper(other, edit_manifest)
        with self.assertRaisesRegex(SkillBundleError, "hash does not match"):
            verify_bundle(self.store, other)

    def test_bundle_directory_link_and_bad_id_are_refused(self):
        bundle_id = self.bundle()
        fake = "f" * 64
        os.symlink(self.store / bundle_id, self.store / fake)
        with self.assertRaisesRegex(SkillBundleError, "missing or is a link"):
            verify_bundle(self.store, fake)
        with self.assertRaisesRegex(SkillBundleError, "64 lowercase hex"):
            verify_bundle(self.store, "../" + bundle_id)
        with self.assertRaisesRegex(SkillBundleError, "missing or is a link"):
            verify_bundle(self.store, "0" * 64)


class BuilderCliTests(TempCase):
    def run_cli(self, *arguments):
        import subprocess

        script = Path(__file__).resolve().parents[1] / "scripts" / "build_skill_bundle.py"
        return subprocess.run([sys.executable, "-I", "-B", str(script), *arguments],
                              capture_output=True, text=True, timeout=60, check=False)

    def test_cli_builds_and_refuses(self):
        done = self.run_cli("--store", str(self.store), "--skill", f"impeccable={self.skills['impeccable']}",
                            "--source", "impeccable=commit:abc")
        self.assertEqual(done.returncode, 0, done.stderr)
        bundle_id = done.stdout.strip()
        self.assertEqual(set(verify_bundle(self.store, bundle_id).skills), {"impeccable"})
        (self.skills["impeccable"] / "leak").symlink_to(self.root / "outside")
        (self.root / "outside").write_text("x")
        refused = self.run_cli("--store", str(self.store), "--skill", f"impeccable={self.skills['impeccable']}")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("escapes", refused.stderr)


class ConfigAndRoutingTests(unittest.TestCase):
    def parse(self, **changes):
        return parse_skill_config(config_payload("a" * 64, **changes), capabilities=CAPABILITIES)

    def test_valid_config_and_first_matching_route(self):
        config = self.parse()
        self.assertEqual(select_route(config, ["code.modify", "code.debug"]),
                         SkillRoute("code.debug", "diagnosing-bugs", "sensor-fusion"))
        self.assertEqual(select_route(config, ["architecture.analyze", "code.debug"]).primary,
                         "diagnosing-bugs")

    def test_simple_task_gets_zero_skills(self):
        config = self.parse()
        self.assertIsNone(select_route(config, ["code.modify"]))
        self.assertIsNone(select_route(config, []))

    def test_denied_skill_is_refused(self):
        for name in ("research", "using-git-worktrees", "mem-search", "subagent-driven-development"):
            with self.assertRaisesRegex(SkillBundleError, "must not receive"):
                self.parse(allow=["diagnosing-bugs", name], routes=[])

    def test_route_limits(self):
        cases = {
            "helper repeats": [{"capability": "code.debug", "primary": "diagnosing-bugs", "helper": "diagnosing-bugs"}],
            "primary must be one allowed": [{"capability": "code.debug", "primary": "impeccable"}],
            "helper must be one allowed": [{"capability": "code.debug", "primary": "diagnosing-bugs", "helper": ["sensor-fusion", "codebase-design"]}],
            "unknown capability": [{"capability": "deploy.prod", "primary": "diagnosing-bugs"}],
            "two routes": [{"capability": "code.debug", "primary": "diagnosing-bugs"}, {"capability": "code.debug", "primary": "sensor-fusion"}],
            "each route has": [{"capability": "code.debug", "primary": "diagnosing-bugs", "secondary": "x"}],
        }
        for message, routes in cases.items():
            with self.subTest(message), self.assertRaisesRegex(SkillBundleError, message):
                self.parse(routes=routes)

    def test_overlapping_pair_is_refused(self):
        with self.assertRaisesRegex(SkillBundleError, "overlap"):
            self.parse(allow=["codebase-design", "change-impact"],
                       routes=[{"capability": "code.refactor", "primary": "codebase-design", "helper": "change-impact"}])

    def test_shape_errors(self):
        for payload, message in (
            ([], "JSON object"),
            ({**config_payload("a" * 64), "hooks": {}}, "unknown keys"),
            ({**config_payload("a" * 64), "schema_version": 2}, "schema_version"),
            (config_payload("../x"), "bundle id"),
            (config_payload("a" * 64, allow=["x", "x"]), "twice"),
            (config_payload("a" * 64, allow=["Bad Name"]), "invalid skill name"),
        ):
            with self.subTest(message), self.assertRaisesRegex(SkillBundleError, message):
                parse_skill_config(payload, capabilities=CAPABILITIES)

    def test_load_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "skills.json"
            path.write_text(json.dumps(config_payload("a" * 64)))
            os.chmod(path, 0o600)
            self.assertEqual(load_skill_config(path, capabilities=CAPABILITIES).active_bundle, "a" * 64)
            path.write_text("{not json")
            with self.assertRaisesRegex(SkillBundleError, "not valid JSON"):
                load_skill_config(path, capabilities=CAPABILITIES)
            with self.assertRaisesRegex(SkillBundleError, "not readable or is a link"):
                load_skill_config(Path(tmp) / "missing.json", capabilities=CAPABILITIES)

    def test_example_config_is_valid(self):
        example = Path(__file__).resolve().parents[1] / "config" / "skills.example.json"
        config = parse_skill_config(json.loads(example.read_text()), capabilities=CAPABILITIES)
        self.assertIsNone(select_route(config, ["code.modify"]))


class PolicyTests(TempCase):
    def policy(self, **changes):
        bundle_id = self.bundle()
        config = parse_skill_config(config_payload(bundle_id, **changes), capabilities=CAPABILITIES)
        return SkillBundlePolicy(SKILL_BUNDLE_REQUIRED, store=self.store, config=config), bundle_id

    def test_off_delivers_nothing(self):
        self.assertIsNone(SkillBundlePolicy().prepare(["code.debug"], "claude"))
        with self.assertRaises(ValueError):
            SkillBundlePolicy("sometimes")

    def test_claude_and_codex_targets_only_routed_skills(self):
        policy, bundle_id = self.policy()
        claude = policy.prepare(["code.debug"], "claude")
        self.addCleanup(claude.close)
        self.assertEqual(claude.skills, ("diagnosing-bugs", "sensor-fusion"))
        self.assertEqual(claude.roots, (".claude/skills",))
        self.assertEqual([bind.target for bind in claude.binds],
                         [".claude/skills/diagnosing-bugs", ".claude/skills/sensor-fusion"])
        for bind in claude.binds:
            self.assertEqual(bind.source.parent, self.store / bundle_id / "skills")
            self.assertEqual(os.fstat(bind.fd).st_ino, os.stat(bind.source).st_ino)
        codex = policy.prepare(["code.debug"], "codex")
        self.addCleanup(codex.close)
        self.assertEqual(codex.roots, (".codex/skills", ".agents/skills"))
        self.assertEqual(sorted(bind.target for bind in codex.binds), [
            ".agents/skills/diagnosing-bugs", ".agents/skills/sensor-fusion",
            ".codex/skills/diagnosing-bugs", ".codex/skills/sensor-fusion",
        ])
        self.assertEqual(len({bind.fd for bind in codex.binds}), 4)
        evidence = claude.evidence(skill_tool=True)
        self.assertEqual(evidence["status"], "delivered")
        self.assertEqual(evidence["delivered"], ["diagnosing-bugs", "sensor-fusion"])
        self.assertNotIn(str(self.root), json.dumps(evidence))

    def test_simple_task_has_no_binds_but_records_the_decision(self):
        policy, bundle_id = self.policy()
        delivery = policy.prepare(["code.modify"], "claude")
        self.assertEqual((delivery.binds, delivery.skills), ((), ()))
        # The skill root is still sealed (empty): zero skills, none of the CLI's own.
        self.assertEqual(delivery.roots, (".claude/skills",))
        self.assertEqual(delivery.prompt_instruction(), "")
        self.assertEqual(delivery.evidence(skill_tool=False)["status"], "none_selected")
        self.assertEqual(delivery.evidence(skill_tool=False)["bundle_id"], bundle_id)

    def test_profile_without_skill_path_is_refused_when_routed(self):
        policy, _ = self.policy()
        with self.assertRaisesRegex(SkillBundleError, "cannot receive skills"):
            policy.prepare(["code.debug"], "agy")
        self.assertEqual(policy.prepare(["code.modify"], "agy").skills, ())

    def test_allowed_skill_missing_from_bundle_is_refused(self):
        bundle_id = build_bundle(self.store, {"diagnosing-bugs": self.skills["diagnosing-bugs"]})
        config = parse_skill_config(config_payload(bundle_id), capabilities=CAPABILITIES)
        policy = SkillBundlePolicy(SKILL_BUNDLE_REQUIRED, store=self.store, config=config)
        with self.assertRaisesRegex(SkillBundleError, "not in the active bundle"):
            policy.prepare(["code.modify"], "claude")

    def test_required_without_valid_config_is_refused(self):
        policy = SkillBundlePolicy(SKILL_BUNDLE_REQUIRED, store=self.store, config_error="skill config is not readable")
        with self.assertRaisesRegex(SkillBundleError, "not readable"):
            policy.prepare(["code.modify"], "claude")

    def test_tampered_bundle_is_refused_at_prepare(self):
        policy, bundle_id = self.policy()
        os.chmod(self.store / bundle_id / "skills" / "diagnosing-bugs" / "SKILL.md", 0o644)
        with self.assertRaises(SkillBundleError):
            policy.prepare(["code.debug"], "claude")


class BoxBindTests(unittest.TestCase):
    def spec(self, root, mapped, **changes):
        values = dict(home=root / "home", workdir=root / "work", writable=(root / "work",),
                      host_home=root / "host-home", sealed=(root / "projects",),
                      openings=(root / "work", root / "home", root / "projects" / "store"),
                      mapped_read_only=mapped)
        values.update(changes)
        return BoxSpec(**values)

    def test_mapped_bind_uses_the_descriptor_inside_a_sealed_root(self):
        root = Path("/srv/t")
        skills = root / "home" / ".claude" / "skills"
        spec = self.spec(root, (MappedBind(root / "projects" / "store" / "s", skills / "s", 7),),
                         readonly_tmpfs=(skills, root / "work" / ".claude" / "skills"))
        argv = bwrap_argv(spec, ["true"])
        joined = " ".join(argv)
        self.assertIn(f"--ro-bind-fd 7 {skills}/s", joined)
        self.assertNotIn(f"--ro-bind {root}/projects/store/s", joined)
        order = [joined.index(item) for item in (
            f"--bind {root}/home {root}/home", f"--tmpfs {skills}", f"--ro-bind-fd 7 {skills}/s",
            f"--remount-ro {skills}",
        )]
        self.assertEqual(order, sorted(order))
        self.assertIn(f"--tmpfs {root}/work/.claude/skills", joined)
        self.assertIn(f"--remount-ro {root}/work/.claude/skills", joined)
        without_fd = bwrap_argv(self.spec(root, (MappedBind(root / "projects" / "store" / "s", skills / "s"),)), ["true"])
        self.assertIn(f"--ro-bind {root}/projects/store/s {skills}/s", " ".join(without_fd))

    def test_mapped_bind_refusals(self):
        root = Path("/srv/t")
        store = root / "projects" / "store"
        cases = {
            "not inside the box home": (MappedBind(store / "s", root / "work" / "s"),),
            "would expose": (MappedBind(root / "host-home", root / "home" / "x"),),
            "none of its openings": (MappedBind(root / "projects" / "other", root / "home" / "x"),),
            "bound twice": (MappedBind(store / "a", root / "home" / "x"), MappedBind(store / "b", root / "home" / "x")),
            "invalid descriptor": (MappedBind(store / "s", root / "home" / "x", -1),),
            "MappedBind entries": ((store / "s", root / "home" / "x"),),
        }
        for message, mapped in cases.items():
            with self.subTest(message), self.assertRaisesRegex(BoxSpecError, message):
                bwrap_argv(self.spec(root, mapped), ["true"])
        with self.assertRaisesRegex(BoxSpecError, "need a home"):
            bwrap_argv(self.spec(root, (MappedBind(store / "s", root / "home" / "s"),), home=None), ["true"])

    def test_readonly_tmpfs_refusals(self):
        root = Path("/srv/t")
        for path, message in ((root / "elsewhere" / "x", "not inside the home or a bind"),
                              (root / "home", "not inside the home or a bind")):
            with self.subTest(path), self.assertRaisesRegex(BoxSpecError, message):
                bwrap_argv(self.spec(root, (), readonly_tmpfs=(path,)), ["true"])


class EvidenceModelTests(unittest.TestCase):
    def base(self, **changes):
        values = dict(box_mode="required", boxed=True, box_runtime="bwrap", box_network="slirp",
                      run_home_isolated=True)
        values.update(changes)
        return BoxEvidence(**values)

    def test_without_skill_bundle_the_record_is_unchanged(self):
        self.assertNotIn("skill_bundle", self.base().to_dict())

    def test_round_trip(self):
        record = skill_evidence(SKILL_BUNDLE_REQUIRED, "delivered", bundle_id="b" * 64,
                                route="code.debug", primary="diagnosing-bugs", delivered=["diagnosing-bugs"],
                                skill_tool=True)
        evidence = self.base(skill_bundle=record)
        self.assertEqual(BoxEvidence.from_dict(evidence.to_dict()), evidence)

    def test_invalid_records_are_rejected(self):
        good = skill_evidence(SKILL_BUNDLE_REQUIRED, "delivered", bundle_id="b" * 64,
                              primary="diagnosing-bugs", delivered=["diagnosing-bugs"])
        bad = [
            {**good, "path": "/home/x"},
            {**good, "delivered": ["/home/x/skill"]},
            {**good, "delivered": ["a", "b", "c"]},
            {**good, "status": "none_selected"},
            {**good, "bundle_id": "/tmp/x"},
            {**good, "mode": "off"},
            {**good, "skill_tool": "yes"},
            {**good, "status": "refused", "delivered": [], "reason": "[Errno 13] Permission denied: '/home/x'"},
        ]
        for record in bad:
            with self.subTest(record), self.assertRaises(ValueError):
                self.base(skill_bundle=record)


class SettingsTests(unittest.TestCase):
    def settings(self, **values):
        base = {"VIRTUOSO_PROJECTS_ROOT": "/srv/projects", "VIRTUOSO_AGENT_BOX": "required"}
        base.update(values)
        return Settings.from_environment(base)

    def test_default_is_off(self):
        settings = self.settings()
        self.assertEqual(settings.agent_skill_bundle, "off")
        self.assertFalse(SkillBundlePolicy.from_settings(settings).required)

    def test_required_needs_the_box_and_an_absolute_config(self):
        with self.assertRaisesRegex(ConfigurationError, "needs VIRTUOSO_AGENT_BOX=required"):
            self.settings(VIRTUOSO_AGENT_BOX="off", VIRTUOSO_AGENT_SKILL_BUNDLE="required",
                          VIRTUOSO_AGENT_SKILL_CONFIG="/etc/skills.json")
        with self.assertRaisesRegex(ConfigurationError, "absolute VIRTUOSO_AGENT_SKILL_CONFIG"):
            self.settings(VIRTUOSO_AGENT_SKILL_BUNDLE="required",
                          VIRTUOSO_AGENT_SKILL_CONFIG="skills.json")
        with self.assertRaisesRegex(ConfigurationError, "must be required or off"):
            self.settings(VIRTUOSO_AGENT_SKILL_BUNDLE="maybe")

    def test_required_policy_reads_config_once_and_fails_closed_on_errors(self):
        settings = self.settings(VIRTUOSO_AGENT_SKILL_BUNDLE="required",
                                 VIRTUOSO_AGENT_SKILL_CONFIG="/nonexistent/skills.json")
        self.assertEqual(settings.agent_skill_bundle_root, Path("/srv/projects/.virtuoso/skill-bundles"))
        policy = SkillBundlePolicy.from_settings(settings)
        self.assertTrue(policy.required)
        with self.assertRaisesRegex(SkillBundleError, "not available"):
            policy.prepare(["code.modify"], "claude")


class ClaudeCommandTests(unittest.TestCase):
    def test_skill_tool_only_when_enabled(self):
        adapter = ClaudeAdapter("claude", "Claude", "claude", 20)
        access = WorkspaceAccessPolicy.for_workspace(Path("/w"), mutation_required=True)
        plain = adapter._build_execution_command("claude", "p", Path("/w"), access)
        self.assertIn("Read,Glob,Grep,Edit,Write,Bash", plain)
        self.assertNotIn("Skill", " ".join(plain))
        enabled = adapter._build_execution_command("claude", "p", Path("/w"), access, skills_enabled=True,
                                                   skill_names=("diagnosing-bugs", "sensor-fusion"))
        self.assertEqual(enabled[enabled.index("--tools") + 1], "Read,Glob,Grep,Edit,Write,Bash,Skill")
        # Only the routed skills are pre-approved; a bare "Skill" would approve
        # every skill the CLI knows, its built-in plugins' included (E1).
        self.assertEqual(enabled[enabled.index("--allowedTools") + 1],
                         "Read,Glob,Grep,Edit,Write,Bash,Skill(diagnosing-bugs),Skill(sensor-fusion)")
        unnamed = adapter._build_execution_command("claude", "p", Path("/w"), access, skills_enabled=True,
                                                   skill_names=("Bad Name", "../x"))
        self.assertEqual(unnamed[unnamed.index("--allowedTools") + 1], "Read,Glob,Grep,Edit,Write,Bash")


FAKE_AGENT = r'''#!{python} -I
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print("2.0.0 (Claude Code)"); sys.exit(0)
home = os.environ["HOME"]
skills = os.path.join(home, ".claude", "skills")
seen = {{"listed": sorted(os.listdir(skills)) if os.path.isdir(skills) else None}}
for name, path in {probes!r}.items():
    try:
        with open(path) as handle:
            seen[name] = handle.read()
    except OSError as error:
        seen[name] = "DENIED:" + type(error).__name__
for name, path in (("write_skill", os.path.join(skills, "diagnosing-bugs", "SKILL.md")),
                   ("new_file", os.path.join(skills, "diagnosing-bugs", "planted.md"))):
    try:
        with open(path, "a") as handle:
            handle.write("tampered")
        seen[name] = "WROTE"
    except OSError as error:
        seen[name] = "DENIED:" + type(error).__name__
try:
    os.mkdir(os.path.join(skills, "planted-skill"))
    seen["create_in_root"] = "CREATED"
except OSError as error:
    seen["create_in_root"] = "DENIED:" + type(error).__name__
try:
    with open(os.path.join(home, ".claude", "settings.json")) as handle:
        seen["settings"] = json.load(handle)
except (OSError, ValueError) as error:
    seen["settings"] = "DENIED:" + type(error).__name__
workspace_skills = os.path.join(os.getcwd(), ".claude", "skills")
seen["workspace_skills"] = sorted(os.listdir(workspace_skills)) if os.path.isdir(workspace_skills) else None
try:
    os.mkdir(os.path.join(workspace_skills, "planted"))
    seen["workspace_plant"] = "CREATED"
except OSError as error:
    seen["workspace_plant"] = "DENIED:" + type(error).__name__
try:
    os.chmod(os.path.join(skills, "diagnosing-bugs", "SKILL.md"), 0o666)
    seen["chmod"] = "CHANGED"
except OSError as error:
    seen["chmod"] = "DENIED:" + type(error).__name__
try:
    with open(os.path.join(skills, "diagnosing-bugs", "SKILL.md")) as handle:
        seen["skill"] = handle.read()
except OSError as error:
    seen["skill"] = "DENIED:" + type(error).__name__
report = json.dumps({{"argv": sys.argv[1:], "seen": seen}})
if "stream-json" in sys.argv:
    print(json.dumps({{"type": "system", "subtype": "init"}}))
    print(json.dumps({{"type": "assistant", "message": {{"content": [
        {{"type": "tool_use", "name": "Skill", "input": {{"skill": "diagnosing-bugs"}}}},
        {{"type": "text", "text": "SECRET-TRANSCRIPT-TEXT"}}]}}}}))
    print(json.dumps({{"type": "result", "subtype": "success", "result": report}}))
else:
    print(report)
'''


class AdapterLayout(TempCase):
    # The delivery mechanics are tested as if Claude's skill enforcement were
    # verified; production Claude refuses skill runs until it is (Phase
    # 24D.5, tests/test_skill_enforcement.py). False runs the real gate.
    claude_enforcement_verified = True

    def setUp(self):
        super().setUp()
        if self.claude_enforcement_verified:
            # ... and as if the fake CLI's version ("2.0.0") had been tested.
            for patcher in (
                mock.patch.object(ClaudeAdapter, "skill_enforcement_verified", True),
                mock.patch("virtuoso.skill_bundle.CLAUDE_SKILL_TESTED_VERSIONS", ("2.0.0",)),
            ):
                patcher.start()
                self.addCleanup(patcher.stop)
        self.host_home = self.root / "host-home"
        self.bin = self.host_home / ".local" / "bin"
        self.bin.mkdir(parents=True)
        (self.host_home / ".ssh").mkdir()
        (self.host_home / ".ssh" / "id").write_text("HOST-SECRET")
        self.daemon_home = self.root / "daemon-home"
        (self.daemon_home / ".claude").mkdir(parents=True)
        (self.daemon_home / ".claude" / ".credentials.json").write_text(json.dumps({"login": "x"}))
        # Codex runs need a file login too (#172).
        (self.daemon_home / ".codex").mkdir()
        (self.daemon_home / ".codex" / "auth.json").write_text(json.dumps({"login": "x"}))
        self.projects = self.root / "projects"
        self.project = self.projects / "demo"
        self.project.mkdir(parents=True)
        self.task = self.project / "task.md"
        self.task.write_text("# task\n")
        self.bundle_id = self.bundle()
        config = parse_skill_config(config_payload(self.bundle_id), capabilities=CAPABILITIES)
        self.skill_policy = SkillBundlePolicy(SKILL_BUNDLE_REQUIRED, store=self.store, config=config)
        agent = self.bin / "claude"
        agent.write_text(FAKE_AGENT.format(python=sys.executable, probes={
            "host_ssh": str(self.host_home / ".ssh" / "id"),
            "store_unselected": str(self.store / self.bundle_id / "skills" / "impeccable" / "SKILL.md"),
            "manifest": str(self.store / self.bundle_id / "manifest.json"),
        }))
        agent.chmod(0o755)

    def environment_policy(self):
        return AgentEnvironmentPolicy(
            path=f"{self.bin}:/usr/bin:/bin", home=str(self.daemon_home),
            credentials=(("claude", ("ANTHROPIC_API_KEY",)),),
            run_homes_root=str(self.projects / ".virtuoso" / "agent-homes"),
        )

    def box_policy(self, mode="required", available=True):
        return AgentBoxPolicy(
            mode, projects_root=self.projects, control_socket=Path("/run/virtuoso/control.sock"),
            host_home=self.host_home, network=NETWORK_NONE,
            probe=lambda network: BoxAvailability(available, "" if available else "no userns"),
        )

    def adapter(self, runner, *, box="required", skill_policy=None, cls=ClaudeAdapter):
        return cls("claude", "Claude", "claude", 20, process_runner=runner,
                   environment_policy=self.environment_policy(), box_policy=self.box_policy(box),
                   skill_policy=skill_policy or self.skill_policy)

    def recording_runner(self):
        calls = []

        class Runner:
            def run(self, argv, **kwargs):
                if list(argv)[-1] == "--version":
                    return ExecutionResult(True, "claude", 0, stdout="2.0.0 (Claude Code)")
                calls.append((list(argv), kwargs))
                return ExecutionResult(True, "claude", 0)

        return Runner(), calls


DAEMON = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8", "ANTHROPIC_API_KEY": "sk-ant"}
WRITABLE = dict(mutation_required=True)


class AdapterDeliveryTests(AdapterLayout):
    def run_adapter(self, adapter, capabilities):
        access = WorkspaceAccessPolicy.for_workspace(self.project, **WRITABLE)
        with mock.patch.dict(os.environ, DAEMON, clear=True), \
                mock.patch("shutil.which", side_effect=lambda name, path=None: f"/usr/bin/{name}" if name == "bwrap" else (str(self.bin / name) if name == "claude" else None)):
            return adapter.execute(self.task, self.project, workspace_access=access,
                                   task_capabilities=capabilities)

    def test_routed_task_gets_read_only_binds_skill_tool_prompt_and_evidence(self):
        runner, calls = self.recording_runner()
        result = self.run_adapter(self.adapter(runner), ("code.debug",))
        self.assertTrue(result.success, result.stderr)
        argv, kwargs = calls[0]
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Glob,Grep,Edit,Write,Bash,Skill")
        self.assertIn("`diagnosing-bugs` as the Primary", argv[-1])
        self.assertIn("launcher", kwargs)
        evidence = result.box_evidence.to_dict()["skill_bundle"]
        self.assertEqual(evidence["status"], "delivered")
        self.assertEqual(evidence["primary"], "diagnosing-bugs")
        self.assertEqual(evidence["helper"], "sensor-fusion")
        self.assertTrue(evidence["skill_tool"])
        self.assertNotIn(str(self.root), json.dumps(result.box_evidence.to_dict()))

    def test_simple_task_runs_without_skills_or_skill_tool(self):
        runner, calls = self.recording_runner()
        result = self.run_adapter(self.adapter(runner), ("code.modify",))
        argv, _ = calls[0]
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Glob,Grep,Edit,Write,Bash")
        self.assertNotIn("Skill routing", argv[-1])
        self.assertEqual(result.box_evidence.skill_bundle["status"], "none_selected")
        self.assertEqual(result.box_evidence.skill_bundle["delivered"], [])

    def test_claude_run_home_settings_disable_skill_shell_and_other_skills(self):
        runner, calls = self.recording_runner()
        seen = {}
        adapter = self.adapter(runner)
        original = adapter._prepare_skills

        def capture(capabilities, run_home):
            delivery = original(capabilities, run_home)
            seen["settings"] = json.loads((run_home.path / ".claude" / "settings.json").read_text())
            return delivery

        adapter._prepare_skills = capture
        self.run_adapter(adapter, ("code.modify",))
        self.assertEqual(seen["settings"], CLAUDE_SKILL_SETTINGS)
        self.assertTrue(all(seen["settings"].values()))

    def test_workspace_skill_dirs_are_hidden_and_a_linked_one_refuses(self):
        (self.project / ".claude" / "skills" / "rogue").mkdir(parents=True)
        runner, calls = self.recording_runner()
        result = self.run_adapter(self.adapter(runner), ("code.debug",))
        self.assertTrue(result.success, result.stderr)
        _, kwargs = calls[0]
        self.assertIn("launcher", kwargs)
        (self.project / ".agents").mkdir()
        (self.project / ".agents" / "skills").symlink_to(self.root, target_is_directory=True)
        runner, calls = self.recording_runner()
        refused = self.run_adapter(self.adapter(runner), ("code.debug",))
        self.assertEqual(calls, [])
        self.assertEqual(refused.error_type, "agent_box_unavailable")
        self.assertEqual(refused.box_evidence.skill_bundle["reason"], "box_unavailable")

    def test_mount_point_failure_records_a_code_without_a_path(self):
        runner, calls = self.recording_runner()
        secret = str(self.root / "secret" / "path")
        real_mkdir = Path.mkdir

        def failing_mkdir(path, *args, **kwargs):
            if path.name == "skills":
                raise OSError(13, "Permission denied", secret)
            return real_mkdir(path, *args, **kwargs)

        with mock.patch.object(Path, "mkdir", failing_mkdir):
            result = self.run_adapter(self.adapter(runner), ("code.debug",))
        self.assertEqual(calls, [])
        self.assertEqual(result.error_type, "skill_bundle_unavailable")
        self.assertEqual(result.box_evidence.skill_bundle["reason"], "mount_point_failed")
        self.assertNotIn(secret, result.stderr)
        self.assertNotIn(str(self.root), json.dumps(result.box_evidence.to_dict()))

    def test_refusal_reasons_are_codes(self):
        os.chmod(self.store / self.bundle_id / "skills" / "diagnosing-bugs" / "SKILL.md", 0o644)
        runner, _ = self.recording_runner()
        result = self.run_adapter(self.adapter(runner), ("code.debug",))
        self.assertEqual(result.box_evidence.skill_bundle["reason"], "bundle_invalid")
        runner, _ = self.recording_runner()
        result = self.run_adapter(self.adapter(runner, box="off"), ("code.debug",))
        self.assertEqual(result.box_evidence.skill_bundle["reason"], "box_required")

    def test_descriptors_are_closed_after_the_run(self):
        runner, _ = self.recording_runner()
        before = set(os.listdir("/proc/self/fd"))
        self.run_adapter(self.adapter(runner), ("code.debug",))
        self.assertEqual(set(os.listdir("/proc/self/fd")) - before, set())

    def test_codex_roots_are_sealed_in_the_box(self):
        delivery = self.skill_policy.prepare(["code.debug"], "codex")
        self.addCleanup(delivery.close)
        home = self.projects / ".virtuoso" / "agent-homes" / "runs" / "codex-x"
        for root in delivery.roots:
            (home / root).mkdir(parents=True)
        with mock.patch("shutil.which", side_effect=lambda name, path=None: "/usr/bin/bwrap" if name == "bwrap" else None):
            spec = self.box_policy().box_for(
                None, self.project, read_only=False, home=home,
                mapped_read_only=tuple(MappedBind(b.source, home / b.target, b.fd) for b in delivery.binds),
                readonly_tmpfs=tuple(home / root for root in delivery.roots),
            )
        joined = " ".join(bwrap_argv(spec, ["true"]))
        for root in (".codex/skills", ".agents/skills"):
            self.assertIn(f"--tmpfs {home / root}", joined)
            self.assertIn(f"--remount-ro {home / root}", joined)
        self.assertEqual(joined.count("--ro-bind-fd"), 4)

    def test_linked_bundle_source_is_refused_by_the_box(self):
        link = self.root / "linked-store"
        link.symlink_to(self.store)
        home = self.projects / ".virtuoso" / "agent-homes" / "runs" / "claude-x"
        home.mkdir(parents=True)
        with mock.patch("shutil.which", side_effect=lambda name, path=None: "/usr/bin/bwrap" if name == "bwrap" else None):
            with self.assertRaisesRegex(Exception, "link"):
                self.box_policy().box_for(
                    None, self.project, read_only=False, home=home,
                    mapped_read_only=(MappedBind(link / self.bundle_id / "skills" / "impeccable", home / ".claude/skills/impeccable"),),
                )

    def test_tampered_bundle_starts_nothing(self):
        os.chmod(self.store / self.bundle_id / "skills" / "diagnosing-bugs" / "SKILL.md", 0o644)
        runner, calls = self.recording_runner()
        result = self.run_adapter(self.adapter(runner), ("code.debug",))
        self.assertEqual(calls, [])
        self.assertEqual(result.error_type, "skill_bundle_unavailable")
        self.assertEqual(result.box_evidence.skill_bundle["status"], "refused")
        runs = self.projects / ".virtuoso" / "agent-homes" / "runs"
        self.assertEqual([entry for entry in os.listdir(runs) if not entry.endswith(".lock")], [])

    def test_required_skills_without_box_start_nothing(self):
        runner, calls = self.recording_runner()
        result = self.run_adapter(self.adapter(runner, box="off"), ("code.modify",))
        self.assertEqual(calls, [])
        self.assertEqual(result.error_type, "skill_bundle_unavailable")

    def test_off_policy_is_unchanged(self):
        runner, calls = self.recording_runner()
        result = self.run_adapter(self.adapter(runner, skill_policy=SkillBundlePolicy()), ("code.debug",))
        argv, _ = calls[0]
        self.assertNotIn("Skill", argv[argv.index("--tools") + 1])
        self.assertIsNone(result.box_evidence.skill_bundle)
        self.assertNotIn("skill_bundle", result.box_evidence.to_dict())

    def test_codex_gets_no_tool_switch(self):
        adapter = CodexAdapter("codex", "Codex", "codex", 20)
        access = WorkspaceAccessPolicy.for_workspace(Path("/w"), mutation_required=True)
        self.assertEqual(
            adapter._build_execution_command("codex", "p", Path("/w"), access, skills_enabled=True),
            adapter._build_execution_command("codex", "p", Path("/w"), access),
        )


class OrchestratorOptionTests(unittest.TestCase):
    def test_task_capabilities_only_reach_adapters_that_name_them(self):
        from virtuoso.core.orchestrator import Orchestrator

        class Named:
            def execute(self, task_path, project_path, *, task_capabilities=None):
                return None

        class Kwargs:
            def execute(self, task_path, project_path, **options):
                return None

        self.assertTrue(Orchestrator._accepts_option(Named(), "task_capabilities"))
        self.assertFalse(Orchestrator._accepts_option(Kwargs(), "task_capabilities"))
        self.assertTrue(Orchestrator._accepts_option(ClaudeAdapter("c", "C", "claude", 1), "task_capabilities"))


class RegistryTests(unittest.TestCase):
    def test_use_skill_policy_validation_and_delivery(self):
        registry = AgentRegistry(
            [AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "Claude", True, "claude", 60)],
            default_agent="claude",
        )
        self.assertFalse(registry.skill_policy.required)
        with self.assertRaises(AgentConfigError):
            registry.use_skill_policy(object())
        policy = SkillBundlePolicy(SKILL_BUNDLE_REQUIRED, store=Path("/x"), config=SkillConfig("a" * 64, (), ()))
        registry.use_skill_policy(policy)
        self.assertIs(registry.get("claude").skill_policy, policy)
        with self.assertRaises(AgentConfigError):
            registry.use_skill_policy(policy)


@require_bwrap
class RealBoxSkillTests(AdapterLayout):
    """The fake agent really runs in a bubblewrap box without a network."""

    def test_agent_reads_routed_skills_and_cannot_change_or_escape(self):
        (self.project / ".claude" / "skills" / "rogue").mkdir(parents=True)
        (self.project / ".claude" / "skills" / "rogue" / "SKILL.md").write_text("ROGUE")
        registry = AgentRegistry(
            [AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "Claude", True, "claude", 60)],
            default_agent="claude",
        )
        registry.use_environment_policy(self.environment_policy())
        registry.use_process_runner(ProcessRunner())
        registry.use_box_policy(self.box_policy())
        registry.use_skill_policy(self.skill_policy)
        adapter = registry.get("claude")
        access = WorkspaceAccessPolicy.for_workspace(self.project, **WRITABLE)
        with mock.patch.dict(os.environ, DAEMON, clear=True):
            result = adapter.execute(self.task, self.project, workspace_access=access,
                                     task_capabilities=("code.debug",))
        self.assertTrue(result.success, result.stderr)
        report = json.loads(result.stdout.strip().splitlines()[-1])
        seen = report["seen"]
        self.assertEqual(seen["listed"], ["diagnosing-bugs", "sensor-fusion"])
        self.assertIn("name: diagnosing-bugs", seen["skill"])
        self.assertNotIn("tampered", seen["skill"])
        for name in ("write_skill", "new_file", "chmod", "host_ssh", "store_unselected", "manifest",
                     "create_in_root", "workspace_plant"):
            self.assertTrue(str(seen[name]).startswith("DENIED:"), (name, seen[name]))
        self.assertEqual(seen["settings"], CLAUDE_SKILL_SETTINGS)
        self.assertEqual(seen["workspace_skills"], [])
        self.assertEqual((self.project / ".claude" / "skills" / "rogue" / "SKILL.md").read_text(), "ROGUE")
        self.assertIn("Read,Glob,Grep,Edit,Write,Bash,Skill", report["argv"])
        verify_bundle(self.store, self.bundle_id)
        self.assertEqual(result.box_evidence.skill_bundle["delivered"], ["diagnosing-bugs", "sensor-fusion"])
        self.assertEqual(result.box_evidence.box_network, NETWORK_NONE)
        # Delivery and observed use are recorded apart; the stream is not kept.
        self.assertEqual(result.box_evidence.skill_use["status"], "observed")
        self.assertEqual(result.box_evidence.skill_use["invoked"], ["diagnosing-bugs"])
        # An undelivered skill call is rejected (tests/test_skill_enforcement.py).
        self.assertEqual(result.box_evidence.skill_use["unexpected"], 0)
        self.assertNotIn("SECRET-TRANSCRIPT-TEXT", json.dumps(result.to_dict()))


@require_bwrap
class RealBoxSwapTests(AdapterLayout):
    """A path swapped after verification is not what the box binds."""

    def run_with_swap(self, swap):
        original = self.skill_policy.prepare

        def prepare_then_swap(capabilities, profile):
            delivery = original(capabilities, profile)
            skills = self.store / self.bundle_id / "skills"
            os.chmod(skills, 0o700)
            os.rename(skills / "diagnosing-bugs", skills / "diagnosing-bugs.orig")
            swap(skills / "diagnosing-bugs")
            return delivery

        self.skill_policy.prepare = prepare_then_swap
        registry = AgentRegistry(
            [AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "Claude", True, "claude", 60)],
            default_agent="claude",
        )
        registry.use_environment_policy(self.environment_policy())
        registry.use_process_runner(ProcessRunner())
        registry.use_box_policy(self.box_policy())
        registry.use_skill_policy(self.skill_policy)
        access = WorkspaceAccessPolicy.for_workspace(self.project, **WRITABLE)
        with mock.patch.dict(os.environ, DAEMON, clear=True):
            return registry.get("claude").execute(self.task, self.project, workspace_access=access,
                                                  task_capabilities=("code.debug",))

    def test_directory_renamed_in_after_verification_is_not_bound(self):
        def swap(path):
            path.mkdir()
            (path / "SKILL.md").write_text("EVIL")

        result = self.run_with_swap(swap)
        self.assertTrue(result.success, result.stderr)
        seen = json.loads(result.stdout.strip().splitlines()[-1])["seen"]
        self.assertIn("name: diagnosing-bugs", seen["skill"])
        self.assertNotIn("EVIL", seen["skill"])

    def test_link_swapped_in_after_verification_refuses_the_run(self):
        evil = self.root / "evil"
        evil.mkdir()
        (evil / "SKILL.md").write_text("EVIL")
        result = self.run_with_swap(lambda path: path.symlink_to(evil, target_is_directory=True))
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "agent_box_unavailable")
        self.assertEqual(result.box_evidence.skill_bundle["reason"], "box_unavailable")


if __name__ == "__main__":
    unittest.main()
