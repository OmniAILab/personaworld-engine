"""Import a WorldBench data folder, export it back and compare with the original."""

import argparse
import json
import sys
from pathlib import Path

import openpyxl
from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from personaworld.export import export_persona
from personaworld.importer import import_worldbench


def content(path):
    path = Path(path)
    if path.suffix == ".xlsx":
        ws = openpyxl.load_workbook(path).active
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        while rows and all(v is None for v in rows[-1]):
            rows.pop()
        return rows
    if path.suffix == ".docx":
        return [(p.style.name, p.text) for p in Document(path).paragraphs]
    return path.read_bytes()


def compare(orig_dir, new_dir):
    diffs = []
    for sub in sorted((orig_dir / "subtasks").glob("*.json")):
        a = json.loads(sub.read_text(encoding="utf-8"))
        b = json.loads((new_dir / "subtasks" / sub.name).read_text(encoding="utf-8"))
        for k in sorted(set(a) | set(b)):
            if a.get(k) != b.get(k):
                diffs.append(f"subtasks/{sub.name}: field {k} differs")
    fa = {p.relative_to(orig_dir).as_posix() for p in (orig_dir / "testbed").rglob("*") if p.is_file()}
    fb = {p.relative_to(new_dir).as_posix() for p in (new_dir / "testbed").rglob("*") if p.is_file()}
    for p in sorted(fa ^ fb):
        diffs.append(f"{p}: only in {'original' if p in fa else 'export'}")
    for p in sorted(fa & fb):
        if content(orig_dir / p) != content(new_dir / p):
            diffs.append(f"{p}: content differs")
    return diffs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--language", action="append")
    args = ap.parse_args()
    data, out = Path(args.data), Path(args.out)
    n, bad = 0, 0
    for persona, tasks in import_worldbench(data, args.language):
        lang, folder = persona["language"], persona["_worldbench"]["persona_folder"]
        new_dir = export_persona(persona, tasks, out / lang / folder)
        diffs = compare(data / lang / folder, new_dir)
        n += 1
        if diffs:
            bad += 1
            print(f"✗ {lang}/{folder}")
            for d in diffs[:5]:
                print("   ", d)
    print(f"\n{n - bad}/{n} personas rebuilt identically")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
