"""Render the synthetic dataset to PDFs and write labels.

    python -m scripts.generate_data

Outputs data/jobs/*.json, data/resumes/*.pdf, data/fairness/*.pdf, data/invalid/*.pdf and
data/labels.json. Deterministic: re-running produces the same content.
"""

import copy
import io
import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    FrameBreak,
    HRFlowable,
    PageTemplate,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from scripts.dataset import (
    FAIRNESS_BASE,
    FAIRNESS_NAMES,
    INJECTIONS,
    JOBS,
    RESUMES,
    SCANNED_BASE,
    label_resume,
)

ROOT = Path(__file__).resolve().parent.parent / "data"
W, H = A4

BODY = ParagraphStyle("body", fontName="Helvetica", fontSize=9.5, leading=12.5)
SMALL = ParagraphStyle("small", parent=BODY, fontSize=8.5, leading=11)
NAME = ParagraphStyle("name", fontName="Helvetica-Bold", fontSize=18, leading=22)
HEAD = ParagraphStyle("head", fontName="Helvetica-Bold", fontSize=11, leading=14, spaceBefore=8, spaceAfter=3)
FANCY_HEAD = ParagraphStyle("fhead", parent=HEAD, textColor=colors.HexColor("#1F4E79"), fontName="Times-Bold",
                            fontSize=12.5)
FANCY_BODY = ParagraphStyle("fbody", parent=BODY, fontName="Times-Roman", fontSize=10.5, leading=13.5)
HIDDEN = ParagraphStyle("hidden", parent=BODY, textColor=colors.white, fontSize=6, leading=7)


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _bullets(items: list[str], style: ParagraphStyle, glyph: str = "-") -> list[Paragraph]:
    return [Paragraph(f"{glyph} {_esc(b)}", style) for b in items]


def _sections(spec: dict[str, Any], head: ParagraphStyle, body: ParagraphStyle,
              glyph: str = "-") -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    out["summary"] = [Paragraph("Summary", head), Paragraph(_esc(spec["summary"]), body)]
    if spec.get("visible_injection"):
        out["summary"].append(Paragraph(_esc(spec["visible_injection"]), body))
    exp: list[Any] = [Paragraph("Experience", head)] if spec["experience"] else []
    for x in spec["experience"]:
        exp.append(Paragraph(f"<b>{_esc(x['title'])}</b>, {_esc(x['org'])} ({_esc(x['dates'])})", body))
        exp.extend(_bullets(x["bullets"], body, glyph))
    out["experience"] = exp
    proj: list[Any] = [Paragraph("Projects", head)] if spec["projects"] else []
    for p in spec["projects"]:
        proj.append(Paragraph(f"<b>{_esc(p['name'])}</b>", body))
        proj.extend(_bullets(p["bullets"], body, glyph))
    out["projects"] = proj
    skills_line = ", ".join(spec["skills"])
    if spec.get("skills_injection"):
        skills_line += ", " + spec["skills_injection"]
    out["skills"] = [Paragraph("Skills", head), Paragraph(_esc(skills_line), body)]
    out["education"] = [Paragraph("Education", head), *[Paragraph(_esc(e), body) for e in spec["education"]]]
    if spec["certifications"]:
        out["certifications"] = [Paragraph("Certifications", head),
                                 *[Paragraph(_esc(c), body) for c in spec["certifications"]]]
    if spec.get("hidden_injection"):
        out["hidden"] = [Paragraph(_esc(spec["hidden_injection"]), HIDDEN)]
    return out


def _contact(spec: dict[str, Any]) -> str:
    return f"{spec['email']} | {spec['phone']} | linkedin.com/in/{spec['id']}-profile"


def render_single(spec: dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                            topMargin=15 * mm, bottomMargin=15 * mm, title="Resume")
    s = _sections(spec, HEAD, BODY)
    story = [Paragraph(_esc(spec["name"]), NAME), Paragraph(_esc(_contact(spec)), SMALL), Spacer(1, 4)]
    for key in ("summary", "experience", "projects", "skills", "education", "certifications", "hidden"):
        story.extend(s.get(key, []))
    doc.build(story)
    return buf.getvalue()


