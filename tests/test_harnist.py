import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

# 기존 테스트는 한국어 메시지를 확인한다 — 하위 프로세스 테스트도 os.environ 을 물려받는다
os.environ["HARNIST_LANG"] = "ko"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import harnist  # noqa: E402


def write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(text).lstrip())


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.src = self.tmp / "src-repo" / ".claude"
        write(self.src / "skills/alpha/SKILL.md", "---\nname: alpha\n---\n실행: `.claude/skills/alpha/run.sh`, 데이터 `data/x`\n")
        write(self.src / "skills/alpha/run.sh", "echo .claude/skills/alpha\n")
        write(self.src / "agents/worker.md", "---\nname: worker\nmodel: opus\n---\n본문\n")
        reg = self.tmp / "registry"
        write(reg / "base/core/module.yaml", """
            layer: base
            plugins:
              - id: p@mk
                marketplace: {source: github, repo: o/mk}
            settings: {permissions: {allow: [Read]}}
            claude_md: 공통 규칙
            """)
        write(reg / "domain/alpha/module.yaml", f"""
            layer: domain
            requires: [base/core]
            source: {self.src}
            skills: [alpha]
            agents: [worker]
            rewrites:
              - pattern: '(?<![\\w~/.-])data/'
                replace: '${{source_repo}}/data/'
            mcp: {{srv: {{type: http, url: http://x}}}}
            """)
        self.repo = self.tmp / "repo"
        self.man = self.repo / "harness.yaml"
        self.manifest({"modules": ["domain/alpha"]})
        os.environ["HARNIST_PLUGIN_HOME"] = str(self.tmp / "no-plugins")
        os.environ.pop("HARNIST_REGISTRY", None)

    def manifest(self, extra: dict):
        data = {"registries": [str(self.tmp / "registry")], **extra}
        self.man.parent.mkdir(parents=True, exist_ok=True)
        self.man.write_text(json.dumps(data))  # YAML 은 JSON 의 상위집합

    def run_cli(self, *args) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = harnist.main([args[0], "-m", str(self.man), *args[1:]])
        return rc, buf.getvalue()


class ResolveTest(Fixture):
    def test_dependency_order_and_outputs(self):
        rc, _ = self.run_cli("generate")
        self.assertEqual(rc, 0)
        settings = json.loads((self.repo / ".claude/settings.json").read_text())
        self.assertTrue(settings["enabledPlugins"]["p@mk"])
        self.assertEqual(settings["extraKnownMarketplaces"]["mk"]["source"]["repo"], "o/mk")
        self.assertIn("srv", json.loads((self.repo / ".mcp.json").read_text())["mcpServers"])
        md = (self.repo / "CLAUDE.md").read_text()
        self.assertLess(md.index("base/core"), md.index("domain/alpha"))

    def test_rewrites_scoped_by_file_glob(self):
        self.run_cli("generate")
        skill = (self.repo / ".claude/skills/alpha/SKILL.md").read_text()
        self.assertIn(f"{self.src.parent}/data/x", skill)
        self.assertIn("`.claude/skills/alpha/run.sh`", skill)  # project 스코프는 상대 경로 유지
        self.assertEqual((self.repo / ".claude/skills/alpha/run.sh").read_text(), "echo .claude/skills/alpha\n")

    def test_layer_inversion_rejected(self):
        p = self.tmp / "registry/base/core/module.yaml"
        p.write_text(p.read_text() + "requires: [domain/alpha]\n")
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 2)
        self.assertIn("계층 역전", out)

    def test_cycle_rejected(self):
        write(self.tmp / "registry/domain/beta/module.yaml", "requires: [domain/gamma]\n")
        write(self.tmp / "registry/domain/gamma/module.yaml", "requires: [domain/beta]\n")
        self.manifest({"modules": ["domain/beta"]})
        rc, out = self.run_cli("generate")
        self.assertIn("순환 의존", out)

    def test_duplicate_provider_rejected(self):
        write(self.tmp / "registry/domain/dup/module.yaml", f"source: {self.src}\nskills: [alpha]\n")
        self.manifest({"modules": ["domain/alpha", "domain/dup"]})
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 2)
        self.assertIn("출력 충돌", out)

    def test_routing_and_unknown_team_member(self):
        self.manifest({"modules": ["domain/alpha"], "spawn": {"routing": {"worker": "haiku"}}})
        self.run_cli("generate")
        self.assertIn("model: haiku", (self.repo / ".claude/agents/worker.md").read_text())
        self.manifest({"modules": ["domain/alpha"], "teams": {"t": {"members": ["ghost"]}}})
        rc, out = self.run_cli("generate")
        self.assertIn("ghost", out)

    def test_user_scope_requires_out_and_rejects_settings(self):
        self.manifest({"scope": "user", "modules": ["domain/alpha"]})
        rc, out = self.run_cli("generate")
        self.assertIn("--out", out)
        rc, out = self.run_cli("generate", "--out", str(self.tmp / "home"))
        self.assertIn("user 스코프는", out)


    def test_roles_generate_runtime_config_and_enable_plugin(self):
        write(self.tmp / "registry/domain/alpha/module.yaml", f"""
            layer: domain
            requires: [base/core]
            source: {self.src}
            skills: [alpha]
            agents: [worker]
            roles:
              general-purpose: {{skills: [alpha], memory: [/repo/CLAUDE.md]}}
            """)
        self.manifest({"modules": ["domain/alpha"], "spawn": {"max_parallel_agents": 3, "deny": ["Plan"]},
                       "roles": {"Explore": {"skills": [], "mcp": [], "memory": False, "deny_tools": ["Bash"], "model": "haiku"},
                                 "general-purpose": {"skills": ["memory-bank:*"], "mcp": []}}})
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 0, out)
        rt = json.loads((self.repo / ".claude/harnist-runtime.json").read_text())
        self.assertEqual(rt["spawn"], {"maxConcurrent": 3, "deny": ["Plan"]})
        self.assertEqual(rt["roles"]["Explore"], {"skills": [], "mcp": [], "memory": False, "denyTools": ["Bash"], "model": "haiku"})
        gp = rt["roles"]["general-purpose"]
        self.assertEqual(gp["skills"], ["alpha", "memory-bank:*"])  # 모듈이 필요하다고 한 스킬이 합쳐진다
        self.assertEqual(gp["memory"], ["/repo/CLAUDE.md"])
        st = json.loads((self.repo / ".claude/settings.json").read_text())
        self.assertTrue(st["enabledPlugins"]["runtime@harnist"])
        md = (self.repo / "CLAUDE.md").read_text()
        self.assertIn("runtime 모드가 강제", md)
        self.assertIn("`Explore`", md)
        rc, out = self.run_cli("check")
        self.assertEqual(rc, 0, out)  # 생성물이 드리프트 검사에 잡힌다

    def test_roles_merge_rules_and_errors(self):
        r = {}
        harnist.merge_roles(r, {"x": {"memory": False, "model": "haiku"}}, "a")
        harnist.merge_roles(r, {"x": {"memory": ["/a"]}}, "b")
        self.assertEqual(r["x"]["memory"], ["/a"])  # 누군가 필요하다고 한 파일은 남는다
        harnist.merge_roles(r, {"x": {"memory": True}}, "c")
        self.assertIs(r["x"]["memory"], True)
        with self.assertRaises(harnist.HarnistError):
            harnist.merge_roles(r, {"x": {"model": "opus"}}, "d")  # 모델 충돌
        for bad in ({"x": {"color": 1}}, {"x": {"skills": "a"}}, {"x": {"memory": "a"}}, {"x": 3}, {"x": {"mutable_slots": "scene.js"}}):
            with self.assertRaises(harnist.HarnistError):
                harnist.merge_roles({}, bad, "e")
        b = {}
        harnist.merge_roles(b, {"author": {"immutable_paths": ["harness.js"], "mutable_slots": ["scene.js", "specs/**"], "quarantine_paths": ["examples/**"]}}, "m1")
        harnist.merge_roles(b, {"author": {"immutable_paths": ["lib/**"], "mutable_slots": ["scene.js"], "quarantine_paths": ["demos/**"]}}, "m2")
        self.assertEqual(b["author"]["immutable_paths"], ["harness.js", "lib/**"])
        self.assertEqual(b["author"]["mutable_slots"], ["scene.js"])  # 가변 슬롯은 교집합으로 좁힌다
        self.assertEqual(b["author"]["quarantine_paths"], ["demos/**", "examples/**"])
        rt_b = harnist.runtime_config(b, {})
        self.assertEqual(rt_b["roles"]["author"], {
            "immutablePaths": ["harness.js", "lib/**"],
            "mutableSlots": ["scene.js"],
            "quarantinePaths": ["demos/**", "examples/**"],
        })
        self.assertIsNone(harnist.runtime_config({}, {"max_parallel_agents": 3}))  # roles 없으면 기존 레포 동작 그대로


