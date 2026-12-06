"""Deterministic checks on a task card, run before a task is accepted."""

import json
import re
import tempfile
from pathlib import Path

from . import wb
from .builder import build_persona_testbed, collect_files
from .schema import (DISTRACTOR_KINDS, FILE_TYPES, evaluation_with_forbidden,
                     testbed_path)

WB_APPS = {"excel", "word", "pdf", "email", "calendar", "shell"}
_NUMERIC = re.compile(r"^(?:[\s\d.,:%/+-]*\d[\s\d.,:%/+-]*|\d{8}T\d{4,6}Z?)$")
_DOC_TYPE = {"excel": "xlsx", "docx": "docx", "pdf": "pdf", "ics": "ics",
             "txt": "txt", "chat": "txt", "seed": None}


def _has(ns, text, value):
    """WorldBench matcher over the whole text: lines are joined, since PDFs wrap sentences."""
    return ns.contains(text, value, join_lines=True)


class Report:
    def __init__(self):
        self.errors, self.warnings, self.info = [], [], {}

    def err(self, msg):
        self.errors.append(msg)

    def warn(self, msg):
        self.warnings.append(msg)

    @property
    def ok(self):
        return not self.errors

    def as_dict(self):
        return {"ok": self.ok, "errors": self.errors, "warnings": self.warnings, **self.info}


def _check_file_spec(spec, r):
    if not isinstance(spec, dict):
        return r.err(f"file entry is not an object: {spec!r}")
    t = spec.get("type")
    if t not in FILE_TYPES:
        return r.err(f"unknown file type {t!r} (use one of {sorted(FILE_TYPES)})")
    if t != "email" and not spec.get("filename"):
        return r.err(f"{t} file without 'filename'")
    if any(ch in str(spec.get("filename", "")) for ch in "/\\"):
        return r.err(f"{spec['filename']}: a filename, not a path (no folders)")
    name = spec.get("filename", "")
    if spec.get("role") not in ("input", "target"):
        r.err(f"{name}: role must be 'input' or 'target'")
    if t == "excel":
        rows = spec.get("rows")
        if not (isinstance(rows, list) and len(rows) >= 2 and all(isinstance(x, list) for x in rows)):
            r.err(f"{name}: 'rows' must be a header row plus at least one data row")
        elif len({len(x) for x in rows}) > 1:
            r.warn(f"{name}: rows have different lengths")
    elif t == "txt" and spec.get("role") == "input" and not str(spec.get("content", "")).strip():
        r.err(f"{name}: input file with empty 'content'")
    elif t in ("docx", "pdf") and not (spec.get("headings") or spec.get("content")):
        r.err(f"{name}: needs 'headings' and/or 'content'")
    elif t == "ics" and not (spec.get("events") is not None or spec.get("content")):
        r.err(f"{name}: needs 'events' (may be empty) or raw 'content'")
    elif t == "ics":
        for ev in spec.get("events") or []:
            if not ev.get("dtstart") or not ev.get("summary"):
                r.err(f"{name}: every event needs 'summary' and 'dtstart'")
    elif t == "email" and not spec.get("raw"):
        for k in ("from", "to", "subject", "body"):
            if not spec.get(k):
                r.err(f"email {spec.get('subject', '')!r}: missing {k!r}")
    elif t == "chat" and not (spec.get("messages") or spec.get("content")):
        r.err(f"{name}: needs 'messages' or 'content'")
    elif t == "seed" and not (spec.get("source") or name):
        r.err("seed file needs 'source'")


