"""Convert a WorldBench persona folder into engine JSON (persona + task cards)."""

import datetime
import json
from pathlib import Path

import openpyxl
from docx import Document

from .schema import slug


def _cell(v):
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return v.isoformat(sep=" ") if isinstance(v, datetime.datetime) else v.isoformat()
    return v


def file_to_spec(path, rel):
    """File spec for a testbed file at testbed-relative path `rel`."""
    path = Path(path)
    ext = path.suffix.lower()
    if rel.startswith("emails/"):
        _, mailbox, name = rel.split("/", 2)
        return {"type": "email", "mailbox": mailbox, "filename": name,
                "raw": path.read_text(encoding="utf-8", errors="replace")}
    name = rel.split("/", 1)[1]
    if ext == ".xlsx":
        ws = openpyxl.load_workbook(path).active
        rows = [[_cell(v) for v in row] for row in ws.iter_rows(values_only=True)]
        while rows and all(v is None for v in rows[-1]):
            rows.pop()
        spec = {"type": "excel", "filename": name, "rows": rows}
        if ws.title != "Sheet":
            spec["sheet"] = ws.title
        return spec
    if ext == ".docx":
        doc = Document(path)
        headings, content, current, loose = [], {}, None, []
        for p in doc.paragraphs:
            if p.style.name.startswith("Heading"):
                current = p.text
                headings.append(current)
            elif p.text.strip():
                if current is None:
                    loose.append(p.text)
                else:
                    content[current] = (content.get(current, "") + "\n" + p.text).strip()
        spec = {"type": "docx", "filename": name, "headings": headings}
        if content or loose:
            spec["content"] = content if not loose else "\n".join(loose)
        return spec
    if ext in (".txt", ".md", ".csv"):
        return {"type": "txt", "filename": name,
                "content": path.read_text(encoding="utf-8", errors="replace")}
    if ext == ".ics":
        return {"type": "ics", "filename": name,
                "content": path.read_text(encoding="utf-8", errors="replace")}
    return {"type": "seed", "filename": name, "source": str(path.resolve())}


def _task_paths(sub):
    """Testbed-relative paths a WorldBench sub-task reads and writes."""
    reads = [f"data/{f}" if "/" not in f else f for f in sub.get("required_files", [])]
    writes = []
    for e in sub.get("evaluation", []):
        f = e.get("args", {}).get("file")
        if f:
            writes.append(f[2:] if f.startswith("./") else f)
        if e.get("function", "").startswith("evaluate_calendar") and e["args"].get("username"):
            u = e["args"]["username"]
            writes += [f"data/{u}.ics", f"calendar/{u}.ics"]
    for entry in (sub.get("target_files") or []) + (sub.get("output_files") or []):
        p = entry["path"] if isinstance(entry, dict) else entry
        writes.append(p if "/" in p else f"data/{p}")
    return reads, writes


def import_persona(persona_dir, language=None):
    persona_dir = Path(persona_dir)
    testbed = persona_dir / "testbed"
    files = {}
    for p in sorted(testbed.rglob("*")):
        if p.is_file():
            rel = p.relative_to(testbed).as_posix()
            files[rel] = file_to_spec(p, rel)

    def key(p):
        return int(p.stem) if p.stem.isdigit() else p.stem
    subs = [(p.stem, json.loads(p.read_text(encoding="utf-8")))
            for p in sorted((persona_dir / "subtasks").glob("*.json"), key=key)]
    if not subs:
        return None, []

    used, tasks = set(), []
    for sid, sub in subs:
        reads, writes = _task_paths(sub)
        mine = [p for p in files if p in reads or p in writes]
        used.update(mine)
        specs = []
        for p in mine:
            spec = dict(files[p])
            spec["role"] = "target" if p in writes else "input"
            specs.append(spec)
        fns = {e["function"] for e in sub.get("evaluation", [])}
        apps = sorted({"excel" if s["type"] == "excel" else
                       "word" if s["type"] == "docx" else
                       "pdf" if s["type"] in ("pdf",) else
                       "calendar" if s["type"] == "ics" else "shell" for s in specs}
                      | ({"email"} if "evaluate_sent_email" in fns else set()))
        tasks.append({
            "task": sub["task"],
            "required_files": sub.get("required_files", []),
            "apps": apps,
            "files": specs,
            "distractors": [],
            "evaluation": sub.get("evaluation", []),
            "_worldbench": {"subtask_id": sid, "imported": True,
                            **{k: sub[k] for k in ("output_files", "target_files") if k in sub}},
        })
    for p in files:
        if p not in used:
            spec = dict(files[p])
            spec["role"] = "input"
            tasks[0]["files"].append(spec)

    text = subs[0][1]["persona"]
    persona = {
        "id": f"{persona_dir.name}",
        "name": text.split()[0].strip(",.:;") if text.split() else persona_dir.name,
        "language": language or persona_dir.parent.name,
        "persona": text,
        "facts": {},
        "_worldbench": {"persona_folder": persona_dir.name},
    }
    if any(s[1]["persona"] != text for s in subs):
        persona["_worldbench"]["persona_text_varies"] = True
        for (_, sub), task in zip(subs, tasks):
            if sub["persona"] != text:
                task["persona_text"] = sub["persona"]
    return persona, tasks


def import_worldbench(root, languages=None, limit=None):
    """Yield (persona, tasks) for every persona folder under a WorldBench data root."""
    root = Path(root)
    n = 0
    for lang_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        if languages and lang_dir.name not in languages:
            continue
        for pdir in sorted(lang_dir.glob("Persona_*"), key=lambda p: int(p.name.split("_")[1])):
            persona, tasks = import_persona(pdir, lang_dir.name)
            if persona:
                yield persona, tasks
                n += 1
                if limit and n >= limit:
                    return


def persona_slug(persona):
    return persona.get("id") or slug(f"{persona.get('name', 'persona')}_{persona.get('country', '')}")