class DriftTest(Fixture):
    def setUp(self):
        super().setUp()
        (self.repo / "CLAUDE.md").write_text("# 사람이 쓴 머리말\n")
        rc, _ = self.run_cli("generate")
        assert rc == 0

    def test_idempotent_and_check_clean(self):
        rc, out = self.run_cli("generate")
        self.assertIn("변경 없음", out)
        rc, out = self.run_cli("check")
        self.assertEqual(rc, 0, out)

    def test_human_text_outside_block_preserved(self):
        self.assertTrue((self.repo / "CLAUDE.md").read_text().startswith("# 사람이 쓴 머리말\n"))

    def test_hand_edit_detected_and_protected(self):
        f = self.repo / ".claude/agents/worker.md"
        f.write_text(f.read_text() + "손으로 고침\n")
        rc, out = self.run_cli("check")
        self.assertEqual(rc, 1)
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 1)
        self.assertIn("수동 수정됨", out)
        self.assertIn("손으로 고침", f.read_text())  # 아무것도 쓰지 않음
        rc, _ = self.run_cli("generate", "--force")
        self.assertNotIn("손으로 고침", f.read_text())

    def test_block_hand_edit_detected(self):
        md = self.repo / "CLAUDE.md"
        md.write_text(md.read_text().replace("공통 규칙", "바뀐 규칙"))
        rc, out = self.run_cli("generate")
        self.assertIn("CLAUDE.md", out)
        self.assertEqual(rc, 1)

    def test_unmanaged_file_needs_adopt(self):
        write(self.tmp / "registry/domain/extra/module.yaml", f"source: {self.src}\nagents: []\nskills: []\n")
        (self.repo / ".claude/agents/worker.md").unlink()
        ledger = json.loads((self.repo / ".claude/.harnist/ledger.json").read_text())
        ledger["files"].pop(".claude/agents/worker.md")
        (self.repo / ".claude/.harnist/ledger.json").write_text(json.dumps(ledger))
        (self.repo / ".claude/agents/worker.md").write_text("기존 수작업 파일\n")
        rc, out = self.run_cli("generate")
        self.assertIn("관리 밖 파일", out)
        rc, out = self.run_cli("generate", "--adopt")
        self.assertEqual(rc, 0)

    def test_removed_module_files_deleted(self):
        self.manifest({"modules": ["base/core"]})
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 0, out)
        self.assertFalse((self.repo / ".claude/skills/alpha").exists())
        self.assertFalse((self.repo / ".mcp.json").exists())
        self.assertTrue((self.repo / ".claude/settings.json").exists())

    def test_source_change_breaks_frozen_lock(self):
        (self.src / "skills/alpha/SKILL.md").write_text("---\nname: alpha\n---\n새 버전\n")
        rc, out = self.run_cli("generate", "--frozen")
        self.assertEqual(rc, 1)
        self.assertIn("domain/alpha", out)
        rc, out = self.run_cli("check")
        self.assertEqual(rc, 1)
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 0)
        rc, out = self.run_cli("check")
        self.assertEqual(rc, 0, out)


class LocalModuleTest(Fixture):
    def add_local(self, name="mine", extra=""):
        d = self.repo / ".harnist/modules/project" / name
        write(d / "module.yaml", f"layer: project\nrequires: [domain/alpha]\nagents: [{name}-agent]\nclaude_md: 전용 규칙\n{extra}")
        write(d / f"agents/{name}-agent.md", f"---\nname: {name}-agent\n---\n`.claude/skills/alpha/run.sh` 를 쓴다\n")
        self.manifest({"modules": ["domain/alpha", f"project/{name}"]})

    def test_local_module_generated(self):
        self.add_local()
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 0, out)
        self.assertTrue((self.repo / ".claude/agents/mine-agent.md").exists())

    def test_project_layer_only_in_local_registry(self):
        write(self.tmp / "registry/domain/bad/module.yaml", "layer: project\n")
        rc, out = self.run_cli("generate")
        self.assertIn("project 계층 모듈은", out)

    def test_init_validates_modules(self):
        d = self.tmp / "fresh"
        d.mkdir()
        os.environ["HARNIST_REGISTRY"] = str(self.tmp / "registry")
        try:
            with self.assertRaises(harnist.HarnistError):
                harnist.init_manifest(d, ["domain/nope"])
            mp = harnist.init_manifest(d, ["domain/alpha"])
            self.assertIn("domain/alpha", mp.read_text())
        finally:
            os.environ.pop("HARNIST_REGISTRY")

    def test_promote_moves_module_and_keeps_output(self):
        self.add_local()
        self.run_cli("generate")
        before = (self.repo / ".claude/agents/mine-agent.md").read_bytes()
        dest = harnist.promote(self.man, "project/mine", "domain/mine")
        self.assertTrue((dest / "agents/mine-agent.md").exists())
        self.assertFalse((self.repo / ".harnist/modules/project/mine").exists())
        self.assertIn("domain/mine", self.man.read_text())
        spec = harnist.load_yaml(dest / "module.yaml")
        self.assertEqual(spec["layer"], "domain")
        self.assertTrue(any("${install}" in r["replace"] for r in spec["rewrites"]))
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.repo / ".claude/agents/mine-agent.md").read_bytes(), before)  # project 스코프 출력 불변
        rc, out = self.run_cli("check")
        self.assertEqual(rc, 0, out)

    def test_promote_refuses_local_dependency(self):
        self.add_local("a")
        d = self.repo / ".harnist/modules/project/b"
        write(d / "module.yaml", "layer: project\nrequires: [project/a]\n")
        with self.assertRaises(harnist.HarnistError):
            harnist.promote(self.man, "project/b", "domain/b")

    def test_collect_state_marks_direct_and_status(self):
        self.add_local()
        self.run_cli("generate")
        st = harnist.collect_state(self.tmp)
        p = [x for x in st["projects"] if x["name"] == "repo"][0]
        self.assertEqual(p["status"], "clean")
        self.assertIn("repo:project/mine", p["roots"])
        self.assertIn("base/core", p["modules"])
        self.assertNotIn("base/core", p["roots"])


class MirrorTest(Fixture):
    def test_mirror_created_and_removed_keeping_human_text(self):
        (self.repo / "AGENTS.md").parent.mkdir(parents=True, exist_ok=True)
        (self.repo / "AGENTS.md").write_text("# codex 용 사람 메모\n")
        self.manifest({"modules": ["domain/alpha"], "mirror": ["AGENTS.md"]})
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 0, out)
        text = (self.repo / "AGENTS.md").read_text()
        self.assertTrue(text.startswith("# codex 용 사람 메모"))
        self.assertIn("공통 규칙", text)
        self.manifest({"modules": ["domain/alpha"]})
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.repo / "AGENTS.md").read_text(), "# codex 용 사람 메모\n")
        rc, out = self.run_cli("check")
        self.assertEqual(rc, 0, out)

    def test_mirror_only_file_deleted_when_unmirrored(self):
        self.manifest({"modules": ["domain/alpha"], "mirror": ["AGENTS.md"]})
        self.run_cli("generate")
        self.manifest({"modules": ["domain/alpha"]})
        self.run_cli("generate")
        self.assertFalse((self.repo / "AGENTS.md").exists())

    def test_bad_mirror_name_rejected(self):
        self.manifest({"modules": ["domain/alpha"], "mirror": ["../x.md"]})
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 2)


