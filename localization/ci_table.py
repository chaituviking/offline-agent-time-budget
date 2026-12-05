#!/usr/bin/env python3
"""Paired-bootstrap CI table for the NO-REPRO configs (in-process, fast).
Each config scored on the same 129 tasks with the loc_bench metric (gold in top-k
chunks; denom = tasks with a gold file). Reports func@5 / file@5 per config and the
paired 95% CI of the difference vs plain BM25 (and deployed vs floor for the query lever).
Oracle-repro rows (rrf/weighted/gated/v2) are produced separately via loc_bench --dump.
"""
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(__file__))
import scout
import loc_bench as L
from bm25_baseline import bm25_plain, paired_ci, hits


def qentry(issue):
    toks, seen = [], set()
    for t in scout.split_ident(issue):
        if t not in seen and len(t) > 2:
            seen.add(t); toks.append(t)
        if len(toks) >= 300:
            break
    return ("<q>", toks, 1.0) if toks else None


def rank(chunks, scores):
    return [chunks[i] for i in sorted(range(len(chunks)), key=lambda i: -scores[i])][:10]


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", required=True)
    ap.add_argument("--snapshots-dir", required=True)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    tasks = [json.loads(l) for l in open(args.tasks) if l.strip()]
    if args.limit:
        tasks = tasks[:args.limit]

    configs = ["bm25", "floor", "oracle_anchors", "field_weighted", "deployed(query)"]
    rec = {c: [] for c in configs}  # per-task hit dicts, aligned across configs
    for t in tasks:
        files, funcs = L.gold_from_patch(t.get("patch", ""))
        if not files:
            continue
        with tempfile.TemporaryDirectory() as td:
            ws = L.extract_snapshot(args.snapshots_dir, t, td)
            if not ws:
                continue
            chunks = list(scout.iter_chunks(ws, time.time() + 20))
            if not chunks:
                continue
            issue = t.get("problem_statement", "")
            heur = scout.parse_anchors("; ".join(L.heuristic_anchors(issue)) or "fix")
            orc = scout.parse_anchors("; ".join(L.oracle_anchors(issue, t.get("patch", ""))) or "fix")
            q = qentry(issue)
            ranks = {
                "bm25": rank(chunks, bm25_plain(chunks, scout.split_ident(issue))),
                "floor": rank(chunks, scout.bm25_rank(chunks, heur, fields="plain")),
                "oracle_anchors": rank(chunks, scout.bm25_rank(chunks, orc, fields="plain")),
                "field_weighted": rank(chunks, scout.bm25_rank(chunks, heur, fields="weighted")),
                "deployed(query)": rank(chunks, scout.bm25_rank(chunks, heur + ([q] if q else []), fields="plain")),
            }
        for c in configs:
            rec[c].append(hits(ranks[c], files, funcs))

    n = len(rec["bm25"])
    def rate(c, k): return sum(h[k] for h in rec[c]) / n
    print("Paired CIs vs plain BM25  (no-repro configs, n=%d)\n" % n)
    for metric in ("fn@5", "f@5", "fn@10", "f@10", "fn@1", "f@1"):
        print("== %s ==" % metric)
        base = [h[metric] for h in rec["bm25"]]
        for c in configs:
            a = [h[metric] for h in rec[c]]
            if c == "bm25":
                print("  %-18s %.3f   (baseline)" % (c, rate(c, metric)))
                continue
            lo, hi = paired_ci(a, base)
            sig = "*" if (lo > 0 or hi < 0) else " "
            print("  %-18s %.3f   vs bm25 %+.3f [%+.3f,%+.3f]%s" % (c, rate(c, metric), rate(c, metric) - rate("bm25", metric), lo, hi, sig))
        # the query lever: deployed vs floor
        if metric in ("fn@5", "f@5"):
            a = [h[metric] for h in rec["deployed(query)"]]
            b = [h[metric] for h in rec["floor"]]
            lo, hi = paired_ci(a, b)
            sig = "*" if (lo > 0 or hi < 0) else " "
            print("  >> deployed - floor (query lever): %+.3f [%+.3f,%+.3f]%s" % (rate("deployed(query)", metric) - rate("floor", metric), lo, hi, sig))
        print()
    print("(* = 95%% CI excludes 0)")


if __name__ == "__main__":
    main()
