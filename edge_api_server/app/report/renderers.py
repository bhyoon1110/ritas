"""ReportDocument 렌더러.

PPTX는 Open XML 패키지로, PDF는 ReportLab으로 만든다. 렌더링의 기준 데이터는
report.json과 동일한 ReportDocument이며, 사람이 검토할 수 있는 요약형 결과물을
제공하는 것을 목표로 한다.
"""

from __future__ import annotations

import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unicodedata
import zipfile
from io import BytesIO
from datetime import datetime
from dataclasses import replace
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Image,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from .model import ReportDocument, ReportFigure, ReportSection, ReportTable
from .posco_template import html_branding, load_posco_layout, posco_layout_rels, uses_posco_template
from ahn.report_branding import BANNER_NAME, LOGO_NAME, BANNER_HEIGHT, BANNER_CROP_BOTTOM, brand_assets

PPTX_SLIDE_W = 12192000
PPTX_SLIDE_H = 6858000
PPTX_MARGIN_X = 609600
PPTX_TITLE_Y = 365760
PPTX_TITLE_H = 548640
PPTX_CONTENT_Y = 1188720
PPTX_FOOTER_Y = 6492240
PPTX_BLUE = "2F80ED"
PPTX_NAVY = "172B4D"
PPTX_TEXT = "243B53"
PPTX_MUTED = "627D98"
PPTX_LINE = "D9E2EC"
PPTX_BG = "F8FAFC"
PPTX_CARD = "FFFFFF"
PPTX_GREEN = "27AE60"
PPTX_ORANGE = "F2994A"
PPTX_RED = "EB5757"
_INSIGHT_SECTION_IDS = frozenset({"interpretation", "qc_notes", "narrative"})
_PDF_COLLECTION_SUFFIXES = {".ttc", ".otc"}
_PDF_COLLECTION_SUBFONT_LIMIT = 16
_SUBSCRIPT_DIGITS = str.maketrans("0123456789+-", "₀₁₂₃₄₅₆₇₈₉₊₋")
_SUPERSCRIPT_DIGITS = str.maketrans("0123456789+-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻")
_ELEMENT_SYMBOLS = frozenset(
    """
    H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co Ni
    Cu Zn Ga Ge As Se Br Kr Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe
    Cs Ba La Ce Pr Nd Pm Sm Eu Gd Tb Dy Ho Er Tm Yb Lu Hf Ta W Re Os Ir Pt Au Hg
    Tl Pb Bi Po At Rn Fr Ra Ac Th Pa U Np Pu Am Cm Bk Cf Es Fm Md No Lr Rf Db Sg
    Bh Hs Mt Ds Rg Cn Nh Fl Mc Lv Ts Og
    """.split()
)
_CHEMICAL_FORMULA_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"((?:[A-Z][a-z]?(?:_?\d+)?|\([A-Z][A-Za-z0-9_]*\)(?:_?\d+)?)+)"
    r"(?:([+-])|(?:\^([+-]?\d*[+-]?)))?"
    r"(?![A-Za-z0-9_])"
)
_CHEMICAL_TOKEN_PATTERN = re.compile(r"([A-Z][a-z]?|\(|\)|_?\d+)")


class PptxPdfConversionError(RuntimeError):
    """PPTX를 PDF로 변환하지 못했을 때의 보고서 렌더링 오류."""


def _macos_pptx_font_dirs() -> list[Path]:
    return [
        Path("/Library/Fonts"),
        Path("/System/Library/Fonts"),
        Path("/System/Library/Fonts/Supplemental"),
        Path.home() / "Library/Fonts",
    ]


def _pptx_pdf_converter_env(work_dir: Path) -> dict[str, str]:
    """Give headless LibreOffice font discovery without changing the server env."""
    env = os.environ.copy()
    font_dirs = [item for item in env.get("SAL_FONTPATH", "").split(os.pathsep) if item]
    configured_font = env.get("RIST_PDF_FONT_PATH", "").strip()
    if configured_font:
        font_path = Path(configured_font).expanduser()
        if font_path.is_file():
            font_dirs.append(str(font_path.resolve().parent))
    if sys.platform == "darwin":
        font_dirs.extend(str(path) for path in _macos_pptx_font_dirs() if path.is_dir())
    font_dirs = list(dict.fromkeys(font_dirs))
    if font_dirs:
        env["SAL_FONTPATH"] = os.pathsep.join(font_dirs)

    # Some headless macOS builds use fontconfig instead of CoreText and cannot
    # discover the installed Korean fonts. Keep any operator-supplied config;
    # otherwise provide a conversion-local config/cache, never a global one.
    if sys.platform == "darwin" and not env.get("FONTCONFIG_FILE") and not env.get("FONTCONFIG_PATH"):
        font_config = work_dir / "fonts.conf"
        font_cache = work_dir / "font-cache"
        font_cache.mkdir()
        font_config.write_text(
            '<?xml version="1.0"?>\n<fontconfig>\n'
            + "".join(f"  <dir>{html.escape(directory)}</dir>\n" for directory in font_dirs)
            + f"  <cachedir>{html.escape(str(font_cache.resolve()))}</cachedir>\n"
            + "</fontconfig>\n",
            encoding="utf-8",
        )
        env["FONTCONFIG_FILE"] = str(font_config.resolve())
        env["FONTCONFIG_PATH"] = str(work_dir.resolve())
    return env


def convert_pptx_to_pdf(
    pptx_path: Path,
    pdf_path: Path,
    *,
    timeout_seconds: int = 120,
) -> Path:
    """LibreOffice/soffice headless로 PPTX 파일을 실제 PDF로 변환한다."""
    converter = (
        os.getenv("RIST_PPTX_TO_PDF_CONVERTER")
        or shutil.which("soffice")
        or shutil.which("libreoffice")
    )
    if not converter:
        raise PptxPdfConversionError(
            "PPTX PDF 변환 도구를 찾을 수 없습니다. soffice 또는 libreoffice를 설치하세요."
        )
    if not pptx_path.is_file():
        raise PptxPdfConversionError(f"PPTX 파일을 찾을 수 없습니다: {pptx_path}")

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rist-pptx-pdf-") as tmp_name:
        tmp_dir = Path(tmp_name)
        profile_dir = tmp_dir / "lo-profile"
        output_dir = tmp_dir / "output"
        profile_dir.mkdir()
        output_dir.mkdir()
        command = [
            converter,
            "--headless",
            f"-env:UserInstallation={profile_dir.resolve().as_uri()}",
            "--convert-to",
            "pdf",
            "--outdir",
            str(output_dir),
            str(pptx_path),
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                check=False,
                text=True,
                timeout=timeout_seconds,
                env=_pptx_pdf_converter_env(tmp_dir),
            )
        except subprocess.TimeoutExpired as exc:
            raise PptxPdfConversionError(
                f"PPTX PDF 변환 시간이 초과되었습니다: {pptx_path.name}"
            ) from exc
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise PptxPdfConversionError(
                f"PPTX PDF 변환 실패(returnCode={completed.returncode}): {detail}"
            )

        converted = output_dir / f"{pptx_path.stem}.pdf"
        if not converted.is_file():
            candidates = sorted(output_dir.glob("*.pdf"))
            converted = candidates[0] if candidates else converted
        if not converted.is_file():
            detail = (completed.stdout or completed.stderr or "").strip()
            raise PptxPdfConversionError(
                f"PPTX PDF 변환 결과 파일이 생성되지 않았습니다: {detail}"
            )
        shutil.copyfile(converted, pdf_path)
    return pdf_path


def render_requested_report(
    document: ReportDocument,
    report_dir: Path,
    report_format: str,
    *,
    pdf_font_path: Path | None = None,
) -> Path:
    selected = report_format.upper()
    if selected == "PDF":
        path = report_dir / "report.pdf"
        render_pdf(document, path, font_path=pdf_font_path)
        return path
    path = report_dir / "report.pptx"
    render_pptx(document, path)
    return path


def render_report_formats(
    document: ReportDocument,
    report_dir: Path,
    report_formats: list[str],
    *,
    pdf_font_path: Path | None = None,
) -> list[Path]:
    """요청한 사용자용 산출물을 모두 렌더링한다."""
    rendered: list[Path] = []
    for report_format in report_formats:
        selected = report_format.upper()
        if selected == "HTML":
            path = report_dir / "report.html"
            render_html(document, path)
        else:
            path = render_requested_report(
                document,
                report_dir,
                selected,
                pdf_font_path=pdf_font_path,
            )
        rendered.append(path)
    return rendered


def _section_lines(section: ReportSection) -> list[str]:
    lines: list[str] = []
    for paragraph in section.paragraphs:
        lines.extend(part for part in paragraph.splitlines() if part)
    lines.extend(f"- {bullet}" for bullet in section.bullets)
    if section.table is not None:
        lines.append(" / ".join(section.table.columns))
        for row in section.table.rows:
            lines.append(" | ".join(row))
    return [line for line in lines if line]


_REPORT_PLACEHOLDER_VALUES = {"", "-", "WEB-PREVIEW", "web-preview", "None", "none", "null"}


def _clean_report_meta_value(value: object) -> str:
    text = str(value or "").strip()
    if text in _REPORT_PLACEHOLDER_VALUES:
        return ""
    return text


def _short_report_datetime(value: object) -> str:
    text = _clean_report_meta_value(value)
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    return parsed.strftime("%Y-%m-%d %H:%M")


def _document_date_metadata(document: ReportDocument, *, short: bool = True) -> tuple[str, str]:
    completion_date = document.completion_date
    if completion_date is not None:
        return "완료일", completion_date
    value = _short_report_datetime(document.generated_at) if short else _clean_report_meta_value(document.generated_at)
    return "생성시각", value


def _document_metadata(
    document: ReportDocument,
    *,
    include_pending: bool = True,
    include_generated: bool = True,
) -> list[tuple[str, str]]:
    if document.section("report_transfer") is not None:
        rows = [(label, str(value)) for label, value in document.section("report_transfer").table.rows]
        if include_generated:
            rows.append(_document_date_metadata(document))
        return rows
    request_number = _clean_report_meta_value(document.pk.get("requestNumber"))
    equipment = _clean_report_meta_value(document.pk.get("equipmentCode"))
    operator = _clean_report_meta_value(document.pk.get("operatorId"))
    rows = [
        ("의뢰번호", request_number or ("Spring Boot 연동 예정" if include_pending else "")),
        ("실험코드", _clean_report_meta_value(document.experiment_code)),
    ]
    if equipment:
        rows.append(("장비", equipment))
    if operator:
        rows.append(("실험자", operator))
    elif include_pending:
        rows.append(("실험자", "회원/SSO 연동 예정"))
    date_label, date_value = _document_date_metadata(document)
    if include_generated and date_value:
        rows.append((date_label, date_value))
    return [(label, value) for label, value in rows if value]


def _plain_lines(document: ReportDocument) -> list[str]:
    lines = [document.title]
    lines.extend(f"{label}: {value}" for label, value in _document_metadata(document))
    lines.append("")
    for section in document.sections:
        lines.append(section.heading)
        lines.extend(_section_lines(section))
        lines.append("")
    return lines


