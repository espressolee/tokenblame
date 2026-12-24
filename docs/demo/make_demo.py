"""Build the synthetic shareable demo: docs/demo/shareable-observatory.html.

usage: python docs/demo/make_demo.py [out_dir]   (default: this directory)

Everything is synthetic: three throwaway Git repositories created in a temporary directory with
fixed author/committer dates, seeded agent sessions on made-up model names (`demo-*`) priced by
an in-memory pricing table, and fixed timezone, salt and generation time. Running it twice gives
byte-identical output (tests/test_p1_docs.py checks this). No real transcript, path or model
name is read or written.
"""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tokenblame.joiner import _fetch_repo_commits_cached, build_observatory_ir  # noqa: E402
from tokenblame.redact import build_shareable_ir  # noqa: E402
from tokenblame.render import render_observatory_html  # noqa: E402
from tokenblame import joiner as _joiner  # noqa: E402
from tokenblame.schema import CommitEvidence, SessionRecord, TokenBuckets, user_pricing  # noqa: E402

OUT_NAME = "shareable-observatory.html"
SALT = "tokenblame-synthetic-demo"
UTC = dt.timezone.utc
AS_OF = dt.datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
GENERATED_AT = AS_OF.strftime("%Y-%m-%dT%H:%M:%SZ")
DAYS = 120
REPOS = ("demo-service", "demo-web", "demo-cli")
# (provider, made-up model id, USD per 1M: uncached input, cache write, cache read, output)
MODELS = (
    ("claude", "demo-large-model", (5.0, 6.25, 0.5, 25.0)),
    ("claude", "demo-small-model", (1.0, 1.25, 0.1, 5.0)),
    ("codex", "demo-coder-model", (2.0, 2.5, 0.2, 10.0)),
    ("gemini_cli", "demo-fast-model", (0.5, 0.5, 0.05, 3.0)),
    ("antigravity", "demo-ide-model", None),  # left unpriced on purpose: shows UNMEASURED handling
)
TOOLS = ("Bash", "Edit", "Read", "Write", "Grep", "Glob")