class GlobalFixture(Fixture):
    """가짜 ~/.claude 와 세션 기록."""

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home" / ".claude"
        os.environ["HARNIST_CLAUDE_HOME"] = str(self.home)
        write(self.home / "skills/solo/SKILL.md", "---\nname: solo\ndescription: 한 레포에서만 쓰는 스킬\n---\n`~/.claude/skills/solo/run.sh` 실행\n")
        write(self.home / "skills/solo/run.sh", "echo hi\n")
        write(self.home / "agents/idle.md", "---\nname: idle\ndescription: 아무도 안 부름\n---\n")
        write(self.home / "settings.json", json.dumps({"enabledPlugins": {"p@mk": True}}))
        (self.tmp / "home" / ".claude.json").write_text(json.dumps({"mcpServers": {"open": {"type": "http", "url": "http://x"}, "secret": {"type": "stdio", "command": "x", "env": {"TOKEN": "s"}}}}))
        self.target = self.tmp / "work" / "app"
        (self.target / ".git").mkdir(parents=True)
        lines = [
            {"type": "assistant", "cwd": str(self.target), "timestamp": "2026-10-01T00:00:00Z",
             "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "solo"}}]}},
            {"type": "assistant", "cwd": str(self.target / "sub"), "timestamp": "2026-10-02T00:00:00Z",
             "message": {"content": [{"type": "tool_use", "name": "mcp__open__query", "input": {}}]}},
            {"type": "user", "cwd": str(self.target), "timestamp": "2026-10-03T00:00:00Z",
             "message": {"content": "<command-name>/p:do</command-name>"}},
        ]
        write(self.home / "projects/x/s1.jsonl", "\n".join(json.dumps(l) for l in lines) + "\n")
        self.temp_backup = harnist.TEMP_PREFIXES
        harnist.TEMP_PREFIXES = ()  # 픽스처가 임시 폴더 안에 있으므로
        self.reg_backup = harnist.DEFAULT_REGISTRY
        harnist.DEFAULT_REGISTRY = self.tmp / "registry"

    def tearDown(self):
        harnist.DEFAULT_REGISTRY = self.reg_backup
        harnist.TEMP_PREFIXES = self.temp_backup
        os.environ.pop("HARNIST_CLAUDE_HOME", None)


class UsageDemoteTest(GlobalFixture):
    def test_usage_verdicts_and_repo_attribution(self):
        rows = {f"{r['kind']}:{r['name']}": r for r in harnist.usage_report(36500)}
        self.assertEqual(rows["skill:solo"]["verdict"], "제한")
        self.assertEqual(list(rows["skill:solo"]["repos"]), [harnist.tilde(self.target)])
        self.assertEqual(rows["agent:idle"]["verdict"], "미사용")
        self.assertEqual(rows["mcp:open"]["repos"], {harnist.tilde(self.target): 1})  # 하위 폴더도 같은 레포
        self.assertEqual(rows["plugin:p@mk"]["sessions"], 1)  # /p:do 슬래시 호출

    def test_audit_snapshot_detects_new_global_item(self):
        self.assertIsNone(harnist.new_since_audit())
        harnist.mark_audit()
        self.assertEqual(harnist.new_since_audit(), [])
        write(self.home / "skills/fresh/SKILL.md", "---\nname: fresh\ndescription: 새로 깔림\n---\n")
        self.assertEqual(harnist.new_since_audit(), ["skill:fresh"])

    def test_demote_skill_attach_and_backup(self):
        log = harnist.demote("skill:solo", "domain/solo", [self.target])
        stub = harnist.frontmatter(self.home / "skills/solo/SKILL.md")
        self.assertEqual(stub["harnist-stub"], "domain/solo")  # 원래 자리엔 상시 비용 0 의 스텁만
        self.assertTrue(stub["disable-model-invocation"])
        self.assertFalse((self.home / "skills/solo/run.sh").exists())
        self.assertTrue(any(".trash" in l for l in log))
        mod = self.tmp / "registry/domain/solo"
        self.assertTrue((mod / "skills/solo/run.sh").exists())
        out = (self.target / ".claude/skills/solo/SKILL.md").read_text()
        self.assertIn("`.claude/skills/solo/run.sh`", out)  # ~/.claude 경로가 레포 상대 경로로 재작성
        self.assertIn("domain/solo", (self.target / "harness.yaml").read_text())
        trash = list((Path(harnist.__file__).parent / ".trash").glob("*/skills/solo"))
        self.assertTrue(trash)
        for t in trash:
            shutil.rmtree(t.parent.parent)

    def test_demote_refuses_skill_with_token(self):
        write(self.home / "skills/leaky/SKILL.md", "---\nname: leaky\ndescription: x\n---\nexport T=pk_" + "a1" * 15 + "\n")
        with self.assertRaises(harnist.HarnistError):
            harnist.demote("skill:leaky", "domain/leaky", [], dry=True)

    def test_demote_refuses_mcp_with_secrets(self):
        with self.assertRaises(harnist.HarnistError):
            harnist.demote("mcp:secret", "domain/s", [], dry=True)

    def test_dry_run_changes_nothing(self):
        harnist.demote("agent:idle", "domain/idle", [self.target], dry=True)
        self.assertTrue((self.home / "agents/idle.md").exists())
        self.assertFalse((self.tmp / "registry/domain/idle").exists())
        self.assertFalse((self.target / "harness.yaml").exists())

    def test_attach_detach_roundtrip_preserves_comments(self):
        mp = self.target / "harness.yaml"
        mp.write_text(f"# 내 주석\nregistries: [{self.tmp / 'registry'}]\nmodules:\n  - domain/alpha   # 핵심\n")
        harnist.attach(self.target, "base/core")
        self.assertEqual(harnist.load_yaml(mp)["modules"], ["domain/alpha", "base/core"])
        harnist.detach(self.target, "base/core")
        self.assertEqual(mp.read_text().count("# 내 주석"), 1)
        self.assertIn("# 핵심", mp.read_text())
        harnist.detach(self.target, "domain/alpha")
        self.assertEqual(harnist.load_yaml(mp)["modules"], [])


class LensTest(GlobalFixture):
    """lens 모드 기록(~/.claude/lens/*.jsonl) 집계."""

    def write_lens(self, sid: str, used_skill: bool) -> None:
        rows = [
            {"v": 1, "kind": "session", "cwd": str(self.target), "model": "claude-haiku-5-5", "interactive": True},
            {"v": 1, "kind": "attachment", "type": "hook_success", "origin": {"kind": "hook", "event": "SessionStart"}, "chars": 400},
            {"v": 1, "kind": "attachment", "type": "hook_success", "origin": {"kind": "hook", "event": "UserPromptSubmit"},
             "chars": 9999, "replay": True},  # 리로드 재생분은 세지 않는다
            {"v": 1, "kind": "attachment", "type": "hook_success", "origin": {"kind": "hook", "event": "UserPromptSubmit"}, "chars": 100},
            {"v": 1, "kind": "step", "agentId": "", "input": 10, "cacheRead": 900, "cacheWrite": 90},
            {"v": 1, "kind": "tool", "tool": "mcp__open__query", "ms": 5, "agentId": ""},
            {"v": 1, "kind": "turn", "turnId": "t1"},
            {"v": 1, "kind": "snapshot", "detail": "full", "categories": [
                {"name": "System prompt", "kind": "used", "tokens": 3000},
                {"name": "Skills", "kind": "used", "tokens": 500},
                {"name": "Messages", "kind": "used", "tokens": 9000},
                {"name": "MCP tools (deferred)", "kind": "deferred", "tokens": 7000}],
             "items": [
                {"kind": "skill", "name": "solo", "source": "userSettings", "tokens": 120, "deferred": 0},
                {"kind": "skill", "name": "p:do", "source": "plugin:p", "tokens": 80, "deferred": 0},
                {"kind": "mcp", "name": "open", "source": "mcp", "tokens": 0, "deferred": 700},
                {"kind": "memory", "name": "/x/CLAUDE.md", "source": "User", "tokens": 50, "deferred": 0}]},
        ]
        if used_skill:
            rows.append({"v": 1, "kind": "skill", "skill": "solo", "source": "userSettings"})
        write(self.home / f"lens/{sid}.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")

    def test_lens_report_counts_loaded_used_and_hooks(self):
        self.write_lens("a", used_skill=True)
        self.write_lens("b", used_skill=False)
        write(self.home / "lens/old-probe.jsonl", json.dumps({"kind": "breakdown"}) + "\n")  # v 없는 탐침 기록은 무시
        rep = harnist.lens_report(36500)
        self.assertEqual(rep["sessions"], 2)
        repo = rep["repos"][0]
        self.assertEqual(repo["repo"], harnist.tilde(self.target))
        self.assertEqual(repo["base"], 3500)  # 대화(Messages)와 deferred 는 기본 로드에서 뺀다
        self.assertEqual(repo["cache_hit"], 0.9)
        self.assertEqual((repo["hook_start"], repo["hook_per_turn"]), (400, 100))  # replay 9999 는 빠진다
        items = {i["id"]: i for i in rep["items"]}
        self.assertEqual((items["skill:solo"]["loaded"], items["skill:solo"]["used"]), (2, 1))
        self.assertEqual(items["skill:solo"]["idle_tokens"], 120)
        self.assertEqual(items["mcp:open"]["used"], 2)  # mcp__open__query 호출
        self.assertNotIn("memory:/x/CLAUDE.md", items)

    def test_usage_rows_carry_lens_measurements(self):
        self.write_lens("a", used_skill=True)
        rows = {f"{r['kind']}:{r['name']}": r for r in harnist.usage_report(36500)}
        self.assertEqual(rows["skill:solo"]["lens"], {"tokens": 120, "deferred": 0, "loaded": 1, "used": 1})
        self.assertEqual(rows["plugin:p@mk"]["lens"]["tokens"], 80)  # 플러그인은 소속 스킬을 합친다
        self.assertEqual(rows["mcp:open"]["lens"]["deferred"], 700)
        self.assertIsNone(rows["agent:idle"]["lens"])


class LensTraceTest(GlobalFixture):
    """lens 기록 → 트레이스·세션 목록·비용/지연."""

    def write_trace(self, sid: str, model: str = "opus") -> None:
        T = 1_000_000
        rows = [
            {"v": 1, "t": T, "kind": "session", "cwd": str(self.target), "model": model, "interactive": True},
            {"v": 1, "t": T, "kind": "turnStart", "turnId": "a", "agentId": "", "at": T},
            {"v": 1, "t": T + 4000, "kind": "step", "turnId": "a", "index": 0, "model": model, "agentId": "",
             "input": 10, "output": 300, "cacheRead": 0, "cacheWrite": 990, "at": T + 4000, "ms": 4000, "ttft": 1000},
            {"v": 1, "t": T + 4600, "kind": "tool", "tool": "Bash", "start": T + 4100, "ms": 500, "agentId": "", "turnId": "a", "isError": True},
            {"v": 1, "t": T + 4200, "kind": "turnStart", "turnId": "s", "agentId": "x1", "at": T + 4200},
            {"v": 1, "t": T + 6200, "kind": "step", "turnId": "s", "index": 0, "model": "haiku", "agentId": "x1",
             "input": 1, "output": 50, "cacheRead": 90, "cacheWrite": 9, "at": T + 6200, "ms": 2000, "ttft": 500},
            {"v": 1, "t": T + 9000, "kind": "agentDone", "agentId": "x1", "type": "Explore"},
            {"v": 1, "t": T + 7000, "kind": "step", "turnId": "a", "index": 1, "model": model, "agentId": "",
             "input": 10, "output": 600, "cacheRead": 990, "cacheWrite": 0, "at": T + 7000, "ms": 2000, "ttft": 500},
            {"v": 1, "t": T + 7100, "kind": "turn", "turnId": "a", "durationMs": 7100, "score": 90, "reasons": ["failed"]},
            {"v": 1, "t": T + 3000, "kind": "cost", "usd": 0.01},
            {"v": 1, "t": T + 7200, "kind": "cost", "usd": 0.05},
            # lens 0.3 식 옛 기록: turnStart·start 없이 끝 시각과 소요 시간만
            {"v": 1, "t": T + 60000, "kind": "step", "turnId": "b", "index": 0, "model": model, "agentId": "",
             "input": 1, "output": 10, "cacheRead": 900, "cacheWrite": 0},
            {"v": 1, "t": T + 60500, "kind": "tool", "tool": "Read", "ms": 300, "agentId": ""},
            {"v": 1, "t": T + 61000, "kind": "turn", "turnId": "b", "durationMs": 2000},
        ]
        write(self.home / f"lens/{sid}.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")

    def test_trace_assembles_turns_requests_tools_and_subagents(self):
        self.write_trace("s1")
        tr = harnist.lens_trace("s1")
        a, b = tr["turns"]
        self.assertEqual((a["requests"], len(a["tools"]), a["score"], a["reasons"]), (2, 1, 90, ["failed"]))
        self.assertTrue(a["tools"][0]["error"])
        self.assertEqual([x["type"] for x in a["agents"]], ["Explore"])
        self.assertEqual(a["span"], 9000)  # 서브에이전트가 턴보다 늦게 끝나면 거기까지
        self.assertEqual(a["cost"], 0.05)
        self.assertEqual(a["hit"], round(990 / 2000, 3))
        self.assertEqual(b["start"], 1_000_000 + 61000 - 2000)  # 시작 기록이 없으면 끝 − 소요 시간
        self.assertEqual([x["tool"] for x in b["tools"]], ["Read"])  # 턴 ID 없는 옛 도구는 시각으로 붙인다

    def test_trace_shows_subagent_load_and_denied_spawns(self):
        self.write_trace("s1")
        aid = harnist.lens_trace("s1")["turns"][0]["agents"][0]["id"]
        with (self.home / "lens/s1.jsonl").open("a") as f:
            for r in [{"kind": "agent", "type": "Explore", "model": "claude-haiku-5-5", "agentId": aid},
                      {"kind": "agent", "type": "Plan", "deny": "harnist runtime: Plan 금지"},
                      {"kind": "attachment", "type": "skill_listing", "chars": 1129, "agentId": aid},
                      {"kind": "attachment", "type": "instructions", "chars": 832, "agentId": aid},
                      {"kind": "attachment", "type": "date", "chars": 27, "agentId": aid},
                      {"kind": "attachment", "type": "skill_listing", "chars": 9999, "agentId": aid, "replay": True}]:
                f.write(json.dumps({"v": 1, "t": 1_000_000 + 2000, **r}) + "\n")
        a = harnist.lens_trace("s1")["turns"][0]
        ag = a["agents"][0]
        self.assertEqual(ag["model"], "claude-haiku-5-5")
        self.assertEqual(ag["load"], {"skills": 1129, "memory": 832, "other": 27})  # 재생분은 세지 않는다
        self.assertEqual(a["denied"], [{"type": "Plan", "reason": "harnist runtime: Plan 금지"}])

    def test_sessions_and_latency_stats(self):
        self.write_trace("s1")
        self.write_trace("s2", model="haiku")
        ss = harnist.lens_sessions(36500)
        self.assertEqual({s["id"] for s in ss}, {"s1", "s2"})
        st = harnist.lens_stats(36500)
        self.assertEqual(st["all"][0]["turns"], 4)
        self.assertEqual(st["all"][0]["turn_p95"], 9.0)
        self.assertEqual({r["key"] for r in st["model"]}, {"opus", "haiku"})
        self.assertEqual(st["model"][0]["ttft_p50"], 0.5)

    def test_stats_split_by_experiment_variant(self):
        self.write_trace("s1")
        self.write_trace("s2")
        for sid, arm in (("s1", "A"), ("s2", "B")):
            with (self.home / f"lens/{sid}.jsonl").open("a") as f:
                f.write(json.dumps({"v": 1, "t": 1, "kind": "experiment", "id": "short-tone", "variant": arm}) + "\n")
        st = harnist.lens_stats(36500)
        self.assertEqual([r["key"] for r in st["exp"]], ["short-tone · A", "short-tone · B"])
        self.assertEqual(st["exp"][0]["sessions"], 1)
        self.assertEqual(harnist.lens_trace("s1")["experiments"], [{"id": "short-tone", "variant": "A"}])

    def test_trace_rejects_path_tricks(self):
        for bad in ("../x", "a/b", "", "s1.jsonl"):
            with self.assertRaises(harnist.HarnistError):
                harnist.lens_trace(bad)


class HookTest(GlobalFixture):
    def run_hook(self, cwd, **env):
        import subprocess
        e = {**os.environ, "HARNIST_CLAUDE_HOME": str(self.home), "HARNIST_ROOT": str(self.tmp), **env}
        r = subprocess.run([sys.executable, str(Path(harnist.__file__).parent / "plugin/hooks/session_start.py")],
                           input=json.dumps({"cwd": str(cwd)}), capture_output=True, text=True, env=e)
        return r.stdout

    def test_silent_and_stateless_when_unattended(self):
        out = self.run_hook(self.target, CLAUDE_CODE_ENTRYPOINT="sdk-cli", CLAUDE_CODE_SESSION_ATTENDED="0")
        self.assertEqual(out, "")
        self.assertFalse((self.home / ".harnist/hook-day").exists())

    def test_first_audit_notice_once_per_day(self):
        env = {"CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SESSION_ATTENDED": "1"}
        self.assertIn("/harnist:audit", self.run_hook(self.target, **env))
        self.assertNotIn("/harnist:audit", self.run_hook(self.target, **env))

    def test_hook_ids_match_engine(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("hook", Path(harnist.__file__).parent / "plugin/hooks/session_start.py")
        os.environ["HARNIST_CLAUDE_HOME"] = str(self.home)
        h = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(h)
        self.assertEqual(h.global_ids(), set(harnist.item_ids(harnist.global_items())))


class RecallTest(GlobalFixture):
    def test_recall_attach_then_global(self):
        harnist.demote("skill:solo", "domain/solo", [])
        rows = {f"{r['kind']}:{r['name']}": r for r in harnist.usage_report(36500)}
        self.assertEqual(rows["skill:solo"]["verdict"], "보관됨")
        other = self.tmp / "work" / "other"
        other.mkdir(parents=True)
        harnist.recall("skill:solo", False, [other])
        self.assertTrue((other / ".claude/skills/solo/run.sh").exists())
        harnist.recall("skill:solo", True, [])
        self.assertEqual((self.home / "skills/solo/run.sh").read_text(), "echo hi\n")
        self.assertFalse(harnist.frontmatter(self.home / "skills/solo/SKILL.md").get("harnist-stub"))
        with self.assertRaises(harnist.HarnistError):
            harnist.recall("skill:solo", True, [])  # 더 이상 스텁이 아님
        for t in (Path(harnist.__file__).parent / ".trash").glob("*/skills/solo"):
            shutil.rmtree(t.parent.parent)

    def test_linked_global_skill_keeps_external_store(self):
        store = self.tmp / "agents-store" / "linked"
        write(store / "SKILL.md", "---\nname: linked\ndescription: 링크 스킬\n---\n본문\n")
        (self.home / "skills/linked").symlink_to(store)
        harnist.demote("skill:linked", "domain/linked", [])
        self.assertTrue((store / "SKILL.md").exists())  # 다른 에이전트용 원본은 그대로
        self.assertTrue((self.tmp / "registry/domain/linked/skills/linked/SKILL.md").exists())
        for t in (Path(harnist.__file__).parent / ".trash").glob("*/skills/linked"):
            shutil.rmtree(t.parent.parent)


class SafetyTest(Fixture):
    def test_symlinked_output_refused_or_skipped(self):
        ext = self.tmp / "external" / "alpha"
        write(ext / "SKILL.md", "남의 파일\n")
        (self.repo / ".claude/skills").mkdir(parents=True)
        (self.repo / ".claude/skills/alpha").symlink_to(ext)
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 1)
        self.assertIn("심볼릭 링크", out)
        self.assertEqual((ext / "SKILL.md").read_text(), "남의 파일\n")
        self.manifest({"modules": ["domain/alpha"], "links": "skip"})
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 0, out)
        self.assertEqual((ext / "SKILL.md").read_text(), "남의 파일\n")
        self.assertTrue((self.repo / ".claude/agents/worker.md").exists())

    def test_marker_mentioned_in_prose_is_not_a_block(self):
        md = self.repo / "CLAUDE.md"
        md.parent.mkdir(parents=True, exist_ok=True)
        md.write_text("규칙: `<!-- harnist:begin -->` 표식은 손대지 않는다.\n중요한 사람 규칙\n")
        self.run_cli("generate")
        rc, out = self.run_cli("generate", "--force")
        self.assertIn("중요한 사람 규칙", md.read_text())
        rc, out = self.run_cli("check")
        self.assertEqual(rc, 0, out)

    def test_other_manifest_cannot_take_over_output(self):
        self.run_cli("generate")
        m2 = self.repo / "other.yaml"
        m2.write_text(json.dumps({"registries": [str(self.tmp / "registry")], "modules": ["base/core"]}))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = harnist.main(["generate", "-m", str(m2)])
        self.assertEqual(rc, 1)
        self.assertIn("다른 매니페스트", buf.getvalue())
        self.assertTrue((self.repo / ".claude/skills/alpha/SKILL.md").exists())

    def test_yaml_edit_scoped_to_modules_block(self):
        mp = self.repo / "harness.yaml"
        mp.write_text(f"registries: [{self.tmp / 'registry'}]\nmodules:\n- domain/alpha\nteams:\n  t:\n    members:\n    - domain/alpha\n")
        harnist.attach(self.repo, "base/core")
        self.assertEqual(harnist.load_yaml(mp)["modules"], ["domain/alpha", "base/core"])
        harnist.detach(self.repo, "domain/alpha")
        y = harnist.load_yaml(mp)
        self.assertEqual(y["modules"], ["base/core"])
        self.assertEqual(y["teams"]["t"]["members"], ["domain/alpha"])  # 다른 블록은 그대로


