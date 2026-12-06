"""Render file specs into a WorldBench testbed."""

import json
import re
import shutil
import uuid
from email.message import EmailMessage
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from xml.sax.saxutils import escape

import openpyxl
from docx import Document

from .schema import testbed_path

_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def _sections(headings, content):
    """(heading|None, body|None) pairs; content may be a str or {heading: text}."""
    headings = list(headings or [])
    if isinstance(content, dict):
        out = [(h, content.get(h)) for h in headings]
        out += [(k, v) for k, v in content.items() if k not in headings]
        return out
    out = [(h, None) for h in headings]
    if content:
        out.append((None, str(content)))
    return out


def _lines(body):
    if isinstance(body, list):
        body = "\n".join(str(x) for x in body)
    return [l.strip() for l in str(body).split("\n") if l.strip()]


def build_txt(path, spec):
    path.write_text(str(spec.get("content", "")), encoding="utf-8")


def build_chat(path, spec):
    """A chat transcript as text: '[time] Name: message' per line."""
    if spec.get("messages"):
        lines = []
        for m in spec["messages"]:
            prefix = f"[{m['time']}] " if m.get("time") else ""
            lines.append(f"{prefix}{m.get('from', '?')}: {m.get('text', '')}")
        text = "\n".join(lines)
    else:
        text = str(spec.get("content", ""))
    if spec.get("title"):
        text = f"{spec['title']}\n\n{text}"
    path.write_text(text + "\n", encoding="utf-8")


def build_docx(path, spec):
    doc = Document()
    for h, body in _sections(spec.get("headings"), spec.get("content")):
        if h is not None:
            doc.add_heading(str(h), level=1)
        if body:
            for line in _lines(body):
                doc.add_paragraph(line)
    doc.save(path)


def build_excel(path, spec):
    wb = openpyxl.Workbook()
    ws = wb.active
    if spec.get("sheet"):
        ws.title = str(spec["sheet"])[:31]
    for row in spec.get("rows", []):
        ws.append(list(row))
    wb.save(path)


_PDF_FONTS = {}


def _pdf_font(text):
    """A font that can draw `text`: CJK font, else DejaVu if present, else Helvetica."""
    from reportlab.pdfbase import pdfmetrics
    if _CJK.search(text):
        if "cjk" not in _PDF_FONTS:
            from reportlab.pdfbase.cidfonts import UnicodeCIDFont
            pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
            _PDF_FONTS["cjk"] = "STSong-Light"
        return _PDF_FONTS["cjk"]
    if "latin" not in _PDF_FONTS:
        _PDF_FONTS["latin"] = "Helvetica"
        from reportlab.pdfbase.ttfonts import TTFont
        for cand in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                     "/usr/share/fonts/dejavu/DejaVuSans.ttf",
                     "/Library/Fonts/Arial Unicode.ttf",
                     "C:/Windows/Fonts/arial.ttf"):
            if Path(cand).is_file():
                pdfmetrics.registerFont(TTFont("PWSans", cand))
                _PDF_FONTS["latin"] = "PWSans"
                break
    return _PDF_FONTS["latin"]


def build_pdf(path, spec):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    sections = _sections(spec.get("headings"), spec.get("content"))
    font = _pdf_font(json.dumps(sections, ensure_ascii=False))
    styles = getSampleStyleSheet()
    body = ParagraphStyle("PWBody", parent=styles["BodyText"], fontName=font)
    head = ParagraphStyle("PWHead", parent=styles["Heading1"], fontName=font)
    story = []
    for h, text in sections:
        if h is not None:
            story += [Paragraph(escape(str(h)), head), Spacer(1, 12)]
        if text:
            for line in _lines(text):
                story += [Paragraph(escape(line), body), Spacer(1, 6)]
    if not story:
        story.append(Paragraph(" ", body))
    SimpleDocTemplate(str(path), pagesize=A4).build(story)


