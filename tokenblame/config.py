"""Optional, environment-driven settings. Every integration is OFF unless its variable is set."""
from __future__ import annotations

import fnmatch
from functools import lru_cache
import json
import ntpath
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import posixpath
import re
import shlex
from typing import Any, Optional

# Generic scan directories under $HOME (documented in README).
DEFAULT_SCAN_DIRS = ("projects", "code", "dev", "src", "work", "repos", "GitHub")
DEFAULT_LANE_LABELS = {"projects": "Projects"}
WORKSPACE_LANE = "Workspace"


def env_path(name: str) -> Optional[Path]:
    """Return the path in env var `name`, or None when unset/empty."""
    raw = os.environ.get(name, "").strip()
    return Path(raw).expanduser() if raw else None


def env_list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [p.strip() for p in raw.split(",") if p.strip()]


def scan_roots() -> list[Path]:
    """Default scan roots under $HOME plus `TOKENBLAME_SCAN_ROOTS` (os.pathsep-separated)."""
    roots = [Path.home() / d for d in DEFAULT_SCAN_DIRS]
    extra = os.environ.get("TOKENBLAME_SCAN_ROOTS", "")
    for part in extra.split(os.pathsep):
        part = part.strip()
        if part:
            roots.append(Path(part).expanduser())
    return roots


def path_patterns(name: str) -> list[str]:
    """Shell-style path patterns from env var `name` (os.pathsep-separated, `~` expanded); [] when unset.

    Each pattern is normalized in its own path rules (`path_flavour`), never the host's: a POSIX pattern such
    as `/srv/agents/*` matches POSIX transcript paths on a Windows host too, and `C:/x` becomes `C:\\x`."""
    out: list[str] = []
    for part in os.environ.get(name, "").split(os.pathsep):
        part = part.strip()
        if part:
            if part.startswith("~"):
                part = os.path.expanduser(part)
            out.append(path_flavour(part).normpath(part))
    return out


def looks_absolute(path: Any) -> bool:
    """True for a POSIX absolute path, a Windows drive path (`C:\\x`, `C:/x`) or a UNC path. Pure string test."""
    s = str(path or "")
    if s.startswith("/") or s.startswith("\\\\"):
        return True
    return len(s) >= 3 and s[0].isalpha() and s[1] == ":" and s[2] in "\\/"


def is_windows_path(path: Any) -> bool:
    """True for a Windows drive (`C:...`) or UNC (`\\\\host\\share`) path. Pure string test, host-independent."""
    return _is_windows(str(path or ""))


# A build asks these about the same few thousand paths millions of times; each answer depends on the text alone.
@lru_cache(maxsize=1 << 17)
def _is_windows(s: str) -> bool:
    return s.startswith("\\\\") or (len(s) >= 2 and s[0].isalpha() and s[1] == ":")


@lru_cache(maxsize=1 << 17)
def _key(s: str) -> str:
    mod = ntpath if _is_windows(s) else posixpath
    return mod.normcase(mod.normpath(s))


def path_flavour(path: Any):
    """`ntpath` for a Windows-shaped path, else `posixpath`. A path recorded in a transcript keeps the rules
    of the OS that wrote it, whatever OS reads it: `os.path` would turn `/home/x` into `\\home\\x` on Windows."""
    return ntpath if is_windows_path(path) else posixpath


def path_key(path: Any) -> str:
    """Comparison key: normalized in the path's own flavour; a Windows path is also case- and slash-folded."""
    return _key(str(path))


def pure_path(path: Any):
    """`PureWindowsPath` or `PurePosixPath` of `path`, chosen by `path_flavour` (no filesystem access)."""
    return (PureWindowsPath if path_flavour(path) is ntpath else PurePosixPath)(str(path))


def path_within(path: Any, root: Any, strictly: bool = False) -> bool:
    """True when `path` is `root` or lies below it (with `strictly`, only below it). Both are read in their own
    path rules, so a Windows pair compares case- and slash-insensitively; paths of different flavours never match."""
    if not path or not root:
        return False
    mod = path_flavour(path)
    if path_flavour(root) is not mod:
        return False
    pk, rk = path_key(path), path_key(root)
    if pk == rk:
        return not strictly
    return pk.startswith(rk if rk.endswith(mod.sep) else rk + mod.sep)


