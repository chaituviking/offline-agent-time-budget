#!/usr/bin/env python3
"""SSG Gate: differential, veto-only patch verification with monotone best-candidate ordering.

Subcommands (called by the model via run_skill_script):
  gate.py check     -> verdict PASS / WEAK / REJECT on the current working tree;
                       updates /tmp/best.patch iff verdict >= best so far (monotone rule)
  gate.py next      -> revert working tree to baseline to start a NEW attempt
  gate.py finalize  -> restore the best verified candidate onto the baseline tree

Stdlib only. Writes nothing inside /workspace except via git revert/apply.
Output capped at ~1,200 chars. The Gate is a veto and tie-breaker, never guidance.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

def _resolve_ws():
    # The ADK skill wrapper chdirs into a temp dir before running this script.
    # Docker: /workspace is real. Subprocess sandbox: repo is exposed via PWD/PYTHONPATH.
    for c in (os.environ.get("SSG_WORKSPACE"), "/workspace", os.environ.get("PWD"),
              (os.environ.get("PYTHONPATH") or "").split(os.pathsep)[0]):
        if c and os.path.isdir(os.path.join(c, ".git")):
            return c
    return "/workspace"


def _resolve_tmp():
    # Subprocess sandbox maps the model's /tmp to $TMPDIR; Docker leaves TMPDIR unset.
    t = os.environ.get("TMPDIR")
    return t if t and os.path.isdir(t) else "/tmp"


WS = _resolve_ws()
TMP = _resolve_tmp()
BASELINE = "_swegemma_baseline"
BEST_PATCH = os.path.join(TMP, "best.patch")
BEST_META = os.path.join(TMP, "best.json")
BASE_REPRO = os.path.join(TMP, "base_repro.json")
REPRO = os.path.join(TMP, "repro.py")
SCOUT_JSON = os.path.join(TMP, "scout.json")
BACKUP_DIR = os.path.join(TMP, "_gate_backup")
OUT_CAP = 1200
TEST_TIMEOUT_S = 45
REPRO_TIMEOUT_S = 12
MAX_DIFF_LINES = 400

# protected paths: hunks here are stripped by the grader, so they are dead weight or a REJECT
PROTECTED = ("conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "setup.py")
VERDICT_RANK = {"REJECT": 0, "NONE": 0, "WEAK": 1, "PASS": 2}


def sh(cmd, timeout=60, cwd=WS):
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return -9, "", "TIMEOUT"


def baseline_ref():
    # the harness creates a baseline commit; fall back to HEAD if absent
    rc, out, _ = sh("git rev-parse --verify %s 2>/dev/null" % BASELINE)
    return BASELINE if rc == 0 else "HEAD"


# bytecode must never enter a patch: it breaks git apply and bloats the diff.
# .adk_exec_*.py is the ADK code-executor wrapper written into the workspace WHILE this
# script runs; without this exclude it lands in every diff (oversized-diff veto, junk file).
EXCL = "':(exclude)*.pyc' ':(exclude)*.pyo' ':(exclude)__pycache__' ':(exclude).adk_exec_*'"
PY = shlex.quote(sys.executable)


def current_diff():
    ref = baseline_ref()
    # -N registers untracked files so stray workspace files show up in the diff
    sh("git add -N -- . %s" % EXCL)
    rc, out, err = sh("git diff %s -- . %s" % (ref, EXCL), timeout=30)
    return out


def clean_tree(ref):
    # full reset to baseline: clear intent-to-add, restore tracked, drop untracked
    sh("git reset -q")
    sh("git checkout %s -- ." % ref)
    sh("git clean -fdq")


def changed_files(diff_text):
    return re.findall(r"^\+\+\+ b/(.+)$", diff_text, re.M)


def is_protected(path):
    base = os.path.basename(path)
    parts = path.split("/")
    if base in PROTECTED:
        return True
    if any(p in ("tests", "test", "testing") for p in parts):
        return True
    return base.startswith("test_") or base.endswith("_test.py")


def run_repro():
    # plain run is enough here; Scout saved the traced base behaviour
    if not os.path.exists(REPRO):
        return None
    rc, out, err = sh("%s %s" % (shlex.quote(sys.executable), shlex.quote(REPRO)), timeout=REPRO_TIMEOUT_S)
    exc = ""
    m = re.findall(r"^(\w+Error|\w+Exception|\w+Warning).*$", err, re.M)
    if m:
        exc = m[-1][:200]
    return {"rc": rc, "exc": exc, "out_tail": out[-800:], "err_tail": err[-800:]}


def edited_function_names(diff_text):
    """Names of the functions/classes enclosing every added/removed line (new-file numbering)."""
    import ast
    lines_by_file, cur, ln = {}, None, 0
    for l in diff_text.splitlines():
        m = re.match(r"^\+\+\+ b/(.+)$", l)
        if m:
            cur = m.group(1); continue
        if l.startswith("---"):
            continue
        m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)", l)
        if m:
            ln = int(m.group(1)); continue
        if cur is None:
            continue
        if l.startswith("+"):
            lines_by_file.setdefault(cur, set()).add(ln); ln += 1
        elif l.startswith("-"):
            lines_by_file.setdefault(cur, set()).add(ln)
        else:
            ln += 1
    names = set()
    for f, lines in lines_by_file.items():
        if not f.endswith(".py"):
            continue
        try:
            tree = ast.parse(open(os.path.join(WS, f), encoding="utf-8", errors="replace").read())
        except Exception:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if any(node.lineno <= x <= (node.end_lineno or node.lineno) for x in lines):
                    names.add(node.name)
    return {n for n in names if len(n) > 3 and not n.startswith("__")}


_TRIVIAL = re.compile(r"^(return|pass|else:|try:|finally:|break|continue|raise|\)|\]|\}|#)")


def _hunk_lines(diff_text):
    """(file, removed stripped lines, old-numbered line set) per edited file."""
    out, cur, ln = {}, None, 0
    for l in diff_text.splitlines():
        m = re.match(r"^--- a/(.+)$", l)
        if m:
            cur = m.group(1); out.setdefault(cur, ([], set())); continue
        if l.startswith("+++") or l.startswith("--- /dev/null"):
            continue
        m = re.match(r"^@@ -(\d+)", l)
        if m:
            ln = int(m.group(1)); continue
        if cur is None:
            continue
        if l.startswith("-"):
            out[cur][0].append(l[1:].strip()); out[cur][1].add(ln); ln += 1
        elif l.startswith("+"):
            out[cur][1].add(ln)
        else:
            ln += 1
    return out


def other_sites(diff_text, k=4):
    """Graph-free multi-site finder: source lines elsewhere in the repo that are byte-identical
    (stripped) to a line the edit removed. Copy-paste twins (sync/async clients, sibling
    subclasses, duplicated validators) are the common reason a right-file fix still fails."""
    import ast
    hl = _hunk_lines(diff_text)
    needles = set()
    for f, (removed, _) in hl.items():
        for s in removed:
            if len(s) >= 16 and not _TRIVIAL.match(s) and not s.startswith(("import ", "from ", "def ", "class ", "@")):
                needles.add(s)
    if not needles:
        return []
    ref = baseline_ref()
    hits = []
    rc, out, _ = sh("git ls-files '*.py'", timeout=20)
    for f in out.split():
        if is_protected(f) or f.startswith(("docs", "docs_src", "examples", "scripts")):
            continue
        if f in hl:   # edited file: compare against its baseline text
            rc2, src, _ = sh("git show %s:'%s'" % (ref, f), timeout=10)
            if rc2 != 0:
                continue
        else:         # untouched file: working tree == baseline
            try:
                src = open(os.path.join(WS, f), encoding="utf-8", errors="replace").read()
            except Exception:
                continue
        if not any(n in src for n in needles):
            continue
        own = hl.get(f, ([], set()))[1]
        lines = src.splitlines()
        found = [i + 1 for i, x in enumerate(lines) if x.strip() in needles and not any(abs(i + 1 - o) <= 3 for o in own)]
        if not found:
            continue
        try:
            tree = ast.parse(src)
            defs = [(n.lineno, n.end_lineno or n.lineno, n.name) for n in ast.walk(tree)
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        except Exception:
            defs = []
        for ln in found:
            enc = [d for d in defs if d[0] <= ln <= d[1]]
            name = min(enc, key=lambda d: d[1] - d[0])[2] if enc else "<module>"
            hits.append("%s:%d in %s" % (f, ln, name))
    return hits[:k]


def select_tests(files, diff_text="", k=3):
    """Rank test files by references to the edited functions (x3), imports of the edited
    module (x2) and name match (x1). Offline on 129 public tasks this finds a file the
    official fix's tests touch for 52% of tasks, vs 19% for the old Scout+naming picks."""
    names = edited_function_names(diff_text) if diff_text else set()
    mods = set()
    for f in files:
        m = f[:-3].replace("/", ".") if f.endswith(".py") else f
        m = m[4:] if m.startswith("src.") else m
        mods.add(m[:-9] if m.endswith(".__init__") else m)
    scored = []
    for root in ("tests", "test", "testing"):
        for dp, dn, fn in os.walk(os.path.join(WS, root)):
            for fname in fn:
                if not (fname.startswith("test") and fname.endswith(".py")):
                    continue
                p = os.path.join(dp, fname)
                try:
                    s = open(p, encoding="utf-8", errors="replace").read()
                except Exception:
                    continue
                sc = sum(3 * len(re.findall(r"\b%s\b" % re.escape(n), s)) for n in names)
                sc += sum(2 for m in mods if m and m in s)
                sc += sum(1 for f in files if os.path.splitext(os.path.basename(f))[0] in fname)
                if sc > 0:
                    scored.append((sc, -len(s), os.path.relpath(p, WS)))
    out = [r for _, _, r in sorted(scored, reverse=True)[:k]]
    if not out and os.path.exists(SCOUT_JSON):     # fallback: Scout's lexical picks
        try:
            out = [t for t in json.load(open(SCOUT_JSON)).get("tests", []) if os.path.exists(os.path.join(WS, t))][:k]
        except Exception:
            pass
    return out