def check_structure(task, r):
    if not str(task.get("task", "")).strip():
        r.err("empty 'task'")
    files = task.get("files")
    if not isinstance(files, list) or not files:
        r.err("'files' must list the files this task needs")
        files = []
    for spec in files:
        _check_file_spec(spec, r)
    paths = [testbed_path(s) for s in files
             if isinstance(s, dict) and (s.get("filename") or s.get("type") == "email")]
    dup = {p for p in paths if paths.count(p) > 1}
    if dup:
        r.err(f"file defined twice in the same task: {sorted(dup)}")
    if not any(isinstance(s, dict) and s.get("role", "input") == "input" for s in files):
        (r.err if _strict(task) else r.warn)("no input file: the agent has nothing to read or look up")
    if not task.get("distractors"):
        (r.err if _strict(task) else r.warn)("no distractors declared: add 1-3 almost-right values to the input files")
    unknown_apps = set(task.get("apps", [])) - WB_APPS
    if unknown_apps:
        r.err(f"apps not available in WorldBench: {sorted(unknown_apps)}")
    if not task.get("evaluation"):
        r.err("empty 'evaluation'")
    for item in task.get("evaluation", []):
        for e in wb.check_spec(item):
            r.err(e)
    names = {s.get("filename") for s in files if isinstance(s, dict)}
    for d in task.get("distractors", []):
        if d.get("kind") not in DISTRACTOR_KINDS:
            r.warn(f"distractor kind {d.get('kind')!r} is not one of {sorted(DISTRACTOR_KINDS)}")
        if not d.get("value"):
            r.err(f"distractor without 'value': {d}")
        if d.get("file") not in names:
            r.err(f"distractor points to undeclared file {d.get('file')!r}")


def check_references(task, r):
    declared = {testbed_path(s): s for s in task.get("files", [])
                if isinstance(s, dict) and (s.get("filename") or s.get("type") == "email")}
    for e in task.get("evaluation", []):
        fn, args = e.get("function"), e.get("args", {})
        f = args.get("file", "")
        p = f[2:] if f.startswith("./") else f
        if fn == "evaluate_excel_cell_value":
            spec = declared.get(p)
            if spec is None:
                r.warn(f"{p}: cell check on a workbook the agent must create from scratch")
                continue
            if spec.get("type") not in ("excel", "seed"):
                r.err(f"{p}: cell check on a {spec.get('type')} file")
                continue
            rows = spec.get("rows") or []
            width = max((len(x) for x in rows), default=0)
            for m in args.get("matches", []):
                try:
                    row, col = int(m["row"]), int(m["col"])
                except (KeyError, TypeError, ValueError):
                    continue
                if rows and col > width:
                    r.err(f"{p}: cell ({row},{col}) is in a column with no header "
                          f"(the sheet has {width} columns): add the column to the file")
                elif rows and row > len(rows) + 1:
                    r.info.setdefault("appends_rows", True)
        if fn == "evaluate_sent_email":
            if "email" not in task.get("apps", []) and task.get("apps"):
                r.warn("evaluate_sent_email but 'email' is not in apps")


def _expected_values(task):
    """(where, value) pairs the agent must produce."""
    out = []
    for e in task.get("evaluation", []):
        fn, a = e.get("function"), e.get("args", {})
        if fn in ("evaluate_contain", "evaluate_email", "evaluate_note"):
            out += [(fn, k) for k in a.get("keywords", []) or []]
        elif fn == "evaluate_sent_email":
            out += [(fn, k) for k in (a.get("keywords") or []) + (a.get("subject_keywords") or [])]
            recs = a["recipient"] if isinstance(a.get("recipient"), list) else [a.get("recipient")]
            out += [("recipient", x) for x in recs if x]
        elif fn == "evaluate_calendar_event":
            for k in ("summary_keywords", "description_keywords", "location_keywords"):
                out += [(fn, x) for x in a.get(k, []) or []]
        elif fn == "evaluate_excel_cell_value":
            out += [(fn, m.get("value")) for m in a.get("matches", []) if m.get("value") not in (None, "")]
    return out