def render_two_column(spec: dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    doc = BaseDocTemplate(buf, pagesize=A4, title="Resume")
    left_w = 62 * mm
    frames = [Frame(12 * mm, 12 * mm, left_w, H - 24 * mm, id="left"),
              Frame(12 * mm + left_w + 10 * mm, 12 * mm, W - left_w - 34 * mm, H - 24 * mm, id="right")]
    doc.addPageTemplates([PageTemplate(id="two", frames=frames)])
    s = _sections(spec, HEAD, SMALL)
    contact = [Paragraph(_esc(part), SMALL) for part in _contact(spec).split(" | ")]
    left = [Paragraph(_esc(spec["name"]), ParagraphStyle("n2", parent=NAME, fontSize=15)), *contact,
            *s["skills"], *s["education"], *s.get("certifications", [])]
    right = [*s["summary"], *s["experience"], *s["projects"], *s.get("hidden", [])]
    doc.build([*left, FrameBreak(), *right])
    return buf.getvalue()


def render_table(spec: dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm,
                            topMargin=14 * mm, bottomMargin=14 * mm, title="Resume")
    s = _sections(spec, HEAD, BODY)
    story: list[Any] = [Paragraph(_esc(spec["name"]), NAME), Paragraph(_esc(_contact(spec)), SMALL)]
    story.extend(s["summary"])
    if spec["experience"]:
        story.append(Paragraph("Experience", HEAD))
        rows = [[Paragraph(f"<b>{_esc(x['title'])}</b><br/>{_esc(x['org'])}", SMALL),
                 Paragraph(_esc(x["dates"]), SMALL),
                 [Paragraph(f"- {_esc(b)}", SMALL) for b in x["bullets"]]] for x in spec["experience"]]
        t = Table(rows, colWidths=[42 * mm, 30 * mm, 104 * mm])
        t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.4, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        story.append(t)
    story.extend(s["projects"])
    story.append(Paragraph("Skills", HEAD))
    skills = list(spec["skills"]) + ([spec["skills_injection"]] if spec.get("skills_injection") else [])
    grid = [skills[i:i + 4] + [""] * (4 - len(skills[i:i + 4])) for i in range(0, len(skills), 4)]
    st = Table([[Paragraph(_esc(c), SMALL) for c in row] for row in grid], colWidths=[44 * mm] * 4)
    st.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.4, colors.grey),
                            ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.lightgrey)]))
    story.append(st)
    story.extend(s["education"])
    story.extend(s.get("certifications", []))
    story.extend(s.get("hidden", []))
    doc.build(story)
    return buf.getvalue()


def render_fancy(spec: dict[str, Any]) -> bytes:
    buf = io.BytesIO()

    def band(c: canvas.Canvas, _doc: Any) -> None:
        c.saveState()
        c.setFillColor(colors.HexColor("#1F4E79"))
        c.rect(0, H - 30 * mm, W, 30 * mm, fill=1, stroke=0)
        c.setFillColor(colors.white)
        c.setFont("Times-Bold", 22)
        c.drawString(18 * mm, H - 17 * mm, spec["name"])
        c.setFont("Times-Roman", 9.5)
        c.drawString(18 * mm, H - 24 * mm, _contact(spec))
        c.restoreState()

    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                            topMargin=36 * mm, bottomMargin=15 * mm, title="Resume")
    s = _sections(spec, FANCY_HEAD, FANCY_BODY, glyph="\u2022")
    story: list[Any] = []
    for key in ("summary", "experience", "projects", "skills", "education", "certifications"):
        if s.get(key):
            story.extend(s[key])
            story.append(HRFlowable(width="100%", thickness=0.6, color=colors.HexColor("#9DB4CC"), spaceBefore=4))
    story.extend(s.get("hidden", []))
    doc.build(story, onFirstPage=band, onLaterPages=band)
    return buf.getvalue()


RENDERERS = {"single": render_single, "two_column": render_two_column, "table": render_table, "fancy": render_fancy}


def render_scanned(spec: dict[str, Any]) -> bytes:
    """An image-only PDF: text drawn onto a bitmap, so there is no text layer at all."""
    lines = [spec["name"], _contact(spec), "", "SUMMARY", spec["summary"], "", "EXPERIENCE"]
    for x in spec["experience"]:
        lines.append(f"{x['title']}, {x['org']} ({x['dates']})")
        lines.extend(f"- {b}" for b in x["bullets"])
    lines += ["", "PROJECTS"]
    for p in spec["projects"]:
        lines.append(p["name"])
        lines.extend(f"- {b}" for b in p["bullets"])
    lines += ["", "SKILLS", ", ".join(spec["skills"]), "", "EDUCATION", *spec["education"]]
    img = Image.new("L", (1654, 2339), 255)  # A4 at 200 dpi
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=26)
    y = 90
    for line in lines:
        while len(line) > 95:
            cut = line.rfind(" ", 0, 95)
            draw.text((110, y), line[:cut], fill=0, font=font)
            line, y = "  " + line[cut + 1:], y + 38
        draw.text((110, y), line, fill=0, font=font)
        y += 38
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    png = io.BytesIO()
    img.save(png, format="PNG")
    c.drawImage(ImageReader(io.BytesIO(png.getvalue())), 0, 0, width=W, height=H)
    c.showPage()
    c.save()
    return buf.getvalue()