def path_map() -> list[tuple[PureWindowsPath, str]]:
    """`TOKENBLAME_PATH_MAP`: `<Windows folder>=<folder here>` pairs separated by `;`, longest folder first."""
    pairs = []
    for part in filter(str.strip, os.environ.get("TOKENBLAME_PATH_MAP", "").split(";")):
        src, _, dst = (x.strip() for x in part.rpartition("="))
        if not (is_windows_path(src) and looks_absolute(src) and dst.startswith("/")):
            raise SystemExit(f"TOKENBLAME_PATH_MAP: cannot read {part.strip()!r}; write C:\\folder=/folder, "
                             "with ; between two pairs")
        pairs.append((PureWindowsPath(src), dst))
    return sorted(pairs, key=lambda p: -len(p[0].parts))


_DRIVE_AS_FOLDER = re.compile(r"^/(?:mnt/)?([A-Za-z]):?(?=/|$)")  # /c/x (Git Bash), /mnt/c/x (WSL), /c:/x (URL)


def map_path(path: Any, pairs: list[tuple[PureWindowsPath, str]]) -> Any:
    """`path` as this machine sees it when it lies in a mapped Windows folder, else `path` unchanged."""
    if not path or not pairs:
        return path
    win = _DRIVE_AS_FOLDER.sub(r"\1:\\", str(path))
    if is_windows_path(win):
        p = PureWindowsPath(ntpath.normpath(win))
        for src, dst in pairs:
            if path_within(p, src):
                return posixpath.join(dst, *p.parts[len(src.parts):])
    return path


def outside_path_map(path: Any) -> bool:
    """With a path map set: a Windows path that no pair covered. Its folder is not here, so nothing may guess it."""
    pairs = path_map()
    return bool(pairs) and is_windows_path(_DRIVE_AS_FOLDER.sub(r"\1:", str(path))) and not any(
        path_within(path, dst) for _, dst in pairs)


_WINDOWS_TEXT = re.compile(r"(?:^|[\s\"'=(;&|])[A-Za-z]:\\[\w.$ -][\w.$ \\-]|\\[\w.-]+\.(?:exe|cmd|bat)\b", re.IGNORECASE)
_BARE_PROGRAM = re.compile(r"^\s*([A-Za-z]:\\[^\"':;&|<>\n]*?\.(?:exe|cmd|bat))(?=\s|$)", re.IGNORECASE)
_PROGRAM_SUFFIX = re.compile(r"\.(?:exe|cmd|bat)$", re.IGNORECASE)


def shell_lexer(text: str, **kw: Any) -> shlex.shlex:
    """A POSIX `shlex` that keeps the backslashes when the command is written with Windows paths."""
    lex = shlex.shlex(text, posix=True, **kw)
    lex.whitespace_split = True
    if _WINDOWS_TEXT.search(text):
        lex.escape = ""
    return lex


def shell_split(text: str) -> list[str]:
    """`shlex.split`, for Windows paths too, also for a program path with spaces and no quotes."""
    lex = shell_lexer(_BARE_PROGRAM.sub(r'"\1"', text))
    lex.commenters = ""
    return list(lex)


def command_name(word: str) -> str:
    """Last part of a program path: `git` for `/usr/bin/git` and for `C:\\Program Files\\Git\\cmd\\git.exe`."""
    if _PROGRAM_SUFFIX.search(word) or is_windows_path(word):
        return _PROGRAM_SUFFIX.sub("", ntpath.basename(word)).lower()
    return word.rsplit("/", 1)[-1]


def matches_path_pattern(path: Optional[str],patterns: list[str], strictly_below: bool = False) -> bool:
    """True when `path` (or one of its ancestors) matches one of `patterns` (fnmatch; `*` may span `/`).

    With `strictly_below`, only proper ancestors count, so the matching directory itself is excluded.
    A Windows-shaped path is compared case-insensitively and with `/` and `\\` as equals, as Windows does.
    """
    if not path or not patterns or not looks_absolute(path):
        return False
    return _matches(str(path), tuple(patterns), strictly_below)