def render_html(document: ReportDocument, path: Path) -> None:
    """외부 자산 없이 열 수 있는 사용자용 HTML 보고서를 만든다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    brand_header, brand_footer = html_branding() if uses_posco_template(document.experiment_code) else ("", "")
    sections: list[str] = []
    for section in document.sections:
        body = "".join(
            f"<p>{_html_text(paragraph)}</p>" for paragraph in section.paragraphs
        )
        if section.bullets:
            body += "<ul>" + "".join(
                f"<li>{_html_text(bullet)}</li>" for bullet in section.bullets
            ) + "</ul>"
        if section.table:
            body += _html_report_table(section.table)
        sections.append(f"<section><h2>{_html_text(section.heading)}</h2>{body}</section>")
    metadata = " · ".join(
        f"{_html_text(label)}: {_html_text(value)}"
        for label, value in _document_metadata(document, include_generated=False)
    )
    date_label, date_value = _document_date_metadata(document, short=False)
    path.write_text(
        "<!doctype html><html lang=\"ko\"><head><meta charset=\"utf-8\">"
        f"<title>{_html_text(document.title)}</title><style>"
        "body{font-family:Arial,sans-serif;line-height:1.6;margin:40px;max-width:920px}"
        "h1{margin-bottom:4px}h2{margin-top:32px}table{border-collapse:collapse;width:100%}"
        "th,td{border:1px solid #bbb;padding:7px;text-align:left}th{background:#f0f4f8}"
        ".report-brand-banner svg{display:block}footer{margin-top:32px}"
        "</style></head><body>" + brand_header +
        f"<h1>{_html_text(document.title)}</h1><p>{metadata}</p>"
        f"<p>{date_label}: {_html_text(date_value)}</p>{''.join(sections)}"
        f"{brand_footer}</body></html>",
        encoding="utf-8",
    )


def _html_text(value: object) -> str:
    return html.escape(_report_readable_text(value))


def _html_report_table(table: ReportTable) -> str:
    colgroup = _html_colgroup(table)
    header = "".join(
        f'<th style="text-align:center;vertical-align:middle">{_html_text(column)}</th>'
        for column in table.columns
    )
    rows = _normalized_table_rows(table)
    alignments = _table_column_alignments(table)
    valign = _html_vertical_align(table)
    spans, covered = _table_vertical_merge_spans(rows, table.merge_columns)
    body_rows: list[str] = []
    for row_idx, row in enumerate(rows):
        cells: list[str] = []
        for col_idx, cell in enumerate(row):
            if (row_idx, col_idx) in covered:
                continue
            span = spans.get((row_idx, col_idx), 1)
            rowspan = f' rowspan="{span}"' if span > 1 else ""
            style = f'text-align:{alignments[col_idx]};vertical-align:{valign}'
            cells.append(f'<td{rowspan} style="{style}">{_html_text(cell)}</td>')
        body_rows.append("<tr>" + "".join(cells) + "</tr>")
    body = "".join(body_rows)
    return (
        f"<table>{colgroup}<thead><tr>{header}</tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def _html_colgroup(table: ReportTable) -> str:
    widths = _table_column_width_ratios(table)
    if not widths:
        return ""
    cols = "".join(f'<col style="width:{width * 100:.2f}%">' for width in widths)
    return f"<colgroup>{cols}</colgroup>"


def _pdf_font_name(font_path: Path | None) -> str:
    if font_path is None:
        failures: list[str] = []
        for candidate in _default_pdf_font_candidates():
            if not candidate.is_file():
                continue
            try:
                return _register_pdf_font(candidate)
            except Exception as exc:
                failures.append(f"{candidate}: {exc}")
                continue
        detail = ""
        if failures:
            detail = " 탐색한 폰트는 있었지만 등록에 실패했습니다: " + " | ".join(failures)
        raise ValueError(_pdf_font_error_message() + detail)
    if not font_path.is_file():
        raise ValueError(f"PDF 임베드 폰트를 찾을 수 없습니다: {font_path}")
    try:
        return _register_pdf_font(font_path)
    except Exception as exc:
        raise ValueError(f"PDF 임베드 폰트를 등록할 수 없습니다: {font_path} ({exc})") from exc


def _pdf_font_error_message() -> str:
    return (
        "PDF 한글 폰트를 찾을 수 없습니다. RIST_PDF_FONT_PATH에 NotoSansKR, "
        "NanumGothic 등 한글 TTF/OTF/TTC 경로를 지정하세요. "
        "Ubuntu에서는 fonts-nanum 설치 후 "
        "RIST_PDF_FONT_PATH=/usr/share/fonts/truetype/nanum/NanumGothic.ttf 를 권장합니다."
    )


def _default_pdf_font_candidates() -> list[Path]:
    return [
        Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
        Path("/System/Library/Fonts/Supplemental/AppleGothic.ttf"),
        Path("/System/Library/Fonts/AppleSDGothicNeo.ttc"),
        Path("/usr/share/fonts/truetype/nanum/NanumGothic.ttf"),
        Path("/usr/share/fonts/truetype/nanum/NanumBarunGothic.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoSansKR-Regular.ttf"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJKkr-Regular.otf"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJKkr-Regular.otc"),
        Path("/usr/local/share/fonts/NotoSansKR-Regular.ttf"),
        Path("/opt/rist/fonts/NotoSansKR-Regular.ttf"),
        Path("/opt/rist/fonts/NanumGothic.ttf"),
    ]


def _register_pdf_font(font_path: Path) -> str:
    if font_path.suffix.lower() in _PDF_COLLECTION_SUFFIXES:
        return _register_pdf_font_collection(font_path)
    return _register_pdf_ttf(font_path)


def _register_pdf_font_collection(font_path: Path) -> str:
    failures: list[str] = []
    for subfont_index in range(_PDF_COLLECTION_SUBFONT_LIMIT):
        try:
            return _register_pdf_ttf(font_path, subfont_index=subfont_index)
        except Exception as exc:
            failures.append(f"{subfont_index}: {exc}")
    raise ValueError(
        f"PDF 폰트 컬렉션에서 한글 TrueType subfont를 찾지 못했습니다: {font_path} "
        f"({'; '.join(failures[:4])})"
    )


def _register_pdf_ttf(font_path: Path, *, subfont_index: int = 0) -> str:
    safe_name = re.sub(r"[^A-Za-z0-9]+", "", font_path.stem) or "Font"
    name = f"RISTEmbeddedKorean-{safe_name[:40]}"
    if font_path.suffix.lower() in _PDF_COLLECTION_SUFFIXES:
        name = f"{name}-Index{subfont_index}"
    if name not in pdfmetrics.getRegisteredFontNames():
        font = TTFont(name, str(font_path), subfontIndex=subfont_index)
        if not _pdf_font_supports_hangul(font):
            raise ValueError(f"PDF 폰트에 한글 글리프가 없습니다: {font_path}")
        pdfmetrics.registerFont(font)
    return name


def _pdf_font_supports_hangul(font: TTFont) -> bool:
    char_to_glyph = getattr(font.face, "charToGlyph", {})
    return any(char_to_glyph.get(ord(character)) for character in "한글가")


def _pdf_text(value: object) -> str:
    return html.escape(_report_readable_text(value)).replace("\n", "<br/>")


def _report_readable_text(value: object) -> str:
    text = str(value or "")
    if not text:
        return ""
    return unicodedata.normalize("NFC", _latex_math_to_plain_text(text))


def _latex_math_to_plain_text(text: str) -> str:
    text = _strip_math_delimiters(text)
    text = _replace_latex_group_commands(text)
    text = _replace_latex_scripts(text)
    text = _replace_latex_fractions(text)
    text = _replace_latex_symbols(text)
    text = _unicode_math_text(text)
    return text


def _strip_math_delimiters(text: str) -> str:
    replacements = [
        (r"\$\$(.*?)\$\$", r"\1"),
        (r"\\\[(.*?)\\\]", r"\1"),
        (r"\\\((.*?)\\\)", r"\1"),
        (r"\$(.*?)\$", r"\1"),
    ]
    for pattern, replacement in replacements:
        text = re.sub(pattern, replacement, text, flags=re.DOTALL)
    return text


def _replace_latex_group_commands(text: str) -> str:
    commands = ("mathrm", "mathbf", "mathit", "text", "operatorname")
    for command in commands:
        pattern = re.compile(rf"\\{command}\s*\{{([^{{}}]*)\}}")
        while True:
            replaced = pattern.sub(r"\1", text)
            if replaced == text:
                break
            text = replaced
    return text


def _replace_latex_scripts(text: str) -> str:
    text = re.sub(
        r"cm\s*\^\s*\{\s*[-−]?\s*1\s*\}",
        "cm-1",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"_\s*\{\s*([^{}]+?)\s*\}", r"_\1", text)
    text = re.sub(
        r"\^\s*\{\s*([^{}]+?)\s*\}",
        lambda match: "^" + match.group(1).replace("−", "-"),
        text,
    )
    return text


def _replace_latex_fractions(text: str) -> str:
    pattern = re.compile(r"\\frac\s*\{\s*([^{}]+?)\s*\}\s*\{\s*([^{}]+?)\s*\}")
    while True:
        replaced = pattern.sub(lambda match: f"{match.group(1)}/{match.group(2)}", text)
        if replaced == text:
            return text
        text = replaced


def _replace_latex_symbols(text: str) -> str:
    replacements = {
        r"\times": "x",
        r"\cdot": "·",
        r"\pm": "±",
        r"\leq": "<=",
        r"\le": "<=",
        r"\geq": ">=",
        r"\ge": ">=",
        r"\approx": "≈",
        r"\sim": "~",
        r"\alpha": "alpha",
        r"\beta": "beta",
        r"\gamma": "gamma",
        r"\delta": "delta",
        r"\Delta": "Delta",
        r"\nu": "nu",
    }
    for source, target in replacements.items():
        text = text.replace(source, target)
    text = re.sub(r"\\([A-Za-z]+)", r"\1", text)
    text = text.replace(r"\_", "_")
    return text


def _unicode_math_text(text: str) -> str:
    text = _unicode_wavenumber_units(text)
    text = _unicode_chemical_formulae(text)
    return text


def _unicode_wavenumber_units(text: str) -> str:
    text = re.sub(
        r"\bcm\s*(?:\^\s*)?-1\b",
        "cm⁻¹",
        text,
        flags=re.IGNORECASE,
    )
    return text


def _unicode_chemical_formulae(text: str) -> str:
    return _CHEMICAL_FORMULA_PATTERN.sub(_unicode_chemical_formula_match, text)


def _unicode_chemical_formula_match(match: re.Match[str]) -> str:
    formula = match.group(1)
    charge = match.group(2) or match.group(3) or ""
    if not _looks_like_chemical_formula(formula, charge=charge):
        return match.group(0)
    rendered = _unicode_chemical_formula_body(formula)
    if charge:
        rendered += _unicode_charge(charge)
    return rendered


def _looks_like_chemical_formula(formula: str, *, charge: str = "") -> bool:
    elements = re.findall(r"[A-Z][a-z]?", formula)
    if len(elements) < 2 and not charge:
        return False
    return all(element in _ELEMENT_SYMBOLS for element in elements)


def _unicode_chemical_formula_body(formula: str) -> str:
    pieces: list[str] = []
    position = 0
    for token in _CHEMICAL_TOKEN_PATTERN.finditer(formula):
        if token.start() != position:
            return formula
        value = token.group(0)
        if value.startswith("_") or value.isdigit():
            pieces.append(value.lstrip("_").translate(_SUBSCRIPT_DIGITS))
        else:
            pieces.append(value)
        position = token.end()
    if position != len(formula):
        return formula
    return "".join(pieces)


def _unicode_charge(charge: str) -> str:
    normalized = charge.replace("−", "-")
    if normalized in {"+", "-"}:
        return normalized.translate(_SUPERSCRIPT_DIGITS)
    return normalized.translate(_SUPERSCRIPT_DIGITS)


def _pdf_color(hex_value: str):
    return colors.HexColor(f"#{hex_value.lstrip('#')}")


def _pdf_style(
    name: str,
    font_name: str,
    *,
    size: float,
    leading: float,
    color: str = PPTX_TEXT,
    space_before: float = 0,
    space_after: float = 0,
    left_indent: float = 0,
    first_line_indent: float = 0,
    alignment: int = 0,
) -> ParagraphStyle:
    return ParagraphStyle(
        name,
        fontName=font_name,
        fontSize=size,
        leading=leading,
        textColor=_pdf_color(color),
        spaceBefore=space_before,
        spaceAfter=space_after,
        leftIndent=left_indent,
        firstLineIndent=first_line_indent,
        alignment=alignment,
        wordWrap="CJK",
    )


def _pdf_styles(font_name: str) -> dict[str, ParagraphStyle]:
    return {
        "title": _pdf_style(
            "RISTTitle",
            font_name,
            size=20,
            leading=25,
            color=PPTX_NAVY,
            space_after=4 * mm,
        ),
        "subtitle": _pdf_style(
            "RISTSubtitle",
            font_name,
            size=9,
            leading=12,
            color=PPTX_MUTED,
            space_after=3 * mm,
        ),
        "section": _pdf_style(
            "RISTSection",
            font_name,
            size=14,
            leading=18,
            color=PPTX_NAVY,
            space_before=5 * mm,
            space_after=2 * mm,
        ),
        "paragraph": _pdf_style(
            "RISTParagraph",
            font_name,
            size=10.5,
            leading=15,
            color=PPTX_TEXT,
            space_after=2 * mm,
        ),
        "bullet": _pdf_style(
            "RISTBullet",
            font_name,
            size=10,
            leading=14,
            color=PPTX_TEXT,
            space_after=1.5 * mm,
            left_indent=5 * mm,
            first_line_indent=-3 * mm,
        ),
        "meta_label": _pdf_style(
            "RISTMetaLabel",
            font_name,
            size=8.5,
            leading=11,
            color=PPTX_MUTED,
        ),
        "meta_value": _pdf_style(
            "RISTMetaValue",
            font_name,
            size=9,
            leading=12,
            color=PPTX_TEXT,
        ),
        "table_head": _pdf_style(
            "RISTTableHead",
            font_name,
            size=8,
            leading=10,
            color=PPTX_NAVY,
        ),
        "table_cell": _pdf_style(
            "RISTTableCell",
            font_name,
            size=8,
            leading=10,
            color=PPTX_TEXT,
        ),
        "caption": _pdf_style(
            "RISTCaption",
            font_name,
            size=8.5,
            leading=11,
            color=PPTX_MUTED,
            space_before=1.5 * mm,
            space_after=3 * mm,
            alignment=1,
        ),
        "notice": _pdf_style(
            "RISTNotice",
            font_name,
            size=9,
            leading=12,
            color=PPTX_ORANGE,
            space_after=3 * mm,
        ),
    }


def _pdf_meta_table(
    document: ReportDocument,
    styles: dict[str, ParagraphStyle],
    available_width: float,
) -> Table:
    metadata = _document_metadata(document)
    rows = [
        [
            Paragraph(_pdf_text(label), styles["meta_label"]),
            Paragraph(_pdf_text(value or "-"), styles["meta_value"]),
        ]
        for label, value in metadata
    ]
    table = Table(rows, colWidths=[24 * mm, available_width - 24 * mm], hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), _pdf_color(PPTX_CARD)),
                ("BOX", (0, 0), (-1, -1), 0.5, _pdf_color(PPTX_LINE)),
                ("INNERGRID", (0, 0), (-1, -1), 0.25, _pdf_color(PPTX_LINE)),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    return table


def _normalized_table_rows(table: ReportTable) -> list[list[str]]:
    column_count = len(table.columns)
    return [
        [
            "" if value is None else str(value)
            for value in list(row[:column_count]) + [""] * max(0, column_count - len(row))
        ]
        for row in table.rows
    ]


def _valid_merge_columns(table: ReportTable) -> list[int]:
    column_count = len(table.columns)
    return sorted(
        {
            int(column)
            for column in table.merge_columns
            if isinstance(column, int) and 0 <= column < column_count
        }
    )


def _table_column_width_ratios(table: ReportTable) -> list[float]:
    column_count = len(table.columns)
    raw_widths = table.column_widths[:column_count]
    if len(raw_widths) != column_count:
        return []
    try:
        widths = [float(value) for value in raw_widths]
    except (TypeError, ValueError):
        return []
    if any(value <= 0 for value in widths):
        return []
    total = sum(widths)
    if total <= 0:
        return []
    return [value / total for value in widths]


def _table_column_widths(table: ReportTable, total_width: int | float) -> list[int | float]:
    ratios = _table_column_width_ratios(table)
    column_count = len(table.columns)
    if not ratios:
        return [total_width / column_count] * column_count
    return [total_width * ratio for ratio in ratios]


def _table_column_alignments(table: ReportTable) -> list[str]:
    column_count = len(table.columns)
    alignments = []
    for index in range(column_count):
        raw = table.alignments[index] if index < len(table.alignments) else "left"
        value = str(raw or "left").lower()
        alignments.append(value if value in {"left", "center", "right"} else "left")
    return alignments


def _html_vertical_align(table: ReportTable) -> str:
    return "middle" if str(table.vertical_alignment).lower() == "middle" else "top"


def _pdf_vertical_align(table: ReportTable) -> str:
    return "MIDDLE" if str(table.vertical_alignment).lower() == "middle" else "TOP"


def _pdf_horizontal_align(value: str) -> str:
    return {"center": "CENTER", "right": "RIGHT"}.get(value, "LEFT")


def _pptx_horizontal_align(value: str) -> str:
    return value if value in {"left", "center", "right"} else "left"


def _pptx_vertical_anchor(table: ReportTable) -> str:
    return "mid" if str(table.vertical_alignment).lower() == "middle" else "t"


def _table_vertical_merge_spans(
    rows: list[list[str]],
    merge_columns: list[int],
) -> tuple[dict[tuple[int, int], int], set[tuple[int, int]]]:
    spans: dict[tuple[int, int], int] = {}
    covered: set[tuple[int, int]] = set()
    if not rows:
        return spans, covered
    for col_idx in merge_columns:
        row_idx = 0
        while row_idx < len(rows):
            value = _merge_cell_key(rows[row_idx][col_idx])
            next_idx = row_idx + 1
            while (
                next_idx < len(rows)
                and value
                and _merge_cell_key(rows[next_idx][col_idx]) == value
            ):
                next_idx += 1
            span = next_idx - row_idx
            if span > 1:
                spans[(row_idx, col_idx)] = span
                for covered_idx in range(row_idx + 1, next_idx):
                    covered.add((covered_idx, col_idx))
            row_idx = next_idx
    return spans, covered


def _merge_cell_key(value: object) -> str:
    return _report_readable_text(value).strip()


def _pdf_report_table(
    section: ReportSection,
    styles: dict[str, ParagraphStyle],
    available_width: float,
) -> Table | None:
    if section.table is None or not section.table.columns:
        return None

    columns = section.table.columns
    column_count = len(columns)
    table_model = section.table
    col_widths = _table_column_widths(table_model, available_width)
    body_rows = _normalized_table_rows(table_model)
    merge_columns = _valid_merge_columns(table_model)
    alignments = _table_column_alignments(table_model)
    cell_styles = [
        _pdf_aligned_table_cell_style(styles["table_cell"], alignment, index)
        for index, alignment in enumerate(alignments)
    ]
    _merge_spans, merge_covered = _table_vertical_merge_spans(body_rows, merge_columns)
    rows = [
        [Paragraph(_pdf_text(column), styles["table_head"]) for column in columns]
    ]
    for row_idx, row in enumerate(body_rows):
        display_row = [
            "" if (row_idx, col_idx) in merge_covered else value
            for col_idx, value in enumerate(row)
        ]
        split_rows = _pdf_split_table_row(
            display_row,
            column_count=column_count,
            col_widths=col_widths,
            styles=cell_styles,
        )
        rows.extend(split_rows)

    style_commands = [
        ("BACKGROUND", (0, 0), (-1, 0), _pdf_color("EAF2FD")),
        ("BACKGROUND", (0, 1), (-1, -1), colors.white),
        ("BOX", (0, 0), (-1, -1), 0.5, _pdf_color(PPTX_LINE)),
        ("INNERGRID", (0, 0), (-1, -1), 0.25, _pdf_color(PPTX_LINE)),
        ("ALIGN", (0, 0), (-1, 0), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), _pdf_vertical_align(table_model)),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]
    for col_idx, alignment in enumerate(alignments):
        style_commands.append(
            ("ALIGN", (col_idx, 1), (col_idx, -1), _pdf_horizontal_align(alignment))
        )

    table = Table(
        rows,
        colWidths=col_widths,
        hAlign="LEFT",
        repeatRows=1,
    )
    table.setStyle(TableStyle(style_commands))
    return table


def _pdf_split_table_row(
    row: list[str],
    *,
    column_count: int,
    col_widths: list[float],
    styles: list[ParagraphStyle],
) -> list[list[Paragraph]]:
    normalized = list(row[:column_count]) + [""] * max(0, column_count - len(row))
    split_cells = [
        _pdf_split_table_cell(cell, styles[idx], col_widths[idx])
        for idx, cell in enumerate(normalized)
    ]
    row_count = max(len(parts) for parts in split_cells)
    rendered_rows: list[list[Paragraph]] = []
    for row_idx in range(row_count):
        rendered_row = []
        for idx, parts in enumerate(split_cells):
            value = parts[row_idx] if row_idx < len(parts) else ""
            rendered_row.append(Paragraph(_pdf_text(value), styles[idx]))
        rendered_rows.append(rendered_row)
    return rendered_rows


def _pdf_aligned_table_cell_style(
    base_style: ParagraphStyle,
    alignment: str,
    index: int,
) -> ParagraphStyle:
    return ParagraphStyle(
        f"{base_style.name}-{alignment}-{index}",
        parent=base_style,
        alignment={"center": 1, "right": 2}.get(alignment, 0),
    )


def _pdf_split_table_cell(
    value: str,
    style: ParagraphStyle,
    col_width: float,
) -> list[str]:
    text = str(value or "")
    max_height = 115 * mm
    if _pdf_paragraph_height(text, style, col_width) <= max_height:
        return [text]

    parts: list[str] = []
    remaining = text
    while remaining:
        if _pdf_paragraph_height(remaining, style, col_width) <= max_height:
            parts.append(remaining)
            break
        cut_at = _pdf_find_table_cell_cut(remaining, style, col_width, max_height)
        parts.append(remaining[:cut_at].rstrip())
        remaining = remaining[cut_at:].lstrip()
    return parts or [""]


def _pdf_paragraph_height(
    text: str,
    style: ParagraphStyle,
    width: float,
) -> float:
    _, height = Paragraph(_pdf_text(text), style).wrap(width, 10000)
    return height


def _pdf_find_table_cell_cut(
    text: str,
    style: ParagraphStyle,
    width: float,
    max_height: float,
) -> int:
    low = 1
    high = len(text)
    best = 1
    while low <= high:
        mid = (low + high) // 2
        if _pdf_paragraph_height(text[:mid], style, width) <= max_height:
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    return _pdf_preferred_table_cell_cut(text, best)


def _pdf_preferred_table_cell_cut(text: str, best: int) -> int:
    if best >= len(text):
        return best
    floor = max(1, int(best * 0.65))
    candidates = [
        text.rfind(separator, floor, best + 1)
        for separator in ("\n", ". ", "; ", ", ", " ")
    ]
    cut_at = max(candidates)
    if cut_at >= floor:
        return cut_at + 1
    return best


def _pdf_figure_story(
    document: ReportDocument,
    styles: dict[str, ParagraphStyle],
    available_width: float,
) -> list[object]:
    story: list[object] = []
    max_height = 95 * mm
    for figure in document.figures:
        figure_path = Path(figure.path)
        if not figure_path.is_file():
            continue
        try:
            reader = ImageReader(str(figure_path))
            image_width, image_height = reader.getSize()
        except Exception:
            continue
        if image_width <= 0 or image_height <= 0:
            continue
        scale = min(available_width / image_width, max_height / image_height)
        story.append(Paragraph(_pdf_text(figure.title), styles["section"]))
        story.append(
            Image(
                str(figure_path),
                width=image_width * scale,
                height=image_height * scale,
                hAlign="CENTER",
            )
        )
        caption_section = document.section(figure.caption_slot)
        caption = ""
        if caption_section is not None and caption_section.paragraphs:
            caption = caption_section.paragraphs[0]
        if caption:
            story.append(Paragraph(_pdf_text(caption), styles["caption"]))
    return story


def _pdf_footer(document: ReportDocument, font_name: str):
    artwork = brand_assets() if uses_posco_template(document.experiment_code) else None

    def draw_footer(pdf_canvas, doc) -> None:
        pdf_canvas.saveState()
        if artwork:
            # Match the PPT's original crop without rasterising or changing the
            # source artwork. Clip the unused lower part of the original JPEG.
            page_width, page_height = doc.pagesize
            banner_height = BANNER_HEIGHT / 12700
            full_height = banner_height / (1 - BANNER_CROP_BOTTOM / 100000)
            pdf_canvas.saveState()
            clip = pdf_canvas.beginPath()
            clip.rect(0, page_height - banner_height, page_width, banner_height)
            pdf_canvas.clipPath(clip, stroke=0, fill=0)
            pdf_canvas.drawImage(ImageReader(BytesIO(artwork[BANNER_NAME])), 0,
                                 page_height - full_height, page_width, full_height)
            pdf_canvas.restoreState()
            pdf_canvas.drawImage(ImageReader(BytesIO(artwork[LOGO_NAME])), 68429 / 12700,
                                 79457 / 12700, 489993 / 12700, 147717 / 12700, mask="auto")
        pdf_canvas.setFont(font_name, 8)
        pdf_canvas.setFillColor(_pdf_color(PPTX_MUTED))
        if not artwork:
            pdf_canvas.drawString(doc.leftMargin, 12 * mm, "RIST Edge Report")
        right_text = f"{document.experiment_code} · {pdf_canvas.getPageNumber()}"
        pdf_canvas.drawRightString(A4[0] - doc.rightMargin, 12 * mm, right_text)
        pdf_canvas.restoreState()

    return draw_footer


def render_pdf(
    document: ReportDocument,
    path: Path,
    *,
    font_path: Path | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    font_name = _pdf_font_name(font_path)
    pdf_doc = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=(28 if uses_posco_template(document.experiment_code) else 18) * mm,
        bottomMargin=18 * mm,
        title=document.title,
    )
    styles = _pdf_styles(font_name)
    available_width = A4[0] - pdf_doc.leftMargin - pdf_doc.rightMargin
    subtitle_date = document.completion_date
    if subtitle_date is None:
        subtitle_date = document.generated_at
    story: list[object] = [
        Paragraph(_pdf_text(document.title), styles["title"]),
        Paragraph(
            _pdf_text(f"{document.experiment_code} · {subtitle_date}"),
            styles["subtitle"],
        ),
        _pdf_meta_table(document, styles, available_width),
        Spacer(1, 4 * mm),
    ]

    common_conditions = _raman_common_conditions(document)
    if common_conditions is None:
        story.extend(_pdf_figure_story(document, styles, available_width))

    ordered_sections = ([common_conditions] if common_conditions else []) + [
        section for section in document.sections if section is not common_conditions
    ]
    for section in ordered_sections:
        story.append(Paragraph(_pdf_text(section.heading), styles["section"]))
        for paragraph in section.paragraphs:
            story.append(Paragraph(_pdf_text(paragraph), styles["paragraph"]))
        for bullet in section.bullets:
            story.append(
                Paragraph(_pdf_text(bullet), styles["bullet"], bulletText="-")
            )
        table = _pdf_report_table(section, styles, available_width)
        if table is not None:
            story.append(table)
            story.append(Spacer(1, 2 * mm))
        if section is common_conditions:
            story.extend(_pdf_figure_story(document, styles, available_width))

    footer = _pdf_footer(document, font_name)
    pdf_doc.build(story, onFirstPage=footer, onLaterPages=footer)


def render_pptx(document: ReportDocument, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    slides = _pptx_slide_payloads(document)
    from .raman_template import enabled as raman_template_enabled
    custom = raman_template_enabled(document)
    size = slides[0].get("size", (PPTX_SLIDE_W, PPTX_SLIDE_H))
    posco_layout = load_posco_layout(*size) if uses_posco_template(document.experiment_code) and not custom else None
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _pptx_content_types(len(slides)))
        archive.writestr("_rels/.rels", _pptx_root_rels())
        archive.writestr("docProps/core.xml", _pptx_core_properties(document))
        archive.writestr("docProps/app.xml", _pptx_app_properties(len(slides)))
        archive.writestr("ppt/presentation.xml", _pptx_presentation(len(slides), size=size))
        archive.writestr("ppt/_rels/presentation.xml.rels", _pptx_presentation_rels(len(slides)))
        archive.writestr("ppt/theme/theme1.xml", _pptx_theme())
        archive.writestr("ppt/slideMasters/slideMaster1.xml", _pptx_empty_master())
        archive.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels", _pptx_master_rels())
        archive.writestr("ppt/slideLayouts/slideLayout1.xml", posco_layout[0] if posco_layout else _pptx_empty_layout())
        archive.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels", posco_layout_rels() if posco_layout else _pptx_layout_rels())
        if posco_layout:
            for name, data in posco_layout[1].items():
                archive.writestr(f"ppt/media/{name}", data)
        written_media = set()
        for idx, slide in enumerate(slides, start=1):
            archive.writestr(f"ppt/slides/slide{idx}.xml", slide["xml"])
            archive.writestr(f"ppt/slides/_rels/slide{idx}.xml.rels", slide["rels"])
            for media_name, media_path in slide.get("media", []):
                if media_name not in written_media:
                    archive.write(media_path, f"ppt/media/{media_name}")
                    written_media.add(media_name)


def _raman_common_conditions(document: ReportDocument) -> ReportSection | None:
    if document.section("raman_samples") is not None or document.experiment_code in {"RAMAN", "RIN", "RIN-RAMAN"}:
        return document.section("experiment_conditions")
    return None


def _pptx_slide_payloads(document: ReportDocument) -> list[dict[str, object]]:
    from .pages import compose, identify
    from .canvas import apply
    base = _pptx_base_slide_payloads(document)
    # Do not impose the interactive editor's page limit on existing batch
    # report generation when no slide inclusion changes were requested.
    if not any(document.page_edits.get(key) for key in ("hidden", "added", "order")):
        return apply(document, identify(base))
    return apply(document, compose(document, base))


def _pptx_base_slide_payloads(document: ReportDocument) -> list[dict[str, object]]:
    from .ftir_compact import enabled, payloads
    if enabled(document):
        return payloads(document)
    from .raman_template import enabled as raman_enabled, payloads as raman_payloads
    if raman_enabled(document):
        return raman_payloads(document)
    slides: list[dict[str, object]] = [_pptx_title_payload(document)]
    if uses_posco_template(document.experiment_code):
        slides.append({"xml": _pptx_traceability_slide(document), "rels": _pptx_slide_rels(),
                       "media": [], "editing": {"kind": "traceability"}})
    common_conditions = _raman_common_conditions(document)
    if common_conditions is not None and common_conditions.table is not None:
        slides.extend(_pptx_complete_table_payloads(document, common_conditions))
    if document.section("summary") is not None or document.section("key_findings") is not None:
        slides.append(_pptx_overview_payload(document))

    media_index = 1
    for figure in document.figures:
        figure_path = Path(figure.path)
        if not figure_path.is_file() or figure_path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            continue
        suffix = ".jpg" if figure_path.suffix.lower() == ".jpeg" else figure_path.suffix.lower()
        media_name = f"image{media_index}{suffix}"
        media_index += 1
        caption_section = document.section(figure.caption_slot)
        caption = ""
        if caption_section is not None and caption_section.paragraphs:
            caption = caption_section.paragraphs[0]
        slides.append(_pptx_image_payload(document, figure, media_name, figure_path, caption))

    if any(document.section(section_id) is not None for section_id in _INSIGHT_SECTION_IDS):
        slides.append(_pptx_insights_payload(document))

    # Summary cards intentionally shorten text. Preserve the full AI interpretation
    # separately when those cards omit anything, including review caveats.
    slides.extend(_pptx_llm_detail_payloads(document))

    summarized_sections = {"summary", "key_findings", "caption", "report_traceability", *_INSIGHT_SECTION_IDS}
    for section in document.sections:
        if section.section_id in summarized_sections or (section is common_conditions and section.table is not None):
            continue
        if section.table is not None:
            if document.section("report_transfer") is not None or section.section_id in {"raman_peaks", "raman_ratios"}:
                slides.extend(_pptx_complete_table_payloads(document, section))
            else:
                slides.append(_pptx_table_payload(document, section))
        else:
            if document.section("report_transfer") is not None:
                lines = [part for line in _section_lines(section) for part in textwrap.wrap(
                    _report_readable_text(line), width=40, break_on_hyphens=False)]
                for start in range(0, max(1, len(lines)), 8):
                    slides.append(_pptx_text_payload(document, section.heading, lines[start:start + 8], section_id=section.section_id))
            else:
                slides.append(_pptx_text_payload(document, section.heading, _section_lines(section)[:10], section_id=section.section_id))
    return slides


def _pptx_complete_table_payloads(document, section):
    """Paginate analyst content instead of truncating rows or cell endings."""
    if section.section_id in {"raman_peaks", "raman_ratios"} or section.section_id.endswith(("-raman_peaks", "-raman_ratios")):
        yield from _pptx_raman_table_payloads(document, section)
        return
    table = section.table
    is_common = section is _raman_common_conditions(document)
    column_map = list(range(len(table.columns)))
    if is_common and table.columns == ["대상", "항목", "값"] and all(row[0] == "공통" for row in table.rows):
        # The heading establishes the common scope; use the space for readable labels.
        table = replace(table, columns=["항목", "값"], rows=[row[1:] for row in table.rows],
                        merge_columns=[], alignments=["left", "left"], column_widths=[0.45, 0.55])
        column_map = [1, 2]
    page_size = 10 if is_common else 9
    widths = _table_column_widths(table, 68)
    rows, row_map = [], []
    for source_row, row in enumerate(_normalized_table_rows(table)):
        cells = [[part for line in str(cell).splitlines() for part in textwrap.wrap(
            _report_readable_text(line), width=max(6, int(widths[i])), break_on_hyphens=False)] or [""]
            for i, cell in enumerate(row)]
        rows.extend([[cell[n] if n < len(cell) else "" for cell in cells]
                     for n in range(max(map(len, cells)))])
        row_map.extend([source_row] * max(map(len, cells)))
    for start in range(0, max(1, len(rows)), page_size):
        page = replace(table, rows=rows[start:start + page_size], merge_columns=[])
        heading = section.heading + (f" · {start // page_size + 1}" if len(rows) > page_size else "")
        yield _pptx_table_payload(document, replace(section, heading=heading, table=page),
                                  row_map=row_map[start:start + page_size], column_map=column_map)


def _raman_table_row_height(row):
    return max(396240, max(len(str(cell).splitlines()) or 1 for cell in row) * 200000 + 137160)


def _pptx_raman_table_payloads(document, section):
    """Keep a peak/pair in one row, including multi-line names and positions."""
    table = section.table
    widths = _table_column_widths(table, 68)
    rows = []
    for source_row, row in enumerate(_normalized_table_rows(table)):
        cells = [[part for line in str(cell).splitlines() for part in textwrap.wrap(
            _report_readable_text(line), width=max(6, int(widths[i])), break_on_hyphens=False)] or [""]
            for i, cell in enumerate(row)]
        # Very long analyst edits continue without losing the shorter identifying cells.
        for start in range(0, max(map(len, cells)), 6):
            rows.append((source_row, ["\n".join(cell[start:start + 6] if len(cell) > start else cell[:6])
                         for cell in cells]))
    pages, page, used = [], [], 548640
    for source_row, row in rows:
        height = _raman_table_row_height(row)
        if page and (used + height > 4663440 or len(page) == 9):
            pages.append(page)
            page, used = [], 548640
        page.append((source_row, row))
        used += height
    if page or not pages:
        pages.append(page)
    for index, page in enumerate(pages):
        heading = section.heading + (f" · {index + 1}" if len(pages) > 1 else "")
        yield _pptx_table_payload(document, replace(section, heading=heading,
                                  table=replace(table, rows=[row for _, row in page], merge_columns=[])),
                                  row_map=[source_row for source_row, _ in page])


def _pptx_llm_detail_payloads(document: ReportDocument) -> list[dict[str, object]]:
    if document.section("report_transfer") is None and document.experiment_code.upper() not in {"FTIR", "FT-IR", "IR", "RAMAN", "RIN", "RIN-RAMAN"}:
        return []
    slides = []
    for section_id in ("summary", "key_findings", "interpretation", "qc_notes", "narrative", "caption"):
        section = document.section(section_id)
        if section is None or section.source not in {"llm", "user"}:
            continue
        original = _section_lines(section)
        if section_id == "summary":
            shown = _overview_pptx_lines(_section_text_lines(section, max_items=4), max_items=3, max_chars=92)
        elif section_id == "key_findings":
            shown = _overview_pptx_lines(_section_text_lines(section, max_items=5), max_items=4, max_chars=86)
        else:
            shown = _short_pptx_lines(_section_text_lines(section, max_items=3), max_items=2, max_chars=105)
        if "".join("".join(original).split()) == "".join("".join(shown).split()):
            continue
        # Bounded lines/pages prevent text overflow without discarding the ending.
        lines = [part for line in original for part in textwrap.wrap(
            _report_readable_text(line), width=40, break_on_hyphens=False)]
        for start in range(0, len(lines), 8):
            suffix = f" · {start // 8 + 1}" if len(lines) > 8 else ""
            slides.append(_pptx_text_payload(document, section.heading + " · 전문" + suffix, lines[start:start + 8], section_id=section_id))
    return slides


def _pptx_title_payload(document: ReportDocument) -> dict[str, object]:
    if uses_posco_template(document.experiment_code):
        from ahn.report_branding import ASSET_DIR
        from ahn.report_cover import SUPPLIED_COVER_MEDIA
        rels = _pptx_slide_rels(SUPPLIED_COVER_MEDIA).replace('</Relationships>',
            '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
            f'Target="../media/{LOGO_NAME}"/></Relationships>')
        return {"xml": _pptx_title_slide(document), "rels": rels,
                "media": [(SUPPLIED_COVER_MEDIA, ASSET_DIR / SUPPLIED_COVER_MEDIA)], "editing": {"kind": "title"}}
    return {"xml": _pptx_title_slide(document), "rels": _pptx_slide_rels(), "media": [], "editing": {"kind": "title"}}


def _pptx_overview_payload(document: ReportDocument) -> dict[str, object]:
    return {"xml": _pptx_overview_slide(document), "rels": _pptx_slide_rels(), "media": [], "editing": {"kind": "overview"}}


def _pptx_insights_payload(document: ReportDocument) -> dict[str, object]:
    return {"xml": _pptx_insights_slide(document), "rels": _pptx_slide_rels(), "media": [], "editing": {"kind": "insights"}}


def _pptx_text_payload(
    document: ReportDocument,
    title: str,
    lines: list[str],
    *, section_id: str | None = None,
) -> dict[str, object]:
    return {"xml": _pptx_text_slide(document, title, lines), "rels": _pptx_slide_rels(), "media": [],
            "editing": {"kind": "text", "sectionId": section_id}}


def _pptx_table_payload(document: ReportDocument, section: ReportSection, *, row_map=None, column_map=None) -> dict[str, object]:
    return {"xml": _pptx_table_slide(document, section), "rels": _pptx_slide_rels(), "media": [],
            "editing": {"kind": "table", "sectionId": section.section_id,
                        "rows": row_map if row_map is not None else list(range(len(section.table.rows))) if section.table else [],
                        "columns": column_map if column_map is not None else list(range(len(section.table.columns))) if section.table else []}}


def _pptx_image_payload(
    document: ReportDocument,
    figure: ReportFigure,
    media_name: str,
    media_path: Path,
    caption: str,
) -> dict[str, object]:
    lines = [caption] if caption else []
    return {
        "xml": _pptx_image_slide(document, figure.title, media_name, lines,
                                 image_size=ImageReader(str(media_path)).getSize()),
        "rels": _pptx_slide_rels(media_name),
        "media": [(media_name, media_path)],
        "editing": {"kind": "image", "sectionId": figure.caption_slot, "figureId": figure.figure_id},
    }


def _pptx_body_pr(
    *,
    anchor: str = "t",
    inset: int = 91440,
) -> str:
    anchor_value = "ctr" if anchor == "mid" else anchor
    return (
        f'<a:bodyPr wrap="square" anchor="{anchor_value}" rtlCol="0" '
        f'lIns="{inset}" tIns="{inset}" rIns="{inset}" bIns="{inset}">'
        '<a:normAutofit fontScale="90000" lnSpcReduction="0"/>'
        "</a:bodyPr>"
    )


def _pptx_rpr(
    *,
    font_size: int,
    color: str = PPTX_TEXT,
    bold: bool = False,
) -> str:
    bold_attr = ' b="1"' if bold else ""
    return (
        f'<a:rPr lang="ko-KR" sz="{font_size}"{bold_attr}>'
        f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill>'
        '<a:latin typeface="Arial"/><a:ea typeface="맑은 고딕"/>'
        "</a:rPr>"
    )


def _pptx_paragraph(
    text: str,
    *,
    font_size: int = 1800,
    color: str = PPTX_TEXT,
    bold: bool = False,
    bullet: bool = False,
    line_spacing_pct: int = 125000,
    space_after_pts: int = 500,
    align: str = "left",
) -> str:
    spacing = (
        f'<a:lnSpc><a:spcPct val="{line_spacing_pct}"/></a:lnSpc>'
        f'<a:spcAft><a:spcPts val="{space_after_pts}"/></a:spcAft>'
    )
    align_value = {"center": "ctr", "right": "r"}.get(align, "l")
    bullet_pr = (
        f'<a:pPr marL="228600" indent="-171450" algn="{align_value}">{spacing}<a:buChar char="•"/></a:pPr>'
        if bullet
        else f'<a:pPr marL="0" indent="0" algn="{align_value}">{spacing}</a:pPr>'
    )
    return (
        f"<a:p>{bullet_pr}<a:r>{_pptx_rpr(font_size=font_size, color=color, bold=bold)}"
        f"<a:t>{_pptx_text(text)}</a:t></a:r></a:p>"
    )


def _pptx_text(value: object) -> str:
    return html.escape(_report_readable_text(value))


def _pptx_paragraphs(
    lines: list[str],
    *,
    font_size: int = 1800,
    color: str = PPTX_TEXT,
    bold: bool = False,
    bullet: bool = False,
    line_spacing_pct: int = 125000,
    space_after_pts: int = 500,
    align: str = "left",
) -> str:
    if not lines:
        return "<a:p/>"
    return "".join(
        _pptx_paragraph(
            line,
            font_size=font_size,
            color=color,
            bold=bold,
            bullet=bullet,
            line_spacing_pct=line_spacing_pct,
            space_after_pts=space_after_pts,
            align=align,
        )
        for line in lines
    )


def _pptx_fill(color: str | None) -> str:
    if not color:
        return "<a:noFill/>"
    return f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill>'


def _pptx_line(color: str | None = PPTX_LINE, *, width: int = 9525) -> str:
    if not color:
        return '<a:ln><a:noFill/></a:ln>'
    return (
        f'<a:ln w="{width}"><a:solidFill><a:srgbClr val="{color}"/></a:solidFill>'
        '<a:prstDash val="solid"/></a:ln>'
    )


def _pptx_shape(
    shape_id: int,
    name: str,
    *,
    x: int,
    y: int,
    cx: int,
    cy: int,
    fill: str | None = None,
    line: str | None = None,
    text: list[str] | None = None,
    font_size: int = 1600,
    color: str = PPTX_TEXT,
    bold: bool = False,
    bullet: bool = False,
    anchor: str = "t",
    inset: int = 91440,
    line_spacing_pct: int = 125000,
    space_after_pts: int = 500,
    align: str = "left",
) -> str:
    paragraphs = _pptx_paragraphs(
        text or [],
        font_size=font_size,
        color=color,
        bold=bold,
        bullet=bullet,
        line_spacing_pct=line_spacing_pct,
        space_after_pts=space_after_pts,
        align=align,
    )
    return f"""
    <p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{html.escape(name)}"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>
      <p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>{_pptx_fill(fill)}{_pptx_line(line)}</p:spPr>
      <p:txBody>{_pptx_body_pr(anchor=anchor, inset=inset)}<a:lstStyle/>{paragraphs}</p:txBody>
    </p:sp>"""


def _pptx_text_shape(
    shape_id: int,
    name: str,
    *,
    x: int,
    y: int,
    cx: int,
    cy: int,
    lines: list[str],
    font_size: int = 1600,
    color: str = PPTX_TEXT,
    bold: bool = False,
    bullet: bool = False,
    anchor: str = "t",
    inset: int = 45720,
    line_spacing_pct: int = 125000,
    space_after_pts: int = 500,
    align: str = "left",
) -> str:
    return _pptx_shape(
        shape_id,
        name,
        x=x,
        y=y,
        cx=cx,
        cy=cy,
        fill=None,
        line=None,
        text=lines,
        font_size=font_size,
        color=color,
        bold=bold,
        bullet=bullet,
        anchor=anchor,
        inset=inset,
        line_spacing_pct=line_spacing_pct,
        space_after_pts=space_after_pts,
        align=align,
    )


def _pptx_frame(
    shapes: list[str], *, background: str = PPTX_BG, document: ReportDocument | None = None,
    show_master: bool = True,
) -> str:
    if document is not None and uses_posco_template(document.experiment_code):
        background = "FFFFFF"
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld{'' if show_master else ' showMasterSp="0"'} xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:cSld><p:bg><p:bgPr>{_pptx_fill(background)}</p:bgPr></p:bg><p:spTree>
    <p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>
    {''.join(shapes)}
  </p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>
</p:sld>"""


