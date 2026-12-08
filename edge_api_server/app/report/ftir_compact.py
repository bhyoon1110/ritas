"""Versioned FTIR delivery layout. Existing authored decks keep their layout."""
from pathlib import Path
import math
import unicodedata

VERSION = "ftir-compact-20261208"
FILES = ("report.pptx", "ftir-edited.html", "raw_data.xlsx")


def enabled(document):
    return document.traceability.get("reportLayout") == VERSION


def initialize(document):
    document.traceability["reportLayout"] = VERSION
    document.auxiliary_texts.update(
        email_subject="[FT-IR] " + document.title + " 송부",
        email_body="안녕하십니까?\n\n의뢰하신 FT-IR 분석 결과를 송부합니다.\n"
                   "첨부 보고서와 그래프, 원자료를 확인해 주세요.\n\n"
                   "문의사항이 있으시면 연락해 주십시오.\n감사합니다.")


def conditions(document):
    from .traceability import values_and_refs
    values, _ = values_and_refs(document)
    items = [values.get("equipmentName", "")]
    section = document.section("experiment_conditions")
    if section and section.table:
        items += [" ".join(str(v) for v in (row[1:] if len(row)>2 and row[0] in {"공통", "전체"} else row) if str(v).strip())
                  for row in section.table.rows if row and str(row[-1]).strip()]
    items += [values.get("environment", "")]
    return " | ".join(dict.fromkeys(item for item in items if item.strip()))


def cover_specs(document, specs):
    from ahn.report_traceability import fitted_size
    result = [dict(spec) for spec in specs if spec["name"] != "Cover sampleNames"]
    text = "측정 조건   " + conditions(document)
    result.append(dict(shape_id=90, name="Cover conditions", x=850000, y=3580000,
        cx=10500000, cy=1100000, fill="F2F6F8", line="D6E1E6", text=[text],
        font_size=max(1000, fitted_size(text, 10100000, 800000, 1450)),
        color="243B53", inset=180000, anchor="ctr"))
    return result


def interpretation(document):
    for sid in ("interpretation", "summary"):
        section = document.section(sid)
        if section and any(t.strip() for t in section.paragraphs + section.bullets):
            return sid, "\n\n".join(section.paragraphs + section.bullets)
    return "interpretation", ""


def _lines(text, units=12):
    # Fit by display width, not byte/character count; never discard long prose.
    output = []
    for paragraph in text.split("\n"):
        line, width = "", 0
        for c in paragraph:
            cw = 1 if unicodedata.east_asian_width(c) in "WF" else .56
            if line and width + cw > units:
                output.append(line); line, width = "", 0
            line += c; width += cw
        output.append(line)
    return output


def payloads(document):
    from .ftir_interpretation import FLAG
    if document.traceability.get(FLAG):
        from .ftir_layout import payloads as linked_payloads
        return linked_payloads(document)
    from reportlab.lib.utils import ImageReader
    from . import renderers as r
    from html import escape
    slides = [r._pptx_title_payload(document)]
    sid, text = interpretation(document)
    lines = _lines(text)
    figures = list(document.figures)
    count = max(1, math.ceil(len(figures) / 4), math.ceil(len(lines) / 25))
    for page in range(count):
        group = figures[page * 4:page * 4 + 4]
        shapes = [r._pptx_posco_banner_title(document)]
        from ahn.report_cover import supplied_cover_logo
        from ahn.report_branding import LOGO_NAME
        shapes.append(supplied_cover_logo().xml(1001, "rId10").decode("utf-8"))
        rels = r._pptx_slide_rels().replace("</Relationships>", '<Relationship Id="rId10" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/' + LOGO_NAME + '"/></Relationships>')
        media = []
        for index, figure in enumerate(group):
            path = Path(figure.path)
            if not path.is_file():
                raise FileNotFoundError("보고서 그래프 파일을 찾을 수 없습니다: " + figure.title)
            cols, rows = (1, len(group)) if len(group) <= 2 else (2, 2)
            w, h = (9100000 - (cols - 1) * 160000) // cols, (5480000 - (rows - 1) * 160000) // rows
            x, y = 280000 + index % cols * (w + 160000), 950000 + index // cols * (h + 160000)
            iw, ih = ImageReader(str(path)).getSize()
            scale = min(w / iw, h / ih)
            cx, cy = round(iw * scale), round(ih * scale)
            x += (w - cx) // 2; y += (h - cy) // 2
            rid = f"rId{index + 2}"
            name = f"ftir-result-{page}-{index}{path.suffix.lower()}"
            rels = rels.replace("</Relationships>", '<Relationship Id="' + rid + '" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/' + name + '"/></Relationships>')
            media.append((name, path))
            shapes.append(f'<p:pic><p:nvPicPr><p:cNvPr id="{20+index}" name="{escape(figure.title, quote=True)}"/><p:cNvPicPr/><p:nvPr/></p:nvPicPr><p:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></p:blipFill><p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>')
        body = lines[page * 25:page * 25 + 25]
        shapes.append(r._pptx_shape(60, "FTIR interpretation", x=9600000, y=950000,
            cx=2300000, cy=5480000, fill="F5F8FA", line="D6E1E6", text=body or [""],
            font_size=1250, color="243B53", inset=150000, line_spacing_pct=112000, space_after_pts=0))
        slides.append(dict(xml=r._pptx_frame(shapes, document=document), rels=rels, media=media,
                           editing=dict(kind="ftir-results", sectionId=sid)))
    return slides


def capture_page(document):
    # Page edits may delete or reorder the results. Never assume page number two.
    from .renderers import _pptx_slide_payloads
    return next((i for i, p in enumerate(_pptx_slide_payloads(document))
                 if p.get("editing", {}).get("kind") == "ftir-results"), None)
