# Seeds

List one or more seed folders in `seeds_dirs` (config/settings.yaml) or pass `--seeds dir1 dir2`.

```
my_seeds/
  seeds.yaml     file roles
  personas/      *.txt ("* " bullets) or *.json (list of strings or {"persona": ...})
  tasks/         *.json task cards (few-shot examples; they set format and difficulty)
  files/         any file: xlsx, csv, docx, pdf, txt, md, eml, ics, json chats
```

```yaml
default_role: inspiration
files:
  fca_update_2026.pdf: {role: material, note: "can be given to the agent"}
  team_chat.json:      {role: inspiration, type: chat}
```

- `inspiration`: profiled into the prompt, never copied: a task reusing its identifiers (codes, email addresses) is rejected.
- `material`: copied unchanged into a testbed via `{"type": "seed", "source": "<name>", "filename": "<name>"}`. It must be readable by a WorldBench app (xlsx, docx, pdf, txt, ics).

Included: `examples_hard/` (task cards that pass every rule; the default few-shot examples), `compliance_audit_uk/` (UK compliance supervision of adviser chats, chatbot transcripts and recorded calls against an internal standard; use it alone), `demo_uk_finance/` (personas, files, a chat), `toy_en/` (five simple annotated cards, used by the tests).
WorldBench persona texts can be added with `worldbench_seeds.personas: true`.
