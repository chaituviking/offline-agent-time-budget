#!/usr/bin/env python3
"""SSG Scout: zero-decode-token fault localization.

Usage (called by the model via run_skill_script):
  scout.py --anchors "sym1; sym2; exact error text" [--repro /tmp/repro.py] [--cached]

Stdlib only. Never writes inside /workspace. Full ranking persisted to
/tmp/scout.json so retries cost nothing. Output hard-capped at 4900 chars.
"""
import argparse
import ast
import json
import math
import os
import re
import subprocess
import sys
import time

WS = os.environ.get("SSG_WORKSPACE", "/workspace")
OUT_CAP = 4900
INDEX_DEADLINE_S = 20.0
REPRO_TIMEOUT_S = 12
SKIP_DIRS = ("tests", "test", "testing", "docs", "doc", "examples", "benchmarks", ".git", "build", "dist", "node_modules", ".tox", ".venv", "venv")
SCOUT_JSON = "/tmp/scout.json"
BASE_REPRO_JSON = "/tmp/base_repro.json"
TRACER = "/tmp/_ssg_tracer.py"

# Tracer wrapper: records repo functions called and the final traceback.
TRACER_SRC = r'''
import json, runpy, sys, traceback
calls = set()
WS = %r
def prof(frame, event, arg):
    if event == "call":
        f = frame.f_code.co_filename
        if f.startswith(WS) and "test" not in f:
            calls.add((f, frame.f_code.co_name, frame.f_lineno))
    return prof
sys.setprofile(prof)
rc, err = 0, ""
try:
    runpy.run_path(sys.argv[1], run_name="__main__")
except SystemExit as e:
    rc = int(e.code or 0)
except BaseException:
    err = traceback.format_exc()
    rc = 1
finally:
    sys.setprofile(None)
    json.dump({"rc": rc, "err": err[-4000:], "calls": sorted(calls)},
              open(sys.argv[2], "w"))
'''


def split_ident(s):
    # snake_case + CamelCase + digits -> lowercase tokens
    return [t.lower() for t in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", s)]


def is_test_path(path):
    parts = path.replace("\\", "/").split("/")
    if any(p in SKIP_DIRS for p in parts):
        return True
    base = parts[-1]
    return base.startswith("test_") or base.endswith("_test.py") or base == "conftest.py"


def iter_chunks(root, deadline):
    # One chunk per function/method/class, with qualname and source window.
    for dirpath, dirnames, filenames in os.walk(root):
        # prune skipped dirs in place
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for fname in filenames:
            if not fname.endswith(".py"):
                continue
            path = os.path.join(dirpath, fname)
            rel = os.path.relpath(path, root)
            if is_test_path(rel):
                continue
            if time.time() > deadline:
                return
            try:
                src = open(path, encoding="utf-8", errors="replace").read()
                tree = ast.parse(src)
            except Exception:
                continue
            lines = src.splitlines()
            # walk with parent tracking for qualnames
            stack = [(tree, "")]
            while stack:
                node, prefix = stack.pop()
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        qual = (prefix + "." + child.name) if prefix else child.name
                        end = getattr(child, "end_lineno", None) or child.lineno
                        body = "\n".join(lines[child.lineno - 1:end])
                        yield {"file": rel, "qual": qual, "name": child.name,
                               "lo": child.lineno, "hi": end, "src": body}
                        stack.append((child, qual))
                    else:
                        stack.append((child, prefix))


def parse_anchors(raw):
    # split on ';' / ',' / newlines; classify tokens for weighting
    items = [a.strip() for a in re.split(r"[;,\n]", raw) if a.strip()]
    weighted = []
    for a in items:
        toks = split_ident(a)
        if re.search(r"[_.]|[a-z][A-Z]", a) and " " not in a:
            # looks like a symbol -> x3
            weighted.append((a, toks, 3.0))
        elif len(a.split()) > 2:
            # looks like an error message -> x2
            weighted.append((a, toks, 2.0))
        else:
            weighted.append((a, toks, 1.0))
    return weighted


def query_expansion_entry(path):
    # open item 1: full-text query. Deduped issue tokens at weight 1.0, capped at
    # 300 distinct; the x3/x2 precise anchors keep their edge on top, so expansion
    # can only ADD recall, never outrank a precise anchor. Measured win: file_cov@3
    # 0.53->0.60 (clears the >=0.55 plateau bar).
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except Exception:
        return None
    seen, toks = set(), []
    for t in split_ident(text):
        if t not in seen and len(t) > 2:
            seen.add(t)
            toks.append(t)
        if len(toks) >= 300:
            break
    return ("<query-file>", toks, 1.0) if toks else None


def bm25_rank(chunks, anchors, k1=1.2, b=0.75, fields="plain"):
    # token stats
    docs = []
    df = {}
    for c in chunks:
        if fields == "weighted":
            # field-weighted doc: the identifier (qualname) and signature line carry
            # the localization signal but are 1-2 tokens lost in a long body under plain
            # BM25. Repeat them so a name/signature match outranks an incidental body hit.
            sig = c["src"].split("\n", 1)[0]
            toks = split_ident(c["qual"]) * 3 + split_ident(sig) * 2 + split_ident(c["src"][:4000])
        else:
            toks = split_ident(c["qual"] + " " + c["src"][:4000])
        tf = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        docs.append(tf)
        for t in tf:
            df[t] = df.get(t, 0) + 1
    N = max(len(docs), 1)
    avgdl = sum(sum(tf.values()) for tf in docs) / N if N else 1.0
    scores = [0.0] * len(chunks)
    for _, toks, w in anchors:
        for t in toks:
            if t not in df:
                continue
            idf = math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5))
            for i, tf in enumerate(docs):
                f = tf.get(t, 0)
                if f:
                    dl = sum(tf.values())
                    scores[i] += w * idf * f * (k1 + 1) / (f + k1 * (1 - b + b * dl / avgdl))
    # exact symbol-name mention is the strongest static signal -> big boost
    for raw, _, w in anchors:
        base = raw.split(".")[-1]
        for i, c in enumerate(chunks):
            if base and (c["name"] == base or c["qual"] == raw):
                scores[i] += 25.0 * w
    return scores


