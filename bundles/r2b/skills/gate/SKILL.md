---
name: gate
description: Read-only verification of your current edit. Runs a compile check, the test files that reference the functions you edited (reports only NEW failures), and lists other places holding the line you changed.
---
# Gate skill

## How to call (exact tool call)
```
run_skill_script(skill_name="gate", file_path="scripts/gate.py", args=["verify"])
```
It never changes the working tree. Output lines: SYNTAX ERROR, TESTS PASS, NEW TEST FAILURES (with traceback tail),
TESTS also fail before your edit (ignore), OTHER SITES (copies of the changed line elsewhere).
