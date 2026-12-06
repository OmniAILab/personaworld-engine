# WorldBench environment and evaluation (bundled)

This folder comes from WorldBench (https://github.com/OmniAILab/WorldBench, main branch, December 2026). It holds only what is needed to run agents and score tasks: `core/` (environment, sandbox, agent policy, LLM clients), `apps/` (excel, word, pdf, email, calendar, shell), `evaluation/` (evaluation functions and matching) and `run_benchmark.py`. The released WorldBench task data (`data/`) is not included.

Everything is identical to WorldBench except one change in `core/env.py`:

- `join_command` replaces `" ".join(command)` for shell commands sent as a list. When the list is a shell called with `-c` (for example `["bash", "-lc", "ls /testbed/data | head"]`), the script after `-c` is quoted so it runs whole. Before, only its first word ran (`bash -lc ls /testbed/data` lists the working folder instead of `/testbed/data`). Every other command is joined exactly as before (globs, pipes and redirections given as separate words still work).

The evaluation functions are unchanged, so task scores mean the same as in WorldBench.
