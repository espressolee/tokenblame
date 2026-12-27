"""One odd value never stops a build and is never lost without a word: every odd value in every field, for every agent.

A case is one session of its own beside a good one with 100 output tokens. Its log is right except for one field. After
the build the case is either counted with all its tokens or named by exactly one warning, and the good one is there.
Which of the two is right stands in FIELDS and TAKEN below, not in the readers: the tables are written twice on purpose.
Everything is made up."""
from __future__ import annotations

from collections import Counter
import contextlib
import copy
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest import mock

from test_agents1_copilot import _make_store_db
from test_agents1_kilo import _init_kilo_db
from test_agents2_goose import _init_goose_db
from tokenblame import cli, harvesters, log_format

TS = "2026-12-10T01:00:00Z"
MS = 1796864400_000  # the same in milliseconds
SEC = MS // 1000

VALUES = {
    "none": None, "empty": "", "text": "odd-text", "five": 5, "fraction": 1.5, "true": True, "list": [1], "object": {"a": 1},
    "2**53": 2**53, "huge": 10**30, "nan": math.nan, "infinity": math.inf, "negative": -5, "half": "odd\ud83d", "nul": "a\0b",
    "long": "x" * 5000}
# What each kind of field takes: such a record counts, without a warning.
TAKEN = {
    "name": {"none", "empty", "text"},
    "key": {"none", "empty", "text", "five", "2**53", "huge", "negative"},
    "text": {"none", "empty", "text", "half", "nul", "long"},
    "model": {"text"},
    "word": set(),
    "time": {"none", "empty", "five", "fraction"},
    "count": {"five"},
    "count?": {"none", "five"},
    "flag": {"none", "true", "five", "2**53", "huge", "negative"},
    "object": set(),
    "list": {"none", "list"},
    "rows": set(),
    "provider": set(),
    "any": set(VALUES),
    "mark": set(VALUES),
    "fork": {"none", "empty"},
    # SQLite turns a number in a text column into a text, and `true` into 1.
    # A byte that is no text becomes a replacement character there, as in the log files.
    "sql any": set(VALUES),
    "sql name": {"none", "empty", "text", "five", "fraction", "true", "2**53", "infinity", "negative", "half"},
    "sql id": {"text", "five", "fraction", "true", "2**53", "infinity", "negative", "half"},
    "sql date": {"none", "empty"},
    "sql time": {"none", "empty", "five", "fraction", "true"},
    "sql count": {"five", "true"},
    "sql count?": {"none", "five", "true"}}
# Not tried: it would be another record (a type), nothing at all (an object that is not there), or it has no place in SQLite.
LEFT_OUT = {"fork": {"text"}, "rows": {"list"}, "mark": {"true"}, "word": {"none", "empty", "text", "half", "nul", "long"}, "object": {"none", "object"}}
NOT_IN_SQL = {"nan", "huge"}
# What a tool was called with, and what it answered, can be anything.
PLACES = ("file_path", "path", "notebook_path", "dir_path", "directory", "workdir", "target_file", "TargetFile", "AbsolutePath")


class Agent:
    """`fields`: path in the document of a session -> kind. `~` before the kind: the value is not in the record with the
    tokens, so they count all the same. `!` before it: the field with the output, where a value that is taken changes it."""
    fields: dict[str, str]

    def document(self, name: str, out: int) -> dict:
        raise NotImplementedError

    def write(self, home: Path, docs: dict[str, dict]) -> None:
        raise NotImplementedError


