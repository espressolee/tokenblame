"""Focused tests. For a staged overlay set TB_SOURCE to the read-only package root."""
from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import random
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = Path(tempfile.gettempdir()).resolve()
if __name__ == "__main__":
    sys.path.insert(0, os.environ.get("TB_SOURCE", str(ROOT)))
    import tokenblame
    tokenblame.__path__.insert(0, str(ROOT / "tokenblame"))

from tokenblame.patch_match import (
    apply_4agent_hooks as apply, compute_commit_patch_id as compute,
    match_rewritten_receipts as match, plan_4agent_hooks as plan,
)
from tokenblame.provenance import record_hook_invocation

PROVIDERS = {
    "claude": (".claude/settings.json", "PostToolUse", "Stop"),
    "gemini_cli": (".gemini/settings.json", "AfterTool", "AfterAgent"),
    "codex": (".codex/hooks.json", "PostToolUse", "Stop"),
    "antigravity": (".gemini/config/hooks.json", "PostToolUse", "Stop"),
}
OLD, NEW, PID = "a"*40, "b"*40, "c"*40
ROW = dict(commit_oid=OLD, patch_id=PID, session_id="s", provider="claude")
LIVE = dict(oid=NEW, patch_id=PID)


class Isolated(unittest.TestCase):
    def setUp(self):
        if SCRATCH.is_symlink():
            self.fail("scratch must be private")
        SCRATCH.mkdir(mode=0o700, exist_ok=True)
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=SCRATCH))).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), TMPDIR=str(self.home)))