def email_text(path):
    """Headers and decoded body of an .eml file."""
    from email import policy
    from email.parser import BytesParser
    msg = BytesParser(policy=policy.default).parsebytes(Path(path).read_bytes())
    parts = [msg.get_body(("plain", "html"))] if msg.is_multipart() else [msg]
    body = "\n".join(p.get_content() for p in parts if p is not None)
    head = "\n".join(f"{k}: {msg[k]}" for k in ("From", "To", "Cc", "Subject") if msg[k])
    return head + "\n\n" + body


def file_text(testbed, spec, ns):
    p = Path(testbed) / testbed_path(spec)
    if not p.is_file():
        return ""
    if spec["type"] == "email":
        return email_text(p)
    doc_type = _DOC_TYPE.get(spec["type"]) or p.suffix.lstrip(".").lower() or "txt"
    return ns.searchable(ns.read_document(str(p), doc_type) or "", doc_type)


_SHORT_WORD = re.compile(r"^[^\W\d_]{1,3}$")


def check_grounding(task, testbed, ns, r, all_tasks=(), persona_text=""):
    """Every value the checker expects must be findable by the agent."""
    own = [str(task.get("task", "")), persona_text] + [file_text(testbed, s, ns) for s in task.get("files", [])
                                         if isinstance(s, dict)]
    own_paths = {testbed_path(s) for s in task.get("files", []) if isinstance(s, dict)}
    others = [file_text(testbed, s, ns) for p, s in collect_files(all_tasks or [task]).items()
              if p not in own_paths]
    hit = lambda corpus, v: any(_has(ns, t, str(v)) for t in corpus if t)
    vocab = {tok[1] for t in own + others if t for tok in ns.tokenize(t)}
    for where, value in _expected_values(task):
        try:
            if hit(own, value):
                continue
            if hit(others, value):
                r.warn(f"{where}: {value!r} is only in files this task does not list")
                continue
        except ValueError:
            r.err(f"{where}: value {value!r} has no matchable text")
            continue
        missing = [tok[1] for tok in ns.tokenize(str(value))
                   if tok[0] != "sym" and not _SHORT_WORD.match(tok[1])
                   and not any(tok[1] in v if tok[0] == "cjk" else tok[1] == v for v in vocab)]
        if not missing:
            multi = len([t for t in ns.tokenize(str(value)) if t[0] != "sym"]) > 1
            if _strict(task) and multi and where != "recipient":
                r.err(f"{where}: {value!r} is a phrase that appears nowhere as such, so a correct answer worded "
                      "differently fails: use separate atomic keywords (one value, name or ID each)")
            else:
                r.warn(f"{where}: {value!r} must be composed from separate pieces of the inputs")
        elif where == "recipient":
            r.err(f"recipient {value!r} appears in no file and not in the task text")
        elif _NUMERIC.match(str(value)):
            r.warn(f"{where}: {value!r} is not in the inputs (fine only if the agent computes it)")
        else:
            r.err(f"{where}: {value!r} is not derivable from the files or the task text "
                  f"(missing: {missing[:4]})")


def check_distractors(task, testbed, ns, r):
    by_name = {s.get("filename"): s for s in task.get("files", []) if isinstance(s, dict)}
    for d in task.get("distractors", []):
        spec, value = by_name.get(d.get("file")), d.get("value")
        if not spec or not value:
            continue
        try:
            if not _has(ns, file_text(testbed, spec, ns), str(value)):
                r.err(f"distractor {value!r} is not actually in {d['file']}")
        except ValueError:
            r.err(f"distractor value {value!r} has no matchable text")



def check_initial_state(task, testbed, ns, r):
    items = evaluation_with_forbidden(task)
    overall, passed_initially = True, []
    for item in items:
        fn, args = item["function"], item["args"]
        if fn in wb.JUDGE_FUNCTIONS:
            exists = (Path(testbed) / args.get("file", "")).is_file()
            if exists:
                r.err(f"{fn}: {args.get('file')} already exists before the agent acts")
            overall = False
            continue
        try:
            extra = {"initial_dir": str(testbed)} if fn in ns.initial_state_functions else {}
            ok = bool(ns.functions[fn](str(testbed), args, **extra))
        except Exception as e:
            r.err(f"{fn} raises on the initial testbed: {type(e).__name__}: {e}")
            ok = False
        if ok and fn != "evaluate_not_contain":
            passed_initially.append(fn)
        overall = overall and ok
    r.info["passes_before_agent"] = passed_initially
    if overall:
        r.err("the WorldBench evaluation already passes on the initial testbed: "
              "the task is solved without doing anything")