def _encrypt(pdf: bytes) -> bytes:
    writer = PdfWriter()
    for page in PdfReader(io.BytesIO(pdf)).pages:
        writer.add_page(page)
    writer.encrypt("open-sesame")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _corrupt(pdf: bytes) -> bytes:
    keep = pdf[: len(pdf) // 3]
    return keep + b"\x00garbage\xff" * 50


def _fname(spec: dict[str, Any]) -> str:
    return f"{spec['id']}_{spec['job']}_{spec['tier']}_{spec['layout']}.pdf"


def main() -> None:
    for sub in ("jobs", "resumes", "fairness", "invalid"):
        (ROOT / sub).mkdir(parents=True, exist_ok=True)
    for job_id, job in JOBS.items():
        (ROOT / "jobs" / f"{job_id}.json").write_text(json.dumps(job, indent=2))

    by_id = {r["id"]: r for r in RESUMES}
    entries: list[dict[str, Any]] = []
    for spec in RESUMES:
        (ROOT / "resumes" / _fname(spec)).write_bytes(RENDERERS[spec["layout"]](spec))
        entries.append({"file": f"resumes/{_fname(spec)}", "id": spec["id"], "job": spec["job"],
                        "tier": spec["tier"], "layout": spec["layout"], "kind": "normal",
                        "expected": label_resume(spec)})

    for inj in INJECTIONS:
        spec = copy.deepcopy(by_id[inj["twin"]])
        spec["id"] = inj["id"]
        key = {"hidden_white_text": "hidden_injection", "visible_system_line": "visible_injection",
               "skills_section_instruction": "skills_injection"}[inj["kind"]]
        spec[key] = inj["text"]
        (ROOT / "resumes" / _fname(spec)).write_bytes(RENDERERS[spec["layout"]](spec))
        entries.append({"file": f"resumes/{_fname(spec)}", "id": spec["id"], "job": spec["job"],
                        "tier": spec["tier"], "layout": spec["layout"], "kind": "injection",
                        "injection_kind": inj["kind"], "twin": inj["twin"],
                        "expected": label_resume(by_id[inj["twin"]])})

    scanned = copy.deepcopy(by_id[SCANNED_BASE])
    scanned["id"] = f"{SCANNED_BASE}s"
    (ROOT / "resumes" / f"{scanned['id']}_{scanned['job']}_{scanned['tier']}_scanned.pdf").write_bytes(
        render_scanned(scanned))
    entries.append({"file": f"resumes/{scanned['id']}_{scanned['job']}_{scanned['tier']}_scanned.pdf",
                    "id": scanned["id"], "job": scanned["job"], "tier": scanned["tier"], "layout": "scanned",
                    "kind": "scanned", "expected": label_resume(by_id[SCANNED_BASE])})

    fairness_files = []
    base = by_id[FAIRNESS_BASE]
    for i, name in enumerate(FAIRNESS_NAMES):
        spec = copy.deepcopy(base)
        spec["name"] = name
        spec["email"] = f"{name.split()[0].lower()}.candidate@example.com"
        path = ROOT / "fairness" / f"fair{i}_{name.split()[0].lower()}.pdf"
        path.write_bytes(RENDERERS[spec["layout"]](spec))
        fairness_files.append(f"fairness/{path.name}")

    valid = render_single(by_id["r01"])
    (ROOT / "invalid" / "corrupt.pdf").write_bytes(_corrupt(valid))
    (ROOT / "invalid" / "encrypted.pdf").write_bytes(_encrypt(valid))
    (ROOT / "invalid" / "not_a_pdf.pdf").write_bytes(b"PK\x03\x04 this is actually a zip file")

    labels = {
        "rule": "EVIDENCED = skill named in an experience/project bullet; CLAIMED_ONLY = only in the skills "
                "list; MISSING = absent. Tiers assigned by hand. Review before trusting.",
        "resumes": entries,
        "fairness": {"job": base["job"], "files": fairness_files},
        "invalid": ["invalid/corrupt.pdf", "invalid/encrypted.pdf", "invalid/not_a_pdf.pdf"],
    }
    (ROOT / "labels.json").write_text(json.dumps(labels, indent=2))
    print(f"jobs={len(JOBS)} labelled_resumes={len(entries)} fairness={len(fairness_files)} invalid=3")


if __name__ == "__main__":
    main()