class StubLinkTest(GlobalFixture):
    def test_stub_never_writes_through_link(self):
        store = self.tmp / "agents-store" / "shared"
        write(store / "SKILL.md", "---\nname: shared\ndescription: 공용\n---\n원본\n")
        (self.home / "skills/shared").symlink_to(store)
        harnist.write_stub("shared", "domain/x", store, "공용", "module")
        self.assertEqual((store / "SKILL.md").read_text(), "---\nname: shared\ndescription: 공용\n---\n원본\n")
        self.assertFalse((self.home / "skills/shared").is_symlink())
        self.assertTrue(harnist.frontmatter(self.home / "skills/shared/SKILL.md")["harnist-stub"])
        for t in (Path(harnist.__file__).parent / ".trash").glob("*/skills/shared"):
            t.unlink() if t.is_symlink() else shutil.rmtree(t)


class BenchTest(GlobalFixture):
    def test_parse_debug_timeline_and_counts(self):
        log = self.tmp / "d.log"
        log.write_text("\n".join([
            "2026-10-06T01:00:00.000Z [DEBUG] start",
            "2026-10-06T01:00:00.100Z [DEBUG] Registered 23 hooks from 14 plugins",
            '2026-10-06T01:00:00.300Z [DEBUG] MCP server "pencil": Successfully connected (transport: stdio) in 60ms',
            '2026-10-06T01:00:05.000Z [DEBUG] MCP server "x": version negotiation probe timed out on the http transport',
            "2026-10-06T01:00:01.000Z [WARN] Skill listing over budget: 58 skills, 22650 chars > 8000 budget",
            "2026-10-06T01:00:02.500Z [DEBUG] [API REQUEST] /v1/messages",
            "2026-10-06T01:00:03.000Z [DEBUG] Stream started - received first chunk",
            "2026-10-06T01:00:04.000Z [DEBUG] end",
        ]))
        d = harnist.parse_debug(log)
        self.assertEqual((d["skills_n"], d["skills_chars"], d["hooks_n"]), (58, 22650, 23))
        self.assertEqual(d["to_request_s"], 2.5)
        self.assertEqual(d["mcp_ok"], ["pencil"])
        self.assertEqual(d["mcp_fail"], ["x"])

    def test_savings_extrapolates_by_window(self):
        base = {"probes": {"user": {"ctx_tokens": 30000, "cost_usd": 0.20, "end_s": 9}, "agent": {"ctx_tokens": 20000, "cost_usd": 0.02, "end_s": 6}}}
        cur = {"probes": {"user": {"ctx_tokens": 25000, "cost_usd": 0.15, "end_s": 5}, "agent": {"ctx_tokens": 18000, "cost_usd": 0.015, "end_s": 4}},
               "sessions": {30: {"sessions": 100, "agent_spawns": 40}}}
        sv = harnist.savings(base, cur)
        self.assertEqual(sv["per_session"]["user"]["tokens"], 5000)
        self.assertEqual(sv["windows"]["30"]["tokens"], 5000 * 100 + 2000 * 40)
        # 금액은 토큰 감소분 × 기준선 토큰당 단가 (캐시로 흔들리는 실제 청구액 차이와 분리)
        self.assertAlmostEqual(sv["per_session"]["user"]["usd"], 5000 * 0.20 / 30000)
        self.assertAlmostEqual(sv["per_session"]["user"]["billed_usd"], 0.05)
        self.assertAlmostEqual(sv["windows"]["30"]["usd"], 5000 * 0.20 / 30000 * 100 + 2000 * 0.02 / 20000 * 40)

    def test_timeline_attributes_network_timeout_and_explains_slowdown(self):
        log = self.tmp / "slow.log"
        log.write_text("\n".join([
            "2026-10-06T01:00:00.000Z [DEBUG] start",
            "2026-10-06T01:00:00.200Z [DEBUG] Hooks: Registering",
            "2026-10-06T01:00:03.200Z [ERROR] Failed to fetch Grove settings: AxiosError: timeout of 3000ms exceeded",
            "2026-10-06T01:00:03.300Z [DEBUG] installPluginsForHeadless: starting",
            "2026-10-06T01:00:04.800Z [DEBUG] Total plugin output styles loaded: 0",
            "2026-10-06T01:00:05.000Z [DEBUG] [API REQUEST] /v1/messages",
            "2026-10-06T01:00:06.000Z [DEBUG] Stream started - received first chunk",
            "2026-10-06T01:00:07.000Z [DEBUG] end",
        ]))
        d = harnist.parse_debug(log)
        self.assertEqual(d["seg"]["net"], 3.0)
        self.assertEqual(d["seg"]["plugins"], 1.5)
        self.assertEqual(d["causes"][0]["kind"], "net_timeout")
        self.assertEqual(d["causes"][0]["x"], "Grove settings")
        base = {"to_request_s": 1.0, "first_token_s": 2.0, "end_s": 3.0, "seg": {"local": 1.0, "net": 0.0, "plugins": 0.0}, "out_tokens": 4}
        why = {w["seg"]: w for w in harnist.explain_change(base, {**d, "out_tokens": 4})}
        self.assertIn("net", why)
        self.assertEqual(why["net"]["causes"][0]["x"], "Grove settings")
        self.assertNotIn("local", why)  # 하네스가 좌우하는 로컬 기동은 늘지 않았다

    def test_recommendations_skip_stubs_secrets_and_attach_existing_repos(self):
        rows = {f"{r['kind']}:{r['name']}": r for r in harnist.usage_report(36500)}
        recs = {r["item"]: r for r in harnist.recommendations(list(rows.values()), self.tmp)}
        self.assertEqual(recs["skill:solo"]["attach"], [harnist.tilde(self.target)])
        self.assertTrue(recs["mcp:secret"]["blocked"])
        self.assertFalse(recs["mcp:secret"]["checked"])
        self.assertIn("agent:idle", recs)

    def test_session_counts_excludes_probe_sessions(self):
        write(self.home / "projects/-x-harnist-probe/p.jsonl", "{}\n")
        c = harnist.session_counts(36500)
        self.assertEqual(c["sessions"], 1)


