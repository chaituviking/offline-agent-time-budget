#!/usr/bin/env python3
"""Reproduce Table 1 and every statistic in Section 4.1 of the paper from results/per_task.json.

Usage: python3 analysis/reproduce_tables.py

Table 2 (time breakdown) needs the per-step traces, which contain competition task text and are
available from the author on request; its aggregates are in results/stats.json ("trace_breakdown",
"threshold_sensitivity") and are printed at the end for reference."""
import json, math, os, random, statistics as st

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
V = json.load(open(os.path.join(ROOT, "results", "per_task.json")))
ORDER = ["v8b", "v9c", "v6", "v10", "p22", "ps", "v12", "v12t"]
tasks = sorted(V["v8b"]["per_task"])
S = {v: {t for t, r in V[v]["per_task"].items() if r["resolved"]} for v in ORDER}
dur = lambda v, ts: [V[v]["per_task"][t]["duration_s"] for t in ts]


def mcnemar(b, c):
    n = b + c
    return 1.0 if n == 0 else min(1.0, 2 * sum(math.comb(n, i) for i in range(min(b, c) + 1)) / 2 ** n)


def boot(a, b, n=10000, seed=0):
    rng = random.Random(seed); d = []
    for _ in range(n):
        smp = [rng.choice(tasks) for _ in tasks]
        d.append(sum((t in S[a]) - (t in S[b]) for t in smp) / len(tasks))
    d.sort(); return d[int(0.025 * n) - 1], d[int(0.975 * n) - 1]


print("Table 1 (36 paired tasks)")
print("%-5s %-14s %8s %8s %8s %9s %10s" % ("var", "run", "resolved", "timeouts", "no_patch", "mean_s", "med_1st_s"))
for v in ORDER:
    p = list(V[v]["per_task"].values())
    fe = [r["first_edit_s"] for r in p if r["first_edit_s"] is not None]
    print("%-5s %-14s %8d %8d %8d %9.0f %10.0f" % (v, V[v]["run"][:14], sum(r["resolved"] for r in p), sum(bool(r["timeout"]) for r in p),
          sum(not r["patch_chars"] for r in p), st.mean(dur(v, tasks)), st.median(fe)))

ever = set.union(*S.values())
print("\nresolved by any configuration: %d / 36; by all: %d" % (len(ever), len(set.intersection(*S.values()))))
pairs = [(a, b) for i, a in enumerate(ORDER) for b in ORDER[i + 1:]]
ps = sorted((mcnemar(len(S[a] - S[b]), len(S[b] - S[a])), a, b) for a, b in pairs)
print("pairwise McNemar: %d comparisons, smallest p = %.3f (%s vs %s), Bonferroni threshold %.4f" % (len(pairs), ps[0][0], ps[0][1], ps[0][2], 0.05 / len(pairs)))
for a, b in (("v8b", "p22"), ("v12t", "p22"), ("v8b", "v6")):
    lo, hi = boot(a, b)
    print("  %s vs %s: discordant %d-%d, p = %.3f, diff %+.3f, bootstrap 95%% CI [%+.3f, %+.3f]" % (
        a, b, len(S[a] - S[b]), len(S[b] - S[a]), mcnemar(len(S[a] - S[b]), len(S[b] - S[a])), (len(S[a]) - len(S[b])) / 36, lo, hi))

both = sorted(S["v8b"] & S["p22"])
faster = sum(V["v8b"]["per_task"][t]["duration_s"] < V["p22"]["per_task"][t]["duration_s"] for t in both)
k = min(faster, len(both) - faster)
print("\njointly resolved by v8b and p22: %d tasks; median %.0f s vs %.0f s; v8b faster on %d; sign test p = %.4f" % (
    len(both), st.median(dur("v8b", both)), st.median(dur("p22", both)), faster,
    min(1.0, 2 * sum(math.comb(len(both), i) for i in range(k + 1)) / 2 ** len(both))))
never = [t for t in tasks if t not in ever]
print("share of time on the %d never-resolved tasks: %s" % (len(never), ", ".join(
    "%s %.0f%%" % (v, 100 * sum(dur(v, never)) / sum(dur(v, tasks))) for v in ORDER)))

stats = json.load(open(os.path.join(ROOT, "results", "stats.json")))
print("\nTable 2 aggregates (precomputed from traces; traces on request):")
for v in ORDER:
    b = stats["trace_breakdown"][v]
    print("  %-5s compaction %2d events %3.0f%% | long turns %2d %3.0f%% | whole-file reads %d/%d" % (
        v, b["compactions"], 100 * b["compaction_share"], b["heavy_steps"], 100 * b["heavy_share"], b["read_file_whole"], b["read_file"]))