def put(path: Path, *rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


class Claude(Agent):
    fields = {
        "a.timestamp": "any", "a.sessionId": "name", "a.requestId": "name", "a.uuid": "name", "a.agentId": "name",
        "a.cwd": "name", "a.gitBranch": "name", "a.version": "name", "a.isSidechain": "flag", "a.message": "object",
        "a.message.id": "name", "a.message.model": "model", "a.message.usage.input_tokens": "count",
        "a.message.usage.output_tokens": "!count", "a.message.usage.cache_creation_input_tokens": "count",
        "a.message.usage.cache_read_input_tokens": "count", "a.message.content.0.id": "name",
        "a.message.content.0.name": "text", "a.message.content.0.type": "word", "a.message.content.0.input": "any",
        **{f"a.message.content.0.input.{k}": "any" for k in ("command", *PLACES)}, "a.message.usage.speed": "any",
        "a.message.usage.cache_creation": "any", "a.message.usage.cache_creation.ephemeral_1h_input_tokens": "any",
        "a.message.usage.output_tokens_details.thinking_tokens": "count?", "a.message.usage.iterations": "list",
        "a.message.usage.iterations.0.input_tokens": "count?", "b.toolUseResult": "any",
        **{f"b.message.content.0.{k}": "any" for k in ("is_error", "isError", "status", "exitCode", "exit_code", "returncode")},
        "b.timestamp": "any", "b.message.content.0.tool_use_id": "~name"}

    def document(self, name, out):
        line = {"sessionId": name, "timestamp": TS, "cwd": "/work/app", "gitBranch": "main", "version": "2.1.0",
                "isSidechain": False}
        return {"a": {**line, "type": "assistant", "uuid": f"u-{name}", "agentId": "", "requestId": f"req_{name}", "message": {
                    "id": f"msg_{name}", "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 10, "output_tokens": out, "cache_creation_input_tokens": 0,
                              "cache_read_input_tokens": 0, "iterations": [{"type": "message"}]},
                    "content": [{"type": "tool_use", "id": f"t-{name}", "name": "Bash", "input": {"command": "ls"}}]}},
                "b": {**line, "type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": f"t-{name}", "content": "made up"}]}}}

    def write(self, home, docs):
        for name, d in docs.items():
            put(home / f".claude/projects/p/{name}.jsonl", *d.values())


class Codex(Agent):
    fields = {
        "a.timestamp": "any", "a.payload.id": "~name", "a.payload.cwd": "~name", "a.payload.cli_version": "~name",
        "a.payload.parent_thread_id": "~name", "a.payload.git.branch": "~name", "a.payload.git.commit_hash": "~name",
        "a.payload.git.repository_url": "~name", "a.payload.git.origin_url": "~name", "a.payload.git.sha": "~name",
        "a.payload.forked_from_id": "~fork", "a.payload.source": "any", "c.type": "word", "c.payload.type": "word",
        "c.payload.info.total_token_usage.cache_write_input_tokens": "count?", "d.payload.arguments": "any",
        **{f"d.payload.arguments.{k}": "any" for k in ("command", "cmd", "script", "CommandLine", *PLACES)}, "b.timestamp": "any", "b.payload.model": "~name", "b.payload.cwd": "~name",
        "c.timestamp": "any", "c.payload": "object", "c.payload.info.total_token_usage.input_tokens": "count",
        "c.payload.info.total_token_usage.cached_input_tokens": "count?",
        "c.payload.info.total_token_usage.output_tokens": "!count",
        "c.payload.info.total_token_usage.reasoning_output_tokens": "count?",
        "c.payload.info.last_token_usage.input_tokens": "count", "c.payload.info.last_token_usage.output_tokens": "!count",
        "c.payload.info.last_token_usage.cached_input_tokens": "count",
        "c.payload.info.last_token_usage.reasoning_output_tokens": "count?",
        "d.timestamp": "any", "d.payload.call_id": "~name", "d.payload.name": "~text"}

    def document(self, name, out):
        usage = {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": out, "reasoning_output_tokens": 0,
                 "total_tokens": 1000 + out}
        return {"a": {"timestamp": TS, "type": "session_meta", "payload": {
                    "id": name, "cwd": "/work/app", "cli_version": "0.50.0", "git": {"branch": "main"}}},
                "b": {"timestamp": TS, "type": "turn_context", "payload": {"model": "gpt-5.5", "cwd": "/work/app"}},
                "d": {"timestamp": TS, "type": "response_item", "payload": {
                    "type": "function_call", "name": "shell", "call_id": f"c-{name}", "arguments": {}}},
                "c": {"timestamp": TS, "type": "event_msg", "payload": {"type": "token_count", "info": {
                    "total_token_usage": usage, "last_token_usage": dict(usage)}}}}

    def write(self, home, docs):
        for name, d in docs.items():
            call = d["d"]["payload"]
            if isinstance(call["arguments"], dict):
                call["arguments"] = json.dumps(call["arguments"])
            put(home / f".codex/sessions/2026/rollout-{name}.jsonl", *d.values())