def run_tests(test_files):
    if not test_files:
        return None
    cmd = "%s -m pytest %s -x -q --no-header -p no:cacheprovider" % (PY, " ".join(test_files))
    rc, out, err = sh(cmd, timeout=TEST_TIMEOUT_S)
    tail = "\n".join((out + "\n" + err).strip().splitlines()[-25:])
    return {"rc": rc, "tail": tail}


def tests_on_base(test_files, files):
    # compare against baseline without stashing: copy changed files aside,
    # checkout baseline versions, run, restore from the copies (crash-safe)
    if not test_files:
        return None
    shutil.rmtree(BACKUP_DIR, ignore_errors=True)
    os.makedirs(BACKUP_DIR)
    saved = []
    try:
        for f in files:
            src = os.path.join(WS, f)
            if os.path.exists(src):
                dst = os.path.join(BACKUP_DIR, f)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
                saved.append(f)
        ref = baseline_ref()
        sh("git checkout %s -- %s" % (ref, " ".join("'%s'" % f for f in files)))
        res = run_tests(test_files)
    finally:
        for f in saved:
            shutil.copy2(os.path.join(BACKUP_DIR, f), os.path.join(WS, f))
    return res


def load_best():
    if os.path.exists(BEST_META):
        try:
            return json.load(open(BEST_META))
        except Exception:
            pass
    return {"verdict": "NONE"}