def run_repro(repro_path):
    # run under the tracer; capture child stdout/stderr tails for the Gate
    open(TRACER, "w").write(TRACER_SRC % WS)
    trace_out = "/tmp/_ssg_trace.json"
    try:
        p = subprocess.run([sys.executable, TRACER, repro_path, trace_out],
                           capture_output=True, text=True, timeout=REPRO_TIMEOUT_S, cwd=WS)
        info = json.load(open(trace_out))
        info["stdout_tail"] = p.stdout[-2000:]
        info["stderr_tail"] = p.stderr[-2000:]
        return info
    except subprocess.TimeoutExpired:
        return {"rc": -9, "err": "TIMEOUT", "calls": [], "stdout_tail": "", "stderr_tail": "TIMEOUT"}
    except Exception as e:
        return {"rc": -1, "err": str(e)[:500], "calls": [], "stdout_tail": "", "stderr_tail": ""}


def traceback_files(err_text):
    # ranked frames from the traceback, deepest (most relevant) last
    frames = re.findall(r'File "([^"]+)", line (\d+)', err_text or "")
    out = []
    for f, ln in frames:
        if f.startswith(WS) and not is_test_path(os.path.relpath(f, WS)):
            out.append((os.path.relpath(f, WS), int(ln)))
    return out


def rrf(ranks_lists, k=60):
    # reciprocal-rank fusion across signal rankings
    fused = {}
    for ranks in ranks_lists:
        for rank, key in enumerate(ranks):
            fused[key] = fused.get(key, 0.0) + 1.0 / (k + rank + 1)
    return fused


def fuse(signals, k=60):
    # weighted reciprocal-rank fusion. signals: list of (ranks, weight, allow_new).
    # A broad execution trace is noisy, so the redesign can (a) down-weight it and
    # (b) set allow_new=False: an exec-only key then only *re-ranks* candidates that
    # the precise signals (lexical / deep traceback) already surfaced, instead of
    # letting generic hot functions enter the shortlist on their own.
    allowed = set()
    for ranks, w, allow_new in signals:
        if allow_new:
            allowed.update(ranks)
    fused = {}
    for ranks, w, allow_new in signals:
        for rank, key in enumerate(ranks):
            if not allow_new and key not in allowed:
                continue
            fused[key] = fused.get(key, 0.0) + w / (k + rank + 1)
    return fused