def _git(repo: Path, *args: str, when: dt.datetime | None = None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_AUTHOR_NAME": "Demo Dev", "GIT_AUTHOR_EMAIL": "dev@example.com",
                "GIT_COMMITTER_NAME": "Demo Dev", "GIT_COMMITTER_EMAIL": "dev@example.com",
                "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(repo.parent)})
    if when is not None:
        stamp = when.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        env.update({"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def _make_repos(base: Path, rng: random.Random) -> tuple[dict[str, tuple[str, str]], list[dict]]:
    """Three repos, ~one commit every other day each; some later commits rewrite earlier lines."""
    repo_map: dict[str, tuple[str, str]] = {}
    commits: list[dict] = []
    start = AS_OF - dt.timedelta(days=DAYS)
    for name in REPOS:
        repo = base / name
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "commit.gpgsign", "false")
        _git(repo, "config", "core.autocrlf", "false")
        files: dict[str, list[str]] = {}
        for k in range(DAYS // 2):
            when = start + dt.timedelta(days=2 * k, hours=9 + rng.randrange(8), minutes=rng.randrange(60))
            fname = f"pkg/module_{rng.randrange(6)}.py"
            lines = files.setdefault(fname, [])
            if lines and rng.random() < 0.35:  # rewrite part of the file: those lines do not survive
                cut = rng.randrange(len(lines))
                del lines[cut:cut + rng.randrange(1, 6)]
            for j in range(rng.randrange(3, 14)):
                lines.append(f"def {name.replace('-', '_')}_step_{k}_{j}(value):\n    return value * {k + j + 2}\n")
            path = repo / fname
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(lines), encoding="utf-8", newline="\n")
            _git(repo, "add", "-A")
            subj = f"{'fix' if rng.random() < 0.3 else 'feat'}: {name} change {k}"
            _git(repo, "commit", "-q", "-m", subj, when=when)
            oid = _git(repo, "rev-parse", "HEAD")
            commits.append({"oid": oid, "epoch_sec": when.timestamp(), "repo_root": str(repo.resolve()), "repo": name})
        repo_map[str(repo.resolve())] = ("Projects", name)
    return repo_map, commits


def _fx(rng: random.Random, heavy: bool) -> dict:
    tc = {t: rng.randrange(1, 30) for t in rng.sample(TOOLS, 4)}
    fx = {"turns": rng.randrange(4, 90), "tool_counts": tc, "max_streak": rng.randrange(1, 9),
          "max_repeat": rng.randrange(1, 12),
          "early_turns": {"fresh_input": rng.randrange(500, 6000), "cached_read": rng.randrange(2000, 60000)},
          "top_spikes": [{"turn": rng.randrange(1, 60), "generated_output": rng.randrange(2000, 25000),
                          "tools": rng.sample(TOOLS, 2)} for _ in range(2)]}
    if heavy:
        fx["loop_warning"] = f"FAILURE_LOOP(Bash:pytest x{rng.randrange(6, 15)}, err={rng.randrange(3, 6)})"
    return fx


def _sessions(rng: random.Random, repo_map: dict, commits: list[dict]) -> tuple[list[SessionRecord], list[dict]]:
    sessions: list[SessionRecord] = []
    receipts: list[dict] = []
    for i, c in enumerate(commits):
        prov, model, _ = MODELS[rng.randrange(len(MODELS))]
        ep = c["epoch_sec"] - rng.randrange(300, 3000)
        sid = f"demo-session-{i:04d}"
        sessions.append(SessionRecord(
            session_id=sid, provider=prov, model=model, status="MEASURED", bucket_fidelity="4_bucket",
            day=dt.datetime.fromtimestamp(ep, UTC).date().isoformat(),
            timestamp=dt.datetime.fromtimestamp(ep, UTC).isoformat(), epoch_sec=ep,
            cwd=c["repo_root"], request_count=rng.randrange(4, 60),
            buckets=TokenBuckets(uncached_input=rng.randrange(2000, 40000), cache_write=rng.randrange(0, 20000),
                                 cached_read=rng.randrange(20000, 600000), visible_output=rng.randrange(1500, 22000)),
            forensics=_fx(rng, False)))
        if prov in ("claude", "gemini_cli") and rng.random() < 0.55:  # transcript-proven exact link (writer v3)
            s = sessions[-1]
            s.session_start_epoch = ep
            s.session_end_epoch = c["epoch_sec"] + 60.0  # author date == committer date in these repos
            s.commit_evidence = [CommitEvidence(
                oid_token=c["oid"][:7], is_full_oid=False, evidence_kind="commit_stdout", evidence_cwd=c["repo_root"],
                call_epoch=c["epoch_sec"] - 2.0, result_epoch=c["epoch_sec"] + 2.0, call_id=f"demo-{i}")]
    roots = list(repo_map)
    for k in range(40):  # uncommitted high-burn and exploration sessions, plus a few outside any repo
        prov, model, _ = MODELS[rng.randrange(len(MODELS))]
        ep = (AS_OF - dt.timedelta(days=rng.randrange(DAYS), hours=rng.randrange(12))).timestamp()
        heavy = rng.random() < 0.5
        cwd = roots[rng.randrange(len(roots))] if rng.random() < 0.8 else "/home/demo/scratch"
        sessions.append(SessionRecord(
            session_id=f"demo-free-{k:03d}", provider=prov, model=model, status="MEASURED",
            bucket_fidelity="4_bucket", day=dt.datetime.fromtimestamp(ep, UTC).date().isoformat(),
            timestamp=dt.datetime.fromtimestamp(ep, UTC).isoformat(), epoch_sec=ep, cwd=cwd,
            request_count=rng.randrange(10, 120),
            buckets=TokenBuckets(uncached_input=rng.randrange(5000, 80000), cached_read=rng.randrange(50000, 900000),
                                 visible_output=rng.randrange(30000, 90000) if heavy else rng.randrange(800, 9000)),
            forensics=_fx(rng, heavy)))
    return sessions, receipts


_PINNED_ENV = ("TOKENBLAME_TZ", "HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
               "TOKENBLAME_DIR", "TOKENBLAME_SCAN_ROOTS", "TOKENBLAME_AUTHOR_ALLOW")


def build_demo_html() -> str:
    """Build the page with a pinned environment, restored afterwards.

    Survival runs read-only `git` children that drop `GIT_*` variables but still read the user's
    `~/.gitconfig` (e.g. `diff.algorithm=histogram` changes the sampled-line count), so HOME and
    the XDG dirs point at an empty temporary directory while the page is built.
    """
    saved = {k: os.environ.get(k) for k in _PINNED_ENV}
    try:
        with tempfile.TemporaryDirectory() as home:
            os.environ.update({"HOME": home, "USERPROFILE": home, "XDG_CONFIG_HOME": str(Path(home) / "xdg-config"),
                               "XDG_DATA_HOME": str(Path(home) / "xdg-data"), "TOKENBLAME_TZ": "UTC"})
            os.environ.pop("TOKENBLAME_DIR", None)
            os.environ.pop("TOKENBLAME_SCAN_ROOTS", None)
            os.environ.pop("TOKENBLAME_AUTHOR_ALLOW", None)  # rc5: an ambient opt-out would add the UNFILTERED banner
            return _build_demo_html()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _build_demo_html() -> str:
    rng = random.Random(20261201)
    rates = {m: r for _p, m, r in MODELS if r is not None}
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        repo_map, commits = _make_repos(base, rng)
        sessions, receipts = _sessions(rng, repo_map, commits)
        with user_pricing(rates):
            # discover_repos=False: never scan the real home; the three synthetic repos are the whole map.
            # Their commits are passed in directly for the same reason.
            # rc5 (review r2 M3): fetched through the author filter (every synthetic commit is by the demo
            # identity), so each carries author_kind=owner and counts as author-checked, not UNVERIFIED.
            commit_dicts = [c for root, (lane, name) in repo_map.items()
                            for c in _fetch_repo_commits_cached(root, lane, name, None,
                                                                author_allow=["dev@example.com"])]
            # The synthetic repos live in a temporary directory, which the writer-v3 temp-root gate (gate 1)
            # excludes from EXACT on real data; the demo lifts that one gate so the page shows the EXACT path.
            saved_prefixes = _joiner.TEMP_PATH_PREFIXES
            _joiner.TEMP_PATH_PREFIXES = ()
            try:
                ir = build_observatory_ir(sessions, commit_dicts, [], repo_map, {},
                                          provenance_records=receipts, discover_repos=False, compute_survival=True,
                                          as_of_epoch=AS_OF.timestamp())
            finally:
                _joiner.TEMP_PATH_PREFIXES = saved_prefixes
            ir["generated_at"] = GENERATED_AT
            s_ir = build_shareable_ir(ir, salt=SALT)
            html = render_observatory_html(s_ir, view_mode="public")
    if td in html:
        raise RuntimeError("temporary path leaked into the demo")
    return html


def main(argv: list[str]) -> int:
    out_dir = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent
    out = out_dir / OUT_NAME
    html = build_demo_html()
    out.write_bytes(html.encode("utf-8"))
    print(f"{out.name}: {len(html.encode('utf-8')):,} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
