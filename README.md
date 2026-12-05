# No Detectable Loss at Half the Time

Code, agent bundles and per-task results for the paper:

> **No Detectable Loss at Half the Time: Thinking Budgets for an Offline Coding Agent Under a Total Runtime Limit**
> Chaitanya Vardhan Ponna, Independent Researcher. Preprint, 2026.

The study covers repair agents in the Kaggle *Gemma 4 Developer Agent* competition: Gemma-4 31B (int4) on four L4 GPUs, about 120 hidden tasks, and a 12-hour total runtime limit. Within eight agent configurations, the solve rate was capped by the model and the task set, but time per task was not. A 256-token thinking budget showed no detectable loss in solve rate against the strongest public 8-minute notebook, and it was faster on every task both solved (median 87 s vs 188 s, sign test p = 0.001).

## Contents

| Path | What it is |
|---|---|
| `bundles/` | The agent submission bundles evaluated in the paper: `v6`, `v8b`, `v9c`, `v10` (the SSG design, 4.5-minute regime) and `v12`, `v12t`, `r2b` (8-minute regime). Each folder is a complete bundle: `agent.yaml`, prompts, sampling and evaluation config, skills. |
| `results/per_task.json` | Per-task outcomes for all eight configurations on the 36 paired tasks: resolved, timeout, duration, time to first edit, tool calls, edits, generated tokens, patch size. No task text. |
| `results/stats.json` | Every aggregate reported in the paper, including the trace-based time breakdown (Table 2) and its threshold sensitivity. |
| `results/localization_ci.txt` | Paired bootstrap confidence intervals behind Table 3. |
| `analysis/reproduce_tables.py` | Reproduces Table 1 and all statistics in Section 4.1 from `results/per_task.json`. |
| `localization/` | The offline localization benchmark (Section 4.3): `scout.py` (the deployed retriever), `loc_bench.py`, `bm25_baseline.py`, `ci_table.py`, `file_axis_bench.py`. |
| `paper/main.tex` | LaTeX source of the paper. |

## Reproducing the results

Table 1 and Section 4.1 need only Python 3.8+ and the standard library:

```
python3 analysis/reproduce_tables.py
```

The localization benchmark needs the competition's public task file and repository snapshots, which are not redistributed here. Download them from the competition's data page, then run, for example:

```
python3 localization/ci_table.py --tasks <path>/tasks.jsonl --snapshots-dir <path>/snapshots
```

The per-step traces behind Table 2 contain task text from the competition dataset, so they are not included. Their aggregates are in `results/stats.json`, and the traces are available from the author on request, subject to the competition's data rules.

## Credits

`p22` and `ps` in the results are public Kaggle notebooks for this competition, evaluated unchanged; their bundles are not redistributed here. `v12`, `v12t` and `r2b` build on the prompt and settings of the public notebook *Budget-Aware Short-Prompt*; see the original notebook for its terms. The paper cites the related work.

## License

Code and bundles written for this study: MIT License (see `LICENSE`). Paper text: CC BY 4.0.