def nearest_tests(root, symbols):
    # cheap lexical match of candidate symbols against test file names
    hits = []
    want = set()
    for s in symbols:
        want.update(split_ident(s))
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in ("docs", "node_modules", ".git")]
        for f in filenames:
            if f.startswith("test_") and f.endswith(".py"):
                toks = set(split_ident(f))
                score = len(toks & want)
                if score:
                    hits.append((score, os.path.relpath(os.path.join(dirpath, f), root)))
    hits.sort(reverse=True)
    return [h[1] for h in hits[:3]]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--anchors", required=True)
    ap.add_argument("--repro", default=None)
    ap.add_argument("--cached", action="store_true")
    ap.add_argument("--top", type=int, default=5)
    # E3 default: `weighted` — the measured-best trace fusion (see E3_EXPERIMENTS.md).
    # Down-weights the broad execution trace and up-weights the deep traceback frame;
    # beats equal-weight RRF union (which degrades) and lifts precision@1.
    ap.add_argument("--fusion", default="weighted", choices=["rrf", "weighted", "rerank", "gated"])
    ap.add_argument("--fields", default="plain", choices=["plain", "weighted"])
    ap.add_argument("--query-file", default=None, help="full-text query expansion (open item 1)")
    args = ap.parse_args()

    # cached mode: retries read the persisted ranking, zero re-indexing
    if args.cached and os.path.exists(SCOUT_JSON):
        data = json.load(open(SCOUT_JSON))
        print(render(data, args.top))
        return

    t0 = time.time()
    chunks = list(iter_chunks(WS, t0 + INDEX_DEADLINE_S))
    anchors = parse_anchors(args.anchors)
    if args.query_file:
        qe = query_expansion_entry(args.query_file)
        if qe:
            anchors.append(qe)
    lex = bm25_rank(chunks, anchors, fields=args.fields)
    lex_order = [i for i in sorted(range(len(chunks)), key=lambda i: -lex[i]) if lex[i] > 0][:50]

    # Per-signal (traceback weight, exec weight, exec-can-add-new-keys). Lexical is
    # always weight 1.0 / allow_new. The deep traceback frame is precise -> up-weight;
    # the broad exec call-set is noisy -> down-weight (and in rerank mode, boost-only).
    w_tb, w_exec, exec_new = {
        "rrf":      (1.0, 1.0, True),   # baseline: equal-weight union RRF
        "weighted": (2.0, 0.3, True),   # deep traceback up, broad exec down, still additive
        "rerank":   (2.0, 0.5, False),  # exec only re-ranks lexical/traceback hits
        "gated":    (2.0, 0.5, True),   # like weighted, but the exec signal is dropped
    }[args.fusion]                      # entirely unless it is SELECTIVE (see EXEC_GATE)
    lex_keys = [chunks[i]["file"] + "::" + chunks[i]["qual"] for i in lex_order]
    signals = [(lex_keys, 1.0, True)]
    repro_info = None
    if args.repro and os.path.exists(args.repro):
        repro_info = run_repro(args.repro)
        # persist base-tree behaviour for the Gate's differential check
        json.dump(repro_info, open(BASE_REPRO_JSON, "w"))
        tb = traceback_files(repro_info.get("err", "") + repro_info.get("stderr_tail", ""))
        # deepest frames first (reverse traceback order)
        tb_keys = []
        for f, ln in reversed(tb):
            for c in chunks:
                if c["file"] == f and c["lo"] <= ln <= c["hi"]:
                    tb_keys.append(c["file"] + "::" + c["qual"])
                    break
        if tb_keys:
            signals.append((tb_keys, w_tb, True))
        called = set()
        for f, name, ln in repro_info.get("calls", []):
            rel = os.path.relpath(f, WS)
            called.add((rel, name))
        exec_keys = [c["file"] + "::" + c["qual"] for c in chunks if (c["file"], c["name"]) in called]
        # Confidence gate: a large exec set means a whole test suite ran (noise);
        # a small one means a focused path hit the bug (trust it). In gated mode a
        # broad trace drops its exec signal entirely, keeping only the precise
        # lexical + deep-traceback signals -> fusion can help but never dilute.
        EXEC_GATE = 20
        drop_exec = args.fusion == "gated" and len(exec_keys) > EXEC_GATE
        if exec_keys and not drop_exec:
            signals.append((exec_keys[:50], w_exec, exec_new))

    fused = fuse(signals)
    by_key = {c["file"] + "::" + c["qual"]: c for c in chunks}
    ranked = sorted(fused.items(), key=lambda kv: -kv[1])
    # File-level aggregation (merged from v3): a file's score = sum of its top-3
    # chunk scores. file@k is the healthier axis (file@5 ~0.51 vs func@5 ~0.32), so
    # the controller (system.md RETRY) walks these TOP FILES and searches within them.
    # NOTE: no per-file cap on `candidates` -- the v2 cap cost ~2 pts of func recall.
    file_scores = {}
    for key, sc in ranked:
        file_scores.setdefault(key.split("::")[0], []).append(sc)
    top_files = sorted(((f, sum(v[:3])) for f, v in file_scores.items()), key=lambda kv: -kv[1])[:3]
    cands = []
    for key, score in ranked[:20]:
        c = by_key.get(key)
        if c:
            cands.append({"file": c["file"], "qual": c["qual"], "lo": c["lo"], "hi": c["hi"],
                          "score": round(score, 4), "src": c["src"][:6000]})
    data = {
        "elapsed_s": round(time.time() - t0, 1),
        "n_chunks": len(chunks),
        "top_files": [{"file": f, "score": round(s, 3)} for f, s in top_files],
        "candidates": cands,
        "tests": nearest_tests(WS, [c["qual"] for c in cands[:5]]
                               + [os.path.splitext(os.path.basename(c["file"]))[0] for c in cands[:5]]),
        "repro": (
            # one-line summary only; full record lives in base_repro.json
            {"rc": repro_info["rc"], "raised": bool(repro_info.get("err"))}
            if repro_info else None
        ),
    }
    json.dump(data, open(SCOUT_JSON, "w"))
    print(render(data, args.top))