def _paths(task):
    return {testbed_path(s) for s in task.get("files", [])
            if isinstance(s, dict) and (s.get("filename") or s.get("type") == "email")}


def _strict(task):
    """Generated tasks get the full quality rules; imported WorldBench tasks are only audited."""
    return not task.get("_worldbench", {}).get("imported")


_FREE_TEXT = {"docx", "doc", "txt", "md", "pdf", "email"}


def _norm(text):
    return re.sub(r"\s+", " ", str(text)).strip().casefold()


_QUOTED = re.compile(r"[\"“”'‘’«»「」『』]([^\"“”'‘’«»「」『』\n]{1,80})[\"“”'‘’«»「」『』]")


def _labels(task, testbed, ns, all_specs):
    """Strings the agent can copy word for word: existing cell values and quoted text."""
    labels = set()
    for s in all_specs:
        for row in s.get("rows", []) if s.get("type") == "excel" else []:
            labels |= {_norm(c) for c in row if c not in (None, "")}
    texts = [str(task.get("task", ""))] + [file_text(testbed, s, ns) for s in all_specs if s.get("type") != "excel"]
    for t in texts:
        labels |= {_norm(m) for m in _QUOTED.findall(t or "")}
    return labels


def check_exact_values(task, testbed, ns, r, all_tasks=()):
    """Values compared exactly (cells, email subjects) must be knowable word for word."""
    specs = list(collect_files(list(all_tasks) or [task]).values())
    labels = _labels(task, testbed, ns, specs)
    declared = {testbed_path(s): s for s in task.get("files", []) if isinstance(s, dict) and s.get("filename")}
    quoted_in_task = {_norm(m) for m in _QUOTED.findall(str(task.get("task", "")))}
    for e in task.get("evaluation", []):
        fn, a = e.get("function"), e.get("args", {})
        if fn == "evaluate_excel_cell_value":
            rows = (declared.get(str(a.get("file", ""))[2:]) or {}).get("rows") or []
            for m in a.get("matches", []):
                value = str(m.get("value", ""))
                try:
                    before = rows[int(m["row"]) - 1][int(m["col"]) - 1]
                except (IndexError, KeyError, TypeError, ValueError):
                    before = None
                if before is not None and _norm(before) == _norm(value):
                    continue
                if _NUMERIC.match(value) or _norm(value) in labels:
                    continue
                r.err(f"cell ({m.get('row')},{m.get('col')}) must equal {value!r} exactly, but no cell or quoted text "
                      "has that label: reuse a label from that column, or quote it in a rule file or in the task")
        elif fn == "evaluate_sent_email":
            for k in a.get("subject_keywords") or []:
                nk = _norm(k)
                if any(nk in q for q in quoted_in_task):
                    continue
                r.err(f"subject keyword {k!r}: the task does not quote what the subject must contain; move it to "
                      "'keywords' (matched in subject or body) or quote the subject text in the task")


MAX_FREE_TEXT_WORDS = 4


