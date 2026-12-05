---
name: scout
description: Zero-decode-token fault localization. Ranks the repo's functions and files against anchors from the issue (BM25 + optional repro trace) and prints TOP FILES, a ranked shortlist, and the source of the top candidate. Call it first on every task.
---
# Scout skill

Zero-decode-token fault localization for the SSG agent.

## When to use
First action on every task. Call once with anchors drawn from the issue text.
On a retry (after a Gate REJECT), call again with `cached` to re-read the
ranking instead of re-indexing.

## How to call (exact tool call)
```
run_skill_script(skill_name="scout", file_path="scripts/scout.py",
                 args={"anchors": "<sym1>; <sym2>; <exact error text>",
                       "query-file": "/tmp/q.txt"})
```
Optional keys in `args`: `"repro": "/tmp/repro.py"`, `"fusion": "weighted"`, `"top": "5"`.
Retry form: `args=["--cached"]`.

- `anchors`: 3–6 items separated by `;`. Exact identifiers and exact error
  strings copied from the issue. Symbols are weighted 3x, error text 2x.
- `repro`: optional runnable reproduction script saved in /tmp (write it with a
  run_command heredoc, NOT write_file — write_file resolves under /workspace and
  would pollute the patch). Its trace joins the ranking; the base-tree
  behaviour is saved for the Gate's differential check.
- `query-file`: key issue sentences saved via a run_command heredoc; their
  tokens join the query at weight 1.0 under the anchors.

## Output
A TOP FILES line (primary signal — retries walk these files in order), a ranked
shortlist `file:lines qualname score`, nearby test files, and the verbatim
source of the #1 candidate. Capped at ~4.9k chars. The right function may be a
sibling of a listed chunk — trust files more than exact line ranges.