def save_best(verdict, diff_text):
    open(BEST_PATCH, "w").write(diff_text)
    json.dump({"verdict": verdict}, open(BEST_META, "w"))


def emit(lines):
    print("\n".join(lines)[:OUT_CAP])


def cmd_check():
    diff = current_diff()
    reasons = []
    verdict = "WEAK"

    # structural vetoes first (free, instant)
    if not diff.strip():
        emit(["VERDICT=REJECT", "REASON=empty diff: no changes vs baseline"])
        return
    files = changed_files(diff)
    prot = [f for f in files if is_protected(f)]
    if prot:
        reasons.append("protected files changed (stripped by grader): %s" % ", ".join(prot))
        verdict = "REJECT"
    if len(diff.splitlines()) > MAX_DIFF_LINES:
        reasons.append("diff too large (%d lines > %d)" % (len(diff.splitlines()), MAX_DIFF_LINES))
        verdict = "REJECT"
    py_files = [f for f in files if f.endswith(".py") and not is_protected(f)]
    for f in py_files:
        rc, _, err = sh("%s -m py_compile '%s'" % (PY, f), timeout=15)
        if rc != 0:
            reasons.append("syntax error in %s: %s" % (f, err.strip().splitlines()[-1][:160] if err.strip() else "py_compile failed"))
            verdict = "REJECT"

    # differential reproducer: behaviour must CHANGE vs the base tree
    repro_note = "no repro"
    if verdict != "REJECT" and os.path.exists(REPRO) and os.path.exists(BASE_REPRO):
        base = json.load(open(BASE_REPRO))
        now = run_repro()
        if now is not None:
            base_sig = (base.get("rc"), (base.get("err", "") or base.get("err_tail", ""))[-200:])
            now_sig = (now["rc"], (now["exc"] or now["err_tail"])[-200:])
            if now["rc"] == 0 and base.get("rc") != 0:
                repro_note = "repro: error gone (rc %s -> 0)" % base.get("rc")
                verdict = "PASS"
            elif now_sig == base_sig and now.get("out_tail", "") == base.get("stdout_tail", ""):
                reasons.append("no-op: repro behaviour byte-identical to base")
                verdict = "REJECT"
            elif now["rc"] != 0:
                repro_note = "repro still failing: %s" % (now["exc"] or ("rc=%d" % now["rc"]))
                reasons.append(repro_note)
                verdict = "REJECT"
            else:
                repro_note = "repro output changed (rc 0)"
                verdict = "PASS"

    # nearby tests: a veto on NEW failures only (base-failing tests don't count)
    test_note = "no tests selected"
    if verdict != "REJECT":
        tsel = select_tests(py_files, diff)
        tres = run_tests(tsel)
        if tres is not None:
            if tres["rc"] == 0:
                test_note = "tests green: %s" % ", ".join(tsel)
            else:
                bres = tests_on_base(tsel, py_files)
                if bres is not None and bres["rc"] != 0:
                    test_note = "tests fail on base too (pre-existing), not counted: %s" % ", ".join(tsel)
                else:
                    reasons.append("NEW test failures:\n%s" % tres["tail"][-500:])
                    verdict = "REJECT"

    # monotone rule: the tree only ever keeps the best verdict seen so far;
    # a REJECT is never a candidate, so only PASS/WEAK can become best
    best = load_best()
    if verdict != "REJECT" and VERDICT_RANK[verdict] >= VERDICT_RANK[best["verdict"]]:
        save_best(verdict, diff)
        best_note = "best updated -> %s" % verdict
    elif verdict == "REJECT" and best["verdict"] == "NONE":
        best_note = "no stored candidate yet"
    else:
        # current attempt is worse than a stored candidate: restore the best
        clean_tree(baseline_ref())
        rc, _, err = sh("git apply --whitespace=nowarn %s" % BEST_PATCH, timeout=20)
        best_note = "RESTORED best (%s); this attempt discarded" % best["verdict"]
        if rc != 0:
            best_note += " [apply error: %s]" % err.strip()[:120]

    lines = ["VERDICT=%s" % verdict, "REPRO: %s" % repro_note, "TESTS: %s" % test_note, "BEST: %s" % best_note]
    if reasons:
        lines.append("REASONS: " + " | ".join(reasons))
    sites = []
    if verdict != "REJECT":
        try:
            sites = other_sites(diff)
        except Exception:
            sites = []
    if sites:
        lines.append("OTHER SITES with the code you changed: " + "; ".join(sites))
        lines.append("ACTION: if the same bug applies there, apply the same change (one edit_file each), gate.py check again, then submit_patch. Otherwise submit_patch now.")
    elif verdict == "PASS":
        lines.append("ACTION: call submit_patch now, then reply Done.")
    elif verdict == "REJECT":
        lines.append("ACTION: run gate.py next, then edit the NEXT scout candidate (scout.py --cached).")
    else:
        lines.append("ACTION: WEAK kept as best. Retry a better fix if >90s remain, else submit_patch.")
    emit(lines)


