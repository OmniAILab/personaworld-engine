"""Run the engine checks on an existing WorldBench data folder and summarise failures."""

import argparse
import collections
import contextlib
import io
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from personaworld.checks import check_persona
from personaworld.importer import import_worldbench

IGNORE_WARNINGS = ("no distractors declared",)


def category(msg):
    msg = re.sub(r"'[^']*'|\"[^\"]*\"", "…", msg)
    msg = re.sub(r"\d+", "N", msg)
    return msg[:110]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--language", action="append")
    ap.add_argument("--out")
    args = ap.parse_args()

    rows, errs, warns = [], collections.Counter(), collections.Counter()
    n_tasks = n_bad = 0
    per_lang = collections.Counter()
    for persona, tasks in import_worldbench(args.data, args.language):
        with contextlib.redirect_stdout(io.StringIO()):
            reports, _ = check_persona(tasks, persona=persona)
        for task, r in zip(tasks, reports):
            n_tasks += 1
            where = f"{persona['language']}/{persona['_worldbench']['persona_folder']}/" \
                    f"{task['_worldbench']['subtask_id']}"
            w = [x for x in r.warnings if x not in IGNORE_WARNINGS]
            if r.errors:
                n_bad += 1
                per_lang[persona["language"]] += 1
            errs.update(category(e) for e in r.errors)
            warns.update(category(x) for x in w)
            rows.append({"task": where, "errors": r.errors, "warnings": w,
                         "passes_before_agent": r.info.get("passes_before_agent", [])})

    print(f"{n_tasks - n_bad}/{n_tasks} tasks pass every check\n")
    print("Tasks with errors per language:", dict(per_lang))
    print("\nErrors:")
    for k, v in errs.most_common(15):
        print(f"  {v:4d}  {k}")
    print("\nWarnings:")
    for k, v in warns.most_common(10):
        print(f"  {v:4d}  {k}")
    if args.out:
        Path(args.out).write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
