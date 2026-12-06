"""Bridge to the WorldBench repository."""

import os
import sys
from pathlib import Path

_LOADED = None

FUNCTION_SPECS = {
    "evaluate_contain":             {"required": ["file|username", "doc_type", "keywords"]},
    "evaluate_not_contain":         {"required": ["file|username", "doc_type", "keywords"]},
    "evaluate_excel_cell_value":    {"required": ["file", "matches"]},
    "evaluate_file_exist":          {"required": ["file"]},
    "evaluate_calendar_event":      {"required": ["file|username"]},
    "evaluate_calendar_no_overlap": {"required": ["file|username"]},
    "evaluate_sent_email":          {"required": ["recipient", "keywords|subject_keywords"]},
    "evaluate_email":               {"required": ["file"], "judge": True},
    "evaluate_note":                {"required": ["file"], "judge": True},
}
JUDGE_FUNCTIONS = {k for k, v in FUNCTION_SPECS.items() if v.get("judge")}
DOC_TYPES = {"docx", "doc", "txt", "pdf", "xlsx", "ics", "email", "csv", "md"}


def _candidates(configured):
    if os.environ.get("WORLDBENCH_DIR"):
        yield Path(os.environ["WORLDBENCH_DIR"])
    if configured:
        yield Path(configured)
    yield Path(__file__).resolve().parent.parent / "third_party" / "WorldBench"


def load(configured=None):
    """Import WorldBench's evaluation module once and return a namespace."""
    global _LOADED
    if _LOADED is not None:
        return _LOADED
    for root in _candidates(configured):
        root = root.expanduser().resolve()
        if (root / "evaluation" / "evaluators.py").is_file():
            break
    else:
        raise RuntimeError(
            "WorldBench not found. Clone https://github.com/OmniAILab/WorldBench into "
            "third_party/WorldBench, or set WORLDBENCH_DIR / worldbench_dir."
        )
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from evaluation import EVALUATION_FUNCTIONS
    from evaluation import evaluators, matching

    unknown = set(EVALUATION_FUNCTIONS) - set(FUNCTION_SPECS)
    if unknown:
        print(f"⚠️  WorldBench has evaluation functions the engine does not know yet: "
              f"{sorted(unknown)}. Add them to FUNCTION_SPECS in personaworld/wb.py.")

    class _NS:
        pass
    ns = _NS()
    ns.root = root
    ns.functions = EVALUATION_FUNCTIONS
    ns.initial_state_functions = getattr(evaluators, "INITIAL_STATE_FUNCTIONS", frozenset())
    ns.read_document = evaluators._read_document
    ns.searchable = evaluators._searchable
    ns.contains = matching.contains
    ns.contains_all = matching.contains_all
    ns.tokenize = matching.tokenize
    _LOADED = ns
    return ns


def check_spec(item):
    """Errors in one evaluation item against FUNCTION_SPECS (no WorldBench call)."""
    errors = []
    fn = item.get("function") if isinstance(item, dict) else None
    args = item.get("args") if isinstance(item, dict) else None
    if fn not in FUNCTION_SPECS:
        return [f"unknown evaluation function {fn!r} (WorldBench has: {sorted(FUNCTION_SPECS)})"]
    if not isinstance(args, dict):
        return [f"{fn}: 'args' must be an object"]
    for req in FUNCTION_SPECS[fn]["required"]:
        options = req.split("|")
        if not any(args.get(o) not in (None, "", []) for o in options):
            errors.append(f"{fn}: missing argument {' or '.join(options)}")
    if "doc_type" in args and args["doc_type"] not in DOC_TYPES:
        errors.append(f"{fn}: unknown doc_type {args['doc_type']!r}")
    if fn == "evaluate_excel_cell_value":
        for m in args.get("matches") or []:
            try:
                if int(m["row"]) < 2 or int(m["col"]) < 1:
                    errors.append(f"{fn}: row must be >= 2 (row 1 is the header), col >= 1")
            except (KeyError, TypeError, ValueError):
                errors.append(f"{fn}: each match needs integer 'row', 'col' and a 'value'")
            if "value" not in m:
                errors.append(f"{fn}: match without 'value'")
    if fn == "evaluate_calendar_event" and not any(
            args.get(k) for k in ("summary_keywords", "description_keywords",
                                  "location_keywords", "date", "time_start", "time_end")):
        errors.append(f"{fn}: declares no event property to check")
    f = args.get("file")
    if f and not (f.startswith("./data/") or f.startswith("./calendar/")):
        errors.append(f"{fn}: file path must start with ./data/ or ./calendar/ (got {f!r})")
    return errors