class Provenance(Isolated):
    def test_real_history(self):
        repo = self.home / "work"
        repo.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   XDG_CONFIG_HOME=str(self.home), GIT_TERMINAL_PROMPT="0")

        def git(*args):
            return subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
                                   "-c", "core.hooksPath=" + os.devnull, "-C", str(repo), *args],
                                  env=env, capture_output=True, check=True, text=True).stdout.strip()

        def add(name):
            (repo / name).write_text(name + "\n", encoding="utf-8")
            git("add", name)
            return git("commit", "-m", name)

        git("init", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.invalid")
        add("base")
        git("switch", "-c", "topic")
        stdout = add("feature")
        v1 = git("rev-parse", "HEAD")
        spool = self.home / "private" / "spool.jsonl"
        payload = dict(cwd=str(repo), session_id="s", tool_input={"command": "git commit -m feature"},
                       tool_response={"exit_code": 0, "stdout": stdout})
        receipt, = record_hook_invocation(json.dumps(payload), "claude", spool_path=spool)
        self.assertEqual(receipt["commit_oid"], v1)
        self.assertFalse(receipt["ambiguous"])
        self.assertEqual(stat.S_IMODE(spool.stat().st_mode), 0o600)
        with patch.dict(os.environ, GIT_DIR=str(self.home / "wrong")):
            pid = compute(repo, v1)
        self.assertRegex(pid, r"^[a-f0-9]{40}$")
        receipt["patch_id"] = pid
        git("commit", "--amend", "-m", "new message")
        amended = git("rev-parse", "HEAD")
        git("switch", "main")
        add("unrelated")
        git("switch", "topic")
        git("rebase", "main")
        v2 = git("rev-parse", "HEAD")
        self.assertEqual(len({v1, amended, v2}), 3)
        self.assertNotIn(v1, git("rev-list", "HEAD").splitlines())
        for oid in (amended, v2):
            self.assertEqual(compute(repo, oid), pid)
            result = match([receipt], [{"commit_oid": oid, "patch_id": pid}], set())
            row, = result["matches"]
            self.assertEqual((row["commit_oid"], row["tier"], row["outcome"]),
                             (oid, "PATCH_ID_HOOK", "PATCH_ID_OUTCOME"))
            self.assertEqual(row["original_oid"], v1)
        git("switch", "-c", "pick", "main")
        git("cherry-pick", v1)
        self.assertEqual(compute(repo, git("rev-parse", "HEAD")), pid)
        git("switch", "main")
        git("merge", "--no-ff", "topic", "-m", "merge")
        self.assertIsNone(compute(repo, git("rev-parse", "HEAD")))
        git("commit", "--allow-empty", "-m", "empty")
        for bad in (git("rev-parse", "HEAD"), "f"*40, "--help", git("rev-parse", "HEAD:base")):
            self.assertIsNone(compute(repo, bad))
        self.assertEqual(git("status", "--porcelain"), "")

    def test_collisions(self):
        for rows, commits, reason in [
            ([ROW, dict(ROW, session_id="t")], [LIVE], "ambiguous_patch_id_sessions"),
            ([ROW, dict(ROW, provider="codex")], [LIVE], "ambiguous_patch_id_sessions"),
            ([ROW], [LIVE, dict(LIVE, oid="d"*40)], "ambiguous_patch_id_commits"),
        ]:
            result = match(rows, commits, set())
            self.assertEqual(result["matches"], [])
            self.assertIn(reason, {item["reason"] for item in result["demotions"]})
        self.assertEqual(len(match([ROW, ROW], [LIVE, LIVE], set())["matches"]), 1)

    def test_inconsistent_live_row(self):
        other = "e"*40
        result = match([ROW, dict(ROW, session_id="other", commit_oid="d"*40, patch_id=other)],
                       [LIVE, dict(LIVE, patch_id=other)], set())
        self.assertEqual(result["matches"], [])
        self.assertIn("conflicting_live_patch_ids", {d["reason"] for d in result["demotions"]})

    def test_exact_and_invalid(self):
        for rows, live, exact in [
            ([ROW], [LIVE], {"s"}), ([ROW], [LIVE, {"oid": OLD}], set()),
            ([ROW, dict(ROW, commit_oid=NEW, session_id="t")], [LIVE], {"t"}),
            ([ROW, dict(ROW, session_id="t")], [LIVE], {"t"}),
            ([dict(ROW, ambiguous=True)], [LIVE], set()),
            ([dict(ROW, oid_source="recency_single")], [LIVE], set()),
            ([dict(ROW, repo_root="/one")], [dict(LIVE, repo_root="/two")], set()),
        ]:
            self.assertFalse(match(rows, live, exact)["matches"])
        for bad in ("", None, "bad", "0"*40):
            self.assertFalse(match([dict(ROW, patch_id=bad)], [dict(LIVE, patch_id=bad)], set())["matches"])


class Seatbelt(Isolated):
    @contextmanager
    def containers(self, allowed, local):
        # Map only the first accessible directory into the disposable home.
        # Subsequent opens, links and writes use real directory descriptors.
        real_open, real_lstat, real_mkdir = os.open, os.lstat, os.mkdir
        denied = set()

        def restricted(name, *args, **kwargs):
            if (name in ("private", "Users") and "dir_fd" in kwargs) or name == "/private/var":
                denied.add(name)
                raise PermissionError(1, "Operation not permitted", name)
            if name in ("tmp", "var") and "dir_fd" in kwargs:
                raise OSError("untranslated alias")
            if os.path.isabs(name) and name != "/":
                self.assertEqual(name, allowed)
                name = local
            return real_open(name, *args, **kwargs)

        def info(name, *args, **kwargs):
            if name in ("/private", "/private/var", "/Users"):
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_uid=0)
            if name in ("/tmp", "/var"):
                return SimpleNamespace(st_mode=stat.S_IFLNK, st_uid=0)
            return real_lstat(local if name == allowed else name, *args, **kwargs)

        def mkdir(name, *args, **kwargs):
            if os.path.isabs(name):
                self.assertEqual(name, allowed)
                name = local
            return real_mkdir(name, *args, **kwargs)

        with (patch("os.open", restricted), patch("os.lstat", info),
              patch("os.mkdir", mkdir), patch("os.uname", return_value=SimpleNamespace(sysname="Darwin")),
              patch("os.path.islink", side_effect=lambda p: p in ("/tmp", "/var")),
              patch("os.readlink", side_effect=lambda p: "private" + p)):
            yield denied

    def test_intermediate_containers(self):
        from tokenblame import cli
        for allowed, home, expected in [
            ("/private/tmp", "/tmp/person", {"private"}),
            ("/private/var/folders", "/private/var/folders/person", {"private", "/private/var"}),
            ("/Users/person", "/Users/person", {"Users"}),
        ]:
            local = self.home / Path(allowed).name
            with self.subTest(home=home), self.containers(allowed, local) as denied:
                preview = apply(home, dry_run=True)
                self.assertEqual([r["status"] for r in preview["results"]], ["would_install"] * 4)
                self.assertFalse(local.exists())
                result = apply(home)
                self.assertEqual([r["status"] for r in result["results"]], ["installed"] * 4)
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(cli.main(["init", "--home-dir", home, "--all", "--guard", "--json"]), 0)
                self.assertEqual(len(json.loads(out.getvalue())["results"]), 4)
                self.assertEqual(denied, expected)
                base = local if home == allowed else local / "person"
                for rel, _, _ in PROVIDERS.values():
                    self.assertIn("guard --current", (base / rel).read_text())

    def test_denied_nonroot_link_and_final_parent(self):
        real_open, real_lstat = os.open, os.lstat
        for name, mode, uid in [("blocked", stat.S_IFDIR, 501), ("blocked", stat.S_IFLNK, 0),
                                ("blocked", stat.S_IFREG, 0), (".claude", stat.S_IFDIR, 0)]:
            def restricted(path, *args, **kwargs):
                if path == name:
                    raise PermissionError(1, "Operation not permitted", name)
                return real_open(path, *args, **kwargs)

            def info(path, *args, **kwargs):
                if Path(path).name == name:
                    return SimpleNamespace(st_mode=mode, st_uid=uid)
                return real_lstat(path, *args, **kwargs)

            with (self.subTest(name=name, mode=mode), patch("os.open", restricted),
                  patch("os.lstat", info), self.assertRaises(PermissionError) as denied):
                apply(self.home if name == ".claude" else self.home / name, claude=True)
            if name == ".claude":
                self.assertEqual(denied.exception.filename, str(self.home / name))
            self.assertEqual(list(self.home.iterdir()), [])

    def test_var_alias_keeps_nested_link(self):
        target = self.home / "target"
        target.mkdir()
        (self.home / "alias").symlink_to(target)
        with self.containers("/private/var/folders", self.home):
            self.assertEqual(plan("/var/folders/person")["home_dir"], "/private/var/folders/person")
            with self.assertRaises(OSError):
                apply("/var/folders/alias", claude=True)
        self.assertEqual(list(target.iterdir()), [])

    def test_alias_requires_trusted_owner_and_target(self):
        from tokenblame.patch_match import _system_tmp_alias
        for name in ("var", "tmp"):
            home = Path("/") / name / "alias"
            for uid, target, trusted in [(501, "private/" + name, False), (0, "elsewhere", False),
                                         (0, "/private/" + name, True), (0, "private/" + name, True)]:
                with (self.subTest(name=name, uid=uid, target=target),
                      patch("os.uname", return_value=SimpleNamespace(sysname="Darwin")),
                      patch("os.path.islink", return_value=True),
                      patch("os.lstat", return_value=SimpleNamespace(st_uid=uid)),
                      patch("os.readlink", return_value=target)):
                    self.assertEqual(_system_tmp_alias(home), Path("/private") / name / "alias" if trusted else home)

    def test_deferred_descriptor_mismatch(self):
        with self.containers("/Users/person", self.home), patch("os.path.samestat", return_value=False):
            with self.assertRaises(OSError):
                apply("/Users/person", claude=True)
        self.assertEqual(list(self.home.iterdir()), [])


