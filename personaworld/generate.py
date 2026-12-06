"""Creation: persona and task generation with a check-and-repair loop."""

import contextlib
import io
import json
import random
from pathlib import Path

from . import checks
from .builder import collect_files
from .llm import parse_json
from .schema import DISTRACTOR_KINDS, normalise_task, slug, testbed_path

PROMPTS = Path(__file__).parent / "prompts"

LANGUAGE_NAMES = {"EN-UK": "British English", "EN-US": "American English", "EN": "English",
                  "IT": "Italian", "FR": "French", "DE": "German", "ES": "Spanish",
                  "PT": "European Portuguese", "PT-BR": "Brazilian Portuguese",
                  "ZH": "Simplified Chinese", "JA": "Japanese", "NL": "Dutch"}

OPERATIONS = ["lookup_update", "send_email", "compose_document", "join", "schedule",
              "aggregate", "extract", "reconcile"]

FUNCTION_REFERENCE = """\
- evaluate_contain: {"doc_type": "docx|txt|pdf|xlsx|ics", "file": "./data/x", "keywords": ["..."]}  all keywords must appear in the file
- evaluate_not_contain: same args; none of the keywords may appear (usually generated for you from distractors)
- evaluate_excel_cell_value: {"file": "./data/x.xlsx", "matches": [{"row": 3, "col": 2, "value": "Reorder"}]}  exact cell values
- evaluate_file_exist: {"file": "./data/new_file.docx"}  a file the agent must create
- evaluate_calendar_event: {"file": "./data/<name>.ics", "summary_keywords": ["..."], "description_keywords": ["..."], "date": "2026-04-03", "time_start": "09:00", "time_end": "10:00"}  one event with all these properties (give only the properties that matter)
- evaluate_calendar_no_overlap: {"file": "./data/<name>.ics"}  no two events overlap
- evaluate_sent_email: {"recipient": "name@domain", "keywords": ["..."]}  a NEW email sent to that address; keywords are matched in subject or body. Add "subject_keywords" only for text the task quotes as the subject
- evaluate_email: {"file": "./data/x.txt", "doc_type": "txt", "keywords": ["..."], "criteria": "..."}  LLM judge on a written email draft (use sparingly)
- evaluate_note: same as evaluate_email, for a note"""


def _fill(template, **values):
    text = (PROMPTS / template).read_text(encoding="utf-8")
    for k, v in values.items():
        text = text.replace(f"<<{k}>>", str(v))
    return text


def _dump(obj):
    return json.dumps(obj, indent=1, ensure_ascii=False)


def _summary(task):
    files = ", ".join(f"{s.get('filename', s.get('subject', ''))} ({s.get('type')})"
                      for s in task.get("files", []))
    fns = sorted({e["function"] for e in task.get("evaluation", [])})
    return f"- [{task.get('operation', '?')}] {task['task']}\n    files: {files}\n    checks: {fns}"


def difficulty_text(cfg):
    """Difficulty requirements for the task prompt, from the settings."""
    if not cfg:
        return ""
    c = {**checks.DIFFICULTY_DEFAULTS, **cfg}
    return (
        "# Difficulty requirements (checked automatically; tasks that miss them are sent back)\n"
        f"- Join: the answer needs facts from at least {c['min_source_files']} different files "
        "(e.g. find the ID or condition in one file and the value in another). No single file holds all the answers.\n"
        f"- Apps: the agent must use at least {c['min_apps']} apps (e.g. read a spreadsheet and a PDF, then send an email).\n"
        f"- Distractors: at least {c['min_distractors']}, of different kinds"
        + (", and at least one in the same file as the right answer (next row, near-identical ID, older value)" if c["distractor_in_answer_file"] else "")
        + ".\n"
        f"- Spreadsheets: at least {c['min_sheet_rows']} data rows; the rows with the answer below data row {c['answer_row_after']}.\n"
        f"- Checkpoints: at least {c['min_checkpoints']} expected values in the evaluation.\n"
        + ("- Do not write the expected values in the task text: say what to find.\n" if c["answer_not_in_task"] else "")
    )