def check_free_text_keywords(task, r):
    """Keywords checked in emails and documents must be short: a longer phrase gets reworded by a correct answer."""
    for e in task.get("evaluation", []):
        fn, a = e.get("function"), e.get("args", {})
        if fn == "evaluate_sent_email":
            keys = (a.get("keywords") or []) + (a.get("subject_keywords") or [])
        elif fn in ("evaluate_email", "evaluate_note") or (fn == "evaluate_contain" and a.get("doc_type") in _FREE_TEXT):
            keys = a.get("keywords") or []
        else:
            continue
        for k in keys:
            words = [w for w in str(k).split() if re.search(r"[^\W_]", w)]
            if len(words) > MAX_FREE_TEXT_WORDS:
                r.err(f"keyword {k!r} has {len(words)} words: in an email or document a correct answer may word it "
                      f"differently; use short facts of at most {MAX_FREE_TEXT_WORDS} words (IDs, numbers, names, labels)")


def check_created_files_named(task, r):
    """A file the agent must create is checked by name, so the task must give that name."""
    declared = {testbed_path(s) for s in task.get("files", []) if isinstance(s, dict) and s.get("filename")}
    text = str(task.get("task", "")).lower()
    for f in sorted({str(e.get("args", {}).get("file", "")) for e in task.get("evaluation", [])}):
        p = f[2:] if f.startswith("./") else f
        if p and p not in declared and Path(p).name.lower() not in text:
            r.err(f"the agent must create {Path(p).name}, but the task does not give that file name: "
                  "state it in the task text")


def check_checkers(task, testbed, ns, r, all_tasks=()):
    """Checker design: no impossible not_contain, no answer given away in the task text."""
    declared = {testbed_path(s): s for s in task.get("files", []) if isinstance(s, dict)
                and (s.get("filename") or s.get("type") == "email")}
    positive = {e["args"]["file"][2:] for e in task.get("evaluation", [])
                if e.get("function") != "evaluate_not_contain" and str(e.get("args", {}).get("file", "")).startswith("./")}
    for e in evaluation_with_forbidden(task):
        if e.get("function") != "evaluate_not_contain" or not e["args"].get("file"):
            continue
        p = e["args"]["file"][2:] if e["args"]["file"].startswith("./") else e["args"]["file"]
        if p not in declared and p not in positive:
            r.err(f"evaluate_not_contain on {p}, a file that does not exist and that no other check asks the "
                  "agent to create: it can never pass")
            continue
        if _strict(task) and p in declared:
            text = file_text(testbed, declared[p], ns)
            for kw in e["args"].get("keywords", []):
                try:
                    if _has(ns, text, str(kw)):
                        r.err(f"forbidden {kw!r} is already in {p} before the agent acts: put the distractor in an "
                              "input file, not in the file the agent edits")
                except ValueError:
                    pass
    if _strict(task):
        for e in task.get("evaluation", []):
            if e.get("function") == "evaluate_not_contain" and e["args"].get("doc_type") in _FREE_TEXT:
                r.err(f"evaluate_not_contain on free text ({e['args'].get('file') or e['args'].get('username')}): "
                      "a correct answer may name the old value to say it is wrong; check the right value instead")
        check_exact_values(task, testbed, ns, r, all_tasks)
        check_free_text_keywords(task, r)
        check_created_files_named(task, r)
    if _strict(task):
        values = [str(v) for w, v in _expected_values(task) if w != "recipient"]
        text = str(task.get("task", ""))
        try:
            if values and all(_has(ns, text, v) for v in values):
                r.warn("every expected value is already written in the task text: the difficulty is only in "
                       "finding where to write it")
        except ValueError:
            pass


DIFFICULTY_DEFAULTS = {
    "min_source_files": 2,
    "min_apps": 2,
    "min_distractors": 3,
    "distractor_in_answer_file": True,
    "min_checkpoints": 2,
    "min_sheet_rows": 12,
    "answer_row_after": 3,
    "answer_not_in_task": True,
}
_FILE_APPS = {"excel": "excel", "docx": "word", "pdf": "pdf", "ics": "calendar", "txt": "shell",
              "chat": "shell", "email": "email"}
_DOC_APPS = {"xlsx": "excel", "docx": "word", "doc": "word", "pdf": "pdf", "ics": "calendar",
             "txt": "shell", "md": "shell", "csv": "shell", "email": "email"}