def cmd_next():
    # fresh attempt starts from the BASELINE (patches never stack)
    clean_tree(baseline_ref())
    emit(["TREE=baseline. Make your next single edit, then gate.py check."])


def cmd_finalize():
    # ensure the graded tree holds the best verified candidate (anytime guarantee)
    best = load_best()
    ref = baseline_ref()
    if best["verdict"] in ("PASS", "WEAK") and os.path.exists(BEST_PATCH):
        clean_tree(ref)
        rc, _, err = sh("git apply --whitespace=nowarn %s" % BEST_PATCH, timeout=20)
        if rc == 0:
            emit(["FINALIZED best=%s. Call submit_patch now, then reply Done." % best["verdict"]])
        else:
            emit(["APPLY FAILED: %s. Current tree left as-is; call submit_patch anyway." % err.strip()[:200]])
    else:
        emit(["NO stored candidate. Current tree stands; call submit_patch if it has your edit."])


def cmd_verify():
    """Read-only check for the single-agent flow: never changes or restores the tree.
    Compile check, the 3 test files that reference the edited functions (new failures only),
    and other sites holding the line you changed."""
    diff = current_diff()
    if not diff.strip():
        emit(["NO EDIT YET: the tree has no source change. Make your edit now."]); return
    files = changed_files(diff)
    lines = []
    prot = [f for f in files if is_protected(f)]
    if prot:
        lines.append("PROTECTED files changed (the grader strips these; revert them): %s" % ", ".join(prot))
    py_files = [f for f in files if f.endswith(".py") and not is_protected(f)]
    ok = True
    for f in py_files:
        rc, _, err = sh("%s -m py_compile '%s'" % (PY, f), timeout=15)
        if rc != 0:
            ok = False
            lines.append("SYNTAX ERROR %s: %s" % (f, err.strip().splitlines()[-1][:160] if err.strip() else "py_compile failed"))
    if ok:
        tsel = select_tests(py_files, diff)
        tres = run_tests(tsel)
        if tres is None:
            lines.append("TESTS: none found that reference your change")
        elif tres["rc"] == 0:
            lines.append("TESTS PASS: %s" % ", ".join(tsel))
        else:
            bres = tests_on_base(tsel, py_files)
            if bres is not None and bres["rc"] != 0:
                lines.append("TESTS: also fail before your edit (pre-existing, ignore): %s" % ", ".join(tsel))
            else:
                lines.append("NEW TEST FAILURES caused by your edit:\n%s" % tres["tail"][-600:])
        try:
            sites = other_sites(diff)
        except Exception:
            sites = []
        if sites:
            lines.append("OTHER SITES with the line you changed (apply the same fix if the same bug is there): " + "; ".join(sites))
    emit(lines)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    os.chdir(WS)
    if cmd == "check":
        cmd_check()
    elif cmd == "next":
        cmd_next()
    elif cmd == "finalize":
        cmd_finalize()
    elif cmd == "verify":
        cmd_verify()
    else:
        emit(["unknown subcommand %r; use check | next | finalize" % cmd])


if __name__ == "__main__":
    main()
