"""PersonaWorld engine."""

import argparse
import contextlib
import io
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from personaworld import checks
from personaworld.export import export_persona
from personaworld.generate import Generator, load_work
from personaworld.importer import import_worldbench
from personaworld.llm import LLMClient
from personaworld.seeds import Seeds


def load_settings(path, overrides):
    s = yaml.safe_load(Path(path).read_text(encoding="utf-8")) if path else {}
    for k, v in overrides.items():
        if v is not None:
            s[k] = v
    wbdir = s.get("worldbench_dir")
    if wbdir and not Path(wbdir).is_absolute():
        s["worldbench_dir"] = str(ROOT / wbdir)
    return s


def _seed_dirs(s):
    dirs = s.get("seeds_dirs") or ([s["seeds_dir"]] if s.get("seeds_dir") else [])
    if isinstance(dirs, str):
        dirs = [dirs]
    return [Path(d) if Path(d).is_absolute() else ROOT / d for d in dirs]


def _seeds(s):
    seeds = Seeds(_seed_dirs(s))
    wbs = s.get("worldbench_seeds") or {}
    if wbs.get("personas") or wbs.get("tasks_as_examples"):
        from personaworld import wb
        data = Path(wb.load(s.get("worldbench_dir")).root) / "data"
        if data.is_dir():
            seeds.add_worldbench(data, wbs.get("languages"), wbs.get("limit", 40),
                                 s.get("random_seed", 0), bool(wbs.get("tasks_as_examples")))
    return seeds


def cmd_generate(a):
    s = load_settings(a.config, {"personas": a.personas, "tasks_per_persona": a.tasks,
                                 "language": a.language, "country": a.country,
                                 "provider": a.provider, "model": a.model,
                                 "seeds_dirs": a.seeds, "prompts_only": a.prompts_only or None,
                                 "prompt_prefix": a.prompt_prefix, "max_tokens": a.max_tokens,
                                 "review": False if a.no_review else None})
    if a.difficulty == "off":
        s["difficulty"] = None
    else:
        d = dict(s.get("difficulty") or {})
        for key, val in (("min_distractors", a.distractors), ("min_source_files", a.min_source_files),
                         ("min_apps", a.min_apps)):
            if val is not None:
                d[key] = val
        s["difficulty"] = {**checks.DIFFICULTY_DEFAULTS, **d}
    if a.files_per_persona is not None:
        s["files_per_persona"] = a.files_per_persona
    Path(a.work).mkdir(parents=True, exist_ok=True)
    (Path(a.work) / "run_config.json").write_text(json.dumps(
        {"difficulty": s["difficulty"], "files_per_persona": s.get("files_per_persona"),
         "seeds_dirs": s.get("seeds_dirs")}, indent=1), encoding="utf-8")
    seeds = _seeds(s)
    print(f"Seed examples loaded (used inside the prompts, not generated): {len(seeds.personas)} persona texts, "
          f"{len(seeds.tasks)} task cards, {len(seeds.files)} files ({len(seeds.material_names())} material)")
    if s.get("prompts_only"):
        print(f"Prompts only: writing the prompts for {s['personas']} persona(s), no LLM calls")
    else:
        print(f"Generating {s['personas']} persona(s) x {s['tasks_per_persona']} task(s) "
              f"with {s['provider']}/{s['model']} in {s['language']} ({s['country']})")
        d = s["difficulty"]
        print("Difficulty: " + (f"join >= {d['min_source_files']} files, >= {d['min_apps']} apps, "
                                f">= {d['min_distractors']} distractors, >= {d['min_sheet_rows']} rows per sheet"
                                if d else "off")
              + f" | files per persona: {s.get('files_per_persona') or 'as needed'}")
    client = None if s.get("prompts_only") else LLMClient(s["provider"], s["model"], s.get("temperature", 0.7))
    gen = Generator(client, seeds, s, a.work)
    stats = gen.run(int(s["personas"]), int(s["tasks_per_persona"]), start=a.start)
    if s.get("prompts_only"):
        return
    if client is not None:
        stats["llm_calls"] = getattr(client, "calls", 0)
        stats["prompt_chars"] = getattr(client, "chars_in", 0)
    print("\n" + json.dumps(stats, indent=1))


def _material_dirs(s):
    return tuple(str(d / "files") for d in _seed_dirs(s))


def _run_config(work):
    p = Path(work) / "run_config.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def _novelty(s):
    """Per-task novelty check across personas, in creation order (the later persona is the copy)."""
    seed_ids = Seeds(_seed_dirs(s)).identifiers()
    earlier = []

    def check(persona, tasks):
        out = [checks.check_novelty(t, seed_ids, earlier) + checks.check_variety(t, tasks[:i])
               for i, t in enumerate(tasks)]
        earlier.extend((persona["id"], t) for t in tasks)
        return out
    return check