class Generator:
    def __init__(self, client, seeds, settings, work_dir, log=print):
        self.client, self.seeds, self.s = client, seeds, settings
        self.work = Path(work_dir)
        self.rng = random.Random(settings.get("random_seed", 0))
        self.log = log
        self.used_names = set()
        self.personas_done, self.others = [], []
        self.seed_ids = seeds.identifiers() if hasattr(seeds, "identifiers") else set()
        if self.work.is_dir():
            for p, tasks, _ in load_work(self.work):
                self.personas_done.append(p)
                self.used_names.add(p.get("name"))
                self.others += [(p["id"], t) for t in tasks]


    def _call(self, prompt, save_as):
        save_as.parent.mkdir(parents=True, exist_ok=True)
        save_as.with_suffix(".prompt.txt").write_text(prompt, encoding="utf-8")
        if self.s.get("prompts_only"):
            return None
        prefix = self.s.get("prompt_prefix") or ""
        raw = self.client.generate(f"{prefix}\n{prompt}" if prefix else prompt,
                                   max_tokens=int(self.s.get("max_tokens", 8192)))
        save_as.with_suffix(".response.txt").write_text(raw, encoding="utf-8")
        return raw

    @property
    def language(self):
        return self.s["language"]


    def make_persona(self, index):
        k = self.s.get("seed_personas_per_prompt", 4)
        seeds = self.seeds.sample_personas(k, self.rng)
        prompt = _fill(
            "persona.txt",
            COUNTRY=self.s["country"],
            LANGUAGE_NAME=LANGUAGE_NAMES.get(self.language, self.language),
            AVOID_NAMES=", ".join(sorted(self.used_names)) or "(none)",
            EXISTING_PERSONAS="\n".join(f"- {p['name']}: {p['persona'].split('. ')[0]}." for p in self.personas_done)
            or "(none yet)",
            EXTRA_INSTRUCTIONS=self.s.get("persona_instructions", ""),
            FILE_CONTEXT=self.seeds.file_context(),
            SEED_PERSONAS="\n".join(f"* {p}" for p in seeds) or "(none)",
        )
        prompts = self.work / self.language / "_persona_prompts"
        for attempt in range(self.s.get("max_repairs", 2) + 1):
            raw = self._call(prompt, prompts / f"persona_{index:03d}_{attempt}")
            if raw is None:
                return None
            try:
                p = parse_json(raw)
                if not (isinstance(p, dict) and p.get("name") and p.get("persona")):
                    raise ValueError("missing name/persona")
                break
            except ValueError as e:
                self.log(f"   ⚠️ persona JSON invalid ({e}), retrying")
        else:
            return None
        p["language"], p["country"] = self.language, self.s["country"]
        p.setdefault("username", slug(p["name"]))
        p["id"] = f"{index:03d}_{slug(p['name'])}"
        self.used_names.add(p["name"])
        pdir = self.work / self.language / p["id"]
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "persona.json").write_text(_dump(p), encoding="utf-8")
        return p


    def _task_prompt(self, persona, accepted, i, total, op):
        used = sorted({s.get("filename") for t in accepted for s in t.get("files", []) if s.get("filename")})
        return _fill(
            "task.txt",
            PERSONA_JSON=_dump(persona),
            PREVIOUS_TASKS="\n".join(_summary(t) for t in accepted) or "(none yet)",
            USED_FILENAMES=", ".join(used) or "(none)",
            TASK_INDEX=i, TASK_TOTAL=total,
            LANGUAGE_NAME=LANGUAGE_NAMES.get(self.language, self.language),
            OPERATION_HINT=op,
            DIFFICULTY=self.seeds.difficulty_profile(),
            MATERIAL_FILES=", ".join(self.seeds.material_names()) or "(none)",
            DISTRACTOR_KINDS="\n".join(f"- {k}: {v}" for k, v in DISTRACTOR_KINDS.items()),
            FUNCTION_REFERENCE=FUNCTION_REFERENCE,
            FILE_CONTEXT=self.seeds.file_context(),
            EXAMPLES="\n\n".join(_dump(c) for c in self.seeds.sample_examples(
                self.s.get("examples_per_prompt", 2), self.rng)) or "(none)",
            EXTRA_INSTRUCTIONS=difficulty_text(self.s.get("difficulty")) + "\n" + self.s.get("task_instructions", ""),
            OTHER_SCENARIOS=self._other_scenarios(persona),
        ), used

    def _other_scenarios(self, persona, limit=30):
        lines = [f"- [{pid}] {t['task'][:200]}" for pid, t in self.others if pid != persona.get("id")]
        return "\n".join(lines[-limit:]) or "(none yet)"

    def _novelty(self, card, persona):
        others = [(pid, t) for pid, t in self.others if pid != persona.get("id")]
        return checks.check_novelty(card, self.seed_ids, others)

    def _review(self, card, persona, save_as, report):
        """LLM review of the checker: every expected value must be asked for or decisive."""
        from .seeds import compact_card
        values = checks.describe_expected(card)
        if not values:
            return []
        files = compact_card(card, max_rows=60, max_chars=4000)["files"]
        prompt = _fill("review.txt", PERSONA_TEXT=persona["persona"], TASK_TEXT=card["task"],
                       FILES=_dump(files),
                       VALUES="\n".join(f"{n}. {where}: {v!r}" for n, (where, v) in enumerate(values, 1)))
        raw = self._call(prompt, save_as)
        try:
            verdict = parse_json(raw)
            items = {int(x["n"]): x for x in verdict.get("values", [])}
        except (ValueError, TypeError, KeyError, AttributeError):
            report.warn("checker review returned no valid JSON: not reviewed")
            return []
        report.info["review"] = verdict
        errors = []
        for n, (where, v) in enumerate(values, 1):
            x = items.get(n, {})
            if x.get("verdict") == "not_asked":
                errors.append(f"review: {where} {v!r} is not asked for by the task ({x.get('why', '')}); remove it "
                              "from the evaluation, or ask for it explicitly in the task text")
        if verdict.get("unambiguous") is False:
            errors.append(f"review: the files do not determine a single correct answer ({verdict.get('why', '')})")
        return errors

    def make_task(self, persona, accepted, i, total, try_no=1):
        pdir = self.work / self.language / persona["id"]
        tag = f"{i}" if try_no == 1 else f"{i}_try{try_no}"
        done = [t.get("operation") for t in accepted]
        op = next((o for o in self.s.get("operations", OPERATIONS) if o not in done),
                  self.rng.choice(OPERATIONS))
        prompt, used = self._task_prompt(persona, accepted, i, total, op)
        raw = self._call(prompt, pdir / "prompts" / f"task_{tag}_0")
        if raw is None:
            return None, None
        card, report = None, None
        max_repairs = self.s.get("max_repairs", 2)
        for attempt in range(max_repairs + 1):
            card = None
            try:
                card = normalise_task(parse_json(raw))
                with contextlib.redirect_stdout(io.StringIO()):
                    report = checks.check_task(card, accepted + [card], self.seeds.material_dirs,
                                               self.s.get("worldbench_dir"), persona, self.s.get("difficulty"))
                report.errors.extend(self._novelty(card, persona))
                report.errors.extend(checks.check_variety(card, accepted))
                if not report.errors and self.s.get("review", True) and self.client is not None:
                    report.errors.extend(self._review(card, persona, pdir / "prompts" / f"review_{tag}_{attempt}", report))
                errors = report.errors
            except (ValueError, TypeError, KeyError, AttributeError) as e:
                errors = [f"the response is not a valid task JSON: {type(e).__name__}: {e}"]
                report = None
            if not errors or attempt == max_repairs:
                break
            self.log(f"   🔧 task {i}: {len(errors)} problem(s), repair {attempt + 1}/{max_repairs}")
            fix = _fill("repair.txt", PERSONA_JSON=_dump(persona),
                        TASK_JSON=_dump(card) if card else raw,
                        ERRORS="\n".join(f"- {e}" for e in errors),
                        USED_FILENAMES=", ".join(used) or "(none)",
                        FUNCTION_REFERENCE=FUNCTION_REFERENCE)
            raw = self._call(fix, pdir / "prompts" / f"task_{tag}_{attempt + 1}")
        ok = report is not None and report.ok
        dest = pdir / (f"task_{i}.json" if ok else f"rejected/task_{tag}.json")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if card is not None:
            dest.write_text(_dump(card), encoding="utf-8")
        else:
            dest.with_suffix(".raw.txt").write_text(raw, encoding="utf-8")
        rep = report.as_dict() if report else {"ok": False, "errors": errors, "warnings": []}
        dest.with_suffix(".report.json").write_text(_dump(rep), encoding="utf-8")
        return (card if ok else None), rep


    def make_background(self, persona, accepted):
        """Fill the shared folder up to files_per_persona with files no task needs."""
        target = int(self.s.get("files_per_persona") or 0)
        current = collect_files(accepted)
        n = target - len(current)
        if n <= 0 or not accepted:
            return 0
        pdir = self.work / self.language / persona["id"]
        existing = "\n".join(f"- {p} ({s['type']})" for p, s in current.items())
        tasks = "\n".join(_summary(t) for t in accepted)
        prompt = _fill("background.txt", PERSONA_JSON=_dump(persona), EXISTING_FILES=existing, TASKS=tasks,
                       N_FILES=n, LANGUAGE_NAME=LANGUAGE_NAMES.get(self.language, self.language),
                       USERNAME=persona.get("username", "inbox"))
        raw = self._call(prompt, pdir / "prompts" / "background")
        if raw is None:
            return 0
        try:
            specs = parse_json(raw)
            specs = specs.get("files", []) if isinstance(specs, dict) else specs
        except ValueError:
            self.log("   ⚠️ background files: invalid JSON, skipped")
            return 0
        names = {s.get("filename") for s in current.values()}
        good = []
        for s in specs if isinstance(specs, list) else []:
            if not isinstance(s, dict):
                continue
            if s.get("filename"):
                s["filename"] = Path(str(s["filename"]).replace("\\", "/")).name
            s = normalise_task({"files": [s]})["files"][0]
            s["role"] = "input"
            r = checks.Report()
            checks._check_file_spec(s, r)
            if r.ok and s.get("filename") not in names:
                names.add(s.get("filename"))
                good.append(s)
        while good:
            persona["background_files"] = good
            with contextlib.redirect_stdout(io.StringIO()):
                reports, _ = checks.check_persona(accepted, self.seeds.material_dirs,
                                                  self.s.get("worldbench_dir"), persona, self.s.get("difficulty"))
            if all(r.ok for r in reports):
                break
            bad = next(r for r in reports if not r.ok)
            self.log(f"   ⚠️ background files break a task ({bad.errors[0][:80]}): dropping the last one")
            good = good[:-1]
        persona["background_files"] = good
        (pdir / "persona.json").write_text(_dump(persona), encoding="utf-8")
        return len(good)

    def run(self, n_personas, tasks_per_persona, start=0):
        stats = {"personas": 0, "tasks_ok": 0, "tasks_rejected": 0}
        for idx in range(start, start + n_personas):
            self.log(f"\n👤 Persona {idx + 1}")
            persona = self.make_persona(idx + 1)
            if persona is None:
                if self.s.get("prompts_only"):
                    text = (self.seeds.personas or ["(placeholder persona)"])[0]
                    ph = {"id": f"{idx + 1:03d}_preview", "name": text.split()[0],
                          "persona": text, "username": slug(text.split()[0]), "facts": {}}
                    prompt, _ = self._task_prompt(ph, [], 1, tasks_per_persona, OPERATIONS[0])
                    out = self.work / self.language / "_persona_prompts" / f"task_preview_{idx + 1:03d}.prompt.txt"
                    out.write_text(prompt, encoding="utf-8")
                    self.log(f"   prompts written to {out.parent}")
                    continue
                self.log("   ❌ persona failed")
                continue
            self.log(f"   {persona['name']}: {persona['persona'][:90]}…")
            accepted = []
            for i in range(1, tasks_per_persona + 1):
                for attempt in range(int(self.s.get("max_task_attempts", 2))):
                    if attempt:
                        self.log(f"   🔁 task {i}: rejected, generating a new one")
                    card, rep = self.make_task(persona, accepted, i, tasks_per_persona, attempt + 1)
                    if card is not None:
                        break
                if card is not None:
                    accepted.append(card)
                    self.others.append((persona["id"], card))
                    stats["tasks_ok"] += 1
                    w = len(rep["warnings"])
                    self.log(f"   ✅ task {i} [{card.get('operation')}] {card['task'][:70]}"
                             + (f"  ({w} warning(s))" if w else ""))
                else:
                    stats["tasks_rejected"] += 1
                    self.log(f"   ❌ task {i} rejected: {(rep or {}).get('errors', ['?'])[:2]}")
            self.personas_done.append(persona)
            added = self.make_background(persona, accepted)
            if added:
                total = len(collect_files(accepted + [{"files": persona["background_files"]}]))
                self.log(f"   📁 {added} background file(s) added: {total} files in the shared folder")
            stats["personas"] += 1
        return stats


def load_work(work_dir, language=None):
    """Yield (persona, accepted task cards) from a work folder, in persona order."""
    root = Path(work_dir)
    for lang_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        if language and lang_dir.name != language:
            continue
        for pdir in sorted(p for p in lang_dir.iterdir() if (p / "persona.json").is_file()):
            persona = json.loads((pdir / "persona.json").read_text(encoding="utf-8"))
            cards = [f for f in pdir.glob("task_*.json") if not f.name.endswith(".report.json")]
            tasks = []
            for f in sorted(cards, key=lambda f: int(f.stem.split("_")[1])):
                t = json.loads(f.read_text(encoding="utf-8"))
                t.setdefault("_worldbench", {}).setdefault("subtask_id", str(int(f.stem.split("_")[1]) - 1))
                tasks.append(t)
            yield persona, tasks, pdir


def used_paths(tasks):
    return {testbed_path(s) for t in tasks for s in t.get("files", [])}
