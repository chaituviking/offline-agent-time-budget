#!/usr/bin/env python3
"""Baseline + significance: plain BM25-no-tests vs Scout-deployed, same pipeline,
same metric as loc_bench (gold file/func among the top-k CHUNKS; denominator = all
tasks with a gold file). No repro (deployed = query, no trace). Reports aggregate
func@5/file@5 for both and a PAIRED bootstrap 95% CI of (Scout - baseline).

  plain BM25-no-tests : standard BM25, tests excluded, query = all issue tokens
                        (uniform), NO anchor weighting, NO exact-name boost.
  Scout-deployed      : bm25_rank with heuristic anchors (x3/x2 + exact-name boost)
                        + query expansion, fields=plain, no repro (fusion no-ops).
"""
import json, math, os, random, sys, tempfile, time
sys.path.insert(0, os.path.dirname(__file__))
import scout
import loc_bench as L


def bm25_plain(chunks, qtokens, k1=1.2, b=0.75):
    docs, df = [], {}
    for c in chunks:
        tf = {}
        for t in scout.split_ident(c["qual"] + " " + c["src"][:4000]):
            tf[t] = tf.get(t, 0) + 1
        docs.append(tf)
        for t in tf:
            df[t] = df.get(t, 0) + 1
    N = max(len(docs), 1)
    avgdl = sum(sum(tf.values()) for tf in docs) / N if N else 1.0
    scores = [0.0] * len(chunks)
    for t in set(qtokens):
        if t not in df:
            continue
        idf = math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5))
        for i, tf in enumerate(docs):
            f = tf.get(t, 0)
            if f:
                dl = sum(tf.values())
                scores[i] += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * dl / avgdl))
    return scores


def hits(order_chunks, files, funcs):
    cf = [c["file"] for c in order_chunks]
    cq = [c["qual"].split(".")[-1] for c in order_chunks]
    h = {}
    for k in (1, 3, 5, 10):
        h["f@%d" % k] = int(any(f in files for f in cf[:k]))
        h["fn@%d" % k] = int(bool(funcs) and any(q in funcs for q in cq[:k]))
    return h


def paired_ci(a, b, B=10000, seed=0):
    # 95% CI of mean(a) - mean(b), paired bootstrap over tasks
    rnd = random.Random(seed)
    n = len(a)
    diffs = []
    idx = range(n)
    for _ in range(B):
        s = [rnd.randrange(n) for _ in idx]
        diffs.append(sum(a[i] - b[i] for i in s) / n)
    diffs.sort()
    return diffs[int(0.025 * B)], diffs[int(0.975 * B)]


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

    per = []  # per-task: (instance_id, repo, base_hits, scout_hits)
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
            # baseline: plain BM25, uniform issue query
            bs = bm25_plain(chunks, scout.split_ident(issue))
            base_order = [chunks[i] for i in sorted(range(len(chunks)), key=lambda i: -bs[i])][:10]
            # Scout-deployed: heuristic anchors (+boosts) + query expansion, no repro
            anchors = scout.parse_anchors("; ".join(L.heuristic_anchors(issue)) or "fix")
            qtoks, seen = [], set()
            for tok in scout.split_ident(issue):
                if tok not in seen and len(tok) > 2:
                    seen.add(tok); qtoks.append(tok)
                if len(qtoks) >= 300:
                    break
            if qtoks:
                anchors.append(("<q>", qtoks, 1.0))
            sc = scout.bm25_rank(chunks, anchors, fields="plain")
            scout_order = [chunks[i] for i in sorted(range(len(chunks)), key=lambda i: -sc[i])][:10]
        per.append((t["instance_id"], t.get("repo", "?"),
                    hits(base_order, files, funcs), hits(scout_order, files, funcs)))

    n = len(per)
    def agg(key, who):  # who: 2=base, 3=scout
        return sum(p[who][key] for p in per) / n
    print("plain BM25-no-tests vs Scout-deployed  (n=%d, same metric as loc_bench)\n" % n)
    print("%-22s %8s %8s %8s %8s" % ("metric", "BM25", "Scout", "diff", "95% CI (paired)"))
    for key in ("f@5", "fn@5", "f@10", "fn@10", "f@1", "fn@1"):
        a = [p[3][key] for p in per]
        b = [p[2][key] for p in per]
        lo, hi = paired_ci(a, b)
        d = agg(key, 3) - agg(key, 2)
        sig = "*" if (lo > 0 or hi < 0) else " "
        print("%-22s %8.3f %8.3f %+8.3f   [%+.3f, %+.3f]%s" % (key, agg(key, 2), agg(key, 3), d, lo, hi, sig))
    print("\n(* = 95%% CI excludes 0. metric: gold in top-k CHUNKS; denom = all %d tasks with a gold file.)" % n)
    json.dump([{"id": p[0], "repo": p[1], "base": p[2], "scout": p[3]} for p in per],
              open("/tmp/bm25_baseline_pertask.json", "w"))


if __name__ == "__main__":
    main()