@lru_cache(maxsize=1 << 16)
def _matches(path: str, patterns: tuple[str, ...], strictly_below: bool) -> bool:
    mod = path_flavour(path)
    pure = PureWindowsPath if mod is ntpath else PurePosixPath
    p = pure(mod.normpath(str(path)))
    pats = [ntpath.normcase(pat) for pat in patterns] if mod is ntpath else patterns
    cands = list(p.parents) if strictly_below else [p, *p.parents]
    for anc in cands:
        a = mod.normcase(str(anc))
        if anc.parent == anc:  # filesystem root ("/" or "C:\\")
            break
        if any(fnmatch.fnmatchcase(a, pat) for pat in pats):
            return True
    return False


# The value `none` (any case) turns a setting off, the same as leaving it unset; it is never read as a path.
_OFF = "none"


def _env_off(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() == _OFF


def board_root(path: Optional[Path]) -> Optional[Path]:
    """A board root; a path that names `<root>/board/handoff` itself is read as `<root>`."""
    if path is None:
        return None
    p = Path(path).expanduser()
    return p.parent.parent if p.name == "handoff" and p.parent.name == "board" else p


# Opt-in settings with no default value. Each is read at call time, so a change applies to the next build.
def wb_root() -> Optional[Path]:
    """`TOKENBLAME_WB_ROOT`: the handoff board root (its `board/handoff` directory may be given instead);
    None when unset or `none`."""
    if _env_off("TOKENBLAME_WB_ROOT"):
        return None
    return board_root(env_path("TOKENBLAME_WB_ROOT"))


def agy_sessions_root() -> Optional[Path]:
    """`TOKENBLAME_AGY_SESSIONS_ROOT`: a directory of per-agent Antigravity data dirs laid out as
    `<root>/<sid>/brain/<conversation>/...` (each `<sid>` may hold its own `conversation_summaries.db`), harvested
    read-only beside the IDE and CLI stores; None when unset or `none`."""
    if _env_off("TOKENBLAME_AGY_SESSIONS_ROOT"):
        return None
    return env_path("TOKENBLAME_AGY_SESSIONS_ROOT")


def protective_paths() -> list[str]:
    """`TOKENBLAME_PROTECTIVE_PATHS`: high-burn sessions under these paths are PROTECTIVE_VERDICT."""
    return path_patterns("TOKENBLAME_PROTECTIVE_PATHS")


def protective_tokens() -> list[str]:
    """`TOKENBLAME_PROTECTIVE_TOKENS`: comma-separated path-component words (for example `audit,review`)."""
    return [t.lower() for t in env_list("TOKENBLAME_PROTECTIVE_TOKENS")]


def control_plane_paths() -> list[str]:
    """`TOKENBLAME_CONTROL_PLANE_PATHS`: sessions under these paths count as control-plane spend (the
    CONTROL_PLANE bucket); [] when unset or `none`."""
    if _env_off("TOKENBLAME_CONTROL_PLANE_PATHS"):
        return []
    return path_patterns("TOKENBLAME_CONTROL_PLANE_PATHS")


def result_roots() -> list[str]:
    """`TOKENBLAME_RESULT_ROOTS`: directories (patterns) whose deliverable files count as linked work;
    [] when unset or `none`."""
    if _env_off("TOKENBLAME_RESULT_ROOTS"):
        return []
    return path_patterns("TOKENBLAME_RESULT_ROOTS")


def report_command() -> list[str]:
    """`TOKENBLAME_REPORT_COMMAND`: shell words of a command that names a session's own report with
    `--report-path`, for example `mytool send --type done`; [] when unset or unparsable."""
    raw = os.environ.get("TOKENBLAME_REPORT_COMMAND", "").strip()
    if not raw:
        return []
    try:
        return shlex.split(raw)
    except ValueError:
        return []


# Author identities that are local automation by construction (no public mail domain). Matched case-insensitively
# against a commit's author EMAIL with shell-style wildcards (never the name); extended by TOKENBLAME_BOT_AUTHORS.
DEFAULT_LOCAL_BOT_AUTHORS = ("*@localhost", "*@local", "*.local", "*@local.invalid", "*.invalid",
                             "noreply@anthropic.com")
REPO_TYPES = ("software", "static_docs", "bot_state")


def author_allow() -> list[str]:
    """`TOKENBLAME_AUTHOR_ALLOW`: comma-separated author email addresses or email wildcards (the owner's
    identities). When set, only commits whose author email (`%ae`) matches it or a local-bot pattern are counted;
    the author name is never matched. [] when unset (see `resolve_author_allow` for the per-repo default) or set
    to an opt-out word (`none`, `off`, `0`, `false`)."""
    if _author_allow_opt_out():
        return []
    return [p.lower() for p in env_list("TOKENBLAME_AUTHOR_ALLOW")]


# Explicit opt-out words for TOKENBLAME_AUTHOR_ALLOW only (the shared `_env_off` stays `none`-only).
AUTHOR_ALLOW_OFF = ("none", "off", "0", "false")
AUTHOR_SOURCES = ("env", "git_config_auto", "unconfigured", "opt_out_none")


def _author_allow_opt_out() -> bool:
    return os.environ.get("TOKENBLAME_AUTHOR_ALLOW", "").strip().lower() in AUTHOR_ALLOW_OFF


def valid_author_email(e: str) -> bool:
    """A discovered identity is usable only as a plain address: one local part, one domain, no whitespace, no
    list separator and no wildcard character (a git config value is never a pattern)."""
    e = (e or "").strip()
    if not e or any(ch.isspace() for ch in e) or any(ch in e for ch in ",*?[]"):
        return False
    local, sep, domain = e.rpartition("@")
    return bool(sep and local and domain)


def discover_author_emails(repo_root: Optional[str]) -> list[str]:
    """The identities this machine commits under for `repo_root`: `git -C <repo_root> config --get-all
    user.email` (repo, then global and system scope as git resolves them) plus `GIT_AUTHOR_EMAIL` when set.
    With no repo (doctor) the config is read outside any repository. Invalid entries are dropped; lower-cased,
    order kept, de-duplicated."""
    import subprocess

    raw: list[str] = []
    cmd = ["git", "--no-optional-locks"] + (["-C", str(repo_root)] if repo_root else []) + ["config", "--get-all", "user.email"]
    # Review r1 M1: the same isolation as commit enumeration (`gitenv.clean_git_env`): no inherited GIT_* variable
    # (GIT_DIR, GIT_CONFIG_GLOBAL / _COUNT / _PARAMETERS, ...) may point the lookup at another repository or
    # inject an identity. GIT_AUTHOR_EMAIL is read below on purpose, from our own environment.
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False, env=child_env,
                              cwd=None if repo_root else str(Path.home()))
        if proc.returncode == 0:
            raw.extend(proc.stdout.splitlines())
    except (OSError, subprocess.SubprocessError):
        pass
    env_email = os.environ.get("GIT_AUTHOR_EMAIL", "")
    if env_email.strip():
        raw.append(env_email)
    out: list[str] = []
    for e in raw:
        e = e.strip().lower()
        if valid_author_email(e) and e not in out:
            out.append(e)
    return out