def render(data, top):
    # shortlist + ONE verbatim body (Skip-the-Compressor: whole code beats summaries)
    out = []
    out.append("SCOUT elapsed=%ss chunks=%s repro=%s" % (data["elapsed_s"], data["n_chunks"], data.get("repro")))
    cands = data["candidates"]
    if not cands:
        out.append("NO CANDIDATES. Anchors matched nothing: retry scout with different anchors (exact identifiers or error text from the issue).")
        return "\n".join(out)
    if data.get("top_files"):
        out.append("TOP FILES (walk these on retry): " + "  ".join(
            "%s(%.2f)" % (tf["file"], tf["score"]) for tf in data["top_files"]))
    out.append("TOP CANDIDATES (file:lines qualname score):")
    for i, c in enumerate(cands[:top]):
        out.append("  %d. %s:%d-%d  %s  %.3f" % (i + 1, c["file"], c["lo"], c["hi"], c["qual"], c["score"]))
    if data.get("tests"):
        out.append("NEARBY TESTS: " + ", ".join(data["tests"]))
    c0 = cands[0]
    out.append("--- source of #1: %s:%d-%d (%s) ---" % (c0["file"], c0["lo"], c0["hi"], c0["qual"]))
    body = c0["src"].splitlines()
    budget = OUT_CAP - sum(len(x) + 1 for x in out) - 100
    acc, used = [], 0
    for j, line in enumerate(body):
        ln = "%5d %s" % (c0["lo"] + j, line)
        if used + len(ln) + 1 > budget:
            acc.append("... [truncated: read_file %s lines %d-%d for the rest]" % (c0["file"], c0["lo"] + j, c0["hi"]))
            break
        acc.append(ln)
        used += len(ln) + 1
    out.extend(acc)
    text = "\n".join(out)
    return text[:OUT_CAP]


if __name__ == "__main__":
    main()