class Config(Isolated):
    def test_dry_run_and_created_files(self):
        preview = plan(self.home, include_guard=True)
        self.assertEqual(preview, apply(self.home, dry_run=True, include_guard=True))
        self.assertEqual(len(preview["results"]), 4)
        self.assertTrue(all(row["diff"] for row in preview["results"]))
        self.assertEqual(list(self.home.iterdir()), [])
        apply(self.home, include_guard=True)
        for name, (rel, event, stop) in PROVIDERS.items():
            path = self.home / rel
            hooks = json.loads(path.read_bytes())["hooks"]
            group, = hooks[event]
            suffix = " --emit-empty-json" if name == "gemini_cli" else ""
            self.assertEqual(group["hooks"][0]["command"], f"tokenblame record-hook --provider {name}{suffix}")
            self.assertEqual(hooks[stop][0]["hooks"][0]["command"], "tokenblame guard --current")
            self.assertEqual(group["matcher"], "run_shell_command" if name == "gemini_cli" else "Bash")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        apply(self.home, uninstall=True)
        self.assertFalse(any(p.is_file() for p in self.home.rglob("*")))

    def test_invalid_batch_and_links(self):
        path = self.home / ".gemini/config/hooks.json"
        path.parent.mkdir(parents=True)
        for bad in (b"{", b"[]", b'{"hooks":null}', b'{"hooks":{"Stop":{}}}',
                    b'{"hooks":{},"hooks":{}}', b'{"bad":NaN}', b'\xff'):
            path.write_bytes(bad)
            with self.assertRaises(ValueError):
                apply(self.home, include_guard=True)
            self.assertFalse((self.home / ".claude").exists())
            self.assertEqual(path.read_bytes(), bad)
        path.unlink()
        other = self.home / "target"
        other.write_bytes(b"{}")
        backup = path.with_name(path.name + ".tokenblame.bak")
        for link in (path, backup):
            link.symlink_to(other)
            with self.assertRaises(OSError):
                apply(self.home)
            link.unlink()
        os.link(other, path)
        with self.assertRaises(OSError):
            apply(self.home)
        path.unlink()
        path.parent.rmdir()
        path.parent.parent.rmdir()
        path.parent.parent.symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(OSError):
            apply(self.home, antigravity=True)
        self.assertFalse((self.home / "config").exists())
        self.assertEqual(other.read_bytes(), b"{}")

    def test_comments_and_selective(self):
        path = self.home / PROVIDERS["codex"][0]
        path.parent.mkdir()
        original = b'{\r\n // preserve\r\n "url":"a://b/*c*/", "hooks":{ /* x */ "Stop":[ ] }\r\n}\r\n'
        path.write_bytes(original)
        apply(self.home, codex=True, include_guard=True)
        installed = path.read_bytes()
        for part in (b'// preserve\r\n', b'"url":"a://b/*c*/"', b' /* x */ "Stop":[ '):
            self.assertIn(part, installed)
        self.assertEqual(list(self.home.iterdir()), [path.parent])
        apply(self.home, codex=True, uninstall=True)
        self.assertEqual(path.read_bytes(), original)

    def test_comments_added_after_install(self):
        path = self.home / PROVIDERS["claude"][0]
        path.parent.mkdir()
        path.write_bytes(b'{"editor": 1}')
        apply(self.home, claude=True)
        edited = path.read_bytes().replace(b'"PostToolUse"', b'// local annotation\n"PostToolUse"')
        path.write_bytes(edited)
        apply(self.home, claude=True, uninstall=True)
        restored = path.read_bytes()
        self.assertIn(b"// local annotation\n", restored)
        self.assertNotIn(b"tokenblame", restored)
        self.assertEqual(json.loads(restored.replace(b"// local annotation", b"")), {"editor": 1})

    def test_drift_and_preexisting(self):
        path = self.home / PROVIDERS["claude"][0]
        path.parent.mkdir()
        prior = {"type":"command", "command":"/bin/tokenblame record-hook --provider claude"}
        group = {"matcher": "Bash", "hooks": [prior]}
        path.write_text(json.dumps({"hooks":{"PostToolUse":[group]}}))
        apply(self.home, claude=True, include_guard=True)
        cfg = json.loads(path.read_bytes())
        self.assertEqual(cfg["hooks"]["PostToolUse"], [group])
        gate = {"type":"command", "command":"run unrelated"}
        cfg["hooks"]["Stop"][0]["hooks"].append(gate)
        cfg["post_install"] = True
        path.write_text(json.dumps(cfg))
        apply(self.home, claude=True, include_guard=True)
        apply(self.home, claude=True, uninstall=True)
        cfg["hooks"]["Stop"][0]["hooks"] = [gate]
        self.assertEqual(json.loads(path.read_bytes()), cfg)

    def test_reinit_after_edit_and_bad_backup(self):
        path = self.home / PROVIDERS["codex"][0]
        path.parent.mkdir()
        path.write_bytes(b"{}")
        row, = apply(self.home, codex=True)["results"]
        backup = Path(row["backup_path"])
        self.assertEqual(backup.read_bytes(), b"{}")
        backup.write_bytes(b'{"untrusted":1}')
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            apply(self.home, codex=True, uninstall=True)
        self.assertEqual(path.read_bytes(), before)
        backup.write_bytes(b"{}")
        cfg = json.loads(before)
        cfg["edited"] = "keep"
        path.write_text(json.dumps(cfg))
        apply(self.home, codex=True, include_guard=True)
        apply(self.home, codex=True, uninstall=True)
        self.assertEqual(json.loads(path.read_bytes()), {"edited": "keep"})

    def test_seeded_round_trips(self):
        rng = random.Random(27503)
        for trial in range(500):
            name = list(PROVIDERS)[trial % 4]
            rel, event, stop = PROVIDERS[name]
            path = self.home / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            group = {"matcher": "Bash|Edit", "hooks": [
                {"type":"command", "command": "external gate " + str(rng.getrandbits(32))},
                {"type":"command", "command": "echo tokenblame guard --current"}]}
            cfg = {"hooks": {event:[group], stop:[group], "Other":[group]}, "keep":["雪", trial]}
            raw = (json.dumps(cfg, indent=rng.choice([None, 1, 3]), ensure_ascii=False) + "\r\n").encode()
            path.write_bytes(raw)
            opts = dict(providers=(name,))
            guarding = False
            for action in ["init", rng.choice(["init","guard","uninstall","dry"]), "guard",
                           rng.choice(["init","guard","dry","uninstall"]), "uninstall"]:
                before = path.read_bytes()
                apply(self.home, **opts, include_guard=action=="guard",
                      uninstall=action=="uninstall", dry_run=action=="dry")
                after = path.read_bytes()
                if action == "uninstall":
                    self.assertEqual(after, raw)
                    guarding = False
                elif action == "dry":
                    self.assertEqual(after, before)
                else:
                    guarding |= action == "guard"
                    installed = json.loads(after)
                    hooks = installed["hooks"]
                    self.assertEqual(len(hooks[event]), 2)
                    self.assertEqual(len(hooks[stop]), 1 + int(guarding))
                    hooks[event].pop()
                    if guarding:
                        hooks[stop].pop()
                    self.assertEqual(installed, cfg)
                    bak = path.with_name(path.name + ".tokenblame.bak")
                    self.assertEqual(bak.read_bytes(), raw)
                    self.assertEqual(bak.stat().st_mode & 0o777, 0o600)
        print("seed=27503 trials=500 providers=4 trials_per_provider=125 actions=2500")


if __name__ == "__main__":
    unittest.main(verbosity=2)
