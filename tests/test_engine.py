"""Tests for the PersonaWorld engine."""

import contextlib
import copy
import io
import json
import os
import shutil
import sys
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from personaworld import checks, wb
from personaworld.export import export_persona
from personaworld.generate import Generator, load_work
from personaworld.llm import LLMClient
from personaworld.schema import normalise_task, to_worldbench
from personaworld.seeds import Seeds

TOY = ROOT / "seeds" / "toy_en"


def toy_cards():
    cards = [json.loads((TOY / "tasks" / f"toy_{i}.json").read_text()) for i in range(1, 6)]
    return [normalise_task(c) for c in cards]


def quiet(fn, *a, **k):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **k)


@pytest.fixture(scope="session")
def ns():
    return wb.load(os.environ.get("WORLDBENCH_DIR"))


def test_toy_tasks_pass_all_checks(ns):
    cards = toy_cards()
    for group in (cards[:3], cards[3:]):
        reports, _ = quiet(checks.check_persona, group)
        for c, r in zip(group, reports):
            assert r.ok, (c["task"], r.errors)


def test_solved_before_agent_is_rejected(ns):
    card = toy_cards()[0]
    tracker = next(s for s in card["files"] if s["filename"] == "stock_tracker.xlsx")
    tracker["rows"][2][1] = "Reorder"
    r = quiet(checks.check_task, card, [card])
    assert any("already passes" in e for e in r.errors)


def test_value_the_agent_cannot_know_is_rejected(ns):
    card = toy_cards()[1]
    card["evaluation"][0]["args"]["keywords"].append("Harrogate Grain Cooperative")
    r = quiet(checks.check_task, card, [card])
    assert any("not derivable" in e for e in r.errors)


def test_distractor_must_be_in_its_file(ns):
    card = toy_cards()[0]
    card["distractors"][0]["value"] = "SKU-9999"
    r = quiet(checks.check_task, card, [card])
    assert any("not actually in" in e for e in r.errors)


def test_filename_collision_between_tasks_is_rejected(ns):
    a, b = toy_cards()[:2]
    clash = copy.deepcopy(next(s for s in a["files"] if s["filename"] == "stock_levels.xlsx"))
    clash["rows"][1][1] = 999
    b["files"].append(clash)
    r = quiet(checks.check_task, b, [a, b])
    assert any("defined differently" in e for e in r.errors)


def test_unknown_function_and_missing_column(ns):
    card = toy_cards()[0]
    card["evaluation"].append({"function": "evaluate_exact_match", "args": {}})
    r = quiet(checks.check_task, card, [card])
    assert any("unknown evaluation function" in e for e in r.errors)
    card = toy_cards()[0]
    card["evaluation"][0]["args"]["matches"][0]["col"] = 5
    r = quiet(checks.check_task, card, [card])
    assert any("no header" in e for e in r.errors)


def test_no_not_contain_is_generated_for_free_text():
    card = toy_cards()[2]
    sub = to_worldbench({"persona": "Ana ..."}, card)
    assert not [e for e in sub["evaluation"] if e["function"] == "evaluate_not_contain"]


def _worldbench_runner(ns):
    sys.path.insert(0, str(ns.root))
    import run_benchmark
    return run_benchmark