class Gemini(Agent):
    fields = {
        "sessionId": "name", "startTime": "any", "messages.0.timestamp": "any", "messages.0.model": "model",
        "messages.0.tokens.input": "count", "messages.0.tokens.output": "!count", "messages.0.tokens.cached": "count",
        "messages.0.tokens.thoughts": "!count?", "messages.0.toolCalls.0.id": "name", "messages.0.toolCalls.0.name": "text",
        "messages.0.type": "word", "messages.0.tokens.tool": "!count?", "messages.0.toolCalls.0.args": "any",
        "messages.0.toolCalls.0.result": "any"}

    def document(self, name, out):
        return {"sessionId": name, "startTime": TS, "messages": [{
            "type": "gemini", "model": "gemini-2.5-pro", "timestamp": TS,
            "tokens": {"input": 900, "output": out, "cached": 0, "thoughts": 0, "tool": 0},
            "toolCalls": [{"id": f"t-{name}", "name": "read_file"}]}]}

    def write(self, home, docs):
        for name, d in docs.items():
            put(home / f".gemini/tmp/x/chats/session-{name}.json", d)


class Antigravity(Agent):
    fields = {
        "created_at": "any", "step_index": "any", "model": "name", "input_tokens": "count", "output_tokens": "!count",
        "cache_read_tokens": "count", "tool_calls.0.name": "text",
        "tool_calls.0.args": "any", "tool_calls.0.arguments": "any"}

    def document(self, name, out):
        return {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": TS, "model": "gemini-3-pro", "input_tokens": 800,
                "cache_read_tokens": 0, "output_tokens": out, "tool_calls": [{"name": "view_file"}]}

    def write(self, home, docs):
        for name, d in docs.items():
            put(home / f".gemini/antigravity/brain/{name}/.system_generated/logs/transcript.jsonl", d)


def insert(conn: sqlite3.Connection, table: str, row: dict) -> None:
    """A list or an object becomes bytes, which SQLite takes in every column; half an emoji a text that is not UTF-8."""
    def cell(v):
        return b"\xff\xfe" if isinstance(v, (list, dict)) else v.encode("utf-8", "surrogatepass") if v == VALUES["half"] else v
    marks = ", ".join("CAST(? AS TEXT)" if v == VALUES["half"] else "?" for v in row.values())
    conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})", [cell(v) for v in row.values()])