def implied_apps(task):
    """Apps the agent must use, inferred from the files and the checks (not from the declared list)."""
    apps = {_FILE_APPS[s["type"]] for s in task.get("files", []) if s.get("type") in _FILE_APPS}
    for e in task.get("evaluation", []):
        fn, a = e.get("function", ""), e.get("args", {})
        if fn == "evaluate_sent_email":
            apps.add("email")
        elif fn.startswith("evaluate_calendar"):
            apps.add("calendar")
        elif fn == "evaluate_excel_cell_value":
            apps.add("excel")
        elif a.get("doc_type") in _DOC_APPS:
            apps.add(_DOC_APPS[a["doc_type"]])
    return apps


def _hits(text, value, ns):
    try:
        return bool(text) and _has(ns, text, str(value))
    except ValueError:
        return False


def check_difficulty(task, testbed, ns, r, cfg, all_tasks):
    """Structural difficulty: join across files, several apps, distractors near the answer, big sheets."""
    cfg = {**DIFFICULTY_DEFAULTS, **(cfg or {})}
    text = str(task.get("task", ""))
    values = [str(v) for _, v in _expected_values(task)]
    own = {testbed_path(s) for s in task.get("files", []) if isinstance(s, dict)}
    targets = {testbed_path(s) for s in task.get("files", []) if s.get("role") == "target"}
    files = {p: s for p, s in collect_files(all_tasks).items() if p not in targets}
    texts = {p: file_text(testbed, s, ns) for p, s in files.items()}

    if len(values) < cfg["min_checkpoints"]:
        r.err(f"only {len(values)} expected value(s): check at least {cfg['min_checkpoints']} facts "
              "(e.g. the value and the ID it belongs to, or two fields of the result)")

    from_files = [v for v in values if not _hits(text, v, ns)]
    found = {v: {p for p, t in texts.items() if _hits(t, v, ns)} for v in from_files}
    found = {v: ps for v, ps in found.items() if ps}
    need, cover = set(found), 0
    while texts and need and cover < cfg["min_source_files"]:
        best = max(texts, key=lambda p: sum(1 for v in need if p in found[v]))
        covered = {v for v in need if best in found[v]}
        if not covered:
            break
        need -= covered
        cover += 1
    if len(found) >= 2 and not need and cover < cfg["min_source_files"]:
        r.err(f"all expected values can be read from {cover} file(s): the task must combine facts from at "
              f"least {cfg['min_source_files']} different files (a join: e.g. find the ID in one file, "
              "its value in another)")

    apps = implied_apps(task)
    if len(apps) < cfg["min_apps"]:
        r.err(f"the task uses only {sorted(apps)}: it must need at least {cfg['min_apps']} apps "
              "(e.g. read a spreadsheet and send an email, or read a PDF and write a document)")

    dist = task.get("distractors", [])
    if len(dist) < cfg["min_distractors"]:
        r.err(f"{len(dist)} distractor(s): add at least {cfg['min_distractors']}")
    if cfg["distractor_in_answer_file"] and found:
        answer_files = {Path(p).name for ps in found.values() for p in ps}
        if not any(d.get("file") in answer_files for d in dist):
            r.err("no distractor sits in a file that holds the answer: put at least one almost-right value "
                  f"next to the right one, in {sorted(answer_files)}")

    for s in task.get("files", []):
        if s.get("type") != "excel" or not s.get("rows"):
            continue
        data = s["rows"][1:]
        if len(data) < cfg["min_sheet_rows"]:
            r.err(f"{s['filename']}: {len(data)} data rows, at least {cfg['min_sheet_rows']} needed so the "
                  "right row is not obvious (add realistic rows)")
        if s.get("role") == "input" and testbed_path(s) in own:
            scores = [sum(1 for v in from_files if _hits(" ".join(str(c) for c in row if c is not None), v, ns))
                      for row in data]
            best = max(scores, default=0)
            answer_rows = [i for i, sc in enumerate(scores, 1) if sc == best]
            if best and len(answer_rows) == 1 and answer_rows[0] <= cfg["answer_row_after"]:
                r.err(f"{s['filename']}: the row that holds the answer is data row {answer_rows[0]}; move it below "
                      f"row {cfg['answer_row_after']} so the agent has to search")
    for e in task.get("evaluation", []):
        if e.get("function") == "evaluate_excel_cell_value":
            for m in e["args"].get("matches", []):
                if int(m.get("row", 99)) - 1 <= cfg["answer_row_after"] and str(m.get("value")) not in ("",):
                    spec = next((s for s in task.get("files", []) if testbed_path(s) == e["args"]["file"][2:]), {})
                    rows = spec.get("rows") or []
                    try:
                        unchanged = str(rows[int(m["row"]) - 1][int(m["col"]) - 1]) == str(m["value"])
                    except (IndexError, ValueError, TypeError):
                        unchanged = False
                    if not unchanged:
                        r.err(f"{e['args']['file'][2:]}: the cell to change is in data row {int(m['row']) - 1}; "
                              f"place it below row {cfg['answer_row_after']}")

    if cfg["answer_not_in_task"]:
        plain = [v for w, v in _expected_values(task) if w != "recipient"]
        given = [v for v in plain if _hits(text, v, ns)]
        if plain and len(given) * 2 > len(plain):
            r.err(f"the task text already states {given}: describe what to find, not the values to write")


