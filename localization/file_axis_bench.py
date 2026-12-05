#!/usr/bin/env python3
"""File-axis benchmark: the number that predicts the deployed agent.

Scores, per attempt budget a=1..A (attempt i = the i-th distinct FILE from
Scout's output, consumed in order):
  file_cov@a : gold file is among the first a files  -> the "model searches
               within the file" world (downstream redesign)
  func_cov@a : a surfaced chunk of those files is the gold function -> the
               "model only reads surfaced chunks" world (status quo)
The gap between the two columns = the measured value of in-file model search.

Reads /tmp/scout.json after each scout run, so it works against ANY scout
version (fusion flags included). File order = scout's top_files if present,
else files aggregated from the candidate list (sum of top-3 chunk scores).

Usage:
  file_axis_bench.py --tasks data/tasks.jsonl --snapshots-dir data/snapshots \
      [--scout scout.py] \
      [--anchors heuristic|oracle] [--attempts 3] [--limit N]
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SCOUT = os.path.join(HERE, "scout.py")


def gold_from_patch(patch_text):
    files = set(re.findall(r"^\+\+\+ b/(.+)$", patch_text, re.M))
    funcs = set()
    for m in re.finditer(r"^@@ .+ @@ ?(.*)$", patch_text, re.M):
        fm = re.search(r"def\s+(\w+)|class\s+(\w+)", m.group(1).strip())
        if fm:
            funcs.add(fm.group(1) or fm.group(2))
    return files, funcs


def heuristic_anchors(issue):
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
    toks = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", issue))
    gold = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", patch_text))
    return sorted(toks & gold, key=len, reverse=True)[:6]


def build_repro(task, ws):
    # HOOK: port your oracle/issue repro builder from loc_bench here if you
    # want trace-fused file ordering; None = lexical/weighted-no-trace floor.
    return None


def extract_snapshot(snapshots_dir, task, dest):
    for key in (task.get("instance_id", ""), task.get("repo", "").replace("/", "__")):
        for ext in (".tgz", ".tar.gz"):
            p = os.path.join(snapshots_dir, key + ext)
            if key and os.path.exists(p):
                with tarfile.open(p) as tf:
                    # data filter: py3.12+ safe-extract, silences 3.14 warning
                    try:
                        tf.extractall(dest, filter="data")
                    except TypeError:
                        tf.extractall(dest)
                entries = os.listdir(dest)
                return os.path.join(dest, entries[0]) if len(entries) == 1 else dest
    return None


def run_scout(scout, ws, anchors, repro):
    env = dict(os.environ, SSG_WORKSPACE=ws, PYTHONPATH=ws)
    cmd = [sys.executable, scout, "--anchors", "; ".join(anchors), "--top", "10"]
    if repro:
        cmd += ["--repro", repro]
    # fresh scout.json per task
    for p in ("/tmp/scout.json", "/tmp/base_repro.json"):
        if os.path.exists(p):
            os.remove(p)
    subprocess.run(cmd, capture_output=True, text=True, timeout=180, env=env, cwd=ws)
    try:
        return json.load(open("/tmp/scout.json"))
    except Exception:
        return {"candidates": [], "top_files": []}


def file_order(data):
    # prefer scout's own top_files; else aggregate from candidates
    tf = [t["file"] for t in data.get("top_files", [])]
    agg = {}
    for c in data.get("candidates", []):
        agg.setdefault(c["file"], []).append(c["score"])
    rest = [f for f, _ in sorted(((f, sum(v[:3])) for f, v in agg.items()), key=lambda kv: -kv[1])]
    out = []
    for f in tf + rest:
        if f not in out:
            out.append(f)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", required=True)
    ap.add_argument("--snapshots-dir", required=True)
    ap.add_argument("--scout", default=DEFAULT_SCOUT)
    ap.add_argument("--anchors", default="heuristic", choices=["heuristic", "oracle"])
    ap.add_argument("--attempts", type=int, default=3)
    ap.add_argument("--chunks-per-file", type=int, default=2,
                    help="chunks of each attempted file counted as 'surfaced' in func_cov")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    tasks = [json.loads(l) for l in open(args.tasks) if l.strip()]
    if args.limit:
        tasks = tasks[:args.limit]

    A = args.attempts
    stats = {}
    for t in tasks:
        gold_files, gold_funcs = gold_from_patch(t.get("patch", ""))
        if not gold_files:
            continue
        with tempfile.TemporaryDirectory() as td:
            ws = extract_snapshot(args.snapshots_dir, t, td)
            if not ws:
                continue
            anchors = (heuristic_anchors(t.get("problem_statement", "")) if args.anchors == "heuristic"
                       else oracle_anchors(t.get("problem_statement", ""), t.get("patch", "")))
            data = run_scout(args.scout, ws, anchors or ["fix"], build_repro(t, ws))
        order = file_order(data)
        # surfaced chunks per file, in candidate order, capped per file
        surf = {}
        for c in data.get("candidates", []):
            surf.setdefault(c["file"], [])
            if len(surf[c["file"]]) < args.chunks_per_file:
                surf[c["file"]].append(c["qual"].split(".")[-1])
        rec = stats.setdefault(t.get("repo", "?"),
                               {"n": 0, "hasdef": 0,
                                **{("fc@%d" % a): 0 for a in range(1, A + 1)},
                                **{("qc@%d" % a): 0 for a in range(1, A + 1)}})
        rec["n"] += 1
        if gold_funcs:
            rec["hasdef"] += 1
        for a in range(1, A + 1):
            tried = order[:a]
            if any(f in gold_files for f in tried):
                rec["fc@%d" % a] += 1
            if gold_funcs and any(q in gold_funcs for f in tried for q in surf.get(f, [])):
                rec["qc@%d" % a] += 1

    print("\n== file-axis coverage, anchors=%s, attempt=next distinct FILE ==" % args.anchors)
    hdr = "repo".ljust(22) + "n".rjust(5)
    for a in range(1, A + 1):
        hdr += ("file_cov@%d" % a).rjust(12)
    for a in range(1, A + 1):
        hdr += ("func_cov@%d" % a).rjust(12)
    print(hdr)
    tot = {"n": 0, "hasdef": 0}
    for repo, r in sorted(stats.items()):
        row = repo.ljust(22) + str(r["n"]).rjust(5)
        for a in range(1, A + 1):
            row += ("%.2f" % (r["fc@%d" % a] / r["n"])).rjust(12)
        for a in range(1, A + 1):
            # func_cov conditioned on has-def tasks (the honest denominator)
            denom = max(r["hasdef"], 1)
            row += ("%.2f" % (r["qc@%d" % a] / denom)).rjust(12)
        print(row)
        for k, v in r.items():
            tot[k] = tot.get(k, 0) + v
    if tot["n"]:
        row = "ALL".ljust(22) + str(tot["n"]).rjust(5)
        for a in range(1, A + 1):
            row += ("%.2f" % (tot.get("fc@%d" % a, 0) / tot["n"])).rjust(12)
        for a in range(1, A + 1):
            row += ("%.2f" % (tot.get("qc@%d" % a, 0) / max(tot["hasdef"], 1))).rjust(12)
        print(row)
        print("(func_cov is conditioned on tasks whose gold patch touches a def/class: %d/%d)"
              % (tot["hasdef"], tot["n"]))
        print("(file_cov@%d - func_cov@%d = the measured value of in-file model search)" % (A, A))


if __name__ == "__main__":
    main()
