"""User seeds (personas, task cards, files) and their prompt context; see seeds/README.md."""

import collections
import csv
import json
import random
from pathlib import Path

import yaml

from .importer import file_to_spec, import_worldbench

MAX_ROWS, MAX_CHARS = 8, 700


def _clip(text, n=MAX_CHARS):
    text = str(text).strip()
    return text if len(text) <= n else text[:n] + " …"


def profile_file(path, kind=None):
    """A compact, prompt-ready description of one seed file."""
    path = Path(path)
    ext = path.suffix.lower()
    try:
        if ext == ".csv":
            with open(path, encoding="utf-8", errors="replace") as f:
                rows = list(csv.reader(f))
            return f"table, columns {rows[0] if rows else []}, {len(rows) - 1} rows; " \
                   f"sample: {rows[1:1 + MAX_ROWS // 2]}"
        if ext == ".json" and (kind == "chat" or "chat" in path.stem.lower()):
            data = json.loads(path.read_text(encoding="utf-8"))
            msgs = data.get("messages", data) if isinstance(data, dict) else data
            lines = [f"{m.get('from', m.get('sender', '?'))}: {m.get('text', m.get('content', ''))}"
                     for m in msgs[:MAX_ROWS] if isinstance(m, dict)]
            return f"chat, {len(msgs)} messages:\n" + _clip("\n".join(lines))
        if ext == ".json":
            return "json: " + _clip(path.read_text(encoding="utf-8", errors="replace"))
        if ext == ".pdf":
            try:
                import pymupdf as fitz
            except ImportError:
                import fitz
            with fitz.open(path) as doc:
                text = "\n".join(page.get_text() for page in list(doc)[:3])
            return "pdf: " + _clip(text)
        rel = "emails/x/" + path.name if ext == ".eml" else "data/" + path.name
        spec = file_to_spec(path, rel)
    except Exception as e:
        return f"(unreadable: {type(e).__name__})"
    t = spec["type"]
    if t == "excel":
        rows = spec["rows"]
        return f"spreadsheet, columns {rows[0] if rows else []}, {len(rows) - 1} rows; " \
               f"sample rows: {rows[1:1 + MAX_ROWS]}"
    if t == "docx":
        return f"word document, headings {spec.get('headings')}; " + _clip(spec.get("content", ""))
    if t in ("txt", "ics"):
        return f"{'calendar' if t == 'ics' else 'text'}: " + _clip(spec["content"])
    if t == "email":
        return "email: " + _clip(spec["raw"])
    return f"{ext or 'file'} ({path.stat().st_size} bytes)"


def seed_text(path):
    """Full text of a seed file, for identifier extraction."""
    path = Path(path)
    ext = path.suffix.lower()
    try:
        if ext in (".xlsx", ".docx"):
            return json.dumps(file_to_spec(path, "data/" + path.name), ensure_ascii=False, default=str)
        if ext == ".pdf":
            try:
                import pymupdf as fitz
            except ImportError:
                import fitz
            with fitz.open(path) as doc:
                return "\n".join(page.get_text() for page in doc)
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def _personas_from_txt(text):
    parts = [p.strip() for p in text.replace("\r", "").split("\n* ")]
    if len(parts) == 1:
        parts = [p.strip() for p in text.split("\n\n")]
    return [p.lstrip("*- ").strip() for p in parts if len(p.strip()) > 40]


