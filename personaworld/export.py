"""Write accepted personas in WorldBench's layout."""

import json
import shutil
from pathlib import Path

from .builder import build_persona_testbed
from .schema import to_worldbench


def export_persona(persona, tasks, persona_dir, seed_dirs=()):
    persona_dir = Path(persona_dir)
    if persona_dir.exists():
        shutil.rmtree(persona_dir)
    (persona_dir / "subtasks").mkdir(parents=True)
    for i, task in enumerate(tasks):
        sid = task.get("_worldbench", {}).get("subtask_id", str(i))
        with open(persona_dir / "subtasks" / f"{sid}.json", "w", encoding="utf-8") as f:
            json.dump(to_worldbench(persona, task), f, indent=2, ensure_ascii=False)
    background = persona.get("background_files") or []
    extra = [{"files": background}] if background else []
    build_persona_testbed(persona_dir / "testbed", list(tasks) + extra, seed_dirs)
    return persona_dir


def export_all(personas, out_root, seed_dirs=()):
    """personas: iterable of (persona, accepted_tasks). Numbers personas per language."""
    out_root = Path(out_root)
    counters, written = {}, []
    for persona, tasks in personas:
        if not tasks:
            continue
        lang = persona.get("language") or "XX"
        counters[lang] = counters.get(lang, 0) + 1
        folder = persona.get("_worldbench", {}).get("persona_folder") or f"Persona_{counters[lang]}"
        written.append(export_persona(persona, tasks, out_root / lang / folder, seed_dirs))
    return written