def test_export_is_scored_by_worldbench(ns, tmp_path):
    cards = toy_cards()[:3]
    persona = {"persona": json.loads((TOY / "personas" / "toy.json").read_text())[0],
               "language": "EN", "username": "ana"}
    pdir = export_persona(persona, cards, tmp_path / "EN" / "Persona_1")
    rb = _worldbench_runner(ns)
    found = rb.discover_subtasks(str(tmp_path))
    assert len(found) == 3

    initial = pdir / "testbed"

    counter = iter(range(100))

    def run(sub_id, act):
        final = tmp_path / f"final_{sub_id}_{next(counter)}"
        shutil.copytree(initial, final)
        act(final)
        config = json.loads((pdir / "subtasks" / f"{sub_id}.json").read_text())
        passed, _ = quiet(rb.evaluate_task, config, str(final), str(initial))
        pres = rb.compute_preservation(str(initial), str(final), config)
        return passed, pres["preserved"]

    def act0(tb):
        wbk = openpyxl.load_workbook(tb / "data" / "stock_tracker.xlsx")
        wbk.active.cell(row=3, column=2, value="Reorder")
        wbk.save(tb / "data" / "stock_tracker.xlsx")
    assert run("0", act0) == (True, True)

    def act0_wrong(tb):
        act0(tb)
        wbk = openpyxl.load_workbook(tb / "data" / "stock_tracker.xlsx")
        wbk.active.cell(row=5, column=2, value="Reorder")
        wbk.save(tb / "data" / "stock_tracker.xlsx")
    assert run("0", act0_wrong)[0] is False

    def act0_messy(tb):
        act0(tb)
        (tb / "data" / "supplier_list.xlsx").write_bytes(b"overwritten")
    assert run("0", act0_messy) == (True, False)

    sys.path.insert(0, str(ns.root / "apps"))
    from email_app import email_send_email

    def send(tb, extra=""):
        os.environ["TESTBED_ROOT"] = str(tb)
        quiet(email_send_email.send_email, "ana@bakery.example", "orders@northernflour.example",
              "SKU-102 - Order Request",
              "Dear team, please deliver 20 units of SKU-102.\nAction: confirm delivery date.\n"
              "Action: send invoice to accounts.\n" + extra + "Kind regards, Ana")
    assert run("2", send) == (True, True)
    assert run("2", lambda tb: send(tb, "Note: the pastry tray cancellation is a separate matter.\n")) == (True, True)


def test_generation_with_repair(ns, tmp_path):
    persona = {"name": "Ana", "username": "ana",
               "persona": "Ana runs a small independent bakery in Leeds.",
               "facts": {"organisation": "Ana's Bakery"}}
    good = json.loads((TOY / "tasks" / "toy_1.json").read_text())
    broken = copy.deepcopy(good)
    broken["evaluation"][0]["args"]["matches"][0]["value"] = "Out of stock"
    broken["evaluation"][0]["args"]["matches"][0]["col"] = 7
    client = LLMClient("replay", "none")
    client.responses = [json.dumps(persona), "```json\n" + json.dumps(broken) + "\n```",
                        json.dumps(good)]
    settings = {"language": "EN-UK", "country": "United Kingdom", "max_repairs": 2, "review": False}
    gen = Generator(client, Seeds(), settings, tmp_path / "work", log=lambda *_: None)
    stats = quiet(gen.run, 1, 1)
    assert stats == {"personas": 1, "tasks_ok": 1, "tasks_rejected": 0}
    assert client.calls == 3
    loaded = list(load_work(tmp_path / "work"))
    assert len(loaded) == 1 and len(loaded[0][1]) == 1
    repair_prompt = next((tmp_path / "work").rglob("task_1_1.prompt.txt")).read_text()
    assert "no header" in repair_prompt


def test_prompts_are_filled(tmp_path):
    s = {"language": "IT", "country": "Italy", "prompts_only": True}
    gen = Generator(None, Seeds([TOY, ROOT / "seeds" / "demo_uk_finance"]), s, tmp_path, log=lambda *_: None)
    gen.run(1, 1)
    prompt = next(tmp_path.rglob("persona_001_0.prompt.txt")).read_text()
    assert "<<" not in prompt and "Italian" in prompt and "team_chat.json [inspiration]" in prompt
    persona = {"id": "001_x", "name": "X", "persona": "X", "username": "x", "facts": {}}
    task_prompt, _ = gen._task_prompt(persona, [], 1, 3, "lookup_update")
    assert "<<" not in task_prompt and "fca_update_2026.pdf" in task_prompt


def test_non_ascii_email_body_is_readable_by_checks(ns):
    card = toy_cards()[0]
    card["files"].append({"type": "email", "mailbox": "ana", "filename": "m1.eml", "role": "input",
                          "from": "élodie@moulin.example", "to": "ana@bakery.example",
                          "subject": "Commande", "body": "Bonjour, la référence LOT-2140 est épuisée."})
    card["distractors"].append({"kind": "near_id", "file": "m1.eml", "value": "LOT-2140",
                                "why": "x", "forbid_in_output": False})
    r = quiet(checks.check_task, card, [card])
    assert r.ok, r.errors


