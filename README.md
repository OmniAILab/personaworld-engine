# PersonaWorld engine

Builds agentic office tasks at scale for [WorldBench](https://github.com/OmniAILab/WorldBench) from user seeds (personas, task examples, files of any kind).

- **Creation**: an LLM writes one `persona.json`, then one JSON per task (request + files with distractors + checker). Failed checks go back to the LLM for repair.
- **Evaluation**: WorldBench's. Its environment and evaluation (`core/`, `apps/`, `evaluation/`, `run_benchmark.py`) are bundled in `third_party/WorldBench`, taken from [WorldBench](https://github.com/OmniAILab/WorldBench) without its task data. The evaluation functions are unchanged; the only change is in the environment: a shell command sent as a list like `["bash", "-lc", "<script>"]` now runs the whole script instead of its first word (see `third_party/WorldBench/README.md`).

## Install

```bash
pip install -r requirements.txt
pip install -r third_party/WorldBench/requirements.txt                      # bundled; WORLDBENCH_DIR points elsewhere
pip install openai                                                          # or anthropic / google-genai
```

## Run

```bash
export OPENAI_API_KEY=...
python engine.py generate --personas 5 --tasks 3 --language IT --country Italy
python engine.py check  --work work
python engine.py export --work work --out benchmark
python third_party/WorldBench/run_benchmark.py --benchmark_dir benchmark/IT --model_name gemini-3.5-flash --tag it
```

`generate --prompts-only` writes the prompts without calling an LLM. Settings: `config/settings.yaml`.

## Notebooks (Colab)

| Notebook | Builds | Seeds |
|---|---|---|
| `notebooks/build_benchmark_colab.ipynb` | a general office benchmark: personas from any job, tasks of any kind | `seeds/examples_hard` and `seeds/demo_uk_finance`, plus your own seed zip (personas, task cards, files) in step 4 |
| `notebooks/build_compliance_benchmark_colab.ipynb` | a UK compliance supervision benchmark: every persona reviews financial conversations (adviser chats, chatbot transcripts, recorded calls) against the firm's internal standard | `seeds/compliance_audit_uk` only; `PROMPT_PREFIX` keeps every persona and task in this domain |

Both run the same engine and score with the bundled WorldBench. The compliance notebook also sets `FILES_PER_PERSONA = 24` and `MAX_TOKENS = 32000` for the long conversations.

## Formats

`persona.json`:

```json
{"id": "001_ana", "name": "Ana", "language": "EN-UK", "country": "United Kingdom", "username": "ana",
 "persona": "Ana runs a small independent bakery in Leeds ...",
 "facts": {"contacts": [{"name": "...", "role": "...", "email": "..."}], "places": ["..."], "rules": ["..."]}}
```

`task_<n>.json` (full examples in `seeds/toy_en/tasks/`):

```json
{"task": "...", "operation": "lookup_update", "apps": ["excel"],
 "files": [{"type": "excel", "filename": "stock_levels.xlsx", "role": "input", "rows": [["SKU", "Qty"], ["SKU-102", 6]]},
           {"type": "excel", "filename": "stock_tracker.xlsx", "role": "target", "rows": [["SKU", "Status"], ["SKU-102", "Check"]]}],
 "distractors": [{"kind": "near_id", "file": "stock_levels.xlsx", "value": "SKU-1020", "why": "...", "forbid_in_output": false}],
 "evaluation": [{"function": "evaluate_excel_cell_value",
                 "args": {"file": "./data/stock_tracker.xlsx", "matches": [{"row": 2, "col": 2, "value": "Reorder"}]}}]}
```

| Field | Values |
|---|---|
| file `type` | `excel`, `docx`, `txt`, `pdf`, `ics`, `email`, `chat`, `seed` |
| file `role` | `input` (read) or `target` (changed); created files appear only in `evaluation` |
| distractor `kind` | `near_id`, `superseded`, `conditional`, `wrong_scope`, `decoy_contact`, `near_duplicate` |
| `forbid_in_output` | adds an `evaluate_not_contain` check on the agent's output |
| `evaluation` | WorldBench functions only |

## Checks

A task is rejected when: it has no input file or no distractor; a keyword checked in an email or document has more than 4 words; a file the agent must create is not named in the task; a keyword is a phrase that appears nowhere as such (keywords must be atomic); an `evaluate_not_contain` targets a file nobody writes, or a forbidden value is already in the file the agent edits; the structure or a WorldBench function call is invalid; a cell check reads a missing column; two tasks of a persona define the same filename differently; an expected value cannot be derived from the files, the persona or the task text; a distractor is not in its file or overlaps the answer; WorldBench's evaluation already passes on the initial testbed.

## Difficulty

On by default (`--difficulty off` disables it); thresholds in `config/settings.yaml` or on the command line:

| Rule | Flag | Default |
|---|---|---|
| answer combines facts from several files (join) | `--min-source-files` | 2 |
| apps the agent must use | `--min-apps` | 2 |
| distractors per task, one next to the answer | `--distractors` | 3 |
| data rows per sheet; answer below row 3 | settings | 12 |
| expected values per task | settings | 2 |
| expected values not written in the task text | settings | on |

Variety: each new persona is asked to differ in job, organisation and place from the personas already created, and each task sees the scenarios of the other personas. A task is rejected if it copies identifiers (codes such as `TX-401`, email addresses) from the inspiration seeds or from another persona; identifiers in `material` seed files are allowed.

Within a persona (4 tasks by default), tasks share the persona's world but must differ: a task is rejected if it repeats another task's operation, uses exactly the same evaluation functions, or largely requires the same answer.

Checker review (`review: true`, `--no-review` to skip): after the code checks pass, one LLM call per task labels every expected value as asked for, decisive, or not asked, and says whether the files determine a single answer. A value not asked for (e.g. a deadline the task never asks to mention) or an ambiguous task goes back to repair. Evaluation itself stays WorldBench's, deterministic.

Each persona has one shared folder for all its tasks, as in WorldBench. `--files-per-persona N` fills it up to N files with background files that no task needs (older versions, archives, other projects); a background file that would break a task is dropped.

## Tools

```bash
python -m pytest -q tests
# the next three need WorldBench's task data in third_party/WorldBench/data (see third_party/README.md)
python tools/roundtrip.py --data third_party/WorldBench/data --out /tmp/rt
python tools/audit.py --data third_party/WorldBench/data --out audit.json
python engine.py import-worldbench --data third_party/WorldBench/data --out work_wb --language IT
```

`reports/worldbench_audit.md`: released WorldBench tasks that fail a check.
