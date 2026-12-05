#!/usr/bin/env python3
"""Check a proof of a posted gap (RULES.md §10, JOIN.md). Standard library only.

A gap is an open issue labelled `gap`, opened by a maintainer, whose body holds one ```lean
block: the skeleton. A proof of gap #N is one new file, lean/Outside/G<N>.lean, whose theorem
`G<N>` has exactly the skeleton's statement. This script is the judge.

    python3 tools/gap_check.py lean/Outside/G412.lean   # your own file, before opening a PR
    python3 tools/gap_check.py --pr 731                  # maintainer: judge pull request #731
    python3 tools/gap_check.py --ci                      # GitHub Actions (advisory only)

Maintainers run --pr from an up-to-date checkout of main, so the PR cannot change its own judge.
It prints ACCEPTED or REJECTED: <reason> on the last line; exit code 0 only for ACCEPTED.

Order matters: every static check runs before Lean is started, because the build executes the
file. Then the file is compiled as module Outside.G<N> with warnings as errors, and a separate
file, which imports it in a clean context, checks that `_root_.G<N>` has the skeleton's
statement and depends on no axiom beyond propext, Classical.choice and Quot.sound.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

REPO = "SzymonPawlus/clanker-solving-riemman-hypothesis-inator"
MAINTAINERS = {"SzymonPawlus", "Flow-25"}          # may post gaps
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEAN_DIR = os.path.join(ROOT, "lean")
PATH_RE = re.compile(r"^lean/Outside/G(\d+)\.lean$")
MAX_BYTES = 512 * 1024
TIME_LIMIT = 30 * 60                                  # seconds for the compile
ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
ALLOWED_OPTIONS = {"maxRecDepth", "maxHeartbeats", "synthInstance.maxSize", "synthInstance.maxHeartbeats"}
# Words that may not appear anywhere outside comments.
BANNED_WORDS = ["sorry", "admit", "axiom", "native_decide", "initialize", "builtin_initialize",
                "macro", "macro_rules", "syntax", "notation", "infix", "infixl", "infixr", "prefix",
                "postfix", "elab", "elab_rules", "run_cmd", "run_tac", "run_elab", "unsafe",
                "implemented_by", "extern", "opaque", "local_notation", "declare_syntax_cat",
                "Lean.Elab", "Lean.Meta", "IO", "ofReduceBool", "decide_by_kernel",
                # An instance, class or unification hint declared in the file would also be in
                # scope when the statement is checked, and could change what the statement means.
                "instance", "class", "unif_hint", "deriving", "export", "attribute"]
# Commands that run or inspect code. Lean accepts a command anywhere, not only at the start of a
# line, so these are banned anywhere; a bare # (Mathlib's #s, the size of s) stays allowed.
BANNED_COMMANDS = re.compile(r"#(eval|exit|print|check|reduce|guard\w*|synth|help|lint|find|where|time|"
                             r"compile\w*|test|sample|norm_num|simp|conv|explode|lookup|leansearch|loogle|moogle)\b")


class Reject(Exception):
    pass


# ------------------------------------------------------------------ fetching

def get_json(url):
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "gap-check"})
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def get_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": "gap-check"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def gap_skeleton(n):
    issue = get_json(f"https://api.github.com/repos/{REPO}/issues/{n}")
    if "pull_request" in issue:
        raise Reject(f"#{n} is a pull request, not a gap")
    if issue["state"] != "open":
        raise Reject(f"gap #{n} is closed (already proved, or withdrawn)")
    if "gap" not in {l["name"] for l in issue["labels"]}:
        raise Reject(f"issue #{n} is not labelled gap")
    if issue["user"]["login"] not in MAINTAINERS:
        raise Reject(f"issue #{n} was not opened by a maintainer")
    blocks = re.findall(r"```lean[ \t]*\r?\n(.*?)```", issue["body"] or "", re.S)
    if len(blocks) != 1:
        raise Reject(f"gap #{n} must hold exactly one ```lean block (found {len(blocks)}); tell a maintainer")
    return blocks[0].replace("\r\n", "\n")


# ------------------------------------------------------------------ parsing

def strip_comments(src):
    """Remove -- line comments and nested /- -/ block comments (docstrings included)."""
    out, i, depth, n = [], 0, 0, len(src)
    while i < n:
        if src.startswith("/-", i):
            depth += 1; i += 2; continue
        if depth and src.startswith("-/", i):
            depth -= 1; i += 2; continue
        if depth:
            out.append("\n" if src[i] == "\n" else " "); i += 1; continue
        if src.startswith("--", i):
            j = src.find("\n", i)
            i = n if j < 0 else j
            continue
        out.append(src[i]); i += 1
    if depth:
        raise Reject("unclosed /- comment")
    return "".join(out)


def parse_skeleton(sk, n):
    code = strip_comments(sk)
    imports = re.findall(r"^import\s+(\S+)\s*$", code, re.M)
    opens = re.findall(r"^(open\s+[^\n]+)$", code, re.M)
    m = re.search(rf"^theorem\s+G{n}\s*:(.*):=\s*(?:by\s+)?sorry\s*$", code, re.M | re.S)
    if not m:
        raise Reject(f"gap #{n}'s skeleton must end with 'theorem G{n} : <statement> := by sorry'; tell a maintainer")
    rest = re.sub(r"^(import|open)\s+[^\n]*$", "", code[:m.start()], flags=re.M).strip()
    if rest:
        raise Reject(f"gap #{n}'s skeleton may hold only imports, open lines and the theorem; tell a maintainer")
    return imports, opens, m.group(1).strip()


def static_checks(src, n, skeleton_imports):
    if len(src.encode()) > MAX_BYTES:
        raise Reject(f"file larger than {MAX_BYTES // 1024} KiB")
    code = strip_comments(src)
    if '"' in code:
        raise Reject("string literals (double quotes) are not allowed")
    for w in BANNED_WORDS:
        if re.search(rf"(?<![\w.']){re.escape(w)}(?![\w'])", code):
            raise Reject(f"'{w}' is not allowed")
    m = BANNED_COMMANDS.search(code)
    if m:
        raise Reject(f"#{m.group(1)} is not allowed")
    for line_no, line in enumerate(code.split("\n"), 1):
        s = line.strip()
        if re.match(r"#[A-Za-z_]", s):
            raise Reject(f"line {line_no}: # commands are not allowed")
        for opt in re.findall(r"\bset_option\s+([\w.]+)", s):
            if opt not in ALLOWED_OPTIONS:
                raise Reject(f"line {line_no}: set_option {opt} is not allowed")
    for attrs in re.findall(r"@\[([^\]]*)\]", code):
        for a in attrs.split(","):
            if a.strip() not in ("simp", "local simp"):
                raise Reject(f"attribute @[{a.strip()}] is not allowed (only simp)")
    for imp in re.findall(r"^\s*import\s+(\S+)", code, re.M):
        if not (imp == "Mathlib" or imp.startswith("Mathlib.") or imp.startswith("Verified.")
                or imp.startswith("Outside.") or imp in skeleton_imports):
            raise Reject(f"import {imp} is not allowed (Mathlib, Verified, Outside only)")
    if not re.search(rf"^theorem\s+G{n}\b", code, re.M):
        raise Reject(f"no top-level 'theorem G{n}' at the start of a line")


# ------------------------------------------------------------------ Lean

def run(cmd, cwd, env=None, timeout=TIME_LIMIT):
    try:
        p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Reject(f"Lean took longer than {timeout // 60} minutes")
    return p.returncode, (p.stdout + p.stderr).strip()


def lean_check(src, n, imports, opens, statement, lean_dir):
    if not shutil.which("lake"):
        raise Reject("lake not found: install elan (see lean/README.md)")
    tmp = tempfile.mkdtemp(prefix="gapcheck-")
    try:
        os.makedirs(os.path.join(tmp, "Outside"))
        mod = os.path.join(tmp, "Outside", f"G{n}.lean")
        with open(mod, "w") as f:
            f.write(src)
        code, lp = run(["lake", "env", "printenv", "LEAN_PATH"], lean_dir)
        if code:
            raise Reject("could not read LEAN_PATH from lake: " + lp[-500:])
        verified = sorted({i for i in re.findall(r"^\s*import\s+(Verified\.\S+)", strip_comments(src), re.M)} |
                          {i for i in imports if i.startswith("Verified.")})
        if verified:
            code, out = run(["lake", "build", *verified], lean_dir)
            if code:
                raise Reject("could not build the Verified modules the file imports:\n" + out[-2000:])
        env = dict(os.environ, LEAN_PATH=lp + os.pathsep + tmp)
        # The same options lean/lakefile.toml gives the Outside library, so an accepted file
        # also passes `lake build --wfail` on main.
        code, out = run(["lean", "-DwarningAsError=true", "-DrelaxedAutoImplicit=false",
                         "-DmaxSynthPendingDepth=3", f"--root={tmp}", mod,
                         "-o", os.path.join(tmp, "Outside", f"G{n}.olean")], lean_dir, env)
        if code:
            raise Reject("the file does not compile (warnings count as errors):\n" + out[-3000:])
        check = os.path.join(tmp, "Check.lean")
        with open(check, "w") as f:
            f.write("".join(f"import {i}\n" for i in imports) + f"import Outside.G{n}\n"
                    + "".join(o + "\n" for o in opens)
                    + f"\nexample : {statement} := _root_.G{n}\n\n#print axioms _root_.G{n}\n")
        code, out = run(["lean", check], lean_dir, env)
        if code:
            raise Reject(f"theorem G{n} does not have the posted statement:\n" + out[-3000:])
        m = re.search(r"depends on axioms: \[(.*?)\]", out, re.S)
        used = {a.strip() for a in m.group(1).split(",")} if m else set()
        if not m and "does not depend on any axioms" not in out:
            raise Reject("could not read the axioms of the theorem:\n" + out[-1000:])
        extra = used - ALLOWED_AXIOMS
        if extra:
            raise Reject("the proof depends on axioms that are not allowed: " + ", ".join(sorted(extra)))
        return used
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ the three ways in

def judge(path, src, lean_dir, skeleton=None):
    m = PATH_RE.match(path)
    if not m:
        raise Reject(f"{path}: a proof must be one file named lean/Outside/G<issue number>.lean")
    n = int(m.group(1))
    imports, opens, statement = parse_skeleton(skeleton if skeleton is not None else gap_skeleton(n), n)
    static_checks(src, n, imports)
    axioms = lean_check(src, n, imports, opens, statement, lean_dir)
    return n, axioms


def pr_files(pr):
    files, page = [], 1
    while True:
        batch = get_json(f"https://api.github.com/repos/{REPO}/pulls/{pr}/files?per_page=100&page={page}")
        files += batch
        if len(batch) < 100:
            return files
        page += 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file", nargs="?", help="a local lean/Outside/G<N>.lean to check")
    ap.add_argument("--pr", type=int, help="judge this pull request (maintainers, from main)")
    ap.add_argument("--ci", action="store_true", help="judge the files changed against origin/main")
    ap.add_argument("--skeleton", help="with a local file: read the skeleton from this file instead of the issue (testing)")
    ap.add_argument("--lean-dir", default=LEAN_DIR, help="the Lean project to build in (default: lean/)")
    a = ap.parse_args()
    try:
        if a.pr:
            pr = get_json(f"https://api.github.com/repos/{REPO}/pulls/{a.pr}")
            if pr["state"] != "open":
                raise Reject(f"pull request #{a.pr} is not open")
            files = pr_files(a.pr)
            if len(files) != 1:
                raise Reject(f"a proof PR changes exactly one file; #{a.pr} changes {len(files)}")
            f = files[0]
            if f["status"] != "added":
                raise Reject(f"{f['filename']} must be a new file (status: {f['status']})")
            src = get_text(f["raw_url"]).decode("utf-8")
            n, axioms = judge(f["filename"], src, a.lean_dir)
            print(f"head {pr['head']['sha']} by @{pr['user']['login']}")
        elif a.ci:
            base = os.environ.get("GAP_BASE", "origin/main")
            out = subprocess.run(["git", "diff", "--name-status", f"{base}...HEAD"], cwd=ROOT,
                                 capture_output=True, text=True, check=True).stdout.split("\n")
            changed = [l.split("\t") for l in out if l.strip()]
            if len(changed) != 1:
                raise Reject(f"a proof PR changes exactly one file; this one changes {len(changed)}")
            status, path = changed[0][0], changed[0][-1]
            if status != "A":
                raise Reject(f"{path} must be a new file")
            with open(os.path.join(ROOT, path), encoding="utf-8") as fh:
                n, axioms = judge(path, fh.read(), a.lean_dir)
        elif a.file:
            rel = os.path.relpath(os.path.abspath(a.file), ROOT)
            sk = open(a.skeleton, encoding="utf-8").read() if a.skeleton else None
            with open(a.file, encoding="utf-8") as fh:
                n, axioms = judge(rel, fh.read(), a.lean_dir, sk)
        else:
            ap.error("give a file, --pr N or --ci")
    except Reject as e:
        print(f"REJECTED: {e}")
        return 1
    except urllib.error.HTTPError as e:
        print(f"REJECTED: GitHub answered {e.code} for {e.url}")
        return 1
    print(f"ACCEPTED: G{n} proves gap #{n}; axioms: {', '.join(sorted(axioms)) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