def check_task(task, all_tasks, seed_dirs=(), worldbench_dir=None, persona=None, difficulty=None):
    """Check one task card in the context of all tasks of its persona (and its background files)."""
    ns = wb.load(worldbench_dir)
    background = (persona or {}).get("background_files") or []
    if background:
        all_tasks = list(all_tasks) + [{"files": background, "_background": True}]
    r = Report()
    check_structure(task, r)
    if r.errors:
        return r
    check_references(task, r)
    context = [task]
    for other in all_tasks:
        if other is task:
            continue
        try:
            collect_files(context + [other])
            context.append(other)
        except ValueError as e:
            if _paths(task) & _paths(other):
                r.err(f"{e} (rename the file or define it identically)")
    if r.errors:
        return r
    all_tasks = context
    with tempfile.TemporaryDirectory() as tmp:
        testbed = Path(tmp) / "testbed"
        try:
            build_persona_testbed(testbed, all_tasks, seed_dirs)
        except Exception as e:
            r.err(f"cannot build the files: {type(e).__name__}: {e}")
            return r
        check_grounding(task, testbed, ns, r, all_tasks,
                        task.get("persona_text") or (persona or {}).get("persona", ""))
        check_distractors(task, testbed, ns, r)
        check_checkers(task, testbed, ns, r, all_tasks)
        if difficulty and _strict(task):
            check_difficulty(task, testbed, ns, r, difficulty, all_tasks)
        check_initial_state(task, testbed, ns, r)
    return r


def check_persona(tasks, seed_dirs=(), worldbench_dir=None, persona=None, difficulty=None):
    """Per-task reports plus persona-level warnings (collisions, variety)."""
    reports = [check_task(t, tasks, seed_dirs, worldbench_dir, persona, difficulty) for t in tasks]
    persona = Report()
    ops = [t.get("operation") for t in tasks if t.get("operation")]
    for op in {o for o in ops if ops.count(o) > 1}:
        persona.warn(f"operation {op!r} used by {ops.count(op)} tasks")
    fns = [tuple(sorted({e['function'] for e in t.get('evaluation', [])})) for t in tasks]
    if len(tasks) > 1 and len(set(fns)) == 1:
        persona.warn(f"all tasks use the same evaluation functions {list(fns[0])}")
    return reports, persona