class Kilo(Agent):
    tables = {"s": "session", "m": "message", "p": "part"}
    fields = {
        "s.directory": "sql name", "s.version": "sql name", "s.time_created": "sql time", "s.parent_id": "sql name",
        "m.data.modelID": "name", "m.data.time.created": "time", "m.data.time.completed": "time",
        "m.data.role": "word", "p.data.type": "word", "p.data.time.start": "time", "m.data.path.cwd": "name", "m.data.generationID": "name", "p.data.time.end": "time", "p.data.generationID": "name",
        "p.data.model.modelID": "name", "p.data.tokens.input": "count", "p.data.tokens.output": "!count",
        "p.data.tokens.reasoning": "!count?", "p.data.tokens.cache.read": "count", "p.data.tokens.cache.write": "count"}
    path = ".local/share/kilo/kilo.db"

    def document(self, name, out):
        tokens = {"input": 700, "output": out, "reasoning": 0, "cache": {"read": 0, "write": 0}}
        return {"s": {"id": name, "project_id": "p1", "parent_id": None, "directory": "/work/app", "version": "7.11.3",
                      "time_created": MS},
                "m": {"id": f"m-{name}", "session_id": name, "time_created": MS, "data": {
                    "role": "assistant", "modelID": "claude-sonnet-4-6", "tokens": tokens, "path": {"cwd": "/work/app"},
                    "time": {"created": MS, "completed": MS + 1000}}},
                "p": {"id": f"p-{name}", "message_id": f"m-{name}", "session_id": name, "time_created": MS, "data": {
                    "type": "step-finish", "tokens": tokens, "time": {"end": MS + 1000},
                    "model": {"modelID": "claude-sonnet-4-6"}}}}

    def create(self, path):
        return _init_kilo_db(path, wal=False)

    def write(self, home, docs):
        with contextlib.closing(self.create(home / self.path)) as conn:
            for d in docs.values():
                for key, row in d.items():
                    insert(conn, self.tables[key], {k: json.dumps(v) if k == "data" else v for k, v in row.items()})
            conn.commit()


class OpenCode(Kilo):
    tables = {"s": "session_v2", "m": "session_message", "p": "session_part"}
    fields = {k: v for k, v in Kilo.fields.items() if k not in ("s.version", "m.data.role", "p.data.type", "m.data.modelID")}
    fields |= {"m.data.model.id": "name", "m.data.model.modelID": "name", "p.data.model.id": "name",
               "s.time_created": "sql any", "m.data.time.created": "any", "m.data.time.completed": "any",
               "p.data.time.start": "any", "p.data.time.end": "any"}
    path = ".local/share/opencode/opencode.db"

    def create(self, path):
        path.parent.mkdir(parents=True)
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT, "
                     "time_created INTEGER)")
        conn.execute("CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER, "
                     "time_created INTEGER, data TEXT)")
        conn.execute("CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT, "
                     "time_created INTEGER, data TEXT)")
        return conn

    def document(self, name, out):
        d = super().document(name, out)
        del d["s"]["version"], d["p"]["id"], d["m"]["data"]["modelID"], d["p"]["data"]["model"]["modelID"]
        d["m"].update(type="assistant", seq=1)
        d["p"].update(type="step-finish", ordinal=0)
        d["m"]["data"]["model"] = {"id": "claude-sonnet-4-6"}
        d["p"]["data"]["model"]["id"] = "claude-sonnet-4-6"
        return d


class Copilot(Agent):
    fields = {
        "a.timestamp": "~time", "a.data.sessionId": "~name", "a.data.copilotVersion": "~name", "a.data.context.cwd": "~name",
        "a.data.context.branch": "~name", "a.data.context.headCommit": "~name", "a.data.selectedModel": "~name",
        "b.type": "word", "b.checkpoint": "mark", "b.occurredAt": "time", "b.timestamp": "time", "b.data": "object",
        "b.data.usage.model": "name", "b.data.usage.inputTokens": "count", "b.data.usage.outputTokens": "!count",
        "b.data.usage.cacheReadTokens": "count?", "b.data.usage.cacheWriteTokens": "count?",
        "b.data.usage.reasoningTokens": "count?", "b.data.usage.accounting.sourceSessionId": "name",
        "b.data.usage.accounting.sequence": "key"}

    def document(self, name, out):
        return {"a": {"type": "session.start", "timestamp": TS, "data": {
                    "sessionId": name, "copilotVersion": "1.0.121", "context": {"cwd": "/work/app", "branch": "main"}}},
                "b": {"type": "session.usage_record", "timestamp": TS, "data": {"usage": {
                    "model": "gpt-5.5", "inputTokens": 1000, "outputTokens": out, "cacheReadTokens": 0, "cacheWriteTokens": 0,
                    "reasoningTokens": 0, "accounting": {"sourceSessionId": name, "sequence": 1}}}}}

    def write(self, home, docs):
        for name, d in docs.items():
            put(home / f".copilot/session-state/{name}/events.jsonl", *d.values())