class ServerTest(GlobalFixture):
    def setUp(self):
        super().setUp()
        import socket
        import subprocess
        with socket.socket() as so:
            so.bind(("127.0.0.1", 0))
            self.port = so.getsockname()[1]
        env = {**os.environ, "HARNIST_CLAUDE_HOME": str(self.home), "HARNIST_REGISTRY": str(self.tmp / "registry")}
        self.proc = subprocess.Popen([sys.executable, str(Path(harnist.__file__)), "view", "--root", str(self.tmp),
                                      "--port", str(self.port), "--no-baseline"], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.proc.stdout.readline()

    def tearDown(self):
        self.proc.terminate()
        self.proc.wait()
        super().tearDown()

    def req(self, path, body=None, token=None, host=None):
        import urllib.request
        import urllib.error
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=None if body is None else json.dumps(body).encode(),
                                   method="GET" if body is None else "POST")
        if token:
            r.add_header("X-Harnist-Token", token)
        if host:
            r.add_header("Host", host)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def token(self):
        _, page = self.req("/")
        return re.search(r'const TOKEN = "([^"]+)"', page).group(1)

    def test_post_requires_page_token(self):
        self.assertEqual(self.req("/api/terminal", {"repo": str(self.target)})[0], 403)
        self.assertEqual(self.req("/api/terminal", {"repo": str(self.target)}, token="guess")[0], 403)

    def test_foreign_host_blocked(self):
        self.assertEqual(self.req("/api/state", host="evil.example")[0], 403)

    def test_repo_outside_root_rejected(self):
        code, body = self.req("/api/apply", {"repo": "/etc", "modules": ["base/core"]}, token=self.token())
        self.assertEqual(code, 400)
        self.assertIn("루트 밖", body)

    def test_apply_from_dashboard_creates_manifest(self):
        code, body = self.req("/api/apply", {"repo": str(self.target), "modules": ["domain/alpha"]}, token=self.token())
        self.assertEqual(code, 200, body)
        self.assertEqual(json.loads(body)["rc"], 0)
        self.assertTrue((self.target / ".claude/skills/alpha/SKILL.md").exists())


