---
name: gate
description: Deterministic, veto-only verification of the current edit. check gives PASS / WEAK / REJECT and keeps the best candidate; next reverts to baseline for a new attempt; finalize restores the best candidate before submit_patch.
---
# Gate skill

Differential, veto-only patch verification with a monotone best-candidate rule.

## When to use
After every edit (`check`), before starting a new attempt (`next`), and once
before the final submit (`finalize`).

## How to call (exact tool calls)
```
run_skill_script(skill_name="gate", file_path="scripts/gate.py", args=["check"])
run_skill_script(skill_name="gate", file_path="scripts/gate.py", args=["next"])
run_skill_script(skill_name="gate", file_path="scripts/gate.py", args=["finalize"])
```

## What `check` does (all deterministic, 0 decode tokens)
1. Structural vetoes: empty diff, protected files (tests/conftest/pyproject/...),
   oversized diff, syntax errors (py_compile).
2. Differential reproducer: reruns /tmp/repro.py and compares against the
   base-tree record saved by Scout. Byte-identical behaviour = no-op = REJECT.
   Error gone = PASS.
3. Nearby tests: runs Scout-selected + convention-matched test files with a 45s
   timeout. Only NEW failures (not failing on base) are a veto.
4. Monotone rule: the stored best only improves (PASS > WEAK > none). If the
   current attempt scores below the stored best, the tree is restored to the best.

The Gate is a veto and tie-breaker only — never guidance for how to write the fix.