class CopilotShutdown(Copilot):
    """A session of an older version, which has only the sums written at its end."""
    fields = {
        "b.data.modelMetrics": "object", "b.data.modelMetrics.gpt-5.usage.inputTokens": "count",
        "b.data.modelMetrics.gpt-5.usage.outputTokens": "!count", "b.data.modelMetrics.gpt-5.usage.cacheReadTokens": "count?",
        "b.data.modelMetrics.gpt-5.usage.cacheWriteTokens": "count?",
        "b.data.modelMetrics.gpt-5.usage.reasoningTokens": "count?", "b.data.modelMetrics.gpt-5.requests.count": "count?",
        "b.data.usageAccountingWatermarks": "object", "b.data.sessionStartTime": "time", "b.timestamp": "time"}

    def document(self, name, out):
        return {"a": super().document(name, out)["a"],
                "b": {"type": "session.shutdown", "timestamp": TS, "data": {"modelMetrics": {"gpt-5": {
                    "usage": {"inputTokens": 1000, "outputTokens": out, "cacheReadTokens": 0, "cacheWriteTokens": 0,
                              "reasoningTokens": 0}, "requests": {"count": 1}}}}}}


class CopilotDatabase(Agent):
    fields = {
        "s.cwd": "~sql name", "s.branch": "~sql name", "r.session_id": "sql id", "r.model": "sql name",
        "r.created_at": "sql date", "r.input_tokens": "sql count", "r.output_tokens": "!sql count",
        "r.cache_read_tokens": "sql count?", "r.cache_write_tokens": "sql count?", "r.reasoning_tokens": "sql count?"}

    def document(self, name, out):
        return {"s": {"id": name, "cwd": "/work/app", "branch": "main"},
                "r": {"session_id": name, "model": "gpt-5.5", "input_tokens": 1000, "output_tokens": out,
                      "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0, "created_at": TS}}

    def write(self, home, docs):
        db = home / ".copilot/session-store.db"
        _make_store_db(db, [], wal=False)
        with contextlib.closing(sqlite3.connect(db)) as conn:
            for d in docs.values():
                insert(conn, "sessions", d["s"])
                insert(conn, "assistant_usage_events", d["r"])
            conn.commit()


class Qwen(Agent):
    fields = {
        "sessionId": "model", "id": "name", "model": "name", "authType": "name", "timestamp": "time", "inputTokens": "count",
        "outputTokens": "!count", "cachedTokens": "count?", "thoughtsTokens": "count?", "totalTokens": "count?"}

    def document(self, name, out):
        return {"sessionId": name, "id": f"id-{name}", "model": "qwen3-coder", "authType": "openai", "timestamp": TS,
                "inputTokens": 1000, "outputTokens": out, "cachedTokens": 0, "thoughtsTokens": 0, "totalTokens": 1000 + out}

    def write(self, home, docs):
        put(home / ".qwen/usage/token-usage-2026-12.jsonl", *docs.values())


class QwenChat(Agent):
    fields = {
        "type": "word", "forkedFrom": "object", "forkedFrom.sessionId": "name", "forkedFrom.messageUuid": "name",
        "sessionId": "name", "uuid": "name", "model": "name", "cwd": "name", "gitBranch": "name", "timestamp": "time",
        "usageMetadata": "object", "usageMetadata.promptTokenCount": "count",
        "usageMetadata.candidatesTokenCount": "!count", "usageMetadata.cachedContentTokenCount": "count?",
        "usageMetadata.thoughtsTokenCount": "count?", "usageMetadata.totalTokenCount": "count?"}

    def document(self, name, out):
        return {"type": "assistant", "sessionId": name, "uuid": f"u-{name}", "model": "qwen3-coder", "cwd": "/work/app",
                "gitBranch": "main", "timestamp": TS, "usageMetadata": {
                    "promptTokenCount": 500, "candidatesTokenCount": out, "cachedContentTokenCount": 0, "thoughtsTokenCount": 0,
                    "totalTokenCount": 500 + out}}

    def write(self, home, docs):
        for name, d in docs.items():
            put(home / f".qwen/projects/p/chats/{name}.jsonl", d)


class Goose(Agent):
    fields = {
        "s.working_dir": "sql name", "s.session_type": "sql name", "s.created_at": "sql time", "s.provider_name": "sql name",
        "s.parent_session_id": "sql name", "r.session_id": "sql name", "r.created_timestamp": "sql time", "r.model": "sql name",
        "r.input_tokens": "sql count", "r.output_tokens": "!sql count", "r.cache_read_tokens": "sql count?",
        "r.cache_write_tokens": "sql count?", "r.total_tokens": "sql count?", "r.cost_source": "sql name"}

    def document(self, name, out):
        return {"s": {"id": name, "session_type": "user", "working_dir": "/work/app", "created_at": "2026-12-10 01:00:00",
                      "provider_name": "anthropic"},
                "r": {"session_id": name, "created_timestamp": SEC + 60, "model": "claude-sonnet-4-6", "input_tokens": 1000,
                      "output_tokens": out, "cache_read_tokens": 0, "cache_write_tokens": 0, "total_tokens": 0,
                      "cost_source": "provider_reported"}}

    def write(self, home, docs):
        with contextlib.closing(_init_goose_db(home / ".local/share/goose/sessions/sessions.db", wal=False)) as conn:
            for d in docs.values():
                insert(conn, "sessions", d["s"])
                insert(conn, "usage_ledger", d["r"])
            conn.commit()


class GooseOlder(Goose):
    """A session from before the ledger: only the sums of the session are there."""
    fields = {
        "s.working_dir": "sql name", "s.created_at": "sql time", "s.provider_name": "sql name",
        "s.model_config_json.model_name": "~name", "s.accumulated_input_tokens": "sql count", "s.accumulated_output_tokens": "!sql count",
        "s.accumulated_cache_read_tokens": "sql count?", "s.accumulated_cache_write_tokens": "sql count?"}

    def document(self, name, out):
        s = super().document(name, out)["s"]
        return {"s": {**s, "model_config_json": {"model_name": "claude-sonnet-4-6"}, "accumulated_input_tokens": 1000,
                      "accumulated_output_tokens": out, "accumulated_cache_read_tokens": 0, "accumulated_cache_write_tokens": 0}}

    def write(self, home, docs):
        with contextlib.closing(_init_goose_db(home / ".local/share/goose/sessions/sessions.db", wal=False)) as conn:
            for d in docs.values():
                insert(conn, "sessions", {**d["s"], "model_config_json": json.dumps(d["s"]["model_config_json"])})
            conn.commit()


class Cline(Agent):
    fields = {
        "a.started_at": "~time", "a.cwd": "~name", "a.model": "~name", "a.provider": "~name", "a.parent_session_id": "~name",
        "b.origin": "any", "b.origin.mode": "any", "b.messages": "rows", "b.messages.0.id": "key", "b.messages.0.ts": "time",
        "b.messages.0.modelInfo.id": "name", "b.messages.0.modelInfo.provider": "name", "b.messages.0.metrics": "object",
        "b.messages.0.metrics.inputTokens": "count", "b.messages.0.metrics.outputTokens": "!count",
        "b.messages.0.metrics.cacheReadTokens": "count?", "b.messages.0.metrics.cacheWriteTokens": "count?"}

    def document(self, name, out):
        return {"a": {"session_id": name, "started_at": TS, "cwd": "/work/app", "model": "claude-sonnet-4-6",
                      "provider": "anthropic"},
                "b": {"version": 1, "origin": {"mode": "cli"}, "messages": [{
                          "id": f"id-{name}", "role": "assistant", "ts": MS,
                          "modelInfo": {"id": "claude-sonnet-4-6", "provider": "anthropic"}, "metrics": {
                              "inputTokens": 1000, "outputTokens": out, "cacheReadTokens": 0, "cacheWriteTokens": 0}}]}}

    def write(self, home, docs):
        for name, d in docs.items():
            folder = home / ".cline/data/sessions" / name
            put(folder / f"{name}.json", d["a"])
            put(folder / f"{name}.messages.json", d["b"])


class ClineTasks(Agent):
    fields = {
        "ts": "time", "say": "word", "modelInfo.providerId": "provider", "modelInfo.modelId": "name", "text.tokensIn": "count", "text.tokensOut": "!count",
        "text.cacheReads": "count?", "text.cacheWrites": "count?"}

    def document(self, name, out):
        return {"ts": MS, "type": "say", "say": "api_req_started", "modelInfo": {
                    "providerId": "openrouter", "modelId": "claude-sonnet-4-6"},
                "text": {"tokensIn": 1000, "tokensOut": out, "cacheReads": 0, "cacheWrites": 0}}

    def write(self, home, docs):
        for name, d in docs.items():
            put(home / ".cline/data/tasks" / name / "ui_messages.json", [{**d, "text": json.dumps(d["text"])}])


AGENTS = {c.__name__: c() for c in (Claude, Codex, Gemini, Antigravity, Kilo, OpenCode, Copilot, CopilotShutdown,
                                    CopilotDatabase, Qwen, QwenChat, Goose, GooseOlder, Cline, ClineTasks)}


def with_value(doc: dict, path: str, value) -> dict:
    doc = copy.deepcopy(doc)
    *above, last = path.split(".")
    at = doc
    for key, below in zip(above, (*above[1:], last)):
        at = at[int(key)] if isinstance(at, list) else at.setdefault(key, [{}] if below.isdigit() else {})
    at[last] = value
    return doc


def cases(agent: Agent):
    """(path, kind, name of the value, value, is it taken?, do the tokens count?)"""
    for path, kind in agent.fields.items():
        side, output, kind = kind.startswith("~"), kind.startswith("!"), kind.lstrip("~!")
        for name, value in VALUES.items():
            taken = name in TAKEN[kind]
            if name in LEFT_OUT.get(kind, ()) or (kind.startswith("sql") and name in NOT_IN_SQL) or (output and taken):
                continue
            yield path, kind, name, value, taken, taken or side


class OddCase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name).resolve() / "home"
        self.home.mkdir()
        own = ("TOKENBLAME_", "GIT_", "XDG_", "GOOSE_", "CLINE_", "QWEN_", "KILO_", "COPILOT_", "OPENCODE_")
        env = {k: v for k, v in os.environ.items() if not k.startswith(own)}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home), TOKENBLAME_TZ="UTC", TOKENBLAME_AUTHOR_ALLOW="none",
                   TOKENBLAME_SCAN_ROOTS=str(self.home / "projects"))
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def build(self, *args: str):
        """(return code, records, warnings, what was printed) of a real build in this process."""
        seen: list = []

        def harvest(**kw):
            seen[:] = harvesters.harvest_all(**kw)
            return seen[0], seen[1]
        out = io.StringIO()
        with mock.patch.object(cli, "harvest_all", harvest), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = cli.main(["build", "--shareable", "--out-dir", str(self.home / "out"), *args])
        self.assertEqual(rc, 0, out.getvalue()[-400:])
        self.assertNotIn("reader_errors", seen[1], "the last net caught an error that a reader should know")
        self.assertFalse(re.search("[\0-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]", out.getvalue()), "control characters printed")
        return seen[0], log_format.format_warnings(seen[0]), out.getvalue()