def _pptx_header_shapes(document: ReportDocument, title: str) -> list[str]:
    if uses_posco_template(document.experiment_code):
        return [
            _pptx_posco_banner_title(document),
            _pptx_text_shape(
                3, "Slide title", x=PPTX_MARGIN_X, y=720000,
                cx=10972800, cy=280000, lines=[title], font_size=2000,
                color=PPTX_NAVY, bold=True, inset=0,
            ),
        ]
    return [
        _pptx_shape(
            2,
            "Top accent",
            x=0,
            y=0,
            cx=PPTX_SLIDE_W,
            cy=91440,
            fill=PPTX_BLUE,
            line=None,
        ),
        _pptx_text_shape(
            3,
            "Slide title",
            x=PPTX_MARGIN_X,
            y=PPTX_TITLE_Y,
            cx=8846820,
            cy=PPTX_TITLE_H,
            lines=[title],
            font_size=3400,
            color=PPTX_NAVY,
            bold=True,
            inset=0,
        ),
        _pptx_text_shape(
            4,
            "Experiment label",
            x=9850000,
            y=411480,
            cx=1737360,
            cy=365760,
            lines=[document.experiment_code],
            font_size=1600,
            color=PPTX_MUTED,
            bold=True,
            anchor="mid",
            inset=0,
        ),
    ]


