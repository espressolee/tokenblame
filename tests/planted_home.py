"""A made-up home with logs of all ten agents, in which every text field holds a word of its own, and a search for those
words in plain and encoded forms. The words are planted by `World`; test_shared_files.py looks for them in the files that
are meant for others. Nothing outside the folder given to `World` is read or written."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import html
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import urllib.parse

import tokenblame

ROOT = Path(tokenblame.__file__).resolve().parents[1]  # the program that the test imports
TZ = "Asia/Kathmandu"  # +05:45: an offset that nothing else in the files has
NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
T0 = (NOW - dt.timedelta(days=2)).replace(hour=6, minute=7, second=13)  # the made-up sessions
OLD = T0 - dt.timedelta(days=9)  # the commits of repository B: too old to be linked


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + "123Z"


def ms(t: dt.datetime) -> int:
    return int(t.timestamp() * 1000)


def mkdir(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    return p


def env_for(home: Path, **more: str) -> dict[str, str]:
    e = {
        "PATH": os.environ.get("PATH", ""), "HOME": str(home), "USERPROFILE": str(home), "LANG": "en_US.UTF-8",
        "TMPDIR": str(mkdir(home / "tmpdir")), "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
        "XDG_DATA_HOME": str(home / ".local/share"), "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"), "XDG_STATE_HOME": str(home / ".local/state"),
        "GIT_CONFIG_GLOBAL": str(home / "gitconfig-none"), "GIT_CONFIG_NOSYSTEM": "1",
        "CLAUDE_CONFIG_DIR": str(home / ".claude"), "CODEX_HOME": str(home / ".codex"),
        "COPILOT_HOME": str(home / ".copilot"), "KILO_DB": str(home / ".local/share/kilo/kilo.db"),
        "QWEN_HOME": str(home / ".qwen"), "QWEN_RUNTIME_DIR": str(home / ".qwen"),
        "GOOSE_PATH_ROOT": str(home / "goose-root"), "CLINE_DIR": str(home / ".cline"),
        "CLINE_DATA_DIR": str(home / ".cline/data"), "CLINE_SESSION_DATA_DIR": str(home / ".cline/data/sessions"),
        "CLINE_DB_DATA_DIR": str(home / ".cline/data/db"), "APPDATA": str(home / "AppData"),
        "TOKENBLAME_DIR": str(home / "tb-data"), "TOKENBLAME_TZ": TZ, "TOKENBLAME_OPEN_COMMAND": "/usr/bin/true",
    }
    e.update(more)
    return {k: v for k, v in e.items() if v != ""}


def tb(home: Path, *args: str, **more: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-B", "-m", "tokenblame.cli", *args], env=env_for(home, **more), cwd=str(home),
                          capture_output=True, timeout=110, stdin=subprocess.DEVNULL)


class Plant:
    """Gives every (agent, field) a word of its own and remembers the whole text that was planted. `tail` follows each word,
    for example control characters."""

    def __init__(self, tail: str = "") -> None:
        self.tail = tail
        self.rows: dict[tuple[str, str], list[str]] = {}

    def __call__(self, agent: str, field: str, tpl: str = "{}") -> str:
        row = self.rows.setdefault((agent, field), [f"ZQMARK{len(self.rows) + 1:03d}", agent, field, ""])
        row[3] = tpl.format(row[0] + self.tail)
        return row[3]

    def plain(self, agent: str, field: str, tpl: str = "{}") -> str:
        """The same without the tail, where Git or the program takes no such characters."""
        return self(agent, field, tpl).replace(self.tail, "")


def git(repo: Path, *args: str, when: dt.datetime | None = None, home: Path) -> str:
    env = env_for(home)
    if when is not None:
        env |= {"GIT_AUTHOR_DATE": when.isoformat(), "GIT_COMMITTER_DATE": when.isoformat()}
    r = subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise AssertionError(f"git {args}: {r.stderr}")
    return r.stdout.strip()


def repo(home: Path, path: Path, P: Plant, key: str, when: dt.datetime) -> str:
    mkdir(path)
    git(path, "init", "-q", home=home)
    git(path, "config", "user.name", P(key, "author name"), home=home)
    git(path, "config", "user.email", P.plain(key, "author e-mail", "{}@mail.example"), home=home)
    git(path, "remote", "add", "origin", "https://git.example/" + P(key, "remote url") + ".git", home=home)
    fname = P(key, "file name", "{}.py")
    for n in (1, 2):
        (path / fname).write_text("".join(f"line {i} {P(key, 'file text')} {n}\n" for i in range(20 * n)), encoding="utf-8")
        git(path, "add", "-A", home=home)
        git(path, "commit", "-q", "-m", P(key, f"commit subject {n}"), "-m",
            (P(key, "commit body") + "\n\nCo-Authored-By: " + P(key, "commit trailer") + " <x@y.example>"),
            when=when + dt.timedelta(minutes=10 * n), home=home)
    git(path, "checkout", "-q", "-b", P.plain(key, "branch"), home=home)
    return git(path, "rev-parse", "HEAD", home=home)


def jsonl(path: Path, rows: list) -> None:
    mkdir(path.parent)
    path.write_text("".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def table(db: Path, name: str, rows: list[dict]) -> None:
    mkdir(db.parent)
    cols = list(dict.fromkeys(k for r in rows for k in r))
    con = sqlite3.connect(db)
    con.execute(f"CREATE TABLE {name} ({', '.join(cols)})")
    con.executemany(f"INSERT INTO {name} VALUES ({', '.join('?' * len(cols))})", [[r.get(c) for c in cols] for r in rows])
    con.commit()
    con.close()


class World:
    def __init__(self, folder: Path, tail: str = "") -> None:
        self.home, self.P = mkdir(folder), Plant(tail)
        P, h = self.P, self.home
        self.repo_a = h / "projects" / P("repo A", "folder name")
        self.repo_b = h / P("lane", "scan folder name") / P("repo B", "folder name")
        self.sha_a = repo(h, self.repo_a, P, "repo A", T0 + dt.timedelta(minutes=5))
        self.sha_b = repo(h, self.repo_b, P, "repo B", OLD)

    def where(self, agent: str, kind: str) -> str:
        """A: a folder of its own inside repository A. B: repository B itself, where nothing was committed since."""
        return str(mkdir(self.repo_a / self.P(agent, "work folder")) if kind == "A" else self.repo_b)

    def model(self, agent: str, kind: str) -> str:
        """A: a plain id. B: a path-like id, which the program must hide."""
        return self.P(agent, "model name, plain") if kind == "A" else self.P(agent, "model name, path", "/Users/zoe/models/{}/m.gguf")

    # -- agents
    def claude(self) -> None:
        P, g = self.P, "claude"
        for kind in "AB":
            sid, rows = P(g, f"session id {kind}"), []
            common = {"userType": P(g, "user type"), "cwd": self.where(g, kind), "sessionId": sid,
                      "version": "2." + P(g, "version"), "gitBranch": P(g, "branch"),
                      "hostname": P(g, "host name"), "zqUnknown": P(g, "unknown extra field"), "slug": P(g, "slug")}
            rows.append({"type": "summary", "summary": P(g, "session title"), "leafUuid": P(g, "leaf uuid")})
            rows.append({"type": "ai-title", "title": P(g, "ai title"), "sessionId": sid})
            rows.append({"type": "user", "message": {"role": "user", "content": P(g, "prompt")}, "uuid": P(g, "uuid"),
                         "timestamp": iso(T0), **common})
            tools = [("Bash", {"command": "pytest " + P(g, "tool argument"), "description": P(g, "tool description")}),
                     ("mcp__" + P(g, "mcp tool name")[:18], {"q": P(g, "mcp argument")}),
                     (P(g, "custom tool name"), {"file_path": self.where(g, kind) + "/" + P(g, "file path")}),
                     ("Write", {"file_path": str(self.home / ("results-" + P(g, "result folder")) /
                                                 P(g, "result file", "{}_REPORT.md")), "content": P(g, "written text")})]
            n_turn = 14
            for i in range(n_turn):
                t = T0 + dt.timedelta(minutes=i)
                tname, targs = tools[1 if i < 9 and kind == "B" else i % 4]
                tid = f"toolu_{kind}{i}"
                rows.append({"type": "assistant", "message": {
                    "id": f"msg_{kind}{i}", "role": "assistant", "model": self.model(g, kind),
                    "content": [{"type": "thinking", "thinking": P(g, "thinking")}, {"type": "text", "text": P(g, "answer")},
                                {"type": "tool_use", "id": tid, "name": tname, "input": targs}],
                    "stop_reason": P(g, "stop reason"),
                    "usage": {"input_tokens": 1000 + i, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 30000 * (i + 1),
                              "output_tokens": 2600 if kind == "B" else 40, "service_tier": P(g, "service tier")}},
                    "requestId": f"req_{kind}{i}", "uuid": f"u{kind}{i}", "timestamp": iso(t), **common})
                rows.append({"type": "user", "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": tid, "is_error": not (tname == "Write"),
                     "content": "Exit code 1 " + P(g, "error text") if tname != "Write" else "ok " + P(g, "tool result")}]},
                    "toolUseResult": {"stdout": P(g, "tool stdout")}, "timestamp": iso(t + dt.timedelta(seconds=20)), **common})
            rows.append({"type": P(g, "unknown record type"), "extra_tokens": 7, "timestamp": iso(T0), **common})
            folder = self.home / ".claude/projects" / P(g, "project folder")
            jsonl(folder / (P(g, f"session file {kind}") + ".jsonl"), rows)
        sub = {"isSidechain": True, "agentId": P(g, "sub-agent id"), "sessionId": P(g, "session id A"), "cwd": self.where(g, "A")}
        jsonl(folder / "subagents" / ("agent-" + P(g, "sub-agent file") + ".jsonl"), [
            {"type": "assistant", "message": {"id": "msg_s", "role": "assistant", "model": P(g, "sub-agent model", "vendor/{}"),
                                              "content": [], "usage": {"input_tokens": 10, "output_tokens": 5}},
             "requestId": "req_s", "timestamp": iso(T0), **sub}])
        (self.home / ".claude/stats-cache.json").write_text(json.dumps({"dailyModelTokens": [
            {"date": (T0 + dt.timedelta(hours=5, minutes=45)).strftime("%Y-%m-%d"), "tokensByModel": {P(g, "stats-cache model"): 999}}]}))

    def codex(self) -> None:
        P, g = self.P, "codex"
        for kind in "AB":
            sid = P(g, f"session id {kind}")
            rows = [{"timestamp": iso(T0), "type": "session_meta", "payload": {
                "id": sid, "cwd": self.where(g, kind), "originator": P(g, "originator"),
                "cli_version": "0." + P(g, "version"), "instructions": P(g, "instructions"),
                "source": P(g, "source"), "zq": P(g, "unknown extra field"),
                "git": {"commit_hash": self.sha_a if kind == "A" else P(g, "commit hash text"), "branch": P(g, "branch"),
                        "repository_url": P(g, "repository url", "git@git.example:{}.git")}}},
                {"timestamp": iso(T0), "type": "turn_context", "payload": {
                    "cwd": self.where(g, kind), "model": self.model(g, kind), "summary": P(g, "summary")}},
                {"timestamp": iso(T0), "type": "event_msg", "payload": {"type": "user_message", "message": P(g, "prompt")}}]
            for i in range(8):
                t, cid = T0 + dt.timedelta(minutes=i), f"call_{kind}{i}"
                rows += [{"timestamp": iso(t), "type": "response_item", "payload": {
                    "type": "function_call", "name": "shell" if i % 2 else P(g, "tool name"), "call_id": cid,
                    "arguments": json.dumps({"command": ["bash", "-lc", P(g, "tool command")], "workdir": self.where(g, kind)})}},
                    {"timestamp": iso(t), "type": "response_item", "payload": {
                        "type": "function_call_output", "call_id": cid, "output": "exit code 1 " + P(g, "tool output")}},
                    {"timestamp": iso(t), "type": "response_item", "payload": {
                        "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": P(g, "answer")}]}},
                    {"timestamp": iso(t), "type": "event_msg", "payload": {"type": "token_count", "info": {
                        "total_token_usage": {"input_tokens": 5000 * (i + 1), "cached_input_tokens": 1000 * (i + 1),
                                              "output_tokens": (4000 if kind == "B" else 50) * (i + 1), "total_tokens": 9000 * (i + 1)},
                        "last_token_usage": {"input_tokens": 5000, "cached_input_tokens": 1000,
                                             "output_tokens": 4000 if kind == "B" else 50, "total_tokens": 9000}},
                        "rate_limits": {"plan_type": P(g, "plan type")}}}]
            rows.append({"timestamp": iso(T0), "type": P(g, "unknown record type"), "payload": {"type": "x", "some_tokens": 5}})
            jsonl(self.home / ".codex/sessions/2026/12/24" / f"rollout-2026-12-24T06-07-13-{P(g, f'session file {kind}')}.jsonl", rows)
        table(self.home / ".codex/state_5.sqlite", "threads", [
            {"id": P(g, "thread id (database only)"), "model": P(g, "thread model, path (database only)", "/Users/zoe/models/{}/t.gguf"),
             "tokens_used": 777, "created_at": int(T0.timestamp()), "cwd": self.where(g, "A"), "git_sha": P(g, "thread commit text"),
             "git_branch": P(g, "thread branch"), "git_origin_url": P(g, "thread origin"), "source": "cli", "title": P(g, "thread title")}])

    def family(self, agent: str) -> None:
        """OpenCode (newer tables) and Kilo CLI (older tables)."""
        P, g, v2 = self.P, agent, agent == "opencode"
        sess, msgs, parts = [], [], []
        for kind in "AB":
            sid = P(g, f"session id {kind}")
            sess.append({"id": sid, "directory": self.where(g, kind), "parent_id": P(g, "parent session id") if kind == "A" else None,
                         "version": "1." + P(g, "version"), "time_created": ms(T0),
                         "project_id": "p1", "title": P(g, "session title"), "slug": P(g, "slug"), "share_url": P(g, "share url")})
            for i in range(7):
                t = ms(T0 + dt.timedelta(minutes=i))
                mid = f"msg_{kind}{i}"
                data = {"role": "assistant", "modelID": self.model(g, kind), "providerID": P(g, "provider name"),
                        "model": {"id": self.model(g, kind), "providerID": P(g, "provider name")},
                        "time": {"created": t, "completed": t + 500}, "path": {"cwd": self.where(g, kind), "root": self.where(g, kind)},
                        "agent": P(g, "agent name"), "mode": P(g, "mode"), "zq": P(g, "unknown extra field"), "error": None,
                        "tokens": {"input": 900, "output": 4500 if kind == "B" else 30, "reasoning": 0,
                                   "cache": {"read": 40000 * (i + 1), "write": 0}}}
                tool = {"type": "tool", "tool": P(g, "tool name"), "name": P(g, "tool name"), "state": {
                    "status": "error", "input": {"filePath": self.where(g, kind) + "/" + P(g, "file path"), "q": P(g, "tool argument")},
                    "output": P(g, "tool output"), "error": P(g, "error text")}}
                text = {"type": "text", "text": P(g, "answer")}
                msgs.append({"id": mid, "session_id": sid, "type": "assistant", "seq": i, "time_created": t, "data": json.dumps(data)})
                for n, p in enumerate((tool, text)):
                    parts.append({"id": f"prt_{kind}{i}{n}", "message_id": mid, "session_id": sid, "type": p["type"], "ordinal": n,
                                  "time_created": t, "data": json.dumps(p)})
            msgs.append({"id": f"usr_{kind}", "session_id": sid, "type": "user", "seq": 99, "time_created": ms(T0),
                         "data": json.dumps({"role": "user", "text": P(g, "prompt")})})
            msgs.append({"id": f"odd_{kind}", "session_id": sid, "type": P(g, "unknown record type"), "seq": 98, "time_created": ms(T0),
                         "data": json.dumps({"role": P(g, "unknown record type"), "tokens": {"input": 4}})})
        db = self.home / (".local/share/opencode/opencode.db" if v2 else ".local/share/kilo/kilo.db")
        names = ("session_v2", "session_message", "session_part") if v2 else ("session", "message", "part")
        for name, rows in zip(names, (sess, msgs, parts)):
            table(db, name, rows)
        table(db, "project", [{"id": "p1", "worktree": self.where(g, "A"), "name": P(g, "project name")}])

    def gemini(self) -> None:
        P, g = self.P, "gemini_cli"
        for kind in "AB":
            jsonl_path = self.home / ".gemini/tmp" / P(g, "project folder") / "chats" / (P(g, f"session file {kind}") + ".json")
            mkdir(jsonl_path.parent)
            jsonl_path.write_text(json.dumps({
                "sessionId": P(g, f"session id {kind}"), "projectHash": P(g, "project hash"), "startTime": iso(T0), "summary": P(g, "session title"),
                "zq": P(g, "unknown extra field"),
                "messages": [{"id": "u", "timestamp": iso(T0), "type": "user", "content": P(g, "prompt")}] + [{
                    "id": f"g{i}", "timestamp": iso(T0 + dt.timedelta(minutes=i)), "type": "gemini", "model": self.model(g, kind),
                    "content": P(g, "answer"), "thoughts": [{"subject": P(g, "thinking")}],
                    "tokens": {"input": 9000 * (i + 1), "output": 3000 if kind == "B" else 20, "cached": 8000 * i, "thoughts": 2, "tool": 0, "total": 1},
                    "toolCalls": [{"id": f"t{i}", "name": P(g, "tool name"), "args": {"p": P(g, "tool argument")}, "status": "error",
                                   "result": P(g, "tool output")}]} for i in range(9)] + [
                    {"id": "x", "type": P(g, "unknown record type"), "usage_tokens": 4, "timestamp": iso(T0)}]}), encoding="utf-8")

    def antigravity(self) -> None:
        P, g = self.P, "antigravity"
        convs = []
        for kind in "AB":
            cid = P(g, f"session id {kind}")
            jsonl(self.home / ".gemini/antigravity/brain" / cid / ".system_generated/logs/transcript.jsonl", [
                {"step_index": i, "type": "PLANNER_RESPONSE", "created_at": iso(T0 + dt.timedelta(minutes=i)), "model": self.model(g, kind),
                 "content": P(g, "answer"), "thinking": P(g, "thinking"), "zq": P(g, "unknown extra field"),
                 "input_tokens": 700, "cache_read_tokens": 30000 * (i + 1), "output_tokens": 5000 if kind == "B" else 20,
                 "tool_calls": [{"name": P(g, "tool name"), "args": {"x": P(g, "tool argument")}}]} for i in range(8)] + [
                {"type": P(g, "unknown record type"), "created_at": iso(T0), "usage": {"output": 3}, "tokens": {"a": 3}}])
            convs.append({"conversation_id": cid, "workspace_uris": json.dumps(["file://" + urllib.parse.quote(self.where(g, kind))]),
                          "parent_conversation_id": P(g, "parent session id") if kind == "A" else "", "nesting_depth": 0, "step_count": 8,
                          "agent_name": P(g, "agent name"), "title": P(g, "session title")})
        table(self.home / ".gemini/antigravity/conversation_summaries.db", "conversation_summaries", convs)

    def copilot(self) -> None:
        P, g = self.P, "copilot"
        db_rows, db_sess = [], []
        for kind in "AB":
            sid = P(g, f"session id {kind}")
            rows = [{"type": "session.start", "timestamp": iso(T0), "data": {
                "sessionId": sid, "copilotVersion": "1.0." + P(g, "version"), "selectedModel": self.model(g, kind),
                "producer": P(g, "producer"), "context": {"cwd": self.where(g, kind), "gitRoot": self.where(g, kind), "branch": P(g, "branch"),
                                                          "headCommit": self.sha_a if kind == "A" else P(g, "commit hash text"),
                                                          "repository": P(g, "repository name"), "hostname": P(g, "host name")}}},
                {"type": "user.message", "timestamp": iso(T0), "data": {"content": P(g, "prompt")}},
                {"type": P(g, "unknown record type"), "timestamp": iso(T0), "data": {"new_tokens": 3, "t": P(g, "unknown extra field")}}]
            for i in range(7):
                t = T0 + dt.timedelta(minutes=i)
                rows += [{"type": "assistant.message", "timestamp": iso(t), "data": {"content": P(g, "answer")}},
                         {"type": "tool.execution_start", "timestamp": iso(t), "data": {"toolName": P(g, "tool name"), "arguments": P(g, "tool argument")}},
                         {"type": "session.error", "timestamp": iso(t), "data": {"message": P(g, "error text")}},
                         {"type": "session.usage_record", "timestamp": iso(t), "data": {"usage": {
                             "model": self.model(g, kind), "inputTokens": 50000 + i, "outputTokens": 5000 if kind == "B" else 25,
                             "cacheReadTokens": 20000, "cacheWriteTokens": 0, "reasoningTokens": 0}}}]
            jsonl(self.home / ".copilot/session-state" / P(g, f"session folder {kind}") / "events.jsonl", rows)
        dsid = P(g, "session id (database only)")
        db_sess.append({"id": dsid, "cwd": self.where(g, "A"), "branch": P(g, "database branch"), "summary": P(g, "session title"),
                        "repository": P(g, "repository name")})
        db_rows.append({"session_id": dsid, "model": P(g, "database model, path", "acme/{}"), "copilot_usage_model": P(g, "second database model"),
                        "input_tokens": 500, "output_tokens": 50, "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
                        "created_at": iso(T0)})
        table(self.home / ".copilot/session-store.db", "sessions", db_sess)
        table(self.home / ".copilot/session-store.db", "assistant_usage_events", db_rows)

    def qwen(self) -> None:
        P, g = self.P, "qwen"
        q = self.home / ".qwen"
        jsonl(q / "usage" / f"token-usage-{T0:%Y-%m}.jsonl", [{
            "id": f"r{i}", "sessionId": P(g, "session id A"), "timestamp": iso(T0 + dt.timedelta(minutes=i)), "model": self.model(g, "A"),
            "authType": P(g, "auth type"), "inputTokens": 900, "outputTokens": 40, "cachedTokens": 100, "thoughtsTokens": 0, "totalTokens": 940,
            "zq": P(g, "unknown extra field")} for i in range(4)])
        proj = q / "projects" / P(g, "project folder")
        jsonl(proj / "chats" / (P(g, "session file B") + ".jsonl"), [
            {"uuid": f"q{i}", "sessionId": P(g, "session id B"), "timestamp": iso(T0 + dt.timedelta(minutes=i)), "type": "assistant",
             "cwd": self.where(g, "B"), "gitBranch": P(g, "branch"), "version": P(g, "version"), "model": self.model(g, "B"),
             "message": {"role": "model", "parts": [{"text": P(g, "answer")}, {"functionCall": {"name": P(g, "tool name"), "args": {"a": P(g, "tool argument")}}}]},
             "usageMetadata": {"promptTokenCount": 9000, "candidatesTokenCount": 7000, "cachedContentTokenCount": 10, "totalTokenCount": 16000}}
            for i in range(5)] + [{"uuid": "qx", "sessionId": P(g, "session id B"), "timestamp": iso(T0), "type": P(g, "unknown record type"), "big_tokens": 3}])
        jsonl(proj / "chats" / "a.jsonl", [{"uuid": "qa", "sessionId": P(g, "session id A"), "timestamp": iso(T0), "type": "user",
                                             "cwd": self.where(g, "A"), "gitBranch": P(g, "branch"), "message": {"parts": [{"text": P(g, "prompt")}]}}])
        jsonl(proj / "subagents" / P(g, "sub-agent folder") / ("agent-" + P(g, "sub-agent file") + ".jsonl"), [
            {"uuid": "qs", "sessionId": P(g, "session id B"), "agentId": P(g, "sub-agent id"), "timestamp": iso(T0), "type": "assistant",
             "model": P(g, "sub-agent model", "https://{}.corp.example/v1"), "usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 7}}])

    def goose(self) -> None:
        P, g, db = self.P, "goose", self.home / "goose-root/data/sessions/sessions.db"
        sess, led = [], []
        for kind in "AB":
            sid = P(g, f"session id {kind}")
            sess.append({"id": sid, "name": P(g, "session title"), "description": P(g, "session description"), "working_dir": self.where(g, kind),
                         "session_type": P(g, "session type"), "parent_session_id": P(g, "parent session id") if kind == "A" else None,
                         "created_at": T0.strftime("%Y-%m-%d %H:%M:%S"), "provider_name": P(g, "provider name"),
                         "model_config_json": json.dumps({"model_name": P(g, "configured model"), "host": P(g, "provider host")}),
                         "recipe_json": P(g, "recipe"), "accumulated_input_tokens": None})
            led += [{"session_id": sid, "created_timestamp": int(T0.timestamp()) + 60 * i, "model": self.model(g, kind), "provider": P(g, "provider name"),
                     "cost_source": P(g, "cost source"), "total_tokens": 10, "input_tokens": 9000, "output_tokens": 6000 if kind == "B" else 20,
                     "cache_read_tokens": 8000, "cache_write_tokens": 0} for i in range(6)]
        table(db, "sessions", sess)
        table(db, "usage_ledger", led)
        table(db, "schema_version", [{"version": 15, "applied_at": "2026-01-01 00:00:00"}])
        table(db, "messages", [{"session_id": sess[0]["id"], "created_timestamp": int(T0.timestamp()), "role": "user", "content_json": P(g, "prompt")}])

    def cline(self) -> None:
        P, g, data = self.P, "cline", self.home / ".cline/data"
        for kind in "AB":
            sid = P(g, f"session id {kind}")
            d = mkdir(data / "sessions" / sid)
            (d / f"{sid}.json").write_text(json.dumps({
                "session_id": sid, "started_at": iso(T0), "cwd": self.where(g, kind), "workspace_root": self.where(g, kind), "provider": P(g, "provider name"),
                "model": self.model(g, kind), "parent_session_id": P(g, "parent session id") if kind == "A" else None, "metadata": {"title": P(g, "session title")},
                "hostname": P(g, "host name")}), encoding="utf-8")
            (d / f"{sid}.messages.json").write_text(json.dumps({"origin": {"mode": P(g, "origin mode")}, "zq": P(g, "unknown extra field"), "messages": [
                {"id": f"{kind}{i}", "role": "assistant", "ts": ms(T0 + dt.timedelta(minutes=i)), "content": [{"type": "text", "text": P(g, "answer")}],
                 "metrics": {"inputTokens": 9000, "cacheReadTokens": 5000, "cacheWriteTokens": 0, "outputTokens": 6000 if kind == "B" else 20},
                 "modelInfo": {"id": self.model(g, kind), "provider": P(g, "provider name")}} for i in range(6)]}), encoding="utf-8")
        task = data / "tasks" / P(g, "older store: task folder")
        mkdir(task)

        def say(kind: str, i: int, provider: str) -> dict:
            return {"ts": ms(T0) + i, "type": "say", "say": kind, "modelInfo": {"providerId": provider, "modelId": P(g, "older store: model name", "ollama/{}:q8")},
                    "text": json.dumps({"request": P(g, "older store: prompt"), "tokensIn": 500, "tokensOut": 20, "cacheReads": 0, "cacheWrites": 0})}
        (task / "ui_messages.json").write_text(json.dumps([
            say("api_req_started", 1, "anthropic"), say("api_req_started", 2, P(g, "older store: provider name")),
            say(P(g, "unknown record type"), 3, "anthropic")]), encoding="utf-8")
        mkdir(data / "state")
        (data / "state/taskHistory.json").write_text(json.dumps([{"id": task.name, "task": P(g, "older store: task text"),
                                                                  "cwdOnTaskInitialization": self.where(g, "A")}]), encoding="utf-8")

    def all_agents(self) -> "World":
        self.claude(), self.codex(), self.family("opencode"), self.family("kilo"), self.gemini(), self.antigravity()
        self.copilot(), self.qwen(), self.goose(), self.cline()
        return self

    def settings(self) -> tuple[list[str], dict[str, str]]:
        """Every optional input switched on, each with markers of its own."""
        P, h = self.P, self.home
        ep = mkdir(h / "wl/records/episodes")
        (ep / "e1.json").write_text(json.dumps({
            "episode_id": P("episode", "id"), "created_at": iso(T0), "line": P("episode", "line"), "handoff_item": P("episode", "handoff item"),
            "task": P("episode", "task"), "outcome": P("episode", "outcome"),
            "ledger": {"model": P("episode", "model, path", "corp/{}"), "oracle": P("episode", "oracle"),
                       "cost": {"d3_reexplain_requests": 3, "d3_" + P("episode", "cost name"): 1}}}), encoding="utf-8")
        jsonl(h / "wb/board/handoff" / (P("handoff", "file name") + ".jsonl"), [
            {"id": P("handoff", "id"), "ts": iso(T0), "title": P("handoff", "title"), "status": P("handoff", "status"), "sha": self.sha_a}])
        (h / "quota.json").write_text(json.dumps({
            "reset_anchor": iso(T0 - dt.timedelta(days=1)), "plan": P("quota file", "plan"), "used_pct": 40, "usd_per_1pct": 1.5,
            "account": P("quota file", "account"), "filters": {}, "anchor_source": {"usd_per_pct": P("quota file", "rate source"),
                                                                                     "calibration_window": P("quota file", "calibration window")}}))
        (h / "remote.jsonl").write_text(json.dumps({
            "schema_version": "tokenblame-ledger/1.1", "provider": P("imported ledger", "provider"), "session_id": P("imported ledger", "session id"),
            "host_tag": P.plain("imported ledger", "host tag"), "model": P("imported ledger", "model name, path", "x/{}"),
            "started_at": iso(T0), "ended_at": iso(T0), "turn_count": 2, "uncached_input": 5, "cache_write": 0, "cached_read": 0,
            "visible_output": 5, "reasoning_output": 0, "api_equiv_cost_usd": 0.5}) + "\n")
        (h / "review.json").write_text(json.dumps([{"oid": self.sha_a, "pr": P("review file", "pr"), "rounds_to_merge": 2}]))
        mkdir(h / "tb-data")
        os.chmod(h / "tb-data", 0o700)
        jsonl(h / "tb-data/nocheat_verdicts.jsonl", [{"verdict": "PASS", "repo": P("nocheat file", "repo"), "survived_mutants": 1}])
        args = ["--quota-file", str(h / "quota.json"), "--import-ledger", str(h / "remote.jsonl"), "--review-metadata", str(h / "review.json"),
                "--quota-plan", P("command line", "quota plan")]
        env = {"TOKENBLAME_SCAN_ROOTS": str(self.repo_b.parent), "TOKENBLAME_WL_ROOT": str(h / "wl"), "TOKENBLAME_WB_ROOT": str(h / "wb"),
               "TOKENBLAME_NOCHEAT": "1", "TOKENBLAME_RESULT_ROOTS": str(h / "results-*")}
        return args, env


def forms(marker: str, value: str) -> dict[str, tuple[bytes, bool]]:
    """form -> (bytes to look for, does the case matter). `value` is the whole planted text of the field."""
    out: dict[str, tuple[bytes, bool]] = {"plain or other case": (marker.lower().encode(), False)}
    for what, text in (("marker", marker), ("whole field", value), ("last part of the path", value.rstrip("/").rsplit("/", 1)[-1])):
        if what != "marker" and (text == marker or len(text) < 6):
            continue
        raw = text.encode("utf-8", "replace")
        if what != "marker":
            out[f"plain, {what}"] = (raw.lower(), False)
        out[f"URL-coded, {what}"] = (urllib.parse.quote(text, safe="").encode().lower(), False)
        out[f"HTML-coded, {what}"] = (html.escape(text, quote=True).encode().lower(), False)
        out[f"JSON-escaped, {what}"] = (json.dumps(text)[1:-1].encode().lower(), False)
        out[f"hex, {what}"] = (raw.hex().encode(), False)
        out[f"all characters as \\u00xx, {what}"] = ("".join(f"\\u{ord(c):04x}" for c in text).encode(), False)
        out[f"all characters as &#n;, {what}"] = ("".join(f"&#{ord(c)};" for c in text).encode(), False)
        out[f"percent for every byte, {what}"] = ("".join(f"%{b:02x}" for b in raw).encode(), False)
        for off in range(3):
            enc = base64.b64encode(b"\0" * off + raw)
            cut = enc[{0: 0, 1: 2, 2: 3}[off]: len(enc.rstrip(b"=")) - (1 if (len(raw) + off) % 3 else 0)]
            out[f"base64 at offset {off}, {what}"] = (cut, True)
            out[f"base64url at offset {off}, {what}"] = (cut.replace(b"+", b"-").replace(b"/", b"_"), True)
        for alg in ("sha256", "sha1", "md5"):
            for case, t in (("", raw), (" of lower case", raw.lower())):
                dig = hashlib.new(alg, t).hexdigest()
                out[f"{alg}{case} first 8 after a dash, {what}"] = (f"-{dig[:8]}".encode(), False)
                out[f"{alg}{case} first 12, {what}"] = (dig[:12].encode(), False)
        out[f"program's ledger session hash, {what}"] = (b"sess-" + hashlib.sha256(f"export-sess:{text}".encode()).hexdigest()[:12].encode(), False)
        out[f"program's ledger model hash, {what}"] = (b"local-model-" + hashlib.sha256(f"export-model:{text}".encode()).hexdigest()[:6].encode(), False)
    return out


def search(data: bytes, rows) -> list[tuple[str, str, str, str, int]]:
    low, hits = data.lower(), []
    for m, agent, field, value in rows:
        for form, (needle, exact) in forms(m, value).items():
            at = (data if exact else low).find(needle)
            if at >= 0:
                hits.append((m, agent, field, form, at))
                if form.startswith("plain"):
                    break  # the longer plain forms say nothing more
    return hits