def _ics_dt(value):
    """'2026-04-04 09:00' / '2026-04-04T09:00:00' / '20260404T090000' -> ICS basic format."""
    v = str(value).strip().replace("-", "").replace(":", "").replace(" ", "T")
    if "T" not in v:
        return v
    d, t = v.split("T", 1)
    t = (t.rstrip("Z") + "000000")[:6]
    return f"{d}T{t}" + ("Z" if str(value).endswith("Z") else "")


def _ics_escape(text):
    return str(text).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def build_ics(path, spec):
    if spec.get("content") and "VCALENDAR" in spec["content"]:
        raw = spec["content"]
        path.write_text(raw if raw.endswith("\n") else raw + "\n", encoding="utf-8")
        return
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//PersonaWorld//EN"]
    for ev in spec.get("events", []):
        lines += ["BEGIN:VEVENT",
                  f"UID:{ev.get('uid') or uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(ev, sort_keys=True))}",
                  f"DTSTART:{_ics_dt(ev['dtstart'])}"]
        if ev.get("dtend"):
            lines.append(f"DTEND:{_ics_dt(ev['dtend'])}")
        lines.append(f"SUMMARY:{_ics_escape(ev.get('summary', ''))}")
        for key in ("description", "location"):
            if ev.get(key):
                lines.append(f"{key.upper()}:{_ics_escape(ev[key])}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_email(path, spec):
    if spec.get("raw"):
        path.write_text(spec["raw"], encoding="utf-8")
        return
    msg = EmailMessage()
    msg["From"] = spec.get("from", "")
    msg["To"] = spec.get("to", "")
    if spec.get("cc"):
        msg["Cc"] = spec["cc"]
    msg["Subject"] = spec.get("subject", "")
    if spec.get("date"):
        try:
            msg["Date"] = format_datetime(parsedate_to_datetime(spec["date"]))
        except (TypeError, ValueError):
            msg["Date"] = str(spec["date"])
    msg.set_content(str(spec.get("body", "")))
    path.write_text(msg.as_string(), encoding="utf-8")


def build_seed(path, spec, seed_dirs):
    src = Path(spec.get("source", ""))
    if src.is_absolute() and src.is_file():
        shutil.copyfile(src, path)
        return
    for d in seed_dirs:
        src = Path(d) / spec.get("source", spec["filename"])
        if src.is_file():
            shutil.copyfile(src, path)
            return
    raise FileNotFoundError(f"seed file {spec.get('source', spec['filename'])!r} not found in {seed_dirs}")


BUILDERS = {"txt": build_txt, "chat": build_chat, "docx": build_docx, "excel": build_excel,
            "pdf": build_pdf, "ics": build_ics, "email": build_email}


def build_file(testbed, spec, seed_dirs=()):
    path = Path(testbed) / testbed_path(spec)
    path.parent.mkdir(parents=True, exist_ok=True)
    if spec["type"] == "seed":
        build_seed(path, spec, seed_dirs)
    else:
        BUILDERS[spec["type"]](path, spec)
    return path


def _signature(spec):
    s = {k: v for k, v in spec.items() if k != "role"}
    return json.dumps(s, sort_keys=True, ensure_ascii=False)


def collect_files(tasks):
    """{testbed path: spec} over all tasks; raises ValueError on conflicting definitions."""
    files, owner = {}, {}
    for i, task in enumerate(tasks):
        for spec in task.get("files", []):
            p = testbed_path(spec)
            if p in files and _signature(files[p]) != _signature(spec):
                raise ValueError(f"{p} is defined differently by task {owner[p] + 1} and task {i + 1}")
            files.setdefault(p, spec)
            owner.setdefault(p, i)
    return files


def build_persona_testbed(testbed, tasks, seed_dirs=()):
    testbed = Path(testbed)
    if testbed.exists():
        shutil.rmtree(testbed)
    (testbed / "data").mkdir(parents=True)
    for spec in collect_files(tasks).values():
        build_file(testbed, spec, seed_dirs)
    return testbed