def _pptx_posco_banner_title(document: ReportDocument) -> str:
    experiment = "Raman" if document.experiment_code.strip().upper() in {"RAMAN", "RIN", "RIN-RAMAN"} else "FT-IR"
    return _pptx_text_shape(
        2, "Experiment banner title", x=254000, y=160020,
        cx=8500000, cy=400050, lines=[f"{experiment} 분석 결과"],
        font_size=2000, color=PPTX_NAVY, bold=True, inset=0,
    )


def _pptx_footer_shape(document: ReportDocument, shape_id: int) -> str:
    # Spectrum previews use this same PPT. Keep only the template's RIST logo
    # at the bottom; request/completion metadata already appears in the body.
    if uses_posco_template(document.experiment_code):
        return ""
    request_number = _clean_report_meta_value(document.pk.get("requestNumber"))
    footer = " · ".join(
        item
        for item in [
            "RIST Edge Report",
            request_number,
            _document_date_metadata(document)[1],
        ]
        if item
    )
    return _pptx_text_shape(
        shape_id,
        "Footer",
        x=PPTX_MARGIN_X,
        y=PPTX_FOOTER_Y,
        cx=10972800,
        cy=274320,
        lines=[footer],
        font_size=1100,
        color=PPTX_MUTED,
        inset=0,
    )


