"""Guards of the two workflows; standard library only. Exit code 1 and one line per reason when something is wrong.

    python tests/release_check.py version             # pyproject.toml, __init__.py and README name one version
    python tests/release_check.py tag v3.1.0          # ... and the tag is that version, and HEAD is on origin/main
    python tests/release_check.py contents dist       # the wheel and the sdist hold only what is listed below
    python tests/release_check.py summary FILE LABEL [SMOKE]  # a Markdown line from the saved output of unittest"""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SDIST_FILES = frozenset({"PKG-INFO", "LICENSE", "NOTICE", "README.md", "pyproject.toml", "setup.cfg"})
CODE = re.compile(r"tokenblame/\w+\.py")
TEST = re.compile(r"tests/test\w*\.py")  # setuptools adds these to an sdist by itself
EGG = re.compile(r"tokenblame\.egg-info/(PKG-INFO|SOURCES\.txt|dependency_links\.txt|entry_points\.txt|top_level\.txt)")
INFO = re.compile(r"tokenblame-[\w.]+\.dist-info/(METADATA|RECORD|WHEEL|entry_points\.txt|top_level\.txt"
                  r"|licenses/(LICENSE|NOTICE))")


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def version_problems(root: Path) -> tuple[str, list[str]]:
    want = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    found = {
        "tokenblame/__init__.py": re.findall(r'__version__ = "([^"]+)"',
                                             (root / "tokenblame" / "__init__.py").read_text(encoding="utf-8")),
        "README.md": re.findall(r"TokenBlame\W{1,6}`v([^`]+)`", (root / "README.md").read_text(encoding="utf-8")),
    }
    return want, [f"{place} says {names or 'nothing'}, pyproject.toml says {want}"
                  for place, names in found.items() if set(names) != {want}]


def tag_problems(root: Path, tag: str) -> list[str]:
    want, out = version_problems(root)
    if tag != f"v{want}":
        out.append(f"the release tag is {tag!r}, the package is v{want}")
    if git(root, "merge-base", "--is-ancestor", "HEAD", "origin/main").returncode:
        out.append("this commit is not on origin/main")
    return out


def contents_problems(root: Path, dist: Path) -> list[str]:
    version, _ = version_problems(root)
    wheels, sdists = sorted(dist.glob("*.whl")), sorted(dist.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1 or len(list(dist.iterdir())) != 2:
        return [f"{dist} must hold one wheel and one sdist and nothing else"]
    tracked = set(git(root, "ls-files", "tokenblame", "tests").stdout.splitlines())
    out = [f"{p.name} is not version {version}" for p in (*wheels, *sdists) if f"tokenblame-{version}" not in p.name]
    with zipfile.ZipFile(wheels[0]) as z:
        in_wheel = [n for n in z.namelist() if not n.endswith("/")]
    for name in in_wheel:
        if not (INFO.fullmatch(name) or CODE.fullmatch(name) and name in tracked):
            out.append(f"{wheels[0].name}: {name} does not belong there")
    with tarfile.open(sdists[0]) as t:
        in_sdist = [(m.name.partition("/")[2], m.isfile()) for m in t.getmembers() if not m.isdir()]
    for name, regular in in_sdist:
        if not regular or not (name in SDIST_FILES or EGG.fullmatch(name)
                               or (CODE.fullmatch(name) or TEST.fullmatch(name)) and name in tracked):
            out.append(f"{sdists[0].name}: {name} does not belong there")
    code = {n for n in tracked if CODE.fullmatch(n)}
    for place, names in ((wheels[0].name, set(in_wheel)), (sdists[0].name, {n for n, _ in in_sdist})):
        out += [f"{place}: {n} is missing" for n in sorted(code - names)]
    return out


def summary(text: str, label: str, smoke: str = "") -> str:
    ran = re.findall(r"^Ran (\d+) tests?", text, re.M)
    end = re.findall(r"^(OK|FAILED)\b(.*)$", text, re.M)
    if not ran or not end:
        said = "**the test run did not finish**, so there is no count"
    else:
        n = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", end[-1][1])}
        said = f"{n.get('failures', 0) + n.get('errors', 0)} of {ran[-1]} tests failed, {n.get('skipped', 0)} skipped"
    return f"- {label}: {said}" + (f"; smoke test: {smoke}" if smoke else "")


def main(argv: list[str]) -> int:
    if argv[:1] == ["summary"] and len(argv) in (3, 4):
        path = Path(argv[1])
        print(summary(path.read_text(encoding="utf-8", errors="replace") if path.is_file() else "", *argv[2:]))
        return 0
    if argv == ["version"]:
        problems = version_problems(ROOT)[1]
    elif argv[:1] == ["tag"] and len(argv) == 2:
        problems = tag_problems(ROOT, argv[1])
    elif argv[:1] == ["contents"] and len(argv) == 2:
        problems = contents_problems(ROOT, Path(argv[1]))
    else:
        sys.exit(__doc__)
    for p in problems:
        print("REFUSED: " + p)
    if not problems:
        print("ok: " + " ".join(argv))
    return bool(problems)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