def global_git_emails_from_files(home: Optional[Path] = None) -> list[str]:
    """`user.email` from the global git config FILES, read without a git subprocess (doctor never spawns git):
    `GIT_CONFIG_GLOBAL` when set, else `$XDG_CONFIG_HOME/git/config` (or `~/.config/git/config`) and
    `~/.gitconfig`. `[include]` / `[includeIf]` are not followed and system config is not read, so a miss here can
    only make doctor say UNCONFIGURED (a loud false alarm), never hide one; builds use git's own resolution.
    Review r1 M1: like the build (which runs git without any inherited GIT_* variable), `GIT_CONFIG_GLOBAL` is
    ignored: the files are `$XDG_CONFIG_HOME/git/config` (or `~/.config/git/config`) and `~/.gitconfig`."""
    h = Path(home) if home is not None else Path.home()
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    files = [(Path(xdg) if xdg else h / ".config") / "git" / "config", h / ".gitconfig"]
    raw: list[str] = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        section = ""
        for line in text.splitlines():
            s = line.strip()
            if not s or s[0] in "#;":
                continue
            if s.startswith("["):
                section = s[1:s.find("]")].strip().lower() if "]" in s else ""
                continue
            if section != "user" or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip().lower() == "email":
                v = v.split(" #", 1)[0].split(" ;", 1)[0].strip().strip('"')
                raw.append(v)
    env_email = os.environ.get("GIT_AUTHOR_EMAIL", "")
    if env_email.strip():
        raw.append(env_email)
    out: list[str] = []
    for e in raw:
        e = e.strip().lower()
        if valid_author_email(e) and e not in out:
            out.append(e)
    return out