def cmd_check(a):
    s = load_settings(a.config, {})
    s.update({k: v for k, v in _run_config(a.work).items() if v is not None})
    total = bad = 0
    novelty = _novelty(s)
    for persona, tasks, pdir in load_work(a.work, a.language):
        with contextlib.redirect_stdout(io.StringIO()):
            reports, persona_rep = checks.check_persona(
                tasks, _material_dirs(s), s.get("worldbench_dir"), persona, s.get("difficulty"))
        for r, extra in zip(reports, novelty(persona, tasks)):
            r.errors.extend(extra)
        for i, (t, r) in enumerate(zip(tasks, reports), 1):
            total += 1
            bad += not r.ok
            flag = "✅" if r.ok else "❌"
            print(f"{flag} {pdir.parent.name}/{pdir.name} task {i}: {t['task'][:70]}")
            for e in r.errors:
                print(f"     error: {e}")
            if a.verbose:
                for w in r.warnings:
                    print(f"     warning: {w}")
        for w in persona_rep.warnings:
            print(f"   persona: {w}")
    print(f"\n{total - bad}/{total} tasks pass every check")
    return 1 if bad else 0


def cmd_export(a):
    s = load_settings(a.config, {})
    s.update({k: v for k, v in _run_config(a.work).items() if v is not None})
    seed_dirs = _material_dirs(s)
    out, n, counters = Path(a.out), 0, {}
    novelty = _novelty(s)
    for persona, tasks, pdir in load_work(a.work, a.language):
        if not tasks:
            continue
        if not a.skip_check:
            with contextlib.redirect_stdout(io.StringIO()):
                reports, _ = checks.check_persona(tasks, seed_dirs, s.get("worldbench_dir"), persona,
                                                  s.get("difficulty"))
            for r, extra in zip(reports, novelty(persona, tasks)):
                r.errors.extend(extra)
            keep = [t for t, r in zip(tasks, reports) if r.ok]
            if len(keep) < len(tasks):
                print(f"   {pdir.name}: {len(tasks) - len(keep)} task(s) fail the checks, not exported")
            tasks = keep
        if not tasks:
            continue
        lang = persona.get("language") or pdir.parent.name
        counters[lang] = counters.get(lang, 0) + 1
        folder = persona.get("_worldbench", {}).get("persona_folder") or f"Persona_{counters[lang]}"
        export_persona(persona, tasks, out / lang / folder, seed_dirs)
        n += len(tasks)
    print(f"✅ exported {n} tasks to {out} (WorldBench layout)")


def cmd_import(a):
    out = Path(a.out)
    n = 0
    for persona, tasks in import_worldbench(a.data, a.language):
        pdir = out / persona["language"] / persona["id"]
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "persona.json").write_text(json.dumps(persona, indent=1, ensure_ascii=False), encoding="utf-8")
        for i, t in enumerate(tasks, 1):
            (pdir / f"task_{i}.json").write_text(json.dumps(t, indent=1, ensure_ascii=False), encoding="utf-8")
        n += 1
    print(f"✅ imported {n} personas into {out}")


def main():
    ap = argparse.ArgumentParser(description="PersonaWorld engine")
    sub = ap.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate", help="create personas and tasks with an LLM")
    g.add_argument("--config", default=str(ROOT / "config" / "settings.yaml"))
    g.add_argument("--work", default="work")
    g.add_argument("--personas", type=int)
    g.add_argument("--tasks", type=int, help="tasks per persona")
    g.add_argument("--language")
    g.add_argument("--country")
    g.add_argument("--provider")
    g.add_argument("--model")
    g.add_argument("--seeds", nargs="+", help="one or more seed folders")
    g.add_argument("--start", type=int, default=0, help="first persona index (resume)")
    g.add_argument("--max-tokens", type=int, help="max output tokens per LLM call")
    g.add_argument("--no-review", action="store_true", help="skip the LLM review of each task's checker")
    g.add_argument("--difficulty", choices=["hard", "off"], default="hard",
                   help="structural difficulty rules (join, apps, distractors, sheet size)")
    g.add_argument("--distractors", type=int, help="minimum distractors per task")
    g.add_argument("--min-source-files", type=int, help="files the answer must be combined from (join)")
    g.add_argument("--min-apps", type=int, help="minimum apps the agent must use")
    g.add_argument("--files-per-persona", type=int, help="total files in each persona's shared folder")
    g.add_argument("--prompt-prefix", help='text put before every prompt, e.g. "/no_think"')
    g.add_argument("--prompts-only", action="store_true",
                   help="write the persona prompts without calling the LLM")
    g.set_defaults(fn=cmd_generate)

    c = sub.add_parser("check", help="re-run the checks on a work folder")
    c.add_argument("--work", default="work")
    c.add_argument("--config", default=str(ROOT / "config" / "settings.yaml"))
    c.add_argument("--language")
    c.add_argument("-v", "--verbose", action="store_true")
    c.set_defaults(fn=cmd_check)

    e = sub.add_parser("export", help="write the WorldBench folder tree")
    e.add_argument("--work", default="work")
    e.add_argument("--out", default="benchmark")
    e.add_argument("--config", default=str(ROOT / "config" / "settings.yaml"))
    e.add_argument("--language")
    e.add_argument("--skip-check", action="store_true", help="export even tasks that fail the checks")
    e.set_defaults(fn=cmd_export)

    i = sub.add_parser("import-worldbench", help="convert WorldBench data into engine JSON")
    i.add_argument("--data", required=True)
    i.add_argument("--out", required=True)
    i.add_argument("--language", action="append")
    i.set_defaults(fn=cmd_import)

    a = ap.parse_args()
    if getattr(a, "config", None) and not Path(a.config).is_file():
        a.config = None
    sys.exit(a.fn(a) or 0)


if __name__ == "__main__":
    main()