def test_collision_only_rejects_the_tasks_involved(ns):
    a, b, c = toy_cards()[:3]
    clash_b = {"type": "txt", "filename": "shared.txt", "role": "input", "content": "one"}
    clash_c = {"type": "txt", "filename": "shared.txt", "role": "input", "content": "two"}
    b["files"].append(clash_b)
    c["files"].append(clash_c)
    reports, _ = quiet(checks.check_persona, [a, b, c])
    assert reports[0].ok
    assert any("defined differently" in e for e in reports[2].errors)


def test_text_cell_value_found_nowhere_is_rejected(ns):
    card = toy_cards()[0]
    card["evaluation"][0]["args"]["matches"][0]["value"] = "Shipped"
    r = quiet(checks.check_task, card, [card])
    assert any("not derivable" in e for e in r.errors)


def test_guard_cells_are_not_target_cells():
    sub = to_worldbench({"persona": "Ana"}, toy_cards()[0])
    cells = sub["target_files"][0]["cells"]
    assert cells == [{"sheet": None, "row": 3, "col": 2}]


def test_slug_is_ascii():
    from personaworld.schema import slug
    assert slug("Élodie Brûlé") == "elodie_brule"


def test_unparseable_final_response_is_kept_raw(ns, tmp_path):
    persona = {"name": "Ana", "persona": "Ana runs a bakery in Leeds.", "facts": {}}
    client = LLMClient("replay", "none")
    client.responses = [json.dumps(persona), "not json", "still not json"]
    gen = Generator(client, Seeds(TOY), {"language": "EN-UK", "country": "UK", "max_repairs": 1,
                                         "max_task_attempts": 1, "review": False},
                    tmp_path, log=lambda *_: None)
    stats = quiet(gen.run, 1, 1)
    assert stats["tasks_rejected"] == 1 and client.calls == 3
    rejected = next(tmp_path.rglob("rejected"))
    assert (rejected / "task_1.raw.txt").read_text() == "still not json"
    assert not (rejected / "task_1.json").exists()


def test_thinking_blocks_are_removed():
    from personaworld.llm import parse_json, strip_thinking
    raw = '<think>maybe {"draft": 1}</think>\n```json\n{"task": "x"}\n```'
    assert parse_json(strip_thinking(raw)) == {"task": "x"}
    assert strip_thinking("<think>never closed {") == ""


def test_prompt_prefix_is_sent(tmp_path):
    client = LLMClient("replay", "none")
    seen = []
    client.responses = [lambda p: seen.append(p) or json.dumps(
        {"name": "Ana", "persona": "Ana runs a bakery in Leeds."})]
    gen = Generator(client, Seeds(TOY), {"language": "EN-UK", "country": "UK", "prompt_prefix": "/no_think"},
                    tmp_path, log=lambda *_: None)
    gen.make_persona(1)
    assert seen[0].startswith("/no_think\n")


def _fca_card():
    return normalise_task({
        "task": "Add a note on the FCA Annual Conduct Report deadline and late penalty under Regulatory Deadlines.",
        "operation": "compose_document", "apps": ["word", "pdf"],
        "files": [
            {"type": "txt", "filename": "fca_update.txt", "role": "input",
             "content": "Annual Conduct Report due 30 April 2026.\nLate submission: a penalty of £5,000 applies.\n"
                        "Old guidance said by 30 April 2025."},
            {"type": "docx", "filename": "compliance_notes.docx", "role": "target",
             "headings": ["General Notes", "Regulatory Deadlines"], "content": {"General Notes": "Desk notes."}},
        ],
        "distractors": [{"kind": "superseded", "file": "fca_update.txt", "value": "30 April 2025",
                         "why": "old deadline", "forbid_in_output": True}],
        "evaluation": [{"function": "evaluate_contain", "args": {
            "doc_type": "docx", "file": "./data/compliance_notes.docx",
            "keywords": ["Annual Conduct Report", "30 April 2026", "£5,000"]}}],
    })


def test_well_built_document_task_passes(ns):
    card = _fca_card()
    r = quiet(checks.check_task, card, [card])
    assert r.ok, r.errors


def test_task_without_input_or_distractor_is_rejected(ns):
    card = normalise_task({
        "task": "Update the volume for Trade ID TX-401 in the transaction log to 120.",
        "files": [{"type": "excel", "filename": "transactions_log.xlsx", "role": "target",
                   "rows": [["Trade_ID", "Desk", "Volume"], ["TX-401", "Rates", 100], ["TX-402", "Rates", 120]]}],
        "evaluation": [{"function": "evaluate_excel_cell_value", "args": {
            "file": "./data/transactions_log.xlsx", "matches": [{"row": 2, "col": 3, "value": "120"}]}}],
    })
    r = quiet(checks.check_task, card, [card])
    assert any("no input file" in e for e in r.errors)
    assert any("no distractors" in e for e in r.errors)