class Seeds:
    """All seeds from one or more seed folders."""

    def __init__(self, folders=None):
        if folders and isinstance(folders, (str, Path)):
            folders = [folders]
        self.folders = [Path(f) for f in folders or [] if Path(f).is_dir()]
        self.personas, self.tasks, self.files = [], [], []
        self.examples = []
        for f in self.folders:
            self.folder = f
            self._load()

    def _load(self):
        meta = {}
        if (self.folder / "seeds.yaml").is_file():
            meta = yaml.safe_load((self.folder / "seeds.yaml").read_text(encoding="utf-8")) or {}
        for p in sorted((self.folder / "personas").glob("*")) if (self.folder / "personas").is_dir() else []:
            if p.suffix == ".json":
                data = json.loads(p.read_text(encoding="utf-8"))
                for x in data if isinstance(data, list) else [data]:
                    self.personas.append(x if isinstance(x, str) else x.get("persona", ""))
            elif p.suffix in (".txt", ".md"):
                self.personas += _personas_from_txt(p.read_text(encoding="utf-8"))
        for p in sorted((self.folder / "tasks").glob("*.json")) if (self.folder / "tasks").is_dir() else []:
            data = json.loads(p.read_text(encoding="utf-8"))
            self.tasks += data if isinstance(data, list) else [data]
        fmeta = meta.get("files", {}) or {}
        default_role = meta.get("default_role", "inspiration")
        fdir = self.folder / "files"
        for p in sorted(fdir.iterdir()) if fdir.is_dir() else []:
            if p.is_file() and not p.name.startswith("."):
                m = fmeta.get(p.name, {}) or {}
                self.files.append({"name": p.name, "path": p,
                                   "role": m.get("role", default_role),
                                   "type": m.get("type"), "note": m.get("note", ""),
                                   "profile": profile_file(p, m.get("type"))})

    @property
    def material_dirs(self):
        return [str(f / "files") for f in self.folders]

    def add_worldbench(self, data_dir, languages=None, limit=40, seed=0, as_examples=False):
        """WorldBench as a seed source: its personas, and optionally its tasks as few-shot."""
        pool = list(import_worldbench(data_dir, languages))
        random.Random(seed).shuffle(pool)
        pool = pool[:limit]
        self.personas += [p["persona"] for p, _ in pool]
        if as_examples:
            self.examples += pool


    def file_context(self):
        if not self.files:
            return "(no file seeds)"
        lines = []
        for f in self.files:
            head = f"- {f['name']} [{f['role']}]" + (f" — {f['note']}" if f["note"] else "")
            lines.append(head + "\n    " + f["profile"].replace("\n", "\n    "))
        return "\n".join(lines)

    def identifiers(self):
        """IDs and addresses in the inspiration seeds (files and task cards); material files are exempt."""
        from .checks import identifiers
        ids, material = set(), set()
        for f in self.files:
            text = seed_text(f["path"])
            (material if f["role"] == "material" else ids).update(identifiers(text))
        for t in self.tasks:
            ids |= identifiers(json.dumps(t, ensure_ascii=False))
        return ids - material

    def material_names(self):
        return [f["name"] for f in self.files if f["role"] == "material"]

    def sample_personas(self, k, rng):
        return rng.sample(self.personas, min(k, len(self.personas)))

    def sample_examples(self, k, rng):
        """k example task cards (from tasks/ and WorldBench), compacted for the prompt."""
        pool = [(None, t) for t in self.tasks] + [(p, t) for p, ts in self.examples for t in ts]
        return [compact_card(t, p, max_rows=16) for p, t in rng.sample(pool, min(k, len(pool)))]

    def difficulty_profile(self):
        """What the seed tasks look like, so generated tasks can match them."""
        cards = list(self.tasks) + [t for _, ts in self.examples for t in ts]
        if not cards:
            return "(no seed tasks: aim for 2-4 input files, one lookup or join, 1-3 distractors)"
        n_in = [sum(1 for s in t.get("files", []) if s.get("role", "input") == "input") for t in cards]
        fns = collections.Counter(e["function"] for t in cards for e in t.get("evaluation", []))
        types = collections.Counter(s.get("type") for t in cards for s in t.get("files", []))
        dist = [len(t.get("distractors", [])) for t in cards]
        return (f"{len(cards)} seed tasks. Input files per task: mean {sum(n_in) / len(n_in):.1f}, "
                f"max {max(n_in)}. File types: {dict(types.most_common())}. "
                f"Evaluation functions: {dict(fns.most_common())}. "
                f"Declared distractors per task: mean {sum(dist) / len(dist):.1f}.")


def compact_card(task, persona=None, max_rows=10, max_chars=500):
    """A task card shortened for few-shot use (long files clipped)."""
    out = {k: v for k, v in task.items() if not k.startswith("_") and k != "required_files"}
    files = []
    for s in task.get("files", []):
        s = dict(s)
        if s.get("type") == "excel" and len(s.get("rows", [])) > max_rows:
            s["rows"] = s["rows"][:max_rows]
        for k in ("content", "body"):
            v = s.get(k)
            if isinstance(v, str) and len(v) > max_chars and "VCALENDAR" not in v:
                cut = v.rfind("\n", 0, max_chars)
                s[k] = v[:cut if cut > 0 else max_chars]
        if s.get("type") == "seed":
            s["source"] = Path(s.get("source", "")).name
        files.append(s)
    out["files"] = files
    if persona:
        out = {"persona": persona["persona"], **out}
    return out