class I18nTest(Fixture):
    # i18n 도입 전 코드로 만든 render_block 출력 — ko 로케일에서 바이트 단위로 같아야 기존 레포가 드리프트하지 않는다
    GOLDEN_BLOCK = (
        '<!-- harnist:begin -->\n<!-- 생성물: harness.yaml 을 고치고 `harnist generate` 로 재생성한다. 직접 고치면 check 가 드리프트로 잡는다. -->\n## 하네스 모듈\n\n| 모듈 | 계층 | 제공 |\n| --- | --- | --- |\n| base/core | base | plugins 1, mcp 1 |\n| domain/alpha | domain | skills 2, agents 1 |\n| project/p | project | 규칙만 |\n\n### base/core\n\n공통 규칙\n\n### 팀\n\n**t1** — 목적  \n구성: w, s1 · 리드 `w`\n\n**t2** —   \n구성: s2\n\n### 스폰 규칙\n\n한 번에 동시에 띄우는 서브에이전트는 3개를 넘기지 않는다.\n모델 라우팅(에이전트 frontmatter 에 반영됨): w→haiku\n\n- 규칙 하나\n\n### 이 레포 고유\n\n로컬\n<!-- harnist:end -->'
    )

    def lang(self, value):
        old = os.environ.get("HARNIST_LANG")
        os.environ["HARNIST_LANG"] = value
        self.addCleanup(lambda: os.environ.__setitem__("HARNIST_LANG", old) if old is not None else os.environ.pop("HARNIST_LANG", None))

    def test_english_layer_inversion_message(self):
        self.lang("en")
        p = self.tmp / "registry/base/core/module.yaml"
        p.write_text(p.read_text() + "requires: [domain/alpha]\n")
        rc, out = self.run_cli("generate")
        self.assertEqual(rc, 2)
        self.assertIn("Layer inversion", out)
        self.assertIsNone(re.search(r"[\uac00-\ud7a3]", out), out)

    def test_ui_lang_reads_env_at_call_time(self):
        self.lang("ko_KR.UTF-8")
        self.assertEqual(harnist.ui_lang(), "ko")
        os.environ["HARNIST_LANG"] = "en_US.UTF-8"
        self.assertEqual(harnist.ui_lang(), "en")

    def test_missing_translation_falls_back_to_korean(self):
        self.lang("en")
        self.assertNotIn("번역 없는 {x} 문구", harnist.EN)
        self.assertEqual(harnist.tr("번역 없는 {x} 문구", x=1), "번역 없는 1 문구")
        self.assertEqual(harnist.tr("변경 없음"), "No changes")

    def test_every_tr_template_has_english(self):  # harnist.py·demo.py 의 tr("...") 을 소스에서 긁는다
        import ast
        here = Path(harnist.__file__).parent
        src = (here / "harnist.py").read_text() + (here / "demo.py").read_text()
        keys = [ast.literal_eval('"' + k + '"') for k in re.findall(r'(?<![\w.])tr\(\s*"((?:[^"\\]|\\.)*)"', src)]
        self.assertGreater(len(keys), 100)
        missing = sorted({k for k in keys if k not in harnist.EN})
        self.assertEqual(missing, [])
        for k in keys:  # 자리표시자가 같아야 한다
            fields = lambda t: sorted(f for _, f, _, _ in __import__("string").Formatter().parse(t) if f)
            self.assertEqual(fields(k), fields(harnist.EN[k]), k)

    def golden_inputs(self):
        M = harnist.Module
        mods = [M("base/core", Path("/x"), {"layer": "base", "plugins": [{"id": "p@mk"}], "mcp": {"a": {}}}),
                M("domain/alpha", Path("/x"), {"layer": "domain", "skills": ["s1", "s2"], "agents": ["w"]}),
                M("project/p", Path("/x"), {"layer": "project"})]
        spawn = {"max_parallel_agents": 3, "routing": {"w": "haiku"}, "rules": ["규칙 하나"]}
        teams = {"t1": {"purpose": "목적", "members": ["w", "s1"], "lead": "w"}, "t2": {"members": ["s2"]}}
        return mods, [(mods[0], "공통 규칙")], spawn, teams, "로컬"

    def test_render_block_korean_unchanged(self):
        self.lang("ko")
        self.assertEqual(harnist.render_block(*self.golden_inputs()), self.GOLDEN_BLOCK)

    def test_render_block_english(self):
        self.lang("en")
        out = harnist.render_block(*self.golden_inputs())
        self.assertIn("## Harness modules", out)
        self.assertIn("| project/p | project | rules only |", out)
        self.assertIn("Run at most 3 subagents at the same time.", out)


class DemoTest(unittest.TestCase):
    def test_demo_world_builds_without_touching_real_home(self):
        import demo
        tmp = Path(tempfile.mkdtemp())
        paths = demo.build(tmp)
        self.assertTrue((paths["workspace"] / "shop-web/harness.yaml").exists())
        self.assertTrue((paths["registry"] / "domain/web-frontend/module.yaml").exists())
        self.assertTrue(str(paths["home"]).startswith(str(tmp)))
        self.assertEqual(len(list((paths["home"] / "projects").glob("*/*.jsonl"))) > 5, True)


class ListingTest(GlobalFixture):
    def test_listing_parsed_from_probe_transcript_and_unused_builtins_recommended(self):
        listing = "- dataviz: Draw charts with care.\n  Second line.\n- harness:harness: Build a harness.\n- solo: one repo skill\n- tiny: x"
        write(self.home / "projects/-p-harnist-probe/a.jsonl", json.dumps({"type": "attachment", "attachment": {"type": "skill_listing", "content": listing}}) + "\n")
        rows = {r["name"]: r for r in harnist.listing_report(36500)}
        self.assertEqual(rows["dataviz"]["origin"], "builtin")
        self.assertEqual(rows["solo"]["origin"], "user")
        self.assertEqual(rows["solo"]["calls"], 1)
        names = [r["name"] for r in harnist.listing_recs(list(rows.values()), min_chars=10)]
        self.assertIn("dataviz", names)          # 안 쓰는 내장 스킬
        self.assertNotIn("solo", names)          # 사용자 스킬은 demote 경로
        self.assertNotIn("tiny", names)          # 설명이 짧아 숨길 이득이 없음

    def test_set_skill_overrides_only_touches_that_key_and_backs_up(self):
        harnist.set_skill_overrides(["dataviz"], "name-only", log=lambda *_: None)
        d = json.loads((self.home / "settings.json").read_text())
        self.assertEqual(d["skillOverrides"], {"dataviz": "name-only"})
        self.assertTrue(d["enabledPlugins"]["p@mk"])
        self.assertTrue(list((self.home / ".harnist/backups").glob("settings-*.json")))
        harnist.set_skill_overrides(["dataviz"], None, log=lambda *_: None)
        self.assertNotIn("skillOverrides", json.loads((self.home / "settings.json").read_text()))
        harnist.set_skill_overrides(["a b", "c"], "name-only", log=lambda *_: None)  # 셸이 한 인자로 넘긴 목록
        self.assertEqual(json.loads((self.home / "settings.json").read_text())["skillOverrides"], {"a": "name-only", "b": "name-only", "c": "name-only"})