def test_not_contain_on_a_file_nobody_writes_is_rejected(ns):
    card = toy_cards()[2]
    card["evaluation"].append({"function": "evaluate_not_contain", "args": {
        "doc_type": "txt", "file": "./data/email_sent.txt", "keywords": ["pastry"]}})
    r = quiet(checks.check_task, card, [card])
    assert any("can never pass" in e for e in r.errors)


def test_phrase_keyword_and_not_contain_on_text_are_rejected(ns):
    card = _fca_card()
    card["evaluation"][0]["args"]["keywords"][2] = "£5,000 penalty"
    r = quiet(checks.check_task, card, [card])
    assert any("atomic keywords" in e for e in r.errors)
    card = _fca_card()
    card["evaluation"].append({"function": "evaluate_not_contain", "args": {
        "doc_type": "docx", "file": "./data/compliance_notes.docx", "keywords": ["30 April 2025"]}})
    r = quiet(checks.check_task, card, [card])
    assert any("free text" in e for e in r.errors)


def test_models_that_reject_max_tokens_get_max_completion_tokens(monkeypatch):
    import httpx
    import openai
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    client = LLMClient("openai", "gpt-6-luna", 0.7)
    calls = []

    class Msg:
        content = "OK"

    class Choice:
        message, finish_reason = Msg(), "stop"

    class Resp:
        choices = [Choice()]

    def create(**kw):
        calls.append(kw)
        if "max_tokens" in kw:
            req = httpx.Request("POST", "https://example/v1/chat/completions")
            raise openai.BadRequestError(
                "Unsupported parameter: 'max_tokens' is not supported with this model. "
                "Use 'max_completion_tokens' instead.",
                response=httpx.Response(400, request=req), body=None)
        return Resp()

    monkeypatch.setattr(client.client.chat.completions, "create", create)
    assert client.generate("hi", max_tokens=500) == "OK"
    assert "max_tokens" in calls[0] and calls[1]["max_completion_tokens"] == 500
    assert "temperature" not in calls[1]
    assert client.generate("again", max_tokens=500) == "OK" and len(calls) == 3


HARD = {"min_source_files": 2, "min_apps": 2, "min_distractors": 3, "distractor_in_answer_file": True,
        "min_checkpoints": 2, "min_sheet_rows": 12, "answer_row_after": 3, "answer_not_in_task": True}


def _hard_card():
    trades = [["Trade_ID", "Instrument", "Volume_GBPm", "Desk"]]
    filler = [("TX-395", "UK_Gilt_5Y", 40), ("TX-396", "EUR_Bund_10Y", 85), ("TX-397", "UK_Gilt_2Y", 60),
              ("TX-398", "USD_TBill_3M", 95), ("TX-399", "EUR_Bund_5Y", 70), ("TX-400", "UK_Gilt_10Y", 55)]
    trades += [[t, i, v, "Rates"] for t, i, v in filler]
    trades += [["TX-404", "GBP_Bond_10Y", 105, "Rates"], ["TX-409", "GBP_Bond_10Y", 130, "Rates"],
               ["TX-4090", "GBP_Bond_2Y", 90, "Credit"], ["TX-410", "UK_Gilt_30Y", 75, "Rates"],
               ["TX-411", "EUR_Bund_2Y", 65, "Rates"], ["TX-412", "UK_Gilt_5Y", 45, "Rates"],
               ["TX-413", "USD_TBill_6M", 35, "Rates"]]
    contacts = [["Name", "Role", "Email"]] + [[f"Staff {i}", "Analyst", f"staff{i}@wdinvest.co.uk"] for i in range(1, 9)]
    contacts += [["Lily Grant", "Compliance Officer", "lily.grant@wdinvest.co.uk"],
                 ["Tom Hale", "Surveillance Officer", "tom.hale@wdinvest.co.uk"],
                 ["Ana Ruiz", "Desk Head", "ana.ruiz@wdinvest.co.uk"], ["Ben Ode", "Ops", "ben.ode@wdinvest.co.uk"]]
    return normalise_task({
        "task": "Find the GBP bond trade that breaches the current volume threshold and email the compliance "
                "officer its trade ID and volume.",
        "operation": "join", "apps": ["excel", "shell", "email"],
        "files": [
            {"type": "excel", "filename": "trades_march.xlsx", "role": "input", "rows": trades},
            {"type": "txt", "filename": "threshold_rule.txt", "role": "input",
             "content": "GBP bond volume threshold: 110 (GBPm) from 1 March 2026.\nThe old limit of 100 is superseded."},
            {"type": "excel", "filename": "contacts.xlsx", "role": "input", "rows": contacts},
        ],
        "distractors": [
            {"kind": "near_id", "file": "trades_march.xlsx", "value": "TX-4090", "why": "2Y bond, below limit"},
            {"kind": "superseded", "file": "threshold_rule.txt", "value": "old limit of 100", "why": "superseded"},
            {"kind": "decoy_contact", "file": "contacts.xlsx", "value": "tom.hale@wdinvest.co.uk", "why": "not compliance"},
        ],
        "evaluation": [{"function": "evaluate_sent_email", "args": {
            "recipient": "lily.grant@wdinvest.co.uk", "keywords": ["TX-409", "130"]}}],
    })