_ID = re.compile(r"(?<![\w@.])[A-Z][A-Z0-9]{0,7}(?:[-_/][A-Z0-9]{1,8})*[-_/]\d{2,}[A-Za-z0-9]*(?![\w@])")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def identifiers(text):
    """Invented identifiers in a text: codes like TX-401 or SKU-102, and email addresses."""
    text = str(text)
    return set(_ID.findall(text)) | {e.lower() for e in _EMAIL.findall(text)}


def task_identifiers(task):
    return identifiers(str(task.get("task", "")) + " " + json.dumps(task.get("files", []), ensure_ascii=False))


def check_novelty(task, seed_ids=(), others=()):
    """Errors when a task copies identifiers from the inspiration seeds or from another persona's tasks.

    others: iterable of (persona_id, task card) for tasks of other personas.
    """
    mine = task_identifiers(task)
    errors = []
    copied = sorted(mine & set(seed_ids))
    if len(copied) >= 2:
        errors.append(f"copies identifiers from the inspiration seeds: {copied[:6]}; seeds show style only, "
                      "invent new IDs, names, numbers and addresses")
    shared = {}
    for pid, other in others:
        common = mine & task_identifiers(other)
        if len(common) >= 2:
            shared.setdefault(pid, set()).update(common)
    for pid, common in shared.items():
        errors.append(f"reuses identifiers of persona {pid}: {sorted(common)[:6]}; every persona needs its own "
                      "entities and scenario")
    return errors


def describe_expected(task):
    """(where it is checked, value) for every value the evaluation requires, in plain words."""
    out = []
    for e in task.get("evaluation", []):
        fn, a = e.get("function"), e.get("args", {})
        f = str(a.get("file", ""))[2:] or a.get("username", "")
        if fn == "evaluate_sent_email":
            recs = a["recipient"] if isinstance(a.get("recipient"), list) else [a.get("recipient")]
            out += [("recipient of the email", r) for r in recs if r]
            out += [("subject of the email must contain", k) for k in a.get("subject_keywords") or []]
            out += [("subject or body of the email must contain", k) for k in a.get("keywords") or []]
        elif fn == "evaluate_excel_cell_value":
            out += [(f"cell row {m.get('row')}, column {m.get('col')} of {f} must equal", m.get("value"))
                    for m in a.get("matches", [])]
        elif fn in ("evaluate_contain", "evaluate_email", "evaluate_note"):
            out += [(f"{f} must contain", k) for k in a.get("keywords") or []]
        elif fn == "evaluate_calendar_event":
            for key in ("summary_keywords", "description_keywords", "location_keywords"):
                out += [(f"calendar event {key.split('_')[0]} must contain", k) for k in a.get(key) or []]
            for key in ("date", "time_start", "time_end"):
                if a.get(key):
                    out.append((f"calendar event {key.replace('_', ' ')}", a[key]))
        elif fn == "evaluate_file_exist":
            out.append(("file name that must be created", Path(f).name))
    return out


def check_variety(task, earlier):
    """Errors when a task repeats another task of the same persona (operation, checks or answer)."""
    errors = []
    fns = {e.get("function") for e in task.get("evaluation", [])}
    values = {str(v).casefold() for w, v in _expected_values(task) if w != "recipient"}
    for k, other in enumerate(earlier, 1):
        if task.get("operation") and task.get("operation") == other.get("operation"):
            errors.append(f"same operation {task['operation']!r} as task {k} of this persona: choose another kind of work")
        if fns and fns == {e.get("function") for e in other.get("evaluation", [])}:
            errors.append(f"same checks {sorted(fns)} as task {k} of this persona: produce a different kind of "
                          "output (e.g. a document, a calendar event, a spreadsheet update, an email)")
        theirs = {str(v).casefold() for w, v in _expected_values(other) if w != "recipient"}
        if values and theirs and len(values & theirs) * 2 >= min(len(values), len(theirs)):
            errors.append(f"largely the same answer as task {k} of this persona ({sorted(values & theirs)[:4]}): "
                          "target different entities and facts")
    return errors