def _pptx_traceability_slide(document: ReportDocument) -> str:
    from ahn.report_traceability import traceability_shapes
    from .traceability import values_and_refs
    experiment = "Raman" if document.experiment_code.strip().upper() in {"RAMAN", "RIN", "RIN-RAMAN"} else "FT-IR"
    return _pptx_frame([_pptx_shape(**spec) for spec in traceability_shapes(
        experiment, document.title, values_and_refs(document)[0])], document=document)


def _pptx_title_slide(document: ReportDocument) -> str:
    meta = _document_metadata(document)
    if uses_posco_template(document.experiment_code):
        from ahn.report_traceability import cover_shapes
        from ahn.report_cover import supplied_cover_picture, supplied_cover_logo
        from .traceability import values_and_refs
        experiment = "Raman" if document.experiment_code.strip().upper() in {"RAMAN", "RIN", "RIN-RAMAN"} else "FT-IR"
        shapes = [supplied_cover_picture().xml(1000, "rId2").decode("utf-8"),
                  supplied_cover_logo().xml(1001, "rId3").decode("utf-8")]
        specs = cover_shapes(experiment, document.title, values_and_refs(document)[0])
        from .ftir_compact import enabled, cover_specs
        if enabled(document):
            specs = cover_specs(document, specs)
        shapes += [_pptx_shape(**spec) for spec in specs]
        return _pptx_frame(shapes, document=document, show_master=False)
    shapes = [
        _pptx_shape(2, "Left accent", x=0, y=0, cx=365760, cy=PPTX_SLIDE_H, fill=PPTX_BLUE, line=None),
        _pptx_text_shape(
            3,
            "Report eyebrow",
            x=762000,
            y=777240,
            cx=7620000,
            cy=365760,
            lines=["분석 결과 보고서"],
            font_size=1700,
            color=PPTX_BLUE,
            bold=True,
            inset=0,
        ),
        _pptx_text_shape(
            4,
            "Report title",
            x=762000,
            y=1219200,
            cx=9753600,
            cy=1219200,
            lines=[document.title],
            font_size=5000,
            color=PPTX_NAVY,
            bold=True,
            inset=0,
        ),
        _pptx_text_shape(
            5,
            "Report subtitle",
            x=762000,
            y=2438400,
            cx=9601200,
            cy=609600,
            lines=["피크 분석 · 그래프 화면 · raw 데이터를 통합 정리"],
            font_size=2000,
            color=PPTX_MUTED,
            inset=0,
        ),
    ]
    x = 762000
    y = 3962400
    card_w = 2057400
    card_h = 822960
    gap = 152400
    for idx, (label, value) in enumerate(meta):
        row = idx // 4
        col = idx % 4
        card_x = x + col * (card_w + gap)
        card_y = y + row * (card_h + gap)
        shapes.append(
            _pptx_shape(
                10 + idx,
                f"Meta card {idx}",
                x=card_x,
                y=card_y,
                cx=card_w,
                cy=card_h,
                fill=PPTX_CARD,
                line=PPTX_LINE,
                text=[label, str(value)],
                font_size=1250,
                color=PPTX_TEXT,
                bold=False,
                inset=91440,
                line_spacing_pct=108000,
                space_after_pts=100,
            )
        )
    if uses_posco_template(document.experiment_code):
        shapes[0] = _pptx_posco_banner_title(document)
    return _pptx_frame(shapes, background=PPTX_BG, document=document)