def test_hard_task_passes_difficulty_rules(ns):
    card = _hard_card()
    r = quiet(checks.check_task, card, [card], difficulty=HARD)
    assert r.ok, r.errors


def test_easy_task_fails_difficulty_rules(ns):
    card = toy_cards()[0]
    r = quiet(checks.check_task, card, [card], difficulty=HARD)
    msgs = " | ".join(r.errors)
    for part in ("at least 2 apps", "distractor(s)", "data row 2", "already states"):
        assert part in msgs, (part, r.errors)


def test_single_file_answer_is_not_a_join(ns):
    card = _hard_card()
    card["files"][0]["rows"][9].append("lily.grant@wdinvest.co.uk")
    card["files"][0]["rows"][0].append("Escalate_to")
    for row in card["files"][0]["rows"][1:]:
        if len(row) < 5:
            row.append("")
    r = quiet(checks.check_task, card, [card], difficulty=HARD)
    assert any("combine facts" in e for e in r.errors)


def test_background_files_fill_the_folder_and_never_break_a_task(ns, tmp_path):
    card = _hard_card()
    persona = {"id": "001_imogen", "name": "Imogen", "username": "imogen", "persona": "Imogen is a compliance analyst."}
    (tmp_path / "EN-UK" / "001_imogen").mkdir(parents=True)
    good = {"type": "txt", "filename": "team_rota_2025.txt", "content": "Rota archive 2025: desk cover schedule."}
    leak = {"type": "txt", "filename": "breach_summary.txt",
            "content": "TX-409 volume 130 escalated to lily.grant@wdinvest.co.uk"}
    client = LLMClient("replay", "none")
    client.responses = [json.dumps([good, leak])]
    gen = Generator(client, Seeds(TOY), {"language": "EN-UK", "country": "UK", "files_per_persona": 5,
                                         "difficulty": HARD}, tmp_path, log=lambda *_: None)
    added = quiet(gen.make_background, persona, [card])
    assert added == 1 and persona["background_files"][0]["filename"] == "team_rota_2025.txt"
    sub = tmp_path / "out"
    export_persona(persona, [card], sub)
    assert (sub / "testbed" / "data" / "team_rota_2025.txt").is_file()
    assert len(list((sub / "subtasks").glob("*.json"))) == 1



def test_exact_values_must_be_copyable(ns):
    card = _hard_card()
    card["evaluation"][0]["args"]["subject_keywords"] = ["Overnight"]
    r = quiet(checks.check_task, card, [card], difficulty=HARD)
    assert any("subject keyword 'Overnight'" in e for e in r.errors)
    card["task"] += " Use the subject 'Overnight breach'."
    r = quiet(checks.check_task, card, [card], difficulty=HARD)
    assert r.ok, r.errors
    card = toy_cards()[0]
    card["evaluation"][0]["args"]["matches"][0]["value"] = "Reordered"
    card["task"] = card["task"].replace("'Reorder'", "the reorder status")
    r = quiet(checks.check_task, card, [card])
    assert any("no cell or quoted text has that label" in e for e in r.errors)