def resolve_author_allow_no_git(home: Optional[Path] = None) -> tuple[list[str], str]:
    """`resolve_author_allow(None)` for doctor, with the identity read from the config files (no subprocess)."""
    if _author_allow_opt_out():
        return [], "opt_out_none"
    env = author_allow()
    if env:
        return env, "env"
    emails = global_git_emails_from_files(home)
    if not emails:
        return [], "unconfigured"
    return emails + [p for p in DEFAULT_LOCAL_BOT_AUTHORS if p not in emails], "git_config_auto"


def resolve_author_allow(repo_root: Optional[str]) -> tuple[list[str], str]:
    """(allow patterns, source) for one repo.

    * an opt-out word (`none|off|0|false`): ([], "opt_out_none"), every commit counted, stated as UNFILTERED;
    * a pattern list: (patterns, "env"), rc4 behaviour (wildcards allowed, email only);
    * unset or blank: the repo's git identities (`discover_author_emails`) plus `DEFAULT_LOCAL_BOT_AUTHORS`,
      source "git_config_auto"; with 0 valid identities ([], "unconfigured"): no filter can be built, which every
      surface (doctor, build summary, IR, observatory.html) states as UNFILTERED / UNCONFIGURED."""
    if _author_allow_opt_out():
        return [], "opt_out_none"
    env = author_allow()
    if env:
        return env, "env"
    emails = discover_author_emails(repo_root)
    if not emails:
        return [], "unconfigured"
    return emails + [p for p in DEFAULT_LOCAL_BOT_AUTHORS if p not in emails], "git_config_auto"


def author_filter_warning(source: str, *, unconfigured_repos: int = 0, total_repos: int = 0) -> Optional[str]:
    """The loud line every surface shows when commits are counted without an author filter, or None."""
    if source == "opt_out_none":
        return ("UNFILTERED: author filter disabled by explicit opt-out (TOKENBLAME_AUTHOR_ALLOW=none); every "
                "commit in a scanned repo counts as yours, including other people's.")
    if source == "unconfigured":
        return ("UNFILTERED / UNCONFIGURED: no author identity found (TOKENBLAME_AUTHOR_ALLOW unset, no git "
                "user.email, no GIT_AUTHOR_EMAIL); every commit counts as yours, including other people's. Fix: "
                "git config --global user.email <you> or export TOKENBLAME_AUTHOR_ALLOW=<your emails>.")
    if unconfigured_repos:
        return (f"UNFILTERED / UNCONFIGURED in {unconfigured_repos} of {total_repos} repos: no git user.email "
                "there, so their commits are counted unfiltered. Fix: set user.email in those repos or export "
                "TOKENBLAME_AUTHOR_ALLOW=<your emails>.")
    return None


def bot_authors() -> list[str]:
    """Local-bot author patterns: the built-in local-only domains plus `TOKENBLAME_BOT_AUTHORS` (comma-separated)."""
    return list(DEFAULT_LOCAL_BOT_AUTHORS) + [p.lower() for p in env_list("TOKENBLAME_BOT_AUTHORS")]


def repo_type_overrides() -> dict[str, str]:
    """`TOKENBLAME_REPO_TYPES`: comma-separated `<repo name or path pattern>=<software|static_docs|bot_state>`."""
    out: dict[str, str] = {}
    for item in env_list("TOKENBLAME_REPO_TYPES"):
        k, sep, v = item.partition("=")
        if sep and k.strip() and v.strip().lower() in REPO_TYPES:
            out[k.strip()] = v.strip().lower()
    return out


def lane_labels() -> dict[str, str]:
    """Directory name -> lane label; `TOKENBLAME_LANE_LABELS` is an optional JSON object."""
    labels = dict(DEFAULT_LANE_LABELS)
    raw = os.environ.get("TOKENBLAME_LANE_LABELS", "").strip()
    if raw:
        try:
            extra = json.loads(raw)
        except ValueError:
            extra = {}
        if isinstance(extra, dict):
            labels.update({str(k): str(v) for k, v in extra.items()})
    return labels