def outputs(records) -> Counter:
    return Counter(r.buckets.generated_output for r in records if r.status == "MEASURED" and r.bucket_fidelity == "4_bucket")


class TestOddValues(OddCase):
    maxDiff = None
    def check(self, name: str) -> None:
        agent = AGENTS[name]
        todo = list(cases(agent))
        docs = {"good": agent.document("good", 100)}
        for i, (path, _kind, _value_name, value, _taken, _counts) in enumerate(todo):
            if value == VALUES["text"] and isinstance(value, str) and path.rsplit(".", 1)[-1] != "cost_source":
                value = f"{value}-{i}"
            docs[f"case-{i}"] = with_value(agent.document(f"case-{i}", 1000 + 10 * i), path, value)
        agent.write(self.home, docs)
        first = self.build()
        for records, warnings, text in (first, self.build()):
            got = outputs(records)
            self.assertEqual(got[100], 1, "the good log")
            wrong = [f"{path} = {v}: {'counted' if got[1000 + 10 * i] else 'not counted'}"
                     for i, (path, _kind, v, _value, _taken, counts) in enumerate(todo) if got[1000 + 10 * i] != counts]
            self.assertEqual(wrong, [], f"{len(wrong)} of {len(todo)} cases")
            self.assertEqual(sum(got.values()), 1 + sum(c[5] for c in todo), "something else was counted")
            refused = Counter(c[0].rsplit(".", 1)[-1] for c in todo if not c[4])
            named: Counter = Counter()
            for w in warnings:
                named[w["field"].rsplit(".", 1)[-1]] += w["records"]
            self.assertEqual({k: (refused[k], named[k]) for k in refused.keys() | named.keys() if refused[k] != named[k]}, {},
                             "field: (odd values, values named by a warning)")
            self.assertGreaterEqual(text.count("WARNING"), 1)
        self.assertGreater(len(todo), 50)