def test_filenames_must_not_be_paths(ns):
    card = _hard_card()
    card["files"][1]["filename"] = "rules/threshold_rule.txt"
    r = quiet(checks.check_task, card, [card])
    assert any("not a path" in e for e in r.errors)


def test_copying_seed_or_other_persona_identifiers_is_rejected():
    seeds = Seeds([TOY, ROOT / "seeds" / "demo_uk_finance"])
    ids = seeds.identifiers()
    assert "TX-401" in ids and "SKU-102" in ids
    card = _hard_card()
    errs = checks.check_novelty(card, ids, [])
    assert any("inspiration seeds" in e for e in errs)
    fresh = json.loads(json.dumps(card).replace("TX-", "QX-"))
    assert checks.check_novelty(fresh, ids, []) == []
    errs = checks.check_novelty(fresh, ids, [("001_other", fresh)])
    assert any("persona 001_other" in e for e in errs)


def test_material_seed_identifiers_are_allowed(tmp_path):
    d = tmp_path / "s"
    (d / "files").mkdir(parents=True)
    (d / "files" / "rule.txt").write_text("Rule RG-2201 applies to lot LT-5501.")
    (d / "files" / "chat.txt").write_text("Order OR-1001 shipped to buyer@shop.example.")
    (d / "seeds.yaml").write_text("files:\n  rule.txt: {role: material}\n")
    ids = Seeds(d).identifiers()
    assert "OR-1001" in ids and "buyer@shop.example" in ids and "RG-2201" not in ids


def test_prompts_carry_other_personas_and_scenarios(tmp_path):
    client = LLMClient("replay", "none")
    gen = Generator(client, Seeds(TOY), {"language": "EN-UK", "country": "UK"}, tmp_path, log=lambda *_: None)
    gen.personas_done = [{"name": "Nadia", "persona": "Nadia is a compliance analyst in Canary Wharf. She checks trades."}]
    gen.others = [("001_nadia", _hard_card())]
    seen = []
    client.responses = [lambda p: seen.append(p) or json.dumps({"name": "Omar", "persona": "Omar runs a dairy."})]
    gen.make_persona(2)
    assert "Nadia is a compliance analyst in Canary Wharf." in seen[0]
    prompt, _ = gen._task_prompt({"id": "002_omar", "name": "Omar", "persona": "Omar", "facts": {}}, [], 1, 3, "join")
    assert "[001_nadia] Find the GBP bond trade" in prompt



def test_tasks_of_a_persona_must_differ():
    a = _hard_card()
    b = copy.deepcopy(a)
    errs = checks.check_variety(b, [a])
    assert any("same operation" in e for e in errs)
    assert any("same checks" in e for e in errs)
    assert any("same answer" in e for e in errs)
    c = toy_cards()[0]
    assert checks.check_variety(c, [a]) == []


def test_review_sends_unasked_values_back_to_repair(ns, tmp_path):
    persona = {"name": "Imogen", "username": "imogen", "persona": "Imogen is a compliance analyst."}
    card = _hard_card()
    unfair = copy.deepcopy(card)
    unfair["evaluation"][0]["args"]["keywords"].append("24 hours")
    unfair["files"][1]["content"] += "\nBreaches must be escalated within 24 hours."
    card["files"][1]["content"] = unfair["files"][1]["content"]
    seen = []
    client = LLMClient("replay", "none")
    client.responses = [
        json.dumps(persona),
        json.dumps(unfair),
        json.dumps({"values": [{"n": 4, "verdict": "not_asked", "why": "deadline for sending, not content"}],
                    "unambiguous": True}),
        lambda p: seen.append(p) or json.dumps(card),
        json.dumps({"values": [{"n": n, "verdict": "decisive"} for n in (1, 2, 3)], "unambiguous": True}),
    ]
    gen = Generator(client, Seeds(), {"language": "EN-UK", "country": "UK", "max_repairs": 2,
                                      "difficulty": HARD}, tmp_path, log=lambda *_: None)
    stats = quiet(gen.run, 1, 1)
    assert stats["tasks_ok"] == 1 and client.calls == 5
    assert "'24 hours' is not asked for by the task" in seen[0]
    report = json.loads(next(tmp_path.rglob("task_1.report.json")).read_text())
    assert report["review"]["unambiguous"] is True


