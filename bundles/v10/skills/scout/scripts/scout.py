#!/usr/bin/env python3
"""SSG Scout v4: unified localization.

Synthesis of the E3 ablation (129 public tasks):
  - ranking  : BM25 lexical base + '--fusion weighted' (row 5, LOCKED: traceback
               strong, broad exec weak, additive) -- wins precision@1 / func@5
  - TOP FILES: aggregated over the FULL ranked list, not the top-20 shortlist
               (the measured +0.05 file_cov@2 of v3 came from aggregation depth)
  - shortlist: UNdiversified top-20 (a <=2-per-file cap costs ~2 pts func@5);
               file diversity lives in the controller, which walks TOP FILES
  - --query-file: optional full-text query expansion (open item 1; file-level
               anchor headroom is +0.13 file_cov@3, so now worth testing)

Usage (model-facing):
  scout.py --anchors "sym1; sym2; error text" [--repro /tmp/repro.py]
           [--query-file /tmp/q.txt] [--fusion weighted|traceback|lexical]
           [--cached] [--top 5]

NOTE acceptance test for the weighted block: it is a reimplementation of the
locked row-5 fusion from its spec (traceback x2, exec x0.3, additive). Rerun
loc_bench with oracle repros; if it does not reproduce row 5 (file@1 0.36,
func@5 0.32), replace fuse_weighted() with your measured implementation.

Stdlib only. Never writes inside /workspace. Output capped at 4900 chars.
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

def _resolve_ws():
    # The ADK skill wrapper chdirs into a temp dir before running this script, so
    # cwd is NOT the repo. Docker: /workspace is real. Subprocess sandbox: the
    # repo is a temp dir exposed via PWD / PYTHONPATH and /workspace is absent.
    for c in (os.environ.get("SSG_WORKSPACE"), "/workspace", os.environ.get("PWD"),
              (os.environ.get("PYTHONPATH") or "").split(os.pathsep)[0]):
        if c and os.path.isdir(os.path.join(c, ".git")):
            return c
    return "/workspace"


def _resolve_tmp():
    # Subprocess sandbox rewrites /tmp -> $TMPDIR only inside shell commands, so the
    # model's `cat > /tmp/q.txt` lands in $TMPDIR. Docker leaves TMPDIR unset -> /tmp.
    t = os.environ.get("TMPDIR")
    return t if t and os.path.isdir(t) else "/tmp"


WS = _resolve_ws()
TMP = _resolve_tmp()


def _p(path):
    """Map /tmp/... and /workspace/... paths written by the model onto real paths
    (identity under Docker)."""
    if not path:
        return path
    if path == "/tmp" or path.startswith("/tmp/"):
        return os.path.join(TMP, path[len("/tmp"):].lstrip("/"))
    if path == "/workspace" or path.startswith("/workspace/"):
        return os.path.join(WS, path[len("/workspace"):].lstrip("/"))
    return path


OUT_CAP = 4900
INDEX_DEADLINE_S = 20.0
REPRO_TIMEOUT_S = 12
SKIP_DIRS = ("tests", "test", "testing", "docs", "doc", "examples", "benchmarks", ".git", "build", "dist", "node_modules", ".tox", ".venv", "venv")
SCOUT_JSON = os.path.join(TMP, "scout.json")
BASE_REPRO_JSON = os.path.join(TMP, "base_repro.json")
TRACER = os.path.join(TMP, "_ssg_tracer.py")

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
    # one chunk per function/method/class, with qualname and source window
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for fname in filenames:
            # skip dotfiles: .adk_exec_*.py is the ADK executor's own wrapper, not repo code
            if not fname.endswith(".py") or fname.startswith("."):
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
    # full-text query: deduped tokens at weight 1.0, capped at 300 distinct;
    # anchors keep their x3/x2 edge on top of this broad signal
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


def bm25_scores(chunks, anchors, k1=1.2, b=0.75):
    docs, df = [], {}
    for c in chunks:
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
    trace_out = os.path.join(TMP, "_ssg_trace.json")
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


def traceback_frames(err_text):
    # in-repo frames, traceback order (deepest LAST)
    frames = re.findall(r'File "([^"]+)", line (\d+)', err_text or "")
    out = []
    for f, ln in frames:
        if f.startswith(WS) and not is_test_path(os.path.relpath(f, WS)):
            out.append((os.path.relpath(f, WS), int(ln)))
    return out


def chunk_key_at(chunks, f, ln):
    for c in chunks:
        if c["file"] == f and c["lo"] <= ln <= c["hi"]:
            return c["file"] + "::" + c["qual"]
    return None


def fuse_weighted(lex, chunks, repro_info, w_tb=2.0, w_exec=0.3, k=60):
    # MEASURED row-5 fusion (rank-based RRF, ported from the locked scout). The
    # from-spec reimplementation drifted file@1 0.34/func@5 0.30 vs the measured
    # 0.36/0.32 because its flat +0.3 exec re-diluted precise hits on broad traces.
    # Every signal contributes w/(k+rank+1): lexical top-50, traceback deepest-first,
    # exec capped 50 (rank-damped). Reproduces row 5 (func@5 0.32).
    lex_order = [key for key, _ in sorted(lex.items(), key=lambda kv: -kv[1])[:50]]
    signals = [(lex_order, 1.0)]
    if repro_info:
        tb = traceback_frames(repro_info.get("err", "") + repro_info.get("stderr_tail", ""))
        tb_keys = []
        for f, ln in reversed(tb):  # deepest frame first
            key = chunk_key_at(chunks, f, ln)
            if key:
                tb_keys.append(key)
        if tb_keys:
            signals.append((tb_keys, w_tb))
        called = {(os.path.relpath(f, WS), name) for f, name, _ in repro_info.get("calls", [])}
        exec_keys = [c["file"] + "::" + c["qual"] for c in chunks if (c["file"], c["name"]) in called]
        if exec_keys:
            signals.append((exec_keys[:50], w_exec))
    s = {}
    for ranks, w in signals:
        for rank, key in enumerate(ranks):
            s[key] = s.get(key, 0.0) + w / (k + rank + 1)
    return s


def fuse_traceback(lex, chunks, repro_info):
    # v3 mode: deepest <=2 frames as a dominant boost; no exec signal
    s = dict(lex)
    if repro_info:
        tb = traceback_frames(repro_info.get("err", "") + repro_info.get("stderr_tail", ""))
        if tb:
            boost = (max(s.values()) if s else 1.0) * 1.5 + 10.0
            for depth, (f, ln) in enumerate(reversed(tb[-2:])):
                key = chunk_key_at(chunks, f, ln)
                if key:
                    s[key] = s.get(key, 0.0) + boost / (depth + 1)
    return s


def nearest_tests(root, symbols):
    # cheap lexical match of candidate symbols/files against test file names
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
    ap.add_argument("--anchors", default="")  # optional so the retry call ["--cached"] works
    ap.add_argument("--repro", default=None)
    ap.add_argument("--query-file", default=None)
    ap.add_argument("--fusion", default="weighted", choices=["weighted", "traceback", "lexical"])
    ap.add_argument("--cached", action="store_true")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--pick", type=int, default=None)  # show candidate N's code from the cached ranking
    args = ap.parse_args()
    args.repro = _p(args.repro)
    args.query_file = _p(args.query_file)

    if args.pick is not None:
        if not os.path.exists(SCOUT_JSON):
            print("No cached ranking yet: run scout with anchors first."); return
        print(render_pick(json.load(open(SCOUT_JSON)), args.pick)); return

    # cached mode: retries read the persisted ranking, zero re-indexing
    if args.cached and os.path.exists(SCOUT_JSON):
        print(render(json.load(open(SCOUT_JSON)), args.top))
        return

    t0 = time.time()
    chunks = list(iter_chunks(WS, t0 + INDEX_DEADLINE_S))
    anchors = parse_anchors(args.anchors)
    if args.query_file:
        qe = query_expansion_entry(args.query_file)
        if qe:
            anchors.append(qe)
    raw = bm25_scores(chunks, anchors)
    lex = {chunks[i]["file"] + "::" + chunks[i]["qual"]: raw[i] for i in range(len(chunks)) if raw[i] > 0}

    repro_info = None
    if args.repro and os.path.exists(args.repro):
        repro_info = run_repro(args.repro)
        # Gate dependency: base-tree behaviour saved regardless of fusion mode
        json.dump(repro_info, open(BASE_REPRO_JSON, "w"))

    if args.fusion == "weighted":
        score = fuse_weighted(lex, chunks, repro_info)
    elif args.fusion == "traceback":
        score = fuse_traceback(lex, chunks, repro_info)
    else:
        score = dict(lex)

    by_key = {c["file"] + "::" + c["qual"]: c for c in chunks}
    ranked = sorted(score.items(), key=lambda kv: -kv[1])

    # TOP FILES over the FULL ranked list (aggregation depth is the win)
    file_scores = {}
    for key, sc in ranked:
        file_scores.setdefault(key.split("::")[0], []).append(sc)
    top_files = sorted(((f, sum(v[:3])) for f, v in file_scores.items()),
                       key=lambda kv: -kv[1])[:3]

    # UNdiversified top-20 shortlist (cap removal: rows 5 vs 8)
    cands = []
    for key, sc in ranked[:20]:
        c = by_key.get(key)
        if c:
            cands.append({"file": c["file"], "qual": c["qual"], "lo": c["lo"], "hi": c["hi"],
                          "score": round(sc, 4), "src": c["src"][:6000]})

    data = {
        "elapsed_s": round(time.time() - t0, 1),
        "n_chunks": len(chunks),
        "fusion": args.fusion,
        "top_files": [{"file": f, "score": round(s, 3)} for f, s in top_files],
        "candidates": cands,
        "tests": nearest_tests(WS, [c["qual"] for c in cands[:5]]
                               + [os.path.splitext(os.path.basename(c["file"]))[0] for c in cands[:5]]),
        "repro": ({"rc": repro_info["rc"], "raised": bool(repro_info.get("err"))} if repro_info else None),
        # token weights for picking which lines of a long candidate to print
        "line_toks": _line_weights(anchors),
    }
    json.dump(data, open(SCOUT_JSON, "w"))
    print(render(data, args.top))


def _line_weights(anchors):
    # explicit anchors dominate; the broad q.txt expansion entry (weight 1.0, many tokens) is damped
    w = {}
    for _, toks, wt in anchors:
        damp = 0.25 if len(toks) > 40 else 1.0
        for t in toks:
            if len(t) > 2:
                w[t] = max(w.get(t, 0.0), wt * damp)
    return w


def _excerpt(c, tokw, budget, small=30, ctx=5):
    """Lines to print for candidate c within `budget` chars: whole chunk if short, else the
    signature plus +-ctx windows around the lines that best match the anchor tokens."""
    lines = c["src"].splitlines()
    fmt = lambda j: "%5d %s" % (c["lo"] + j, lines[j])
    if len(lines) <= small:
        pick = list(range(len(lines)))
    else:
        scored = []
        for j, ln in enumerate(lines):
            s = sum(tokw.get(t, 0.0) for t in set(split_ident(ln)))
            if s > 0:
                scored.append((s, j))
        keep = set(range(min(3, len(lines))))          # signature
        for s, j in sorted(scored, key=lambda x: (-x[0], x[1])):
            win = set(range(max(0, j - ctx), min(len(lines), j + ctx + 1)))
            trial = sorted(keep | win)
            if sum(len(fmt(k)) + 1 for k in trial) + 8 * len(trial) // 10 > budget:
                break
            keep |= win
        if len(keep) <= 3:                                # nothing matched: show the head
            keep = set(range(min(len(lines), small)))
        pick = sorted(keep)
    out, used, prev = [], 0, None
    for j in pick:
        if prev is not None and j != prev + 1:
            out.append("  ...")
        ln = fmt(j)
        if used + len(ln) + 1 > budget:
            out.append("... [truncated: read_file %s start_line=%d end_line=%d]" % (c["file"], c["lo"] + j, c["hi"]))
            break
        out.append(ln); used += len(ln) + 1; prev = j
    return out


def render(data, top):
    out = []
    out.append("SCOUT elapsed=%ss chunks=%s fusion=%s repro=%s"
               % (data["elapsed_s"], data["n_chunks"], data.get("fusion", "?"), data.get("repro")))
    cands = data["candidates"]
    if not cands:
        out.append("NO CANDIDATES. Anchors matched nothing: retry scout with different anchors (exact identifiers or error text from the issue).")
        return "\n".join(out)
    if data.get("top_files"):
        out.append("TOP FILES: " + "  ".join("%s(%.2f)" % (tf["file"], tf["score"]) for tf in data["top_files"]))
    # Re-rank view: every candidate with the evidence needed to choose between them
    # (signature + the line that best matches the issue). #1 is right only ~27% of the time,
    # but the true function is in this top-10 ~56% of the time (129 public tasks).
    tokw = data.get("line_toks") or {}
    out.append("CANDIDATES (choose the one that CAUSES the bug, not where it surfaces):")
    for i, c in enumerate(cands[:top]):
        out.append("  %d. %s:%d-%d  %s" % (i + 1, c["file"], c["lo"], c["hi"], c["qual"]))
        for ev in _evidence(c, tokw):
            out.append("       | " + ev)
    if data.get("tests"):
        out.append("NEARBY TESTS: " + ", ".join(data["tests"]))
    pick_hint = ('To see candidate N: run_skill_script(skill_name="scout", file_path="scripts/scout.py", '
                 'args=["--pick", "N"])')
    remaining = OUT_CAP - sum(len(x) + 1 for x in out) - len(pick_hint) - 140
    c = cands[0]
    if remaining >= 300:
        out.append("--- source of #1: %s:%d-%d (%s) ---" % (c["file"], c["lo"], c["hi"], c["qual"]))
        out.extend(_excerpt(c, tokw, remaining))
    out.append(pick_hint)
    return "\n".join(out)[:OUT_CAP]


def _evidence(c, tokw, width=110):
    """Signature line plus the single line that best matches the anchors (if different)."""
    lines = c["src"].splitlines()
    if not lines:
        return []
    sig = lines[0].strip()
    ev = [sig[:width]]
    best, bj = 0.0, None
    for j, ln in enumerate(lines[1:], 1):
        s = sum(tokw.get(t, 0.0) for t in set(split_ident(ln)))
        if s > best:
            best, bj = s, j
    if bj is not None:
        ev.append(("L%d: " % (c["lo"] + bj) + lines[bj].strip())[:width])
    return ev


def render_pick(data, n):
    cands = data.get("candidates") or []
    if not 1 <= n <= len(cands):
        return "No candidate #%d (have %d)." % (n, len(cands))
    c = cands[n - 1]
    out = ["--- source of #%d: %s:%d-%d (%s) ---" % (n, c["file"], c["lo"], c["hi"], c["qual"])]
    out.extend(_excerpt(c, data.get("line_toks") or {}, OUT_CAP - 200, small=60))
    return "\n".join(out)[:OUT_CAP]


if __name__ == "__main__":
    main()
