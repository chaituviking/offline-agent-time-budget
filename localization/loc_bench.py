#!/usr/bin/env python3
"""E3: Scout localization benchmark on the 129 public tasks. CPU only, no GPU.

Usage:
  loc_bench.py --tasks tasks.jsonl --snapshots-dir snapshots [--anchors heuristic|oracle|both] [--limit N]

Gold = files/functions touched by the task's reference `patch`.
Anchor modes:
  heuristic : anchors extracted from problem_statement by regex (deployed-proxy,
              what the model could plausibly extract) -> the HONEST number.
  oracle    : issue tokens that also appear in the gold patch (upper bound).
Reports hit@1/3/5/10 at file and function level, per repo and overall.
Paper Table 1 = heuristic row; report oracle alongside, never alone.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCOUT = os.path.join(HERE, "scout.py")
SUPPORTS_FUSION = True  # resolved in main() from the chosen scout's source
SUPPORTS_FIELDS = True
FIELDS = "plain"
SUPPORTS_QUERY = True
QUERY_EXPAND = False
QUERY_TRUNC = 0  # 0 = whole issue; else first N sentences (the retype-budget sweep)
DUMP_PATH = None
PERTASK = []


def gold_from_patch(patch_text):
    # changed files + enclosing-hunk function names from @@ headers
    files = set(re.findall(r"^\+\+\+ b/(.+)$", patch_text, re.M))
    funcs = set()
    for m in re.finditer(r"^@@ .+ @@ ?(.*)$", patch_text, re.M):
        ctx = m.group(1).strip()
        fm = re.search(r"def\s+(\w+)|class\s+(\w+)", ctx)
        if fm:
            funcs.add(fm.group(1) or fm.group(2))
    return files, funcs


def heuristic_anchors(issue):
    # what a model can lift verbatim: backticked code, CamelCase, snake_case,
    # dotted paths, *Error names, quoted strings
    cands = []
    cands += re.findall(r"`([^`\n]{2,60})`", issue)
    cands += re.findall(r"\b[A-Z][a-z]+[A-Z]\w+\b", issue)
    cands += re.findall(r"\b[a-z_][a-z0-9_]*_[a-z0-9_]+\b", issue)
    cands += re.findall(r"\b\w+(?:\.\w+){1,3}\b", issue)
    cands += re.findall(r"\b\w+(?:Error|Exception|Warning)\b", issue)
    seen, out = set(), []
    for c in cands:
        c = c.strip()
        if 2 < len(c) < 60 and c.lower() not in seen:
            seen.add(c.lower())
            out.append(c)
    return out[:6]


def oracle_anchors(issue, patch_text):
    # issue tokens that appear in the gold patch: the retrieval upper bound
    toks = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", issue))
    gold = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", patch_text))
    hits = sorted(toks & gold, key=len, reverse=True)
    return hits[:6]


def extract_snapshot(snapshots_dir, task, dest):
    # snapshots ship as <repo or instance>.tgz; try the obvious names
    for key in (task.get("instance_id", ""), task.get("repo", "").replace("/", "__")):
        for ext in (".tgz", ".tar.gz"):
            p = os.path.join(snapshots_dir, key + ext)
            if key and os.path.exists(p):
                with tarfile.open(p) as tf:
                    tf.extractall(dest)
                entries = os.listdir(dest)
                return os.path.join(dest, entries[0]) if len(entries) == 1 else dest
    return None


REPRO_NAME = "_ssg_repro.py"
BASE_REPRO_JSON = "/tmp/base_repro.json"


def synth_repro(task, ws, repro_mode):
    """Write a reproducer into ws and return its path, or None.

    issue  : largest import-bearing fenced code block from the issue text
             (the DEPLOYED-honest source: only what the model can lift verbatim).
    oracle : the gold test_patch, driven via pytest (the trace-fusion CEILING).
             Base-tree run: the gold test exercises the buggy code path before
             it fails, so the tracer still records the functions to localize.
    """
    if repro_mode == "none":
        return None
    if repro_mode == "issue":
        blocks = re.findall(r"```(?:python|py|python3)?\s*\n(.*?)```", task.get("problem_statement", ""), re.S)
        runnable = sorted((b for b in blocks if re.search(r"\bimport\b", b)), key=len, reverse=True)
        if not runnable:
            return None
        p = os.path.join(ws, REPRO_NAME)
        open(p, "w").write(runnable[0])
        return p
    if repro_mode == "oracle":
        tp = task.get("test_patch", "")
        if not tp:
            return None
        pf = os.path.join(ws, "_tp.patch")
        open(pf, "w").write(tp if tp.endswith("\n") else tp + "\n")
        ap = subprocess.run(["git", "apply", "--whitespace=nowarn", pf], cwd=ws, capture_output=True, text=True)
        if ap.returncode != 0:
            subprocess.run(["patch", "-p1", "-i", pf], cwd=ws, capture_output=True, text=True)
        tests = [f for f in re.findall(r"^\+\+\+ b/(.+)$", tp, re.M) if f.endswith(".py")]
        tests = [f for f in tests if os.path.exists(os.path.join(ws, f))]
        if not tests:
            return None
        # Drive the gold tests WITHOUT pytest: pytest.main() owns sys.setprofile
        # and defeats Scout's tracer. Instead, import each test module (module-level
        # repo code traces on import) and call the ADDED test_* functions directly;
        # fixture-requiring ones throw and are swallowed, fixture-free ones run and
        # trace the buggy path. Base tree => the test fails, but after executing it.
        added = list(dict.fromkeys(re.findall(r"^\+\s*(?:async\s+)?def\s+(test_\w+)", tp, re.M)))
        p = os.path.join(ws, REPRO_NAME)
        open(p, "w").write(
            "import importlib.util as U, traceback\n"
            "TESTS = %r\n"
            "WANT = set(%r)\n"
            "for tf in TESTS:\n"
            "    try:\n"
            "        s = U.spec_from_file_location('gold_test', tf)\n"
            "        m = U.module_from_spec(s); s.loader.exec_module(m)\n"
            "    except BaseException:\n"
            "        traceback.print_exc(); continue\n"
            "    names = [n for n in dir(m) if (n in WANT) or (not WANT and n.startswith('test_'))]\n"
            "    for n in names:\n"
            "        fn = getattr(m, n, None)\n"
            "        if callable(fn):\n"
            "            try: fn()\n"
            "            except BaseException: traceback.print_exc()\n"
            % (tests, added))
        return p
    return None


def repro_traced():
    # did the last repro actually execute repo code? (>0 traced calls)
    try:
        return len(json.load(open(BASE_REPRO_JSON)).get("calls", [])) > 0
    except Exception:
        return False


def run_scout(ws, anchors, repro_path=None, top=10, fusion="rrf", query_text=None):
    # The deployed harness pip-installs the task repo; on a bare machine we emulate
    # that by putting the workspace on PYTHONPATH so the repro can import the package.
    env = dict(os.environ, SSG_WORKSPACE=ws, PYTHONPATH=ws + os.pathsep + os.environ.get("PYTHONPATH", ""))
    cmd = [sys.executable, SCOUT, "--anchors", "; ".join(anchors), "--top", str(top)]
    if fusion and SUPPORTS_FUSION:
        cmd += ["--fusion", fusion]
    if SUPPORTS_FIELDS:
        cmd += ["--fields", FIELDS]
    if QUERY_EXPAND and SUPPORTS_QUERY and query_text:
        qt = query_text
        if QUERY_TRUNC:
            # the controller writes the first N sentences, not the whole issue
            sents = re.split(r"(?<=[.!?])\s+", query_text)
            qt = " ".join(sents[:QUERY_TRUNC])
        qp = "/tmp/_ssg_locq.txt"
        open(qp, "w").write(qt)
        cmd += ["--query-file", qp]
    if repro_path:
        cmd += ["--repro", repro_path]
    try:
        os.remove(BASE_REPRO_JSON)
    except OSError:
        pass
    subprocess.run(cmd, capture_output=True, text=True, timeout=180, env=env)
    try:
        return json.load(open("/tmp/scout.json"))["candidates"]
    except Exception:
        return []


def evaluate(tasks, snapshots_dir, mode, limit, repro_mode="none", fusion="rrf"):
    ks = (1, 3, 5, 10)
    stats = {}
    for t in tasks[:limit] if limit else tasks:
        repo = t.get("repo", "?")
        files, funcs = gold_from_patch(t.get("patch", ""))
        if not files:
            continue
        traced = False
        with tempfile.TemporaryDirectory() as td:
            ws = extract_snapshot(snapshots_dir, t, td)
            if not ws:
                continue
            anchors = (heuristic_anchors(t.get("problem_statement", "")) if mode == "heuristic"
                       else oracle_anchors(t.get("problem_statement", ""), t.get("patch", "")))
            if not anchors:
                anchors = ["fix"]
            repro_path = synth_repro(t, ws, repro_mode)
            cands = run_scout(ws, anchors, repro_path, fusion=fusion, query_text=t.get("problem_statement", ""))
            traced = bool(repro_path) and repro_traced()
        rec = stats.setdefault(repo, {"n": 0, "traced": 0, **{("f@%d" % k): 0 for k in ks}, **{("fn@%d" % k): 0 for k in ks}})
        rec["n"] += 1
        rec["traced"] += 1 if traced else 0
        cf = [c["file"] for c in cands]
        cq = [c["qual"].split(".")[-1] for c in cands]
        hit = {}
        for k in ks:
            hit["f@%d" % k] = int(any(f in files for f in cf[:k]))
            hit["fn@%d" % k] = int(bool(funcs) and any(q in funcs for q in cq[:k]))
            rec["f@%d" % k] += hit["f@%d" % k]
            rec["fn@%d" % k] += hit["fn@%d" % k]
        if DUMP_PATH:
            PERTASK.append({"id": t.get("instance_id", ""), "repo": repo, "mode": mode,
                            "repro": repro_mode, "fusion": fusion, **hit})
    return stats, ks


def report(stats, ks, mode, repro_mode="none", fusion="rrf"):
    tag = " fusion=%s" % fusion if repro_mode != "none" else ""
    print("\n== Scout localization, anchors=%s repro=%s%s ==" % (mode, repro_mode, tag))
    hdr = "repo".ljust(22) + "n".rjust(5) + "trc".rjust(5) + "".join(("file@%d" % k).rjust(9) for k in ks) + "".join(("func@%d" % k).rjust(9) for k in ks)
    print(hdr)
    tot = {"n": 0}
    for repo, r in sorted(stats.items()):
        row = repo.ljust(22) + str(r["n"]).rjust(5) + str(r.get("traced", 0)).rjust(5)
        for k in ks:
            row += ("%.2f" % (r["f@%d" % k] / r["n"])).rjust(9)
        for k in ks:
            row += ("%.2f" % (r["fn@%d" % k] / r["n"])).rjust(9)
        print(row)
        tot["n"] += r["n"]
        for key in r:
            if key != "n":
                tot[key] = tot.get(key, 0) + r[key]
    if tot["n"]:
        row = "ALL".ljust(22) + str(tot["n"]).rjust(5) + str(tot.get("traced", 0)).rjust(5)
        for k in ks:
            row += ("%.2f" % (tot.get("f@%d" % k, 0) / tot["n"])).rjust(9)
        for k in ks:
            row += ("%.2f" % (tot.get("fn@%d" % k, 0) / tot["n"])).rjust(9)
        print(row)
        # the published BM25-no-tests reference line this must beat per H1
        print("(reference [N:mstege]: BM25 no-tests gold-function top-10 = 0.54; kill H1 if func@5 < 0.52)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", required=True)
    ap.add_argument("--snapshots-dir", required=True)
    ap.add_argument("--anchors", default="both", choices=["heuristic", "oracle", "both"])
    ap.add_argument("--repro", default="none", choices=["none", "issue", "oracle"])
    ap.add_argument("--fusion", default="rrf", choices=["rrf", "weighted", "rerank", "gated"])
    ap.add_argument("--scout", default=None, help="path to scout.py (default: ./scout.py)")
    ap.add_argument("--fields", default="plain", choices=["plain", "weighted"])
    ap.add_argument("--query-expand", action="store_true", help="pass problem_statement as --query-file")
    ap.add_argument("--query-trunc", type=int, default=0, help="truncate query to first N sentences (0=all)")
    ap.add_argument("--dump", default=None, help="write per-task hit vectors to this json (for paired CIs)")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    global SCOUT, SUPPORTS_FUSION, SUPPORTS_FIELDS, FIELDS, SUPPORTS_QUERY, QUERY_EXPAND, QUERY_TRUNC, DUMP_PATH
    if args.scout:
        SCOUT = os.path.abspath(args.scout)
    src = open(SCOUT).read()
    SUPPORTS_FUSION = "--fusion" in src
    SUPPORTS_FIELDS = "--fields" in src
    SUPPORTS_QUERY = "--query-file" in src
    FIELDS = args.fields
    QUERY_EXPAND = args.query_expand
    QUERY_TRUNC = args.query_trunc
    DUMP_PATH = args.dump
    tasks = [json.loads(l) for l in open(args.tasks) if l.strip()]
    modes = ["heuristic", "oracle"] if args.anchors == "both" else [args.anchors]
    # when a repro source is requested, also run the no-repro baseline so the
    # trace-fusion lift is a direct A/B on identical anchors.
    repro_modes = ["none", args.repro] if args.repro != "none" else ["none"]
    for m in modes:
        for rm in repro_modes:
            fu = args.fusion if rm != "none" else "rrf"
            stats, ks = evaluate(tasks, args.snapshots_dir, m, args.limit, rm, fu)
            report(stats, ks, m, rm, fu)
    if DUMP_PATH:
        json.dump(PERTASK, open(DUMP_PATH, "w"))
        print("\n[dumped %d per-task records to %s]" % (len(PERTASK), DUMP_PATH))


if __name__ == "__main__":
    main()
