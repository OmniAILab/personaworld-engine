"""Persona and task card formats, and conversion of a task card to a WorldBench sub-task."""

import copy
import json
import re

FILE_TYPES = {"excel", "docx", "txt", "pdf", "ics", "email", "chat", "seed"}
DISTRACTOR_KINDS = {
    "near_id":       "identifier almost equal to the right one (SKU-1020 next to SKU-102)",
    "superseded":    "old value next to the updated one (last year's figure, old deadline)",
    "conditional":   "rule that holds only under a condition the task does not meet",
    "wrong_scope":   "right kind of value for another date, site, client or period",
    "decoy_contact": "plausible recipient or address that is not the right one",
    "near_duplicate": "a second file/row/event that looks like the target but is not it",
}
APP_ALIASES = {"txt": "shell", "text": "shell", "terminal": "shell", "bash": "shell", "chat": "shell",
               "docx": "word", "doc": "word", "document": "word", "xlsx": "excel", "spreadsheet": "excel",
               "csv": "excel", "ics": "calendar", "eml": "email", "mail": "email", "outlook": "email"}
TYPE_ALIASES = {"xlsx": "excel", "word": "docx", "text": "txt", "calendar": "ics",
                "eml": "email", "md": "txt"}


def slug(text, max_len=40):
    import unicodedata
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return s[:max_len] or "x"


def testbed_path(spec):
    """Path of a file spec inside testbed/ (e.g. 'data/x.xlsx', 'emails/bob/m.eml')."""
    if spec.get("type") == "email":
        name = spec.get("filename") or f"{slug(spec.get('subject', 'message'))}.eml"
        if not name.endswith(".eml"):
            name += ".eml"
        return f"emails/{spec.get('mailbox') or slug(spec.get('to', 'inbox').split('@')[0])}/{name}"
    return f"data/{spec['filename']}"


def normalise_task(task):
    """Fix harmless format drift from the LLM; never changes meaning."""
    task = copy.deepcopy(task)
    task.setdefault("files", task.pop("testbed_config", []))
    task.setdefault("distractors", [])
    task.setdefault("evaluation", [])
    task.setdefault("apps", [])
    if isinstance(task["apps"], list):
        task["apps"] = list(dict.fromkeys(APP_ALIASES.get(str(a).lower(), str(a).lower()) for a in task["apps"]))
    for spec in task["files"]:
        if not isinstance(spec, dict):
            continue
        spec["type"] = TYPE_ALIASES.get(spec.get("type"), spec.get("type"))
        spec.setdefault("role", "input")
        if spec["type"] == "excel" and isinstance(spec.get("rows"), list):
            rows = spec["rows"]
            if rows and isinstance(rows[0], dict):
                header = list(rows[0].keys())
                spec["rows"] = [header] + [[r.get(h) for h in header] for r in rows]
    for item in task["evaluation"]:
        args = item.get("args", {}) if isinstance(item, dict) else {}
        f = args.get("file")
        if isinstance(f, str) and f and not f.startswith("./"):
            args["file"] = "./" + f if f.startswith(("data/", "calendar/")) else "./data/" + f
        for key in ("keywords", "subject_keywords", "summary_keywords",
                    "description_keywords", "location_keywords"):
            if isinstance(args.get(key), (str, int, float)):
                args[key] = [str(args[key])]
        for m in args.get("matches", []) or []:
            for k in ("row", "col"):
                if isinstance(m.get(k), str) and m[k].isdigit():
                    m[k] = int(m[k])
            if "value" in m and not isinstance(m["value"], str):
                m["value"] = str(m["value"])
    checked = set(eval_files(task))
    for item in task["evaluation"]:
        user = (item.get("args") or {}).get("username") if isinstance(item, dict) else None
        if user and item.get("function", "").startswith("evaluate_calendar"):
            checked |= {f"data/{user}.ics", f"calendar/{user}.ics"}
    for spec in task["files"]:
        if isinstance(spec, dict) and spec.get("filename") and testbed_path(spec) in checked:
            spec["role"] = "target"
    return task


def forbidden_checks(task):
    """Retired: a correct answer may name an old value to say it is wrong, so free text gets no not_contain."""
    return []


def evaluation_with_forbidden(task):
    """The task's evaluation plus the generated not_contain checks (deduplicated)."""
    ev = list(task.get("evaluation", []))
    seen = {json.dumps(e, sort_keys=True) for e in ev}
    for e in forbidden_checks(task):
        if json.dumps(e, sort_keys=True) not in seen:
            ev.append(e)
    return ev


def eval_files(task):
    """Testbed-relative paths ('data/x') named by evaluation items."""
    out = []
    for e in task.get("evaluation", []):
        f = e.get("args", {}).get("file")
        if f:
            out.append(f[2:] if f.startswith("./") else f)
    return out


def to_worldbench(persona, task):
    """WorldBench sub-task JSON for one task card."""
    files = task.get("files", [])
    declared = {testbed_path(s): s for s in files}
    targets = [p for p, s in declared.items() if s.get("role") == "target"]
    created = [p for p in eval_files(task) if p not in declared]

    def initial(path, row, col):
        rows = (declared.get(path) or {}).get("rows") or []
        try:
            return "" if rows[row - 1][col - 1] is None else str(rows[row - 1][col - 1]).strip()
        except IndexError:
            return ""

    cells = {}
    for e in task.get("evaluation", []):
        if e.get("function") == "evaluate_excel_cell_value":
            p = e["args"]["file"][2:]
            cells.setdefault(p, []).extend(
                {"sheet": None, "row": int(m["row"]), "col": int(m["col"])}
                for m in e["args"].get("matches", [])
                if initial(p, int(m["row"]), int(m["col"])) != str(m.get("value", "")).strip())

    target_files = []
    for p in targets:
        entry = {"path": p, "change": "modify"}
        if p in cells:
            entry["cells"] = cells[p]
        target_files.append(entry)
    for p in dict.fromkeys(created):
        target_files.append({"path": p, "change": "create"})

    original = task.get("_worldbench", {})
    output_files = list(dict.fromkeys(targets + created))
    if original.get("imported"):
        target_files, output_files = original.get("target_files"), original.get("output_files")
    sub = {
        "persona": task.get("persona_text") or persona["persona"],
        "task": task["task"],
        "required_files": task.get("required_files") or [
            s["filename"] for s in files
            if s.get("role", "input") == "input" and s.get("type") != "email"],
        "output_files": output_files,
        "evaluation": evaluation_with_forbidden(task),
        "target_files": target_files,
    }
    for key in ("output_files", "target_files"):
        if sub[key] is None:
            del sub[key]
    if task.get("username") or persona.get("username"):
        sub["username"] = task.get("username") or persona.get("username")
    return sub