def _sentence_lines(text: str, *, max_items: int = 5) -> list[str]:
    chunks = []
    for raw_line in text.splitlines():
        chunks.extend(
            item.strip()
            for item in re.split(r"(?<=[.!?。])\s+", raw_line.strip())
            if item.strip()
        )
    return chunks[:max_items]


def _short_pptx_lines(
    lines: list[str],
    *,
    max_items: int,
    max_chars: int = 95,
) -> list[str]:
    shortened = []
    for line in lines:
        text = " ".join(str(line).split())
        if not text:
            continue
        if len(text) > max_chars:
            text = text[: max_chars - 1].rstrip() + "…"
        shortened.append(text)
        if len(shortened) >= max_items:
            break
    return shortened


def _overview_pptx_lines(
    lines: list[str],
    *,
    max_items: int,
    max_chars: int,
) -> list[str]:
    summarized = []
    for line in lines:
        text = _overview_pptx_line(line, max_chars=max_chars)
        if not text:
            continue
        summarized.append(text)
        if len(summarized) >= max_items:
            break
    return summarized


def _overview_pptx_line(value: object, *, max_chars: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= max_chars:
        return text
    for candidate in _overview_sentence_candidates(text):
        if 12 <= len(candidate) <= max_chars:
            return candidate
    return _overview_compact_clause(text, max_chars=max_chars)


def _overview_sentence_candidates(text: str) -> list[str]:
    candidates = []
    pattern = (
        r".*?(?:[!?。]|"
        r"습니다\.|입니다\.|됩니다\.|"
        r"확인되었습니다\.|관찰되었습니다\.|시사합니다\.)"
    )
    for match in re.finditer(pattern, text):
        candidate = match.group(0).strip()
        if candidate:
            candidates.append(candidate)
    return candidates


def _overview_compact_clause(text: str, *, max_chars: int) -> str:
    window = text[:max_chars]
    separators = [
        " 또한 ",
        " 그리고 ",
        " 그러나 ",
        " 따라서 ",
        "이며",
        "이고",
        "하고",
        "하지만",
        ";",
        ",",
    ]
    cut_at = -1
    for separator in separators:
        index = window.rfind(separator)
        if index >= 18:
            cut_at = max(cut_at, index)
    if cut_at >= 18:
        text = window[:cut_at]
    else:
        words = window.split()
        text = " ".join(words[:-1] if len(words) > 1 else words)
    text = text.rstrip(" ,;·")
    text = _overview_finish_clause(text)
    if text and text[-1] not in ".!?。":
        text += "."
    return text


def _overview_finish_clause(text: str) -> str:
    replacements = [
        ("되었고", "되었습니다"),
        ("였고", "였습니다"),
        ("이고", "입니다"),
        ("이며", "입니다"),
        ("하고", "합니다"),
        ("하며", "합니다"),
        ("하지만", "합니다"),
    ]
    for source, target in replacements:
        if text.endswith(source):
            return text[: -len(source)] + target
    return text


def _section_text_lines(section: ReportSection | None, *, max_items: int = 5) -> list[str]:
    if section is None:
        return []
    lines: list[str] = []
    for paragraph in section.paragraphs:
        lines.extend(_sentence_lines(paragraph, max_items=max_items))
    lines.extend(section.bullets)
    return [line for line in lines if line][:max_items]


def _pptx_overview_slide(document: ReportDocument) -> str:
    summary_lines = _overview_pptx_lines(
        _section_text_lines(document.section("summary"), max_items=4),
        max_items=3,
        max_chars=92,
    )
    finding_lines = _overview_pptx_lines(
        _section_text_lines(document.section("key_findings"), max_items=5),
        max_items=4,
        max_chars=86,
    )
    verdict_lines = _overview_pptx_lines(
        _section_text_lines(document.section("verdict"), max_items=4),
        max_items=4,
        max_chars=86,
    )
    if not summary_lines:
        summary_lines = ["요약 문안이 제공되지 않았습니다."]
    if not finding_lines:
        finding_lines = verdict_lines or ["핵심 관찰사항이 제공되지 않았습니다."]
    shapes = _pptx_header_shapes(document, "분석 요약")
    shapes.extend(
        [
            _pptx_shape(
                10,
                "Summary card",
                x=PPTX_MARGIN_X,
                y=PPTX_CONTENT_Y,
                cx=5181600,
                cy=3261360,
                fill=PPTX_CARD,
                line=PPTX_LINE,
                text=[document.section("summary").heading if document.section("summary") else "고객 보고서용 요약"],
                font_size=1900,
                color=PPTX_NAVY,
                bold=True,
                inset=182880,
            ),
            _pptx_text_shape(
                11,
                "Summary text",
                x=792480,
                y=1737360,
                cx=4815840,
                cy=2499360,
                lines=summary_lines,
                font_size=1400,
                color=PPTX_TEXT,
                inset=0,
                line_spacing_pct=125000,
                space_after_pts=500,
            ),
            _pptx_shape(
                12,
                "Findings card",
                x=6096000,
                y=PPTX_CONTENT_Y,
                cx=5486400,
                cy=3261360,
                fill=PPTX_CARD,
                line=PPTX_LINE,
                text=[document.section("key_findings").heading if document.section("key_findings") else "핵심 관찰사항"],
                font_size=1900,
                color=PPTX_NAVY,
                bold=True,
                inset=182880,
            ),
            _pptx_text_shape(
                13,
                "Findings text",
                x=6278880,
                y=1737360,
                cx=5120640,
                cy=2499360,
                lines=finding_lines,
                font_size=1400,
                color=PPTX_TEXT,
                bullet=True,
                inset=0,
                line_spacing_pct=125000,
                space_after_pts=450,
            ),
        ]
    )
    cards = [
        ("의뢰번호", _clean_report_meta_value(document.pk.get("requestNumber")) or "Spring Boot 연동 예정", PPTX_BLUE),
        ("실험코드", _clean_report_meta_value(document.experiment_code) or "-", PPTX_GREEN),
        ("장비", _clean_report_meta_value(document.pk.get("equipmentCode")) or "실험조건 기준", PPTX_ORANGE),
    ]
    if document.section("report_transfer") is not None:
        cards = [("의뢰번호", document.pk.get("requestNumber", ""), PPTX_BLUE),
                 ("실험코드", document.pk.get("experimentCode", ""), PPTX_GREEN),
                 ("장비", document.pk.get("equipmentCode", ""), PPTX_ORANGE)]
    for idx, (label, value, color) in enumerate(cards):
        shapes.append(
            _pptx_shape(
                20 + idx,
                f"Info card {idx}",
                x=PPTX_MARGIN_X + idx * 3657600,
                y=4724400,
                cx=3352800,
                cy=1005840,
                fill=PPTX_CARD,
                line=PPTX_LINE,
                text=[label, str(value)],
                font_size=1500,
                color=PPTX_TEXT,
                inset=137160,
            )
        )
        shapes.append(
            _pptx_shape(
                30 + idx,
                f"Info accent {idx}",
                x=PPTX_MARGIN_X + idx * 3657600,
                y=4724400,
                cx=76200,
                cy=1005840,
                fill=color,
                line=None,
            )
        )
    shapes.append(_pptx_footer_shape(document, 40))
    return _pptx_frame(shapes, document=document)


def _pptx_insights_slide(document: ReportDocument) -> str:
    cards = [
        ("interpretation", "피크 해석", PPTX_BLUE),
        ("qc_notes", "품질 확인 및 검토사항", PPTX_ORANGE),
        ("narrative", "보조 설명", PPTX_GREEN),
    ]
    shapes = _pptx_header_shapes(document, "해석 및 검토사항")
    card_x = PPTX_MARGIN_X
    card_w = 10972800
    card_h = 1493520
    card_gap = 182880
    shape_id = 10
    for idx, (section_id, heading, accent) in enumerate(cards):
        section = document.section(section_id)
        if section is None:
            continue
        heading = section.heading
        y = PPTX_CONTENT_Y + idx * (card_h + card_gap)
        lines = _short_pptx_lines(
            _section_text_lines(section, max_items=3),
            max_items=2,
            max_chars=105,
        )
        if not lines:
            lines = ["해당 항목의 보고서용 문안이 없습니다."]
        shapes.extend(
            [
                _pptx_shape(
                    shape_id,
                    f"{section_id} card",
                    x=card_x,
                    y=y,
                    cx=card_w,
                    cy=card_h,
                    fill=PPTX_CARD,
                    line=PPTX_LINE,
                ),
                _pptx_shape(
                    shape_id + 1,
                    f"{section_id} accent",
                    x=card_x,
                    y=y,
                    cx=91440,
                    cy=card_h,
                    fill=accent,
                    line=None,
                ),
                _pptx_text_shape(
                    shape_id + 2,
                    f"{section_id} heading",
                    x=card_x + 274320,
                    y=y + 182880,
                    cx=2743200,
                    cy=365760,
                    lines=[heading],
                    font_size=1750,
                    color=PPTX_NAVY,
                    bold=True,
                    inset=0,
                ),
                _pptx_text_shape(
                    shape_id + 3,
                    f"{section_id} text",
                    x=card_x + 274320,
                    y=y + 594360,
                    cx=10363200,
                    cy=731520,
                    lines=lines,
                    font_size=1500,
                    color=PPTX_TEXT,
                    inset=0,
                ),
            ]
        )
        shape_id += 4
    shapes.append(_pptx_footer_shape(document, shape_id + 1))
    return _pptx_frame(shapes, document=document)


def _pptx_text_slide(document: ReportDocument, title: str, lines: list[str]) -> str:
    shapes = _pptx_header_shapes(document, title)
    display_lines = lines or ["보고서용 상세 문안이 없습니다."]
    has_bullets = any(line.startswith("- ") for line in display_lines)
    display_lines = [
        line[2:].strip() if line.startswith("- ") else line for line in display_lines
    ]
    line_count = max(1, len(display_lines))
    card_h = min(4937760, max(1371600, 822960 + line_count * 457200))
    text_h = max(822960, card_h - 640080)
    shapes.extend(
        [
            _pptx_shape(
                10,
                "Content card",
                x=PPTX_MARGIN_X,
                y=PPTX_CONTENT_Y,
                cx=10972800,
                cy=card_h,
                fill=PPTX_CARD,
                line=PPTX_LINE,
            ),
            _pptx_text_shape(
                11,
                "Content text",
                x=914400,
                y=1463040,
                cx=10363200,
                cy=text_h,
                lines=display_lines,
                font_size=1900,
                color=PPTX_TEXT,
                bullet=has_bullets,
                inset=0,
            ),
        ]
    )
    shapes.append(_pptx_footer_shape(document, 20))
    return _pptx_frame(shapes, document=document)


def _pptx_table_cell_text(value: object, *, column_index: int, column_count: int) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    if column_count >= 3 and column_index == column_count - 1:
        limit = 90
    else:
        limit = 38
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _pptx_table_slide(document: ReportDocument, section: ReportSection) -> str:
    table = section.table
    if table is None or not table.columns:
        return _pptx_text_slide(document, section.heading, _section_lines(section)[:10])
    max_rows = 10 if section.section_id == "experiment_conditions" and _raman_common_conditions(document) is not None else 9
    all_rows = _normalized_table_rows(table)
    rows = all_rows[:max_rows]
    omitted = max(0, len(all_rows) - len(rows))
    alignments = _table_column_alignments(table)
    vertical_anchor = _pptx_vertical_anchor(table)
    merge_spans, merge_covered = _table_vertical_merge_spans(
        rows,
        _valid_merge_columns(table),
    )
    shapes = _pptx_header_shapes(document, section.heading)
    x = PPTX_MARGIN_X
    y = PPTX_CONTENT_Y
    w = 10972800
    h = 4663440
    row_count = max(1, len(rows) + 1)
    row_h = min(548640, max(396240, h // min(row_count, max_rows + 1)))
    is_raman_table = section.section_id in {"raman_peaks", "raman_ratios"}
    if is_raman_table:
        row_h = 548640  # Header height; body rows retain complete multi-line cells.
    body_heights = [_raman_table_row_height(row) if is_raman_table else row_h for row in rows]
    col_count = max(1, len(table.columns))
    col_widths = [int(value) for value in _table_column_widths(table, w)]
    col_widths[-1] += w - sum(col_widths)
    # A single native DrawingML table, not independently positioned cell shapes.
    # Keep the same pagination, column proportions, fonts and source bindings.
    from .pptx_tables import table_cell, table_frame
    header_cells = []
    for col_idx, column in enumerate(table.columns):
        header_cells.append(
            table_cell(
                fill=PPTX_NAVY,
                line="FFFFFF",
                text=[str(column)],
                font_size=1500,
                color="FFFFFF",
                bold=True,
                anchor="mid",
                inset=91440,
                align="center",
            )
        )
    table_rows = [(row_h, header_cells)]
    for row_idx, row in enumerate(rows):
        fill = "FFFFFF" if row_idx % 2 == 0 else "F8FAFC"
        cells = []
        for col_idx in range(col_count):
            covered = (row_idx, col_idx) in merge_covered
            value = row[col_idx] if col_idx < len(row) else ""
            span = merge_spans.get((row_idx, col_idx), 1)
            display_value = _pptx_table_cell_text(
                value,
                column_index=col_idx,
                column_count=col_count,
            )
            if document.section("report_transfer") is not None or section.section_id in {"raman_peaks", "raman_ratios"}:
                display_value = _report_readable_text(value)
            cells.append(
                table_cell(
                    fill=fill,
                    line=PPTX_LINE,
                    text=[""] if covered else display_value.splitlines() or [""],
                    font_size=1250,
                    color=PPTX_TEXT,
                    inset=68580,
                    anchor=vertical_anchor,
                    align=_pptx_horizontal_align(alignments[col_idx]),
                    line_spacing_pct=108000,
                    space_after_pts=100,
                    row_span=span,
                    covered=covered,
                )
            )
        table_rows.append((body_heights[row_idx], cells))
    shapes.append(table_frame(10, "Report table", x, y, col_widths, table_rows))
    shape_id = 11
    if omitted:
        shapes.append(
            _pptx_text_shape(
                shape_id,
                "Table note",
                x=PPTX_MARGIN_X,
                y=y + (len(rows) + 1) * row_h + 137160,
                cx=10972800,
                cy=274320,
                lines=[f"표시는 상위 {len(rows)}개 행으로 제한했습니다. 전체 데이터는 report.html 또는 raw_data.xlsx를 확인하십시오. (생략 {omitted}행)"],
                font_size=1200,
                color=PPTX_MUTED,
                inset=0,
            )
        )
        shape_id += 1
    if section.section_id in {"raman_peaks", "raman_ratios"} and section.paragraphs:
        shapes.append(_pptx_text_shape(
            shape_id, "Table explanation", x=PPTX_MARGIN_X, y=5989320,
            cx=10972800, cy=411480, lines=section.paragraphs,
            font_size=1000, color=PPTX_MUTED, inset=0,
        ))
    shapes.append(_pptx_footer_shape(document, shape_id + 1))
    return _pptx_frame(shapes, document=document)


def _pptx_added_slide(document, title, lines, font):
    shapes = _pptx_header_shapes(document, title)
    title_lines = textwrap.wrap(title, width=42 if len(title) <= 42 else 52, break_on_hyphens=False) or [""]
    shapes = [shape for shape in shapes if 'name="Slide title"' not in shape]
    shapes.append(_pptx_text_shape(3, "Slide title", x=PPTX_MARGIN_X, y=720000,
                                   cx=10972800, cy=620000, lines=title_lines,
                                   font_size=2000 if len(title) <= 42 else 1600,
                                   color=PPTX_NAVY, bold=True, inset=0))
    shapes.append(_pptx_shape(10, "Content card", x=PPTX_MARGIN_X, y=1463040,
                              cx=10972800, cy=4389120, fill=PPTX_CARD, line=PPTX_LINE))
    shapes.append(_pptx_text_shape(11, "Content text", x=914400, y=1645920,
                                   cx=10363200, cy=4053840, lines=lines, font_size=font,
                                   color=PPTX_TEXT, inset=0))
    shapes.append(_pptx_footer_shape(document, 20))
    return _pptx_frame(shapes, document=document)


def _pptx_image_slide(
    document: ReportDocument,
    title: str,
    media_name: str,
    lines: list[str],
    *, image_size: tuple[int, int] | None = None,
) -> str:
    shapes = _pptx_header_shapes(document, title)
    shapes.append(
        _pptx_shape(
            10,
            "Image frame",
            x=PPTX_MARGIN_X,
            y=1036320,
            cx=10972800,
            cy=4572000,
            fill=PPTX_CARD,
            line=PPTX_LINE,
        )
    )
    # Contain the complete canvas, including axes/legend, without stretching it
    # to the fixed slide frame. PDF uses the same aspect-preserving placement.
    image_x, image_y, image_cx, image_cy = 701040, 1127760, 10789920, 4389120
    if image_size and image_size[0] > 0 and image_size[1] > 0:
        scale = min(image_cx / image_size[0], image_cy / image_size[1])
        fitted_cx, fitted_cy = round(image_size[0] * scale), round(image_size[1] * scale)
        image_x += (image_cx - fitted_cx) // 2
        image_y += (image_cy - fitted_cy) // 2
        image_cx, image_cy = fitted_cx, fitted_cy
    image = f"""
    <p:pic><p:nvPicPr><p:cNvPr id="11" name="{html.escape(media_name)}"/><p:cNvPicPr><a:picLocks noChangeAspect="1"/></p:cNvPicPr><p:nvPr/></p:nvPicPr>
      <p:blipFill><a:blip r:embed="rId2"/><a:stretch><a:fillRect/></a:stretch></p:blipFill>
      <p:spPr><a:xfrm><a:off x="{image_x}" y="{image_y}"/><a:ext cx="{image_cx}" cy="{image_cy}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>{_pptx_line(PPTX_LINE)}</p:spPr>
    </p:pic>"""
    shapes.append(image)
    if lines:
        shapes.append(
            _pptx_shape(
                12,
                "Caption card",
                x=PPTX_MARGIN_X,
                y=5745480,
                cx=10972800,
                cy=548640,
                fill=PPTX_CARD,
                line=PPTX_LINE,
                text=lines[:2],
                font_size=1600,
                color=PPTX_TEXT,
                inset=137160,
            )
        )
    shapes.append(_pptx_footer_shape(document, 20))
    return _pptx_frame(shapes, document=document)


def _pptx_content_types(slide_count: int) -> str:
    slides = "".join(
        f'<Override PartName="/ppt/slides/slide{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        for i in range(1, slide_count + 1)
    )
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Default Extension="png" ContentType="image/png"/>
  <Default Extension="jpg" ContentType="image/jpeg"/>
  <Default Extension="jpeg" ContentType="image/jpeg"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
  <Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>
  <Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>
  <Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>
  <Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>
  {slides}
</Types>"""


def _pptx_root_rels() -> str:
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>"""


def _pptx_core_properties(document: ReportDocument) -> str:
    title = html.escape(document.title)
    created = html.escape(document.generated_at or "2026-06-30T00:00:00Z")
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" xmlns:dcmitype="http://purl.org/dc/dcmitype/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <dc:title>{title}</dc:title>
  <dc:creator>RIST Edge</dc:creator>
  <cp:lastModifiedBy>RIST Edge</cp:lastModifiedBy>
  <dcterms:created xsi:type="dcterms:W3CDTF">{created}</dcterms:created>
  <dcterms:modified xsi:type="dcterms:W3CDTF">{created}</dcterms:modified>
</cp:coreProperties>"""


def _pptx_app_properties(slide_count: int) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">
  <Application>RIST Edge</Application>
  <PresentationFormat>On-screen Show (16:9)</PresentationFormat>
  <Slides>{slide_count}</Slides>
  <Company>RIST</Company>
  <AppVersion>16.0000</AppVersion>
</Properties>"""


def _pptx_presentation(slide_count: int, *, size=(PPTX_SLIDE_W, PPTX_SLIDE_H)) -> str:
    slide_ids = "".join(f'<p:sldId id="{255 + i}" r:id="rId{i}"/>' for i in range(1, slide_count + 1))
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId{slide_count + 1}"/></p:sldMasterIdLst>
  <p:sldIdLst>{slide_ids}</p:sldIdLst>
  <p:sldSz cx="{size[0]}" cy="{size[1]}" type="{'screen16x9' if size == (PPTX_SLIDE_W, PPTX_SLIDE_H) else 'custom'}"/>
  <p:notesSz cx="6858000" cy="9144000"/>
</p:presentation>"""


def _pptx_presentation_rels(slide_count: int) -> str:
    rels = [
        f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide{i}.xml"/>'
        for i in range(1, slide_count + 1)
    ]
    rels.append(
        f'<Relationship Id="rId{slide_count + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>'
    )
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{''.join(rels)}</Relationships>"""


def _pptx_slide_rels(media_name: str | None = None) -> str:
    media_rel = ""
    if media_name:
        media_rel = (
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
            f'Target="../media/{html.escape(media_name)}"/>'
        )
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>
  """ + media_rel + """
</Relationships>"""


def _pptx_empty_master() -> str:
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr></p:spTree></p:cSld>
  <p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>
  <p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>
  <p:txStyles><p:titleStyle/><p:bodyStyle/><p:otherStyle/></p:txStyles>
</p:sldMaster>"""


def _pptx_master_rels() -> str:
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/>
</Relationships>"""


def _pptx_empty_layout() -> str:
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" type="blank" preserve="1">
  <p:cSld name="Blank"><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr></p:spTree></p:cSld>
  <p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>
</p:sldLayout>"""


def _pptx_layout_rels() -> str:
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/>
</Relationships>"""


def _pptx_theme() -> str:
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="RIST">
  <a:themeElements>
    <a:clrScheme name="RIST">
      <a:dk1><a:srgbClr val="1F2933"/></a:dk1>
      <a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>
      <a:dk2><a:srgbClr val="334E68"/></a:dk2>
      <a:lt2><a:srgbClr val="F0F4F8"/></a:lt2>
      <a:accent1><a:srgbClr val="2F80ED"/></a:accent1>
      <a:accent2><a:srgbClr val="27AE60"/></a:accent2>
      <a:accent3><a:srgbClr val="F2994A"/></a:accent3>
      <a:accent4><a:srgbClr val="9B51E0"/></a:accent4>
      <a:accent5><a:srgbClr val="EB5757"/></a:accent5>
      <a:accent6><a:srgbClr val="56CCF2"/></a:accent6>
      <a:hlink><a:srgbClr val="2F80ED"/></a:hlink>
      <a:folHlink><a:srgbClr val="9B51E0"/></a:folHlink>
    </a:clrScheme>
    <a:fontScheme name="RIST">
      <a:majorFont><a:latin typeface="Arial"/><a:ea typeface="맑은 고딕"/><a:cs typeface=""/></a:majorFont>
      <a:minorFont><a:latin typeface="Arial"/><a:ea typeface="맑은 고딕"/><a:cs typeface=""/></a:minorFont>
    </a:fontScheme>
    <a:fmtScheme name="RIST">
      <a:fillStyleLst>
        <a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
        <a:gradFill rotWithShape="1"><a:gsLst><a:gs pos="0"><a:schemeClr val="phClr"/></a:gs><a:gs pos="100000"><a:schemeClr val="phClr"><a:tint val="50000"/></a:schemeClr></a:gs></a:gsLst><a:lin ang="5400000" scaled="0"/></a:gradFill>
        <a:solidFill><a:schemeClr val="phClr"><a:tint val="75000"/></a:schemeClr></a:solidFill>
      </a:fillStyleLst>
      <a:lnStyleLst>
        <a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:prstDash val="solid"/></a:ln>
        <a:ln w="25400" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:prstDash val="solid"/></a:ln>
        <a:ln w="38100" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:prstDash val="solid"/></a:ln>
      </a:lnStyleLst>
      <a:effectStyleLst>
        <a:effectStyle><a:effectLst/></a:effectStyle>
        <a:effectStyle><a:effectLst/></a:effectStyle>
        <a:effectStyle><a:effectLst/></a:effectStyle>
      </a:effectStyleLst>
      <a:bgFillStyleLst>
        <a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
        <a:solidFill><a:schemeClr val="phClr"><a:tint val="95000"/></a:schemeClr></a:solidFill>
        <a:solidFill><a:schemeClr val="phClr"><a:tint val="85000"/></a:schemeClr></a:solidFill>
      </a:bgFillStyleLst>
    </a:fmtScheme>
  </a:themeElements>
  <a:objectDefaults/>
  <a:extraClrSchemeLst/>
</a:theme>"""