for _name in AGENTS:
    setattr(TestOddValues, f"test_{_name.lower()}", lambda self, name=_name: self.check(name))


class Reads(dict):
    """A JSON object that remembers which of its keys a reader asked for."""
    asked: set[str] = set()
    on = True

    def get(self, key, default=None):
        self.asked.update({key} if Reads.on else ())
        return super().get(key, default)

    def __getitem__(self, key):
        self.asked.update({key} if Reads.on else ())
        return super().__getitem__(key)


def reads(v):
    return Reads({k: reads(x) for k, x in v.items()}) if isinstance(v, dict) else [reads(x) for x in v] if isinstance(v, list) else v


class TestTablesAreComplete(OddCase):
    maxDiff = None

    def test_every_key_that_a_reader_asks_for_is_tried(self):
        real_loads, unseen = log_format.loads, {}

        def quiet(fn):  # the check of the shape itself, and the search for unknown record types, are no use of a value
            def call(*args, **kw):
                before, Reads.on = Reads.on, False
                try:
                    return fn(*args, **kw)
                finally:
                    Reads.on = before
            return call
        with mock.patch.object(log_format, "loads", lambda text: reads(real_loads(text))), \
                mock.patch.object(log_format, "odd_field", quiet(log_format.odd_field)), \
                mock.patch.object(log_format, "has_token_counts", quiet(log_format.has_token_counts)):
            for name, agent in AGENTS.items():
                Reads.asked = set()
                home = self.home / name
                agent.write(home, {"good": agent.document("good", 100)})
                with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
                    records, stats = harvesters.harvest_all(cache_db=home / "cache.sqlite")
                self.assertEqual(outputs(records)[100], 1, name)
                self.assertNotIn("reader_errors", stats)
                tried = {part for c in type(agent).__mro__ for path in vars(c).get("fields", ()) for part in path.split(".")}
                unseen[name] = Reads.asked - tried
        self.assertEqual({k: sorted(v) for k, v in unseen.items() if v}, {})


if __name__ == "__main__":
    unittest.main()