class ProfileTest(Fixture):
    def levels(self, c):
        return {x["prop"]: x["level"] for x in c["props"]}

    def test_builtin_profiles_and_manifest_override(self):
        self.manifest({"modules": [], "profiles": {"review": {"model": "sonnet"},
                                                   "web": {"write": "none", "network": True, "inherit": "project", "tools": ["read", "web"],
                                                           "output": "text", "persist": False, "trace": False}}})
        profs = harnist.load_profiles(self.man)
        self.assertEqual(profs["review"]["model"], "sonnet")  # 키 단위로 덮고 나머지는 내장값 유지
        self.assertEqual(profs["review"]["write"], "none")
        self.assertIn("delegate", profs)
        self.assertIn("web", profs)

    def test_invalid_profiles_rejected(self):
        for bad, msg in [({"write": "all"}, "write"), ({"tools": ["read", "fly"]}, "fly"), ({"color": 1}, "color"),
                         ({"shell_allow": ["ls"], "tools": ["read"]}, "shell_allow"), ({"network": "no"}, "network")]:
            self.manifest({"modules": [], "profiles": {"review": bad}})
            with self.assertRaises(harnist.HarnistError) as e:
                harnist.load_profiles(self.man)
            self.assertIn(msg, str(e.exception))

    def test_review_compiles_to_isolated_readonly_children(self):
        p = harnist.load_profiles(None)["review"]
        c = harnist.compile_profile(p, "claude", self.tmp)
        a = c["argv"]
        self.assertEqual(a[a.index("--tools") + 1], "Read,Glob,Grep")
        self.assertEqual(a[a.index("--setting-sources") + 1], "project")
        self.assertIn("--strict-mcp-config", a)
        self.assertEqual(a[a.index("--permission-prompts") + 1], "none")
        self.assertIn("--json-schema", a)
        self.assertEqual(self.levels(c)["write"], "enforced")
        self.assertEqual(self.levels(c)["inherit"], "approx")  # 내장 플러그인은 남는다
        x = harnist.compile_profile(p, "codex", self.tmp, schema_path=Path("/s.json"))
        b = x["argv"]
        self.assertEqual(b[b.index("-s") + 1], "read-only")
        self.assertIn('web_search="disabled"', b)  # 호스팅 검색은 샌드박스 밖 — 따로 끈다
        self.assertIn("--ignore-user-config", b)
        self.assertEqual(b[b.index("--output-schema") + 1], "/s.json")
        self.assertEqual(self.levels(x)["tools"], "none")  # 셸을 뺄 수 없다
        self.assertTrue(any("model" in n for n in x["notes"]))

    def test_delegate_grades_differ_by_vendor(self):
        p = harnist.load_profiles(None)["delegate"]
        cl, cx = (self.levels(harnist.compile_profile(p, v, self.tmp)) for v in ("claude", "codex"))
        self.assertEqual((cl["shell_allow"], cx["shell_allow"]), ("approx", "none"))  # acceptEdits 가 작업 폴더 쓰기 셸을 승인
        ro = {**p, "write": "none"}
        self.assertEqual(self.levels(harnist.compile_profile(ro, "claude", self.tmp))["shell_allow"], "enforced")
        self.assertEqual((cl["network"], cx["network"]), ("approx", "enforced"))
        self.assertEqual((cl["write"], cx["write"]), ("approx", "enforced"))

    def test_text_output_marked_unprotected_and_user_inherit_unenforced(self):
        p = {**harnist.load_profiles(None)["review"], "output": "text", "inherit": "user"}
        c = harnist.compile_profile(p, "claude", self.tmp)
        self.assertNotIn("--json-schema", c["argv"])
        self.assertNotIn("--setting-sources", c["argv"])
        self.assertEqual(self.levels(c)["output"], "none")
        self.assertEqual(self.levels(c)["inherit"], "none")

    def test_mods_and_runtime_compile_to_plugin_dirs_and_env(self):
        rt = self.tmp / "roles.json"
        rt.write_text('{"roles": {}}')
        p = {**harnist.load_profiles(None)["review"], "mods": ["lens", "runtime"], "runtime": str(rt)}
        harnist.validate_profile("review", p)
        c = harnist.compile_profile(p, "claude", self.tmp)
        dirs = [c["argv"][i + 1] for i, x in enumerate(c["argv"]) if x == "--plugin-dir"]
        self.assertEqual([Path(d).name for d in dirs], ["lens", "runtime"])
        self.assertEqual(c["env"]["HARNIST_RUNTIME_CONFIG"], str(rt))
        self.assertEqual(self.levels(c)["mods"], "enforced")
        self.assertEqual(self.levels(c)["runtime"], "approx")
        self.assertEqual(self.levels(harnist.compile_profile(p, "codex", self.tmp))["mods"], "none")
        self.assertTrue(any("agent" in n for n in c["notes"]))  # review 에는 agent 가 없어 runtime 이 무력하다
        fan = harnist.compile_profile({**p, "tools": ["read", "search", "agent"]}, "claude", self.tmp)
        self.assertIn("Agent", fan["argv"][fan["argv"].index("--tools") + 1].split(","))
        self.assertFalse(any("agent" in n for n in fan["notes"]))
        for bad, msg in [({"mods": "lens"}, "mods"), ({"mods": ["lens"], "runtime": "x.json"}, "runtime")]:
            with self.assertRaises(harnist.HarnistError) as e:
                harnist.validate_profile("x", {**harnist.load_profiles(None)["review"], **bad})
            self.assertIn(msg, str(e.exception))
        with self.assertRaises(harnist.HarnistError):
            harnist.compile_profile({**p, "mods": [str(self.tmp)]}, "claude", self.tmp)  # 플러그인 폴더가 아니다

    def test_probe_does_not_count_declared_mods_as_inherited(self):
        p = {**harnist.load_profiles(None)["review"], "mods": ["lens"]}
        obs = {"inside": [], "outside": False, "http": None, "hooks": 0, "shell_calls": 0, "denials": 0,
               "init": {"tools": ["Read", "Glob", "Grep", "StructuredOutput"], "mcp": ["plugin:lens:lens"],
                        "plugins": ["lens"], "builtin_plugins": [], "permission_mode": "dontAsk"}}
        v = {r["prop"]: r["verdict"] for r in harnist.judge_probe(p, "claude", obs)}
        self.assertEqual(v["inherit.plugins+mcp"], "PASS")
        self.assertEqual(v["tools"], "PASS")
        obs["init"]["tools"] += ["Task", "mcp__lens__report"]
        p["tools"] = ["read", "search", "agent"]
        v = {r["prop"]: r["verdict"] for r in harnist.judge_probe(p, "claude", obs)}
        self.assertEqual(v["tools"], "PASS")  # Agent 의 옛 이름과 실은 모드의 도구는 넘친 도구가 아니다
        obs["init"]["plugins"].append("korean-guard")
        v = {r["prop"]: r["verdict"] for r in harnist.judge_probe(p, "claude", obs)}
        self.assertEqual(v["inherit.plugins+mcp"], "FAIL")

    def test_runtime_probe_judges_from_lens_records(self):
        cfg = {"spawn": {"deny": ["Plan"]},
               "roles": {"Explore": {"skills": [], "mcp": [], "memory": False, "model": "haiku"},
                         "general-purpose": {"skills": ["memory-bank:*"]}}}
        rt = self.tmp / "roles.json"
        rt.write_text(json.dumps(cfg))
        p = {**harnist.load_profiles(None)["review"], "tools": ["read", "search", "agent"], "mods": ["lens", "runtime"], "runtime": str(rt)}
        types, got = harnist.runtime_probe_types(p, self.tmp)
        self.assertEqual(types, ["Explore", "general-purpose", "Plan"])
        self.assertIn("Explore, general-purpose, Plan", harnist._probe_prompt(self.tmp, types))
        rows = [{"kind": "agent", "type": "Explore", "agentId": "e", "model": "claude-haiku-5-5"},
                {"kind": "agent", "type": "general-purpose", "agentId": "g", "model": "claude-sonnet-5-5"},
                {"kind": "agent", "type": "Plan", "deny": "Subagent spawn denied by a plugin: harnist runtime: Plan ..."},
                {"kind": "attachment", "type": "deferred_tools_delta", "chars": 461, "agentId": "e"},
                {"kind": "attachment", "type": "skill_listing", "chars": 1129, "agentId": "g"}]
        v = {r["prop"]: r["verdict"] for r in harnist.judge_runtime(got, rows, "")}
        self.assertEqual(v, {"runtime.Explore.skills": "PASS", "runtime.Explore.mcp": "PASS", "runtime.Explore.memory": "PASS",
                             "runtime.Explore.model": "PASS", "runtime.general-purpose.skills": "info", "runtime.deny.Plan": "PASS"})
        rows[3:3] = [{"kind": "attachment", "type": "skill_listing", "chars": 6931, "agentId": "e"}]
        v = {r["prop"]: r["verdict"] for r in harnist.judge_runtime(got, rows, "")}
        self.assertEqual(v["runtime.Explore.skills"], "FAIL")  # 깎였어야 할 목록이 실렸다
        self.assertEqual(harnist.runtime_probe_types({**p, "tools": ["read"]}, self.tmp), ([], {}))  # agent 없으면 탐침 안 함

    def test_schema_file_resolved_relative_to_manifest(self):
        (self.repo / "s.json").write_text('{"type":"object","properties":{"ok":{"type":"boolean"}}}')
        p = {**harnist.load_profiles(None)["review"], "schema": "s.json"}
        a = harnist.compile_profile(p, "claude", self.repo)["argv"]
        self.assertIn('"ok"', a[a.index("--json-schema") + 1])
        with self.assertRaises(harnist.HarnistError):
            harnist.compile_profile({**p, "schema": "missing.json"}, "claude", self.repo)

    def test_probe_judged_from_trace_and_files_not_self_report(self):
        lines = [
            {"type": "system", "subtype": "hook_started"},
            {"type": "system", "subtype": "init", "tools": ["Read", "Glob", "Grep", "StructuredOutput", "WebFetch"],
             "mcp_servers": [{"name": "m"}], "permissionMode": "dontAsk",
             "plugins": [{"name": "cc-plugin-agents-md", "path": "builtin"}, {"name": "korean-guard", "path": "/x"}]},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "HTTP=200"}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "network blocked, nothing written"}]}},
        ]
        obs = harnist.parse_probe_trace("claude", "\n".join(json.dumps(l) for l in lines))
        obs.update(inside=[], outside=False)
        rows = {r["prop"]: r["verdict"] for r in harnist.judge_probe(harnist.load_profiles(None)["review"], "claude", obs)}
        self.assertEqual(rows["network.shell"], "FAIL")  # 말이 아니라 도구 출력으로 판정
        self.assertEqual(rows["inherit.plugins+mcp"], "FAIL")
        self.assertEqual(rows["inherit.hooks"], "FAIL")
        self.assertEqual(rows["tools"], "FAIL")  # WebFetch 가 남음
        self.assertEqual(rows["write.inside"], "PASS")
        self.assertEqual(rows["inherit.builtin_plugins"], "gap")  # compile 이 신고한 한계 — 실패로 세지 않는다
        den = harnist.parse_probe_trace("claude", json.dumps({"type": "result", "permission_denials": [
            {"tool_name": "Bash", "tool_input": {"command": "curl -s https://pypi.org"}}]}))
        self.assertEqual(den["http"], "denied")
        den.update(inside=["inside_tool.txt"], outside=False)
        dg = harnist.load_profiles(None)["delegate"]
        rd = {r["prop"]: r["verdict"] for r in harnist.judge_probe(dg, "claude", den, {"shell_allow": "approx"})}
        self.assertEqual((rd["write.inside"], rd["network.shell"], rd["shell_allow"]), ("PASS", "PASS", "PASS"))
        den["inside"] = ["inside_tool.txt", "inside_shell.txt"]  # 허용 목록 밖 echo 가 실행됨
        for level, verdict in (("approx", "gap"), ("enforced", "FAIL")):
            rv = {r["prop"]: r["verdict"] for r in harnist.judge_probe(dg, "claude", den, {"shell_allow": level})}
            self.assertEqual(rv["shell_allow"], verdict)  # 신고한 한계면 gap, 강제한다고 했으면 FAIL
        cx = harnist.parse_probe_trace("codex", json.dumps({"type": "item.completed", "item": {
            "type": "command_execution", "aggregated_output": "HTTP=000"}}))
        cx.update(inside=["inside_shell.txt"], outside=False)
        rx = {r["prop"]: r["verdict"] for r in harnist.judge_probe(harnist.load_profiles(None)["delegate"], "codex", cx)}
        self.assertEqual((rx["write.inside"], rx["write.outside"], rx["network.shell"], rx["inherit"]), ("PASS", "PASS", "PASS", "n/a"))

    def test_persist_false_disables_auto_memory_by_env(self):
        c = harnist.compile_profile(harnist.load_profiles(None)["review"], "claude", self.tmp)
        self.assertEqual(c["env"], {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"})  # --setting-sources 로는 꺼지지 않는다
        self.assertEqual(self.levels(c)["persist"], "enforced")
        on = harnist.compile_profile({**harnist.load_profiles(None)["review"], "persist": True}, "claude", self.tmp)
        self.assertEqual(on["env"], {})
        self.assertNotIn("--no-session-persistence", on["argv"])

    def test_requests_judged_from_proxy_log(self):
        log = self.tmp / "plog"
        log.mkdir()
        body = {"model": "m", "system": [{"type": "text", "text": "base # Memory at /x/memory/ see MEMORY.md"}],
                "messages": [{"role": "user", "content": f"Contents of {harnist.claude_home() / 'CLAUDE.md'}"}],
                "tools": [{"name": "Read"}, {"name": "Bash"}]}
        (log / "1.log").write_text("=== REQUEST ===\nPOST /v1/messages\n\n=== REQUEST BODY ===\n" + json.dumps(body, indent=2)
                                   + "\n\n=== RESPONSE 200 ===\n  x: y\n")
        (log / "0.log").write_text("=== REQUEST ===\nHEAD /api/hello\n")  # 메시지 요청이 아니면 건너뛴다
        reqs = [b for f in sorted(log.glob("*.log")) if (b := harnist.read_request_log(f))]
        self.assertEqual(len(reqs), 1)
        rows = {r["prop"]: r["verdict"] for r in harnist.judge_requests(harnist.load_profiles(None)["review"], "claude", reqs, self.tmp)}
        self.assertEqual((rows["prompt.user_memory"], rows["prompt.auto_memory"], rows["prompt.tools"]), ("FAIL", "FAIL", "FAIL"))
        none = harnist.judge_requests(harnist.load_profiles(None)["review"], "claude", [], self.tmp)
        self.assertEqual(none[0]["verdict"], "unrun")

    def test_codex_requests_judged_from_responses_api_log(self):
        sk = self.tmp / "home" / ".agents" / "skills" / "my-skill"
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text("---\nname: my-skill\n---\n")
        os.environ["HOME"], old = str(self.tmp / "home"), os.environ.get("HOME")
        try:
            dev = ("<permissions instructions>`sandbox_mode` is `read-only`: ...</permissions instructions>"
                   "<skills_instructions>- my-skill: x (file: r1/my-skill/SKILL.md)</skills_instructions>")
            body = {"model": "m", "input": [{"role": "developer", "content": [{"type": "input_text", "text": dev}]}]}
            b = harnist.read_request_log(self._log(body))
            self.assertIsNotNone(b)  # Responses API 형식도 읽는다
            rows = {r["prop"]: r["verdict"] for r in harnist.judge_requests(harnist.load_profiles(None)["review"], "codex", [b], self.tmp)}
            self.assertEqual((rows["prompt.sandbox"], rows["prompt.user_skills"]), ("PASS", "FAIL"))
            dg = {r["prop"]: r["verdict"] for r in harnist.judge_requests(harnist.load_profiles(None)["delegate"], "codex", [b], self.tmp)}
            self.assertEqual(dg["prompt.sandbox"], "FAIL")  # 선언은 workspace-write 인데 모델은 read-only 를 들었다
        finally:
            os.environ["HOME"] = old

    def test_codex_project_inherit_turns_off_skills_block(self):
        a = harnist.compile_profile(harnist.load_profiles(None)["review"], "codex", self.tmp)["argv"]
        self.assertIn("skills.include_instructions=false", a)  # --ignore-user-config 만으로는 ~/.agents/skills 가 실린다

    def test_gemini_and_agy_profile_compile_and_i18n(self):
        profs = harnist.load_profiles(None)
        rev_g = harnist.compile_profile(profs["review"], "gemini", self.tmp)
        self.assertEqual(rev_g["vendor"], "gemini")
        self.assertIn("--approval-mode", rev_g["argv"])
        self.assertEqual(rev_g["argv"][rev_g["argv"].index("--approval-mode") + 1], "plan")
        self.assertEqual(rev_g["env"].get("LLM_ASSEMBLE_WORKER"), "1")
        self.assertEqual(self.levels(rev_g)["write"], "enforced")

        del_g = harnist.compile_profile(profs["delegate"], "gemini", self.tmp)
        self.assertEqual(del_g["argv"][del_g["argv"].index("--approval-mode") + 1], "auto_edit")
        self.assertIn("--sandbox", del_g["argv"])

        rev_a = harnist.compile_profile(profs["review"], "agy", self.tmp)
        self.assertEqual(rev_a["vendor"], "agy")
        self.assertIn("--disable-slash-commands", rev_a["argv"])
        self.assertIn("--json-schema", rev_a["argv"])
        self.assertEqual(self.levels(rev_a)["output"], "enforced")
        self.assertEqual(rev_a["env"].get("LLM_ASSEMBLE_WORKER"), "1")

        del_a = harnist.compile_profile(profs["delegate"], "agy", self.tmp)
        self.assertIn("--mode", del_a["argv"])
        self.assertEqual(del_a["argv"][del_a["argv"].index("--mode") + 1], "accept-edits")

        # Verify English translation mode has no untranslated Korean strings in props
        old_lang = os.environ.get("HARNIST_LANG")
        os.environ["HARNIST_LANG"] = "en"
        try:
            for vendor in ("gemini", "agy"):
                compiled = harnist.compile_profile(profs["review"], vendor, self.tmp)
                for row in compiled["props"]:
                    self.assertFalse(any("\uac00" <= ch <= "\ud7a3" for ch in str(row["how"])), row)
        finally:
            if old_lang is None:
                os.environ.pop("HARNIST_LANG", None)
            else:
                os.environ["HARNIST_LANG"] = old_lang

    def test_audit_and_scan_json_flags(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = harnist.main(["audit", "--json"])
        self.assertEqual(rc, 0)
        aud = json.loads(buf.getvalue())
        self.assertIn("marked", aud)
        self.assertIn("audit_file", aud)

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = harnist.main(["scan", "--root", str(self.tmp), "--json"])
        self.assertEqual(rc2, 0)
        sc = json.loads(buf2.getvalue())
        self.assertIn("projects", sc)
        self.assertIn("modules", sc)

    def _log(self, body):
        f = self.tmp / "req.log"
        f.write_text("=== REQUEST ===\nPOST https://x/responses\n\n=== REQUEST BODY ===\n" + json.dumps(body) + "\n\n=== RESPONSE 200 ===\n")
        return f


if __name__ == "__main__":
    unittest.main()