def test_answer_row_is_the_row_with_the_answer_not_a_repeated_value(ns):
    card = _hard_card()
    rows = card["files"][0]["rows"]
    for row in rows[1:]:
        row[3] = "Rates"
    r = quiet(checks.check_task, card, [card], difficulty=HARD)
    assert not any("holds the answer is data row" in e for e in r.errors), r.errors
    card["files"][0]["rows"] = [rows[0], rows[8]] + rows[1:8] + rows[9:]
    r = quiet(checks.check_task, card, [card], difficulty=HARD)
    assert any("holds the answer is data row 1" in e for e in r.errors)


def test_distractor_sentence_wrapped_in_a_pdf_is_found(ns):
    card = _hard_card()
    long = ("Note for the desk: the previous limit of 100 GBPm, which applied to all GBP bond trades until the end "
            "of February 2026, is superseded and must not be used for March reviews.")
    card["files"].append({"type": "pdf", "filename": "limits_memo.pdf", "role": "input",
                          "headings": ["Limits"], "content": {"Limits": long}})
    card["distractors"].append({"kind": "superseded", "file": "limits_memo.pdf", "value": long})
    r = quiet(checks.check_task, card, [card], difficulty=HARD)
    assert r.ok, r.errors


def test_app_names_are_normalised():
    card = normalise_task({"task": "x", "apps": ["txt", "xlsx", "Email"], "files": [], "evaluation": []})
    assert card["apps"] == ["shell", "excel", "email"]


def test_ids_belong_in_keywords_not_subject(ns):
    card = _hard_card()
    card["evaluation"][0]["args"]["subject_keywords"] = ["TX-409"]
    r = quiet(checks.check_task, card, [card], difficulty=HARD)
    assert any("subject keyword 'TX-409'" in e for e in r.errors)


def test_regenerated_task_keeps_the_first_attempt_logs(ns, tmp_path):
    persona = {"name": "Imogen", "username": "imogen", "persona": "Imogen is a compliance analyst."}
    bad = _hard_card()
    bad["evaluation"][0]["args"]["matches"] = [{"row": 2, "col": 9, "value": "x"}]
    bad["evaluation"][0]["function"] = "evaluate_excel_cell_value"
    bad["evaluation"][0]["args"] = {"file": "./data/trades_march.xlsx", "matches": [{"row": 2, "col": 9, "value": "x"}]}
    client = LLMClient("replay", "none")
    client.responses = [json.dumps(persona), json.dumps(bad), json.dumps(_hard_card())]
    gen = Generator(client, Seeds(), {"language": "EN-UK", "country": "UK", "max_repairs": 0,
                                      "max_task_attempts": 2, "review": False}, tmp_path, log=lambda *_: None)
    stats = quiet(gen.run, 1, 1)
    assert stats["tasks_ok"] == 1
    pdir = next(tmp_path.rglob("persona.json")).parent
    assert (pdir / "rejected" / "task_1.json").is_file() and (pdir / "task_1.json").is_file()
    assert (pdir / "prompts" / "task_1_0.prompt.txt").is_file()
    assert (pdir / "prompts" / "task_1_try2_0.prompt.txt").is_file()


def test_long_keywords_in_free_text_are_rejected(ns):
    card = _hard_card()
    card["evaluation"][0]["args"]["keywords"].append("GBP bond volume threshold from 1 March 2026")
    r = quiet(checks.check_task, card, [card])
    assert any("has 8 words" in e for e in r.errors)
    card = _hard_card()
    card["evaluation"][0]["args"]["keywords"] = ["TX-409", "130", "No access - second attempt", "07 April 2026 16:20"]
    r = quiet(checks.check_task, card, [card])
    assert not any("words:" in e for e in r.errors), r.errors


def test_file_to_create_must_be_named_in_the_task(ns):
    card = _fca_card()
    card["files"] = [card["files"][0]]
    card["evaluation"][0]["args"]["file"] = "./data/deadline_note.docx"
    card["task"] = "Write a short note on the FCA Annual Conduct Report deadline and late penalty."
    r = quiet(checks.check_task, card, [card])
    assert any("does not give that file name" in e for e in r.errors)
    card["task"] += " Save it as deadline_note.docx."
    r = quiet(checks.check_task, card, [card])
    assert not any("does not give that file name" in e for e in r.errors), r.errors
