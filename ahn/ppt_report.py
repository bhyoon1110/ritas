"""PowerPoint report builder for AHN TEM/STEM/EDS/coating-layer analysis."""

from __future__ import annotations

import hashlib
from io import BytesIO
import re
import tempfile
import xml.etree.ElementTree as ET
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable
from zipfile import ZipFile

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps, ImageStat

from .docx_extract import DocxImage, extract_docx
from .eds_map import MapGroup, split_map_groups
from .report_branding import brand_assets, brand_pictures
from .report_cover import COVER_NAME, shape_xml, supplied_cover_asset, supplied_cover_picture, supplied_cover_logo


def _require_pptx():
    try:
        from pptx import Presentation
        from pptx.dml.color import RGBColor
        from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
        from pptx.util import Inches, Pt
    except Exception as exc:  # pragma: no cover - depends on runtime packaging.
        raise RuntimeError(
            "AHN PPT 보고서를 생성하려면 python-pptx 패키지가 필요합니다."
        ) from exc
    return Presentation, RGBColor, PP_ALIGN, MSO_ANCHOR, Inches, Pt


Presentation, RGBColor, PP_ALIGN, MSO_ANCHOR, Inches, Pt = _require_pptx()

SLIDE_W = Inches(13.333)
SLIDE_H = Inches(7.5)
NAVY = RGBColor(31, 55, 87)
BLUE = RGBColor(47, 125, 211)
LIGHT_GRAY = RGBColor(245, 247, 250)
GRID_LINE = RGBColor(210, 220, 232)
TEXT = RGBColor(30, 47, 70)
TEMPLATE_PATH = Path(__file__).resolve().parent / "resources" / "templates" / "ahn_tem_template.pptx"
EMU_PER_INCH = 914400
PICTURE_SHAPE_TYPE = 13
TABLE_SHAPE_TYPE = 19
CAPTION_GAP = Inches(0.06)
CAPTION_HEIGHT = Inches(0.28)
CAPTION_FONT_SIZE = 9
COATING_TABLE_DPI = 220
COATING_TABLE_HEADER_RGB = (31, 55, 87)
COATING_TABLE_TEXT_RGB = (30, 47, 70)
COATING_TABLE_GRID_RGB = (0, 0, 0)
COATING_TABLE_BG_RGB = (255, 255, 255)
COATING_TABLE_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/Library/Fonts/AppleGothic.ttf",
    "/System/Library/Fonts/AppleSDGothicNeo.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
)
XLSX_NS = {
    "x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}
TEMPLATE_SLIDES = {
    "tem": 0,
    "stem": 5,
    "stem_bf": 6,
    "eds_map": 7,
    "eds_line_first": 9,
    "eds_line_page": 10,
    "eds_table": 16,
    "coating_images": 19,
    "coating": 20,
}


def _chunks(items: list[Any], size: int) -> Iterable[list[Any]]:
    for index in range(0, len(items), size):
        yield items[index:index + size]


def _path(input_root: Path, relative: str) -> Path:
    return input_root / relative


def _new_slide(prs):
    return prs.slides.add_slide(prs.slide_layouts[6])


def _remove_shape(shape) -> None:
    shape.element.getparent().remove(shape.element)


def _clear_slides(prs) -> None:
    slide_id_list = prs.slides._sldIdLst
    for slide_id in list(slide_id_list):
        prs.part.drop_rel(slide_id.rId)
        slide_id_list.remove(slide_id)


def _shape_text(shape) -> str:
    if not getattr(shape, "has_text_frame", False):
        return ""
    return " ".join(shape.text.split())


def _shape_bounds(shape) -> tuple[int, int, int, int]:
    return int(shape.left), int(shape.top), int(shape.width), int(shape.height)


def _slot_row_bucket(top: int) -> int:
    top_inches = top / EMU_PER_INCH
    return int((top_inches + 0.35) / 0.75)


def _sort_slots(slots: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
    return sorted(slots, key=lambda slot: (_slot_row_bucket(slot[1]), slot[0]))


def _natural_key(value: str | Path) -> list[Any]:
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", str(value))]


def _magnification_sort_value(value: str) -> float:
    match = re.search(r"x?\s*(\d+(?:\.\d+)?)\s*([kKmM]?)", str(value or ""))
    if not match:
        return float("inf")
    scale = 1.0
    suffix = match.group(2).lower()
    if suffix == "k":
        scale = 1_000.0
    elif suffix == "m":
        scale = 1_000_000.0
    return float(match.group(1)) * scale


def _image_sort_key(item: dict[str, Any]) -> tuple[float, int, list[Any]]:
    sequence = item.get("sequence")
    sequence_value = sequence if isinstance(sequence, int) else 1_000_000_000
    return (
        _magnification_sort_value(str(item.get("magnification") or "")),
        sequence_value,
        _natural_key(str(item.get("file_name") or item.get("path") or "")),
    )


def _sort_image_items_for_report(image_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(image_items, key=_image_sort_key)


def _fit_slot_to_canvas(slot: tuple[int, int, int, int], slide_width: int, slide_height: int) -> tuple[int, int, int, int]:
    left, top, width, height = slot
    margin = Inches(0.08)
    right = min(left + width, slide_width - margin)
    bottom = min(top + height, slide_height - margin)
    left = max(left, margin)
    top = max(top, margin)
    return left, top, max(1, right - left), max(1, bottom - top)


class AhnTemplate:
    def __init__(self, path: Path):
        self.path = path
        self.source = Presentation(path)
        self.output = Presentation(path)
        _strip_layout_footer(self.output)
        _apply_report_branding(self.output)
        _clear_slides(self.output)

    def source_slide(self, key: str):
        return self.source.slides[TEMPLATE_SLIDES[key]]

    def picture_slots(self, key: str) -> list[tuple[int, int, int, int]]:
        return _sort_slots(
            [
                _fit_slot_to_canvas(_shape_bounds(shape), self.output.slide_width, self.output.slide_height)
                for shape in self.source_slide(key).shapes
                if shape.shape_type == PICTURE_SHAPE_TYPE
            ]
        )

    def label_slots(self, key: str) -> list[tuple[int, int, int, int]]:
        return _sort_slots(
            [
                _shape_bounds(shape)
                for shape in self.source_slide(key).shapes
                if getattr(shape, "has_text_frame", False)
                and _shape_text(shape).startswith("[")
                and _shape_text(shape).endswith("]")
            ]
        )

    def table_slots(self, key: str) -> list[tuple[int, int, int, int]]:
        return _sort_slots(
            [
                _shape_bounds(shape)
                for shape in self.source_slide(key).shapes
                if shape.shape_type == TABLE_SHAPE_TYPE
            ]
        )

    def new_slide(self, key: str, title: str):
        slide = self.output.slides.add_slide(self.output.slide_layouts[0])
        for shape in list(slide.shapes):
            _remove_shape(shape)

        for shape in self.source_slide(key).shapes:
            slide.shapes._spTree.insert_element_before(deepcopy(shape.element), "p:extLst")

        _strip_template_payload(slide, key)
        _replace_template_title(slide, title)
        # The new source banner is light on the left. The old TEM template
        # used white title text, which would disappear against this artwork.
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False) and 0 <= shape.top < Inches(0.7):
                for paragraph in shape.text_frame.paragraphs:
                    for run in paragraph.runs:
                        run.font.color.rgb = NAVY
        return slide


def _strip_layout_footer(prs) -> None:
    for layout in prs.slide_layouts:
        for shape in list(layout.shapes):
            text = _shape_text(shape)
            if "‹#›" in text or "<#>" in text or ("/ 22" in text and shape.top > Inches(6.5)):
                _remove_shape(shape)


def _apply_report_branding(prs) -> None:
    """Replace only layout decorations; leave all TEM content slots unchanged."""
    from pptx.oxml import parse_xml

    assets = brand_assets()
    for layout in prs.slide_layouts:
        for shape in list(layout.shapes):
            # The bundled TEM layout contains one cropped banner and no body
            # images. Never remove arbitrary pictures belonging to a user slide.
            if shape.name in {"POSCO background", "RIST logo"} or (
                shape.shape_type == PICTURE_SHAPE_TYPE and shape.top <= 0
                and shape.width >= prs.slide_width and shape.height <= Inches(0.8)
            ):
                _remove_shape(shape)
        next_id = max((int(node.get("id")) for node in layout.element.xpath(".//p:cNvPr")), default=1) + 1
        for picture in brand_pictures(prs.slide_width, prs.slide_height):
            _, rid = layout.part.get_or_add_image_part(BytesIO(assets[picture.media]))
            layout.shapes._spTree.insert_element_before(parse_xml(picture.xml(next_id, rid)), "p:extLst")
            next_id += 1


def _strip_template_payload(slide, key: str) -> None:
    for shape in list(slide.shapes):
        text = _shape_text(shape)
        if shape.shape_type == PICTURE_SHAPE_TYPE:
            _remove_shape(shape)
            continue
        if getattr(shape, "has_text_frame", False) and text.startswith("[") and text.endswith("]"):
            _remove_shape(shape)
            continue
        if shape.shape_type == TABLE_SHAPE_TYPE:
            if key == "coating" and shape.left < Inches(7.8):
                continue
            _remove_shape(shape)


def _replace_template_title(slide, title: str) -> None:
    title_text = f"■ {title}"
    for shape in slide.shapes:
        if not getattr(shape, "has_text_frame", False):
            continue
        if _shape_text(shape).startswith("■"):
            shape.left = Inches(0.2)
            shape.width = Inches(10.35)
            frame = shape.text_frame
            frame.clear()
            para = frame.paragraphs[0]
            run = para.add_run()
            run.text = title_text
            _set_run(run, size=16, bold=True, color=TEXT)
            return
    _add_text(slide, title_text, Inches(0.09), Inches(0.76), Inches(10.66), Inches(0.45), size=16, bold=True)


def _set_run(run, *, size: int, bold: bool = False, color=TEXT) -> None:
    run.font.name = "Malgun Gothic"
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = color


def _add_text(
    slide,
    text: str,
    left,
    top,
    width,
    height,
    *,
    size: int = 14,
    bold: bool = False,
    color=TEXT,
    align=None,
):
    box = slide.shapes.add_textbox(left, top, width, height)
    frame = box.text_frame
    frame.clear()
    frame.margin_left = Inches(0.04)
    frame.margin_right = Inches(0.04)
    frame.margin_top = Inches(0.02)
    frame.margin_bottom = Inches(0.02)
    para = frame.paragraphs[0]
    if align is not None:
        para.alignment = align
    run = para.add_run()
    run.text = text
    _set_run(run, size=size, bold=bold, color=color)
    return box


def _add_header(slide, section_title: str) -> None:
    _add_text(
        slide,
        "TEM 분석 결과",
        Inches(0.25),
        Inches(0.18),
        Inches(2.5),
        Inches(0.35),
        size=15,
        bold=True,
        color=NAVY,
    )
    _add_text(
        slide,
        f"■ {section_title}",
        Inches(0.35),
        Inches(0.80),
        Inches(9.6),
        Inches(0.42),
        size=16,
        bold=True,
        color=NAVY,
    )
    line = slide.shapes.add_shape(1, Inches(0.35), Inches(1.24), Inches(12.55), Inches(0.02))
    line.fill.solid()
    line.fill.fore_color.rgb = BLUE
    line.line.color.rgb = BLUE


def _image_background_color(image: Image.Image) -> tuple[int, int, int] | None:
    width, height = image.size
    patch = max(2, min(width, height) // 50)
    corners = (
        (0, 0, patch, patch),
        (width - patch, 0, width, patch),
        (0, height - patch, patch, height),
        (width - patch, height - patch, width, height),
    )
    medians = [tuple(int(value) for value in ImageStat.Stat(image.crop(box)).median[:3]) for box in corners]
    if any(min(color) < 235 for color in medians):
        return None
    if any(max(color[channel] for color in medians) - min(color[channel] for color in medians) > 18 for channel in range(3)):
        return None
    return tuple(round(sum(color[channel] for color in medians) / len(medians)) for channel in range(3))


def _projection_content_bounds(mask: Image.Image, *, horizontal: bool) -> tuple[int, int] | None:
    length = mask.width if horizontal else mask.height
    projection_size = (length, 1) if horizontal else (1, length)
    projection = mask.resize(projection_size, Image.Resampling.BOX)
    flattened_data = getattr(projection, "get_flattened_data", projection.getdata)
    values = list(flattened_data())
    active = [index for index, value in enumerate(values) if value >= 2]
    if not active:
        return None
    return active[0], active[-1] + 1


def _image_content_bounds(image: Image.Image) -> tuple[int, int, int, int]:
    """Return visible content bounds while retaining labels, axes, legends, and scale bars."""
    source_width, source_height = image.size
    if source_width <= 0 or source_height <= 0:
        return 0, 0, source_width, source_height

    preview = image.convert("RGB")
    preview.thumbnail((1000, 1000), Image.Resampling.LANCZOS)
    background_color = _image_background_color(preview)
    if background_color is None:
        return 0, 0, source_width, source_height

    background = Image.new("RGB", preview.size, background_color)
    difference = ImageChops.difference(preview, background).convert("L")
    mask = difference.point(lambda value: 255 if value >= 18 else 0, mode="L")
    horizontal = _projection_content_bounds(mask, horizontal=True)
    vertical = _projection_content_bounds(mask, horizontal=False)
    if horizontal is None or vertical is None:
        return 0, 0, source_width, source_height

    left, right = horizontal
    top, bottom = vertical
    width, height = preview.size
    padding_x = max(2, int((right - left) * 0.018))
    padding_y = max(2, int((bottom - top) * 0.018))
    left = max(0, left - padding_x)
    right = min(width, right + padding_x)
    top = max(0, top - padding_y)
    bottom = min(height, bottom + padding_y)

    if left <= int(width * 0.025):
        left = 0
    if right >= int(width * 0.975):
        right = width
    if top <= int(height * 0.025):
        top = 0
    if bottom >= int(height * 0.975):
        bottom = height
    if (right - left) / width < 0.22:
        left, right = 0, width
    if (bottom - top) / height < 0.22:
        top, bottom = 0, height

    return (
        int(left * source_width / width),
        int(top * source_height / height),
        int(right * source_width / width),
        int(bottom * source_height / height),
    )


def _convert_image(path: Path, tmp_dir: Path) -> Path:
    cache_dir = tmp_dir / "converted-images"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_key = f"content-trim-v2:{path.resolve()}"
    digest = hashlib.sha1(cache_key.encode("utf-8")).hexdigest()[:16]
    target = cache_dir / f"{digest}.jpg"
    if target.exists():
        return target
    with Image.open(path) as image:
        image = ImageOps.exif_transpose(image)
        if image.mode == "RGBA":
            background = Image.new("RGB", image.size, (255, 255, 255))
            background.paste(image, mask=image.getchannel("A"))
            image = background
        elif image.mode != "RGB":
            image = image.convert("RGB")
        bounds = _image_content_bounds(image)
        if bounds != (0, 0, image.width, image.height):
            image = image.crop(bounds)
        image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
        image.save(target, format="JPEG", quality=90, optimize=True)
    return target


def _image_size(path: Path) -> tuple[int, int]:
    with Image.open(path) as image:
        return image.size


def _image_aspect(path: Path) -> float:
    width, height = _image_size(path)
    if height <= 0:
        return 0.0
    return width / height


def _add_fit_converted_picture(slide, converted: Path, left, top, width, height):
    image_w, image_h = _image_size(converted)
    if image_w <= 0 or image_h <= 0:
        return None
    scale = min(width / image_w, height / image_h)
    pic_w = int(image_w * scale)
    pic_h = int(image_h * scale)
    pic_left = int(left + (width - pic_w) / 2)
    pic_top = int(top + (height - pic_h) / 2)
    return slide.shapes.add_picture(str(converted), pic_left, pic_top, width=pic_w, height=pic_h)


def _add_fit_picture(slide, path: Path, left, top, width, height, tmp_dir: Path):
    return _add_fit_converted_picture(slide, _convert_image(path, tmp_dir), left, top, width, height)


def _add_eds_anchor_picture(slide, path: Path, left, top, width, height, tmp_dir: Path):
    converted = _convert_image(path, tmp_dir)
    return _add_fit_converted_picture(slide, converted, left, top, width, height)


def _add_cover_picture(slide, path: Path, left, top, width, height, tmp_dir: Path):
    """Fill a fixed slot while preserving aspect ratio and cropping centrally."""
    converted = _convert_image(path, tmp_dir)
    image_w, image_h = _image_size(converted)
    if image_w <= 0 or image_h <= 0 or width <= 0 or height <= 0:
        return None
    picture = slide.shapes.add_picture(str(converted), left, top, width=width, height=height)
    image_aspect = image_w / image_h
    slot_aspect = width / height
    if image_aspect > slot_aspect:
        visible_fraction = slot_aspect / image_aspect
        crop = max(0.0, (1.0 - visible_fraction) / 2.0)
        picture.crop_left = crop
        picture.crop_right = crop
    elif image_aspect < slot_aspect:
        visible_fraction = image_aspect / slot_aspect
        crop = max(0.0, (1.0 - visible_fraction) / 2.0)
        picture.crop_top = crop
        picture.crop_bottom = crop
    return picture


def _caption_slot_for_image(slot: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    return (slot[0], slot[1] + slot[3] + CAPTION_GAP, slot[2], CAPTION_HEIGHT)


def _add_label(slide, label: str, slot: tuple[int, int, int, int]) -> None:
    _add_text(
        slide,
        label,
        slot[0],
        slot[1],
        slot[2],
        slot[3],
        size=CAPTION_FONT_SIZE,
        bold=True,
        color=TEXT,
        align=PP_ALIGN.CENTER,
    )


def _add_template_image_items(
    slide,
    image_items: list[dict[str, Any]],
    image_slots: list[tuple[int, int, int, int]],
    label_slots: list[tuple[int, int, int, int]],
    input_root: Path,
    tmp_dir: Path,
    *,
    show_labels: bool = True,
) -> None:
    for index, item in enumerate(image_items[: len(image_slots)]):
        slot = image_slots[index]
        _add_fit_picture(slide, _path(input_root, item["path"]), *slot, tmp_dir)
        if show_labels:
            label = item.get("magnification") or Path(item["file_name"]).stem
            if label and not label.startswith("["):
                label = f"[{label}]"
            _add_label(slide, label, _caption_slot_for_image(slot))


def _add_template_paths(
    slide,
    paths: list[Path],
    image_slots: list[tuple[int, int, int, int]],
    tmp_dir: Path,
) -> None:
    for index, path in enumerate(paths[: len(image_slots)]):
        _add_fit_picture(slide, path, *image_slots[index], tmp_dir)


def _add_image_grid(
    slide,
    image_items: list[dict[str, Any]],
    input_root: Path,
    tmp_dir: Path,
    *,
    left,
    top,
    width,
    height,
    cols: int,
    rows: int,
    show_labels: bool = True,
) -> None:
    gap = Inches(0.1)
    label_h = CAPTION_HEIGHT if show_labels else 0
    cell_w = (width - gap * (cols - 1)) / cols
    cell_h = (height - gap * (rows - 1)) / rows
    for index, item in enumerate(image_items[: cols * rows]):
        col = index % cols
        row = index // cols
        cell_left = left + col * (cell_w + gap)
        cell_top = top + row * (cell_h + gap)
        image_h = cell_h - label_h
        _add_fit_picture(slide, _path(input_root, item["path"]), cell_left, cell_top, cell_w, image_h, tmp_dir)
        if not show_labels:
            continue
        label = item.get("magnification") or Path(item["file_name"]).stem
        if label and not label.startswith("["):
            label = f"[{label}]"
        _add_text(
            slide,
            label,
            cell_left,
            cell_top + image_h,
            cell_w,
            label_h,
            size=CAPTION_FONT_SIZE,
            bold=True,
            color=TEXT,
            align=PP_ALIGN.CENTER,
        )


def _add_image_grid_slides(
    prs,
    template: AhnTemplate | None,
    template_key: str,
    title: str,
    image_items: list[dict[str, Any]],
    input_root: Path,
    tmp_dir: Path,
    *,
    per_slide: int = 8,
) -> None:
    if not image_items:
        return
    sorted_items = _sort_image_items_for_report(image_items)
    for page_index, chunk in enumerate(_chunks(sorted_items, per_slide), start=1):
        suffix = f" ({page_index})" if len(image_items) > per_slide else ""
        if template:
            slide = template.new_slide(template_key, title + suffix)
            _add_image_grid(
                slide,
                chunk,
                input_root,
                tmp_dir,
                left=Inches(0.36),
                top=Inches(1.25),
                width=Inches(10.45),
                height=Inches(5.85),
                cols=4,
                rows=2,
            )
        else:
            slide = _new_slide(prs)
            _add_header(slide, title + suffix)
            _add_image_grid(
                slide,
                chunk,
                input_root,
                tmp_dir,
                left=Inches(0.65),
                top=Inches(1.25),
                width=Inches(12.0),
                height=Inches(5.95),
                cols=4,
                rows=2,
            )


def _add_table(
    slide,
    rows: list[list[str]],
    left,
    top,
    width,
    height,
    *,
    font_size: int = 9,
    column_widths: list[int] | None = None,
    alignments: list[Any] | None = None,
    draw_borders: bool = False,
    border_color: str = "1F3757",
    border_width: int = 12700,
):
    if not rows:
        return None
    cols = max(len(row) for row in rows)
    table_shape = slide.shapes.add_table(len(rows), cols, left, top, width, height)
    table = table_shape.table
    if column_widths:
        for col_index, col_width in enumerate(column_widths[:cols]):
            table.columns[col_index].width = int(col_width)
    for row_index, row in enumerate(rows):
        for col_index in range(cols):
            cell = table.cell(row_index, col_index)
            value = row[col_index] if col_index < len(row) else ""
            cell.text = str(value)
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            cell.margin_left = Inches(0.03)
            cell.margin_right = Inches(0.03)
            cell.margin_top = Inches(0.02)
            cell.margin_bottom = Inches(0.02)
            cell.text_frame.word_wrap = True
            alignment = (
                alignments[col_index]
                if alignments and col_index < len(alignments)
                else PP_ALIGN.CENTER
            )
            if row_index == 0:
                cell.fill.solid()
                cell.fill.fore_color.rgb = NAVY
                text_color = RGBColor(255, 255, 255)
            else:
                cell.fill.solid()
                cell.fill.fore_color.rgb = RGBColor(255, 255, 255)
                text_color = TEXT
            for para in cell.text_frame.paragraphs:
                para.alignment = alignment
                if not para.runs:
                    para.add_run()
                for run in para.runs:
                    _set_run(run, size=font_size, bold=row_index == 0, color=text_color)
            if draw_borders:
                _set_cell_borders(cell, color=border_color, width=border_width)
    return table_shape


def _set_cell_borders(cell, *, color: str = "1F3757", width: int = 12700) -> None:
    from pptx.oxml.ns import qn
    from pptx.oxml.xmlchemy import OxmlElement

    tc_pr = cell._tc.get_or_add_tcPr()
    for edge in ("lnL", "lnR", "lnT", "lnB"):
        existing = tc_pr.find(qn(f"a:{edge}"))
        if existing is not None:
            tc_pr.remove(existing)
        line = OxmlElement(f"a:{edge}")
        line.set("w", str(width))
        line.set("cap", "flat")
        line.set("cmpd", "sng")
        line.set("algn", "ctr")

        solid_fill = OxmlElement("a:solidFill")
        rgb = OxmlElement("a:srgbClr")
        rgb.set("val", color)
        solid_fill.append(rgb)
        line.append(solid_fill)

        dash = OxmlElement("a:prstDash")
        dash.set("val", "solid")
        line.append(dash)
        tc_pr.append(line)


def _xlsx_shared_strings(zip_file: ZipFile) -> list[str]:
    try:
        root = ET.fromstring(zip_file.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    return [
        "".join(node.text or "" for node in item.findall(".//x:t", XLSX_NS)).strip()
        for item in root.findall("x:si", XLSX_NS)
    ]


def _xlsx_sheet_paths(zip_file: ZipFile) -> list[tuple[str, str]]:
    try:
        workbook = ET.fromstring(zip_file.read("xl/workbook.xml"))
        relationships = ET.fromstring(zip_file.read("xl/_rels/workbook.xml.rels"))
    except KeyError:
        return []
    targets = {
        relationship.attrib.get("Id", ""): relationship.attrib.get("Target", "")
        for relationship in relationships.findall("rel:Relationship", XLSX_NS)
    }
    paths: list[tuple[str, str]] = []
    for sheet in workbook.findall(".//x:sheet", XLSX_NS):
        relationship_id = sheet.attrib.get(f"{{{XLSX_NS['r']}}}id", "")
        target = targets.get(relationship_id, "")
        if not target:
            continue
        if target.startswith("/"):
            path = target.lstrip("/")
        elif target.startswith("xl/"):
            path = target
        else:
            path = f"xl/{target}"
        paths.append((sheet.attrib.get("name", ""), path))
    return paths


def _xlsx_col_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    value = 0
    for letter in letters:
        value = value * 26 + ord(letter) - 64
    return max(0, value - 1)


def _format_xlsx_text(value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    try:
        numeric = float(text)
    except ValueError:
        return text
    if numeric.is_integer():
        return str(int(numeric))
    if abs(numeric) >= 1000 or 0 < abs(numeric) < 0.001:
        return f"{numeric:.3g}"
    return f"{numeric:.3f}".rstrip("0").rstrip(".")


def _xlsx_cell_text(cell: ET.Element, shared_strings: list[str]) -> str:
    if cell.attrib.get("t") == "inlineStr":
        return "".join(node.text or "" for node in cell.findall(".//x:t", XLSX_NS)).strip()
    value = cell.find("x:v", XLSX_NS)
    if value is None or value.text is None:
        return ""
    text = value.text.strip()
    if cell.attrib.get("t") == "s":
        try:
            return shared_strings[int(text)]
        except (IndexError, ValueError):
            return text
    return _format_xlsx_text(text)


def _read_xlsx_tables(path: Path, *, max_tables: int = 2, max_rows: int = 12, max_cols: int = 10) -> list[list[list[str]]]:
    tables: list[list[list[str]]] = []
    try:
        with ZipFile(path) as zip_file:
            shared_strings = _xlsx_shared_strings(zip_file)
            for _sheet_name, sheet_path in _xlsx_sheet_paths(zip_file):
                try:
                    sheet = ET.fromstring(zip_file.read(sheet_path))
                except KeyError:
                    continue
                rows: list[list[str]] = []
                for row in sheet.findall(".//x:sheetData/x:row", XLSX_NS):
                    values: list[str] = []
                    for cell in row.findall("x:c", XLSX_NS):
                        col_index = _xlsx_col_index(cell.attrib.get("r", "A1"))
                        if col_index >= max_cols:
                            continue
                        while len(values) <= col_index:
                            values.append("")
                        values[col_index] = _xlsx_cell_text(cell, shared_strings)
                    while values and not values[-1]:
                        values.pop()
                    if any(values):
                        rows.append(values)
                    if len(rows) >= max_rows:
                        break
                if len(rows) >= 2 and max(len(row) for row in rows) >= 2:
                    tables.append(rows)
                if len(tables) >= max_tables:
                    break
    except (OSError, ET.ParseError):
        return []
    return tables


def _normalize_lookup(value: str) -> str:
    return "".join(ch.lower() for ch in value if ch.isalnum())


def _matching_spreadsheet_tables(data: dict[str, Any], report: dict[str, Any], input_root: Path) -> list[list[list[str]]]:
    sample_key = _normalize_lookup(str(report.get("sample_name") or ""))
    title_key = _normalize_lookup(str(report.get("title") or ""))
    candidates: list[Path] = []
    fallback: list[Path] = []
    for item in data.get("spreadsheets") or []:
        path = _path(input_root, item.get("path", ""))
        if path.suffix.lower() != ".xlsx":
            continue
        lookup = _normalize_lookup(path.stem)
        fallback.append(path)
        if (sample_key and sample_key in lookup) or (title_key and title_key in lookup):
            candidates.append(path)
    if not candidates and len(fallback) == 1:
        candidates = fallback
    for path in candidates:
        tables = _read_xlsx_tables(path)
        if tables:
            return tables
    return []


def _eds_report_tables(data: dict[str, Any], report: dict[str, Any], input_root: Path, docx_tables: list[list[list[str]]]) -> list[list[list[str]]]:
    if docx_tables:
        return docx_tables
    return _matching_spreadsheet_tables(data, report, input_root)


def _build_tem(prs, template: AhnTemplate | None, data: dict[str, Any], input_root: Path, tmp_dir: Path) -> None:
    for sample in data.get("tem_samples") or []:
        _add_image_grid_slides(
            prs,
            template,
            "tem",
            f"TEM 이미지 분석결과 : [{sample['sample_name']}]",
            sample.get("images") or [],
            input_root,
            tmp_dir,
        )


def _build_stem(prs, template: AhnTemplate | None, data: dict[str, Any], input_root: Path, tmp_dir: Path) -> None:
    for sample in data.get("stem_samples") or []:
        if sample.get("images"):
            _add_image_grid_slides(
                prs,
                template,
                "stem",
                f"STEM 이미지 분석결과 : [{sample['sample_name']}]",
                sample.get("images") or [],
                input_root,
                tmp_dir,
            )
        if sample.get("bf_images"):
            _add_image_grid_slides(
                prs,
                template,
                "stem_bf",
                f"STEM BF 이미지 분석결과 : [{sample['sample_name']}]",
                sample.get("bf_images") or [],
                input_root,
                tmp_dir,
            )


def _eds_anchor_slot() -> tuple[int, int, int, int]:
    return Inches(0.15), Inches(1.2), Inches(4.7), Inches(5.85)


def _eds_right_slot() -> tuple[int, int, int, int]:
    return Inches(4.35), Inches(1.25), Inches(6.25), Inches(4.85)


def _eds_map_grid_slot() -> tuple[int, int, int, int]:
    return Inches(4.85), Inches(1.2), Inches(5.8), Inches(5.85)


def _eds_full_grid_slot() -> tuple[int, int, int, int]:
    return Inches(0.15), Inches(1.22), Inches(10.5), Inches(5.83)


def _eds_line_anchor_slot() -> tuple[int, int, int, int]:
    return Inches(0.15), Inches(1.2), Inches(4.7), Inches(5.85)


def _eds_line_top_slot() -> tuple[int, int, int, int]:
    return Inches(4.85), Inches(1.22), Inches(5.8), Inches(2.45)


def _eds_line_bottom_slot() -> tuple[int, int, int, int]:
    return Inches(4.85), Inches(3.7), Inches(5.8), Inches(3.35)


def _eds_table_slots(count: int, area: tuple[int, int, int, int]) -> list[tuple[int, int, int, int]]:
    left, top, width, height = area
    if count <= 1:
        return [(left, top, width, height)]
    gap = Inches(0.16)
    slot_h = int((height - gap) / 2)
    return [
        (left, top, width, slot_h),
        (left, top + slot_h + gap, width, height - slot_h - gap),
    ]


def _add_eds_anchor_image(slide, first_image: Path | None, tmp_dir: Path) -> None:
    if first_image:
        _add_eds_anchor_picture(slide, first_image, *_eds_anchor_slot(), tmp_dir)


def _add_eds_right_grid(
    slide,
    images: list[Path],
    tmp_dir: Path,
    *,
    cols: int,
    rows: int,
) -> None:
    if not images:
        return
    _add_absolute_image_grid(
        slide,
        [{"path": str(path), "file_name": path.name, "magnification": ""} for path in images],
        tmp_dir,
        *_eds_map_grid_slot(),
        cols,
        rows,
    )


def _add_eds_anchor_grid(
    slide,
    first_image: Path | None,
    images: list[Path],
    tmp_dir: Path,
    *,
    cols: int,
    rows: int,
) -> None:
    _add_eds_anchor_image(slide, first_image, tmp_dir)
    _add_eds_right_grid(slide, images, tmp_dir, cols=cols, rows=rows)


def _add_eds_line_overview(
    slide,
    first_image: Path | None,
    line_images: list[Path],
    tmp_dir: Path,
) -> None:
    if first_image:
        _add_eds_anchor_picture(slide, first_image, *_eds_line_anchor_slot(), tmp_dir)
    if line_images[:1]:
        _add_fit_picture(slide, line_images[0], *_eds_line_top_slot(), tmp_dir)
    if line_images[1:2]:
        _add_fit_picture(slide, line_images[1], *_eds_line_bottom_slot(), tmp_dir)


def _add_eds_slide(prs, template: AhnTemplate | None, key: str, title: str):
    if template:
        return template.new_slide(key, f"STEM EDS 분석결과 : [{title}]")
    slide = _new_slide(prs)
    _add_header(slide, f"STEM EDS 분석결과 : [{title}]")
    return slide


def _add_eds_map_slide(
    prs,
    template: AhnTemplate | None,
    title: str,
    first_image: Path | None,
    map_images: list[Path],
    tmp_dir: Path,
) -> None:
    if not first_image and not map_images:
        return
    slide = _add_eds_slide(prs, template, "eds_map", title)
    title_bottom = max((shape.top + shape.height for shape in slide.shapes
                        if shape.has_text_frame and "STEM EDS 분석결과" in shape.text), default=0)

    def below_title(slot):
        left, top, width, height = slot
        gap = max(0, title_bottom + Inches(0.06) - top)
        return left, top + gap, width, height - gap

    # The dataset suffix can extend above the first map column. Reserve the
    # full title height so opaque image margins cannot cover its text.
    if first_image:
        _add_eds_anchor_picture(slide, first_image, *below_title(_eds_anchor_slot()), tmp_dir)
    _add_absolute_image_grid(
        slide,
        [{"path": str(path), "file_name": path.name, "magnification": ""} for path in map_images],
        tmp_dir, *below_title(_eds_map_grid_slot()), 2, 3,
    )


def _add_eds_map_pages(
    prs,
    template: AhnTemplate | None,
    title: str,
    images: list[Path],
    tmp_dir: Path,
    *,
    image_items: list[DocxImage] | None = None,
) -> None:
    groups = split_map_groups(image_items) if image_items is not None else ([MapGroup("", images)] if images else [])
    for group in groups:
        first_image, map_images = group.images[0], group.images[1:]
        group_title = f"{title}_{group.label}" if group.label else title
        if not map_images:
            _add_eds_map_slide(prs, template, group_title, first_image, [], tmp_dir)
        for page, chunk in enumerate(_chunks(map_images, 6), start=1):
            # Captioned datasets retain their identity on every continuation page.
            page_title = group_title if group.label or page == 1 else f"{title}_Data{page}"
            _add_eds_map_slide(prs, template, page_title, first_image, chunk, tmp_dir)


def _add_absolute_image_grid(slide, image_items: list[dict[str, Any]], tmp_dir: Path, left, top, width, height, cols: int, rows: int) -> None:
    gap = Inches(0.035)
    cell_w = (width - gap * (cols - 1)) / cols
    cell_h = (height - gap * (rows - 1)) / rows
    for index, item in enumerate(image_items[: cols * rows]):
        col = index % cols
        row = index // cols
        _add_fit_picture(
            slide,
            Path(item["path"]),
            left + col * (cell_w + gap),
            top + row * (cell_h + gap),
            cell_w,
            cell_h,
            tmp_dir,
        )


def _add_eds_image_pages(
    prs,
    template: AhnTemplate | None,
    title: str,
    images: list[Path],
    tmp_dir: Path,
    *,
    start_page: int = 1,
    template_key: str = "eds_line_page",
    cols: int = 3,
    rows: int = 2,
    append_data_suffix: bool = True,
) -> None:
    per_page = max(1, cols * rows)
    for offset, chunk in enumerate(_chunks(images, per_page)):
        page = start_page + offset
        if append_data_suffix:
            page_title = f"{title}_Data{page}"
        else:
            page_title = title if offset == 0 else f"{title}_Graph{offset + 1}"
        slide = _add_eds_slide(prs, template, template_key, page_title)
        _add_absolute_image_grid(
            slide,
            [{"path": str(path), "file_name": path.name, "magnification": ""} for path in chunk],
            tmp_dir,
            *_eds_full_grid_slot(),
            cols,
            rows,
        )


def _line_eds_group_starts(images: list[Path]) -> list[int]:
    starts: list[int] = []
    for index, image in enumerate(images):
        if index + 2 >= len(images):
            continue
        try:
            aspect = _image_aspect(image)
            next_aspect = _image_aspect(images[index + 1])
            third_aspect = _image_aspect(images[index + 2])
        except Exception:
            continue
        if 1.1 <= aspect <= 2.2 and next_aspect >= 2.4 and third_aspect >= 2.4:
            starts.append(index)
    if not starts:
        return [0] if images else []
    if starts[0] != 0:
        starts.insert(0, 0)
    return starts


def _split_line_eds_groups(images: list[Path]) -> list[list[Path]]:
    starts = _line_eds_group_starts(images)
    groups: list[list[Path]] = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(images)
        group = images[start:end]
        if group:
            groups.append(group)
    return groups


def _add_eds_line_group(
    prs,
    template: AhnTemplate | None,
    title: str,
    group: list[Path],
    tmp_dir: Path,
    *,
    data_index: int,
) -> None:
    if not group:
        return
    page_title = f"{title}_Data{data_index}"
    slide = _add_eds_slide(prs, template, "eds_line_first", page_title)
    _add_eds_line_overview(slide, group[0], group[1:3], tmp_dir)
    _add_eds_image_pages(
        prs,
        template,
        page_title,
        group[3:],
        tmp_dir,
        start_page=1,
        template_key="eds_line_page",
        cols=2,
        rows=3,
        append_data_suffix=False,
    )


def _add_eds_line_pages(
    prs,
    template: AhnTemplate | None,
    title: str,
    images: list[Path],
    tmp_dir: Path,
) -> None:
    for data_index, group in enumerate(_split_line_eds_groups(images), start=1):
        _add_eds_line_group(prs, template, title, group, tmp_dir, data_index=data_index)


def _add_eds_anchor_grid_pages(
    prs,
    template: AhnTemplate | None,
    title: str,
    first_image: Path | None,
    images: list[Path],
    tmp_dir: Path,
    *,
    start_page: int,
) -> None:
    """Add EDS continuation slides while keeping the first Word image anchored left."""
    if not images:
        return
    for page, chunk in enumerate(_chunks(images, 6), start=start_page):
        if template:
            slide = template.new_slide("eds_line_first", f"STEM EDS 분석결과 : [{title}_Data{page}]")
        else:
            slide = _new_slide(prs)
            _add_header(slide, f"STEM EDS 분석결과 : [{title}_Data{page}]")
        _add_eds_anchor_grid(slide, first_image, chunk, tmp_dir, cols=2, rows=3)


def _is_point_spectrum_table(table: list[list[str]]) -> bool:
    return bool(
        table
        and table[0]
        and "spectrum" in str(table[0][0]).strip().lower()
        and len(table) >= 2
    )


def _point_header(value: str) -> str:
    return "".join(c for c in str(value).casefold() if c.isalnum() or c == "%")


def _point_table_unit(table: list[list[str]]) -> str:
    return next((str(v).strip() for v in (table[0] if table else [])
                 if _point_header(v) in {"at%", "wt%"}), "")


def _point_table_indices(table: list[list[str]]) -> list[int]:
    # Unit headers in older Oxford exports sit above project-path values.
    # Keep the numeric Total column, but never report filesystem metadata.
    return [i for i, value in enumerate(table[0] if table else [])
            if _point_header(value) not in {"projectpath", "at%", "wt%"}]


def _point_table_value_width(table: list[list[str]]) -> int:
    return len(_point_table_indices(table))


def _normalized_point_composition_rows(table: list[list[str]], *, body_index: int | None = None) -> list[list[str]]:
    if not _is_point_spectrum_table(table):
        return []
    indices = _point_table_indices(table)
    if not indices:
        return []
    source_rows = table[1:]
    if body_index is not None:
        source_rows = source_rows[body_index:body_index + 1] if body_index >= 0 else []
        if not source_rows:
            return []
    rows = [[_point_table_unit(table) or "Composition"] + [""] * (len(indices) - 1)]
    for row in [table[0], *source_rows]:
        rows.append([" ".join(str(row[i]).split()) if i < len(row) else "" for i in indices])
    return rows


def _point_text_units(text: str) -> float:
    return sum(1.0 if ord(c) > 127 else .32 if c in " .,:;ilI" else .65 for c in text)


def _point_table_font_size(rows: list[list[str]], *, detail: bool = False) -> int:
    return 11 if detail and max(map(len, rows), default=0) <= 9 else 10


def _point_table_column_widths(width: int, rows: list[list[str]]) -> list[int] | None:
    cols = max(map(len, rows), default=0)
    if cols <= 1:
        return None
    data = rows[1:] if rows and len(rows) > 1 and all(not v for v in rows[0][1:]) else rows
    needs = [max((_point_text_units(str(r[c])) for r in data if c < len(r)), default=0) * 10 + 4.32 for c in range(cols)]
    needs[0] = max(92.16, needs[0])
    needs = [max(18, n) for n in needs]
    available = width / 12700
    if sum(needs) < available:
        extra = (available - sum(needs)) / max(1, cols - 1)
        needs = [needs[0]] + [n + extra for n in needs[1:]]
    scale = width / sum(needs)
    widths = [int(n * scale) for n in needs]
    for i in range(width - sum(widths)):
        widths[(i + 1) % cols] += 1
    return widths


def _restyle_merged_header(cell, text: str, font_size: int) -> None:
    cell.text = text
    cell.vertical_anchor = MSO_ANCHOR.MIDDLE
    cell.fill.solid()
    cell.fill.fore_color.rgb = NAVY
    for paragraph in cell.text_frame.paragraphs:
        paragraph.alignment = PP_ALIGN.CENTER
        if not paragraph.runs:
            paragraph.add_run()
        for run in paragraph.runs:
            _set_run(run, size=font_size, bold=True, color=RGBColor(255, 255, 255))


POINT_TABLE_TITLE_ROW_HEIGHT = int(Inches(0.27))
POINT_SUMMARY_BODY_ROW_HEIGHT = int(Inches(0.55))


def _point_table_slot(
    slot: tuple[int, int, int, int],
    row_count: int,
    *,
    compact: bool,
) -> tuple[int, int, int, int]:
    if not compact or row_count <= 1:
        return slot
    natural_height = POINT_TABLE_TITLE_ROW_HEIGHT + (
        POINT_SUMMARY_BODY_ROW_HEIGHT * (row_count - 1)
    )
    return slot[0], slot[1], slot[2], min(slot[3], natural_height)


def _set_point_table_row_heights(table_shape, total_height: int) -> None:
    row_count = len(table_shape.table.rows)
    if row_count <= 1:
        return

    title_height = min(POINT_TABLE_TITLE_ROW_HEIGHT, total_height - (row_count - 1))
    body_height, extra = divmod(total_height - title_height, row_count - 1)
    table_shape.table.rows[0].height = title_height
    for row_index in range(1, row_count):
        table_shape.table.rows[row_index].height = body_height + (
            1 if row_index <= extra else 0
        )


def _add_point_composition_table(
    slide,
    table: list[list[str]],
    slot: tuple[int, int, int, int],
    *,
    body_index: int | None = None,
) -> Any | None:
    rows = _normalized_point_composition_rows(table, body_index=body_index)
    if not rows:
        return None
    font_size = _point_table_font_size(rows, detail=body_index is not None)
    table_slot = _point_table_slot(
        slot,
        len(rows),
        compact=body_index is None,
    )
    table_shape = _add_table(
        slide,
        rows,
        *table_slot,
        font_size=font_size,
        column_widths=_point_table_column_widths(table_slot[2], rows),
        alignments=[PP_ALIGN.CENTER] * max(len(row) for row in rows),
        draw_borders=True,
    )
    if table_shape is None:
        return None
    _set_point_table_row_heights(table_shape, table_slot[3])
    cols = len(rows[0])
    if cols > 1:
        header_cell = table_shape.table.cell(0, 0)
        header_cell.merge(table_shape.table.cell(0, cols - 1))
        _restyle_merged_header(header_cell, rows[0][0], font_size)
    # Do not allow PowerPoint/LibreOffice to grow rows when a value wraps.
    # Fit every cell to its allocated width without changing the source values.
    for r, row in enumerate(table_shape.table.rows):
        for c, cell in enumerate(row.cells):
            cell.text_frame.word_wrap = False
            units = _point_text_units(cell.text)
            available = (table_slot[2] if r == 0 else table_shape.table.columns[c].width) / 12700 - 4.32
            size = max(1, min(font_size, available / max(1, units), row.height / 12700 - 2.88))
            for paragraph in cell.text_frame.paragraphs:
                paragraph.space_before = Pt(0)
                paragraph.space_after = Pt(0)
                for run in paragraph.runs:
                    run.font.size = Pt(size)
    return table_shape


def _valid_point_tables(tables: list[list[list[str]]]) -> list[list[list[str]]]:
    valid = [table for table in tables if _is_point_spectrum_table(table)]
    unit_order = {"wt%": 0, "at%": 1}
    return sorted(
        valid[:2],
        key=lambda table: unit_order.get(_point_table_unit(table).lower(), 2),
    )


def _eds_point_anchor_slot() -> tuple[int, int, int, int]:
    return Inches(0.26), Inches(1.55), Inches(4.0), Inches(4.0)


def _eds_point_summary_table_slot() -> tuple[int, int, int, int]:
    left, top, width, height = _eds_right_slot()
    return left, top + Inches(0.12), width, height


def _eds_point_table_area() -> tuple[int, int, int, int]:
    return Inches(4.55), Inches(1.32), Inches(5.98), Inches(1.78)


def _eds_point_graph_slot() -> tuple[int, int, int, int]:
    return Inches(4.55), Inches(3.20), Inches(5.98), Inches(4.05)


def _add_eds_point_summary_slide(
    prs,
    template: AhnTemplate | None,
    title: str,
    first_image: Path | None,
    point_tables: list[list[list[str]]],
    tmp_dir: Path,
) -> None:
    for table in point_tables:
        slide = _add_eds_slide(prs, template, "eds_table", title)
        if first_image:
            _add_cover_picture(slide, first_image, *_eds_point_anchor_slot(), tmp_dir)
        _add_point_composition_table(slide, table, _eds_point_summary_table_slot())


def _point_spectrum_labels(point_tables: list[list[list[str]]]) -> list[str]:
    if not point_tables:
        return []
    return [
        str(row[0]).strip() or f"Spectrum {index + 1}"
        for index, row in enumerate(point_tables[0][1:])
    ]


def _add_eds_point_detail_slide(
    prs,
    template: AhnTemplate | None,
    title: str,
    first_image: Path | None,
    spectrum_image: Path | None,
    point_tables: list[list[list[str]]],
    body_index: int,
    spectrum_label: str,
    tmp_dir: Path,
) -> None:
    slide = _add_eds_slide(prs, template, "eds_line_first", f"{title}_{spectrum_label}")
    slide._element.cSld.set("name", "rist-spectrum-detail:" + title + " · " + spectrum_label)
    if first_image:
        _add_cover_picture(slide, first_image, *_eds_point_anchor_slot(), tmp_dir)
    slots = _eds_table_slots(len(point_tables), _eds_point_table_area())
    for table, slot in zip(point_tables, slots):
        _add_point_composition_table(slide, table, slot, body_index=body_index)
    if spectrum_image:
        _add_fit_picture(slide, spectrum_image, *_eds_point_graph_slot(), tmp_dir)


def _add_eds_point_pages(
    prs,
    template: AhnTemplate | None,
    title: str,
    images: list[Path],
    tables: list[list[list[str]]],
    tmp_dir: Path,
) -> None:
    point_tables = _valid_point_tables(tables)
    if not point_tables:
        _add_eds_tables_slide(prs, template, title, images[:1], tables, tmp_dir)
        _add_eds_anchor_grid_pages(
            prs,
            template,
            title,
            images[0] if images else None,
            images[1:],
            tmp_dir,
            start_page=1,
        )
        return

    first_image = images[0] if images else None
    spectrum_images = images[1:]
    _add_eds_point_summary_slide(prs, template, title, first_image, point_tables, tmp_dir)
    labels = _point_spectrum_labels(point_tables)
    for index, label in enumerate(labels):
        _add_eds_point_detail_slide(
            prs,
            template,
            title,
            first_image,
            spectrum_images[index] if index < len(spectrum_images) else None,
            point_tables,
            index,
            label,
            tmp_dir,
        )
    if len(spectrum_images) > len(labels):
        _add_eds_image_pages(
            prs,
            template,
            title,
            spectrum_images[len(labels):],
            tmp_dir,
            start_page=len(labels) + 1,
            template_key="eds_line_page",
            cols=2,
            rows=3,
        )


def _add_eds_tables_slide(prs, template: AhnTemplate | None, title: str, images: list[Path], tables: list[list[list[str]]], tmp_dir: Path) -> None:
    if not images and not tables:
        return
    if template:
        slide = template.new_slide("eds_table", f"STEM EDS 분석결과 : [{title}]")
    else:
        slide = _new_slide(prs)
        _add_header(slide, f"STEM EDS 분석결과 : [{title}]")
    _add_eds_anchor_image(slide, images[0] if images else None, tmp_dir)
    if not tables:
        return
    table_area = _eds_right_slot() if images else _eds_full_grid_slot()
    slots = _eds_table_slots(len(tables[:2]), table_area)
    for table, slot in zip(tables[:2], slots):
        normalized = [row[:10] for row in table[:14]]
        _add_table(slide, normalized, *slot, font_size=7)


def _build_eds(prs, template: AhnTemplate | None, data: dict[str, Any], input_root: Path, tmp_dir: Path) -> None:
    for report in data.get("eds_reports") or []:
        docx_path = _path(input_root, report["path"])
        # Different sample folders often contain the same report filename.
        # Conversion caches key on the extracted path, so isolate each source.
        source_key = hashlib.sha256(str(docx_path.resolve()).encode("utf-8")).hexdigest()[:20]
        extract_dir = tmp_dir / "docx" / source_key
        extracted = extract_docx(docx_path, extract_dir)
        images = extracted.media_paths
        tables = _eds_report_tables(data, report, input_root, extracted.tables)
        analysis_type = str(report.get("analysis_type") or "").upper()
        title = report.get("title") or docx_path.stem
        if not images and not tables:
            detail = "; ".join(extracted.diagnostics)
            raise ValueError(f"{report['path']}: DOCX에서 보고서에 사용할 이미지 또는 표를 찾지 못했습니다. {detail}")
        if not images and analysis_type == "POINT" and _valid_point_tables(tables):
            _add_eds_point_pages(prs, template, title, [], tables, tmp_dir)
            continue
        if not images:
            for index in range(0, len(tables), 2):
                _add_eds_tables_slide(prs, template, title, images, tables[index:index + 2], tmp_dir)
        elif analysis_type == "MAP":
            _add_eds_map_pages(prs, template, title, images, tmp_dir,
                               image_items=getattr(extracted, "image_items", None) or [DocxImage(path) for path in images])
        elif analysis_type == "LINE":
            _add_eds_line_pages(prs, template, title, images, tmp_dir)
        elif analysis_type == "POINT":
            _add_eds_point_pages(prs, template, title, images, tables, tmp_dir)
        else:
            _add_eds_map_pages(prs, template, title, images, tmp_dir)


def _coating_grid_shape(count: int) -> tuple[int, int, int]:
    if count <= 9:
        return 3, 3, 9
    if count <= 12:
        return 4, 3, 12
    return 4, 4, 16


def _format_nm(value: Any) -> str:
    if value is None:
        return "검토 필요"
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "검토 필요"


def _coating_note(value: Any) -> str:
    note = str(value or "")
    return (
        note.replace("OCR 라벨", "라벨")
        .replace("OCR 후보값", "후보값")
        .replace("OCR 실패", "자동 판독 실패")
        .replace("OCR 엔진", "자동 판독 엔진")
    )


def _coating_rows(measurements: list[dict[str, Any]]) -> list[list[str]]:
    rows = [["측정개소", "두께(nm)"]]
    values: list[float] = []
    row_number = 1
    for item in measurements:
        item_values = item.get("thickness_values_nm") or []
        if not item_values and item.get("thickness_nm") is not None:
            item_values = [item.get("thickness_nm")]
        if not item_values:
            rows.append([str(row_number), "검토 필요"])
            row_number += 1
            continue
        for value in item_values:
            try:
                numeric_value = float(value)
            except (TypeError, ValueError):
                rows.append([str(row_number), "검토 필요"])
                row_number += 1
                continue
            values.append(numeric_value)
            rows.append([str(row_number), _format_nm(numeric_value)])
            row_number += 1
    average = sum(values) / len(values) if values else None
    rows.append(["전체 평균", _format_nm(average)])
    return rows


def _coating_column_widths(width: int) -> list[int]:
    first = int(width * 0.42)
    return [first, int(width - first)]


def _coating_table_font_size(row_count: int) -> int:
    if row_count > 32:
        return 9
    if row_count > 24:
        return 10
    return 12


@lru_cache(maxsize=32)
def _coating_table_font(size_px: int) -> ImageFont.ImageFont:
    for candidate in COATING_TABLE_FONT_CANDIDATES:
        path = Path(candidate)
        if not path.is_file():
            continue
        try:
            return ImageFont.truetype(str(path), size_px)
        except OSError:
            continue
    return ImageFont.load_default()


def _coating_table_text_size(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
) -> tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def _draw_centered_table_text(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    text: str,
    *,
    base_font_size: int,
    fill: tuple[int, int, int],
) -> None:
    x1, y1, x2, y2 = box
    max_width = max(1, x2 - x1 - 12)
    font_size = max(8, base_font_size)
    font = _coating_table_font(font_size)
    text_width, text_height = _coating_table_text_size(draw, text, font)
    while text_width > max_width and font_size > 8:
        font_size -= 1
        font = _coating_table_font(font_size)
        text_width, text_height = _coating_table_text_size(draw, text, font)
    draw.text(
        (x1 + (x2 - x1 - text_width) / 2, y1 + (y2 - y1 - text_height) / 2),
        text,
        font=font,
        fill=fill,
    )


def _coating_table_image_path(
    rows: list[list[str]],
    width: int,
    height: int,
    tmp_dir: Path,
) -> Path:
    table_dir = tmp_dir / "coating-tables"
    table_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1(
        (
            "\n".join("\t".join(str(cell) for cell in row) for row in rows)
            + f"|{width}|{height}"
        ).encode("utf-8")
    ).hexdigest()[:16]
    output = table_dir / f"{digest}.png"
    if output.exists():
        return output

    image_width = max(160, int(width / EMU_PER_INCH * COATING_TABLE_DPI))
    image_height = max(160, int(height / EMU_PER_INCH * COATING_TABLE_DPI))
    image = Image.new("RGB", (image_width, image_height), COATING_TABLE_BG_RGB)
    draw = ImageDraw.Draw(image)
    row_count = max(1, len(rows))
    column_widths = _coating_column_widths(image_width)
    max_x = image_width - 1
    max_y = image_height - 1
    x_positions = [0, column_widths[0], max_x]
    y_positions = [
        round(image_height * row_index / row_count)
        for row_index in range(row_count + 1)
    ]
    y_positions[-1] = max_y

    draw.rectangle((0, 0, image_width, y_positions[1]), fill=COATING_TABLE_HEADER_RGB)
    base_font_size = max(10, round(_coating_table_font_size(len(rows)) * COATING_TABLE_DPI / 72))
    for row_index, row in enumerate(rows):
        for col_index in range(2):
            x1, x2 = x_positions[col_index], x_positions[col_index + 1]
            y1, y2 = y_positions[row_index], y_positions[row_index + 1]
            value = str(row[col_index]) if col_index < len(row) else ""
            _draw_centered_table_text(
                draw,
                (x1, y1, x2, y2),
                value,
                base_font_size=base_font_size,
                fill=(255, 255, 255) if row_index == 0 else COATING_TABLE_TEXT_RGB,
            )

    line_width = max(2, round(COATING_TABLE_DPI / 90))
    for x_position in x_positions[1:-1]:
        draw.line((x_position, 0, x_position, max_y), fill=COATING_TABLE_GRID_RGB, width=line_width)
    for y_position in y_positions[1:-1]:
        draw.line((0, y_position, max_x, y_position), fill=COATING_TABLE_GRID_RGB, width=line_width)
    draw.rectangle((0, 0, max_x, max_y), outline=COATING_TABLE_GRID_RGB, width=line_width)
    image.save(output)
    return output


def _add_coating_table_picture(
    slide,
    rows: list[list[str]],
    left: int,
    top: int,
    width: int,
    height: int,
    tmp_dir: Path,
):
    table_image = _coating_table_image_path(rows, width, height, tmp_dir)
    picture = slide.shapes.add_picture(str(table_image), left, top, width=width, height=height)
    # Keep the exact raster appearance, but retain cell values for the analyst
    # review UI. This contains only the already-visible table, not raw paths.
    import json
    picture.name = "TEM coating thickness table"
    picture.element.xpath("./p:nvPicPr/p:cNvPr")[0].set(
        "descr", "rist-coating-table:" + json.dumps(rows, ensure_ascii=False))
    return picture


def _remove_tables(slide) -> None:
    for shape in list(slide.shapes):
        if shape.shape_type == TABLE_SHAPE_TYPE:
            _remove_shape(shape)


def _add_coating_table_slide(
    prs,
    template: AhnTemplate | None,
    title: str,
    measurements: list[dict[str, Any]],
    tmp_dir: Path,
) -> None:
    table_rows = _coating_rows(measurements)
    if template:
        slide = template.new_slide("coating", f"{title} 두께 요약")
        _remove_tables(slide)
        left, top, width = Inches(1.65), Inches(1.35), Inches(7.55)
        height = min(Inches(5.75), max(Inches(1.0), Inches(0.33 * len(table_rows))))
    else:
        slide = _new_slide(prs)
        _add_header(slide, f"{title} 두께 요약")
        left, top, width = Inches(2.2), Inches(1.35), Inches(8.9)
        height = min(Inches(5.75), max(Inches(1.0), Inches(0.33 * len(table_rows))))
    _add_coating_table_picture(
        slide,
        table_rows,
        left,
        top,
        width,
        height,
        tmp_dir,
    )


def _add_coating_image_only_slides(
    prs,
    template: AhnTemplate | None,
    title: str,
    measurements: list[dict[str, Any]],
    input_root: Path,
    tmp_dir: Path,
) -> None:
    if not measurements:
        return
    if template:
        slots = template.picture_slots("coating_images")
        per_slide = max(1, len(slots))
    else:
        per_slide = 12
    for page_index, chunk in enumerate(_chunks(measurements, per_slide), start=1):
        suffix = f" ({page_index})" if len(measurements) > per_slide else ""
        if template:
            slide = template.new_slide("coating_images", title + suffix)
            image_items = [
                {
                    "path": item["path"],
                    "file_name": item["file_name"],
                    "magnification": item.get("magnification") or "",
                }
                for item in chunk
            ]
            _add_template_image_items(
                slide,
                image_items,
                template.picture_slots("coating_images"),
                [],
                input_root,
                tmp_dir,
                show_labels=False,
            )
        else:
            slide = _new_slide(prs)
            _add_header(slide, title + suffix)
            image_items = [
                {
                    "path": item["path"],
                    "file_name": item["file_name"],
                    "magnification": item.get("magnification") or "",
                }
                for item in chunk
            ]
            _add_image_grid(
                slide,
                image_items,
                input_root,
                tmp_dir,
                left=Inches(0.65),
                top=Inches(1.25),
                width=Inches(9.8),
                height=Inches(5.95),
                cols=4,
                rows=3,
                show_labels=False,
            )


def _coating_final_grid_shape(count: int) -> tuple[int, int]:
    if count <= 9:
        return 3, 3
    return 4, 3


def _add_coating_images_with_table_slide(
    prs,
    template: AhnTemplate | None,
    title: str,
    image_measurements: list[dict[str, Any]],
    all_measurements: list[dict[str, Any]],
    input_root: Path,
    tmp_dir: Path,
) -> None:
    if template:
        slide = template.new_slide("coating", title)
        _remove_tables(slide)
    else:
        slide = _new_slide(prs)
        _add_header(slide, title)
    image_items = [
        {
            "path": item["path"],
            "file_name": item["file_name"],
            "magnification": item.get("magnification") or "",
        }
        for item in image_measurements
    ]
    cols, rows = _coating_final_grid_shape(len(image_items))
    _add_image_grid(
        slide,
        image_items,
        input_root,
        tmp_dir,
        left=Inches(0.72),
        top=Inches(1.22),
        width=Inches(6.72),
        height=Inches(5.95),
        cols=cols,
        rows=rows,
        show_labels=False,
    )
    table_rows = _coating_rows(all_measurements)
    table_left, table_top = Inches(7.75), Inches(1.2)
    table_width, table_height = Inches(2.85), Inches(5.95)
    _add_coating_table_picture(
        slide,
        table_rows,
        table_left,
        table_top,
        table_width,
        table_height,
        tmp_dir,
    )


def _build_coating(prs, template: AhnTemplate | None, data: dict[str, Any], input_root: Path, tmp_dir: Path) -> None:
    for sample in data.get("coating_samples") or []:
        measurements = sample.get("measurements") or []
        if not measurements:
            continue
        base_title = f"TEM 코팅층 두께 분석 결과 : [{sample['sample_name']}]"
        if len(measurements) >= 10:
            image_page_size = 12
            remainder = len(measurements) % image_page_size
            final_size = remainder or min(image_page_size, len(measurements))
            image_only_measurements = measurements[:-final_size]
            final_measurements = measurements[-final_size:]
            if image_only_measurements:
                _add_coating_image_only_slides(
                    prs,
                    template,
                    base_title,
                    image_only_measurements,
                    input_root,
                    tmp_dir,
                )
            final_page = (len(image_only_measurements) // image_page_size) + 1
            final_title = (
                f"{base_title} ({final_page})"
                if image_only_measurements
                else base_title
            )
            _add_coating_images_with_table_slide(
                prs,
                template,
                final_title,
                final_measurements,
                measurements,
                input_root,
                tmp_dir,
            )
            continue
        if template:
            per_slide = max(1, len(template.picture_slots("coating")))
        else:
            cols, rows, per_slide = _coating_grid_shape(len(measurements))
        for page_index, chunk in enumerate(_chunks(measurements, per_slide), start=1):
            suffix = f" ({page_index})" if len(measurements) > per_slide else ""
            title = f"{base_title}{suffix}"
            if template:
                slide = template.new_slide("coating", title)
            else:
                slide = _new_slide(prs)
                _add_header(slide, title)
            image_items = [
                {
                    "path": item["path"],
                    "file_name": item["file_name"],
                    "magnification": item.get("magnification") or "",
                }
                for item in chunk
            ]
            if template:
                _add_template_image_items(
                    slide,
                    image_items,
                    template.picture_slots("coating"),
                    [],
                    input_root,
                    tmp_dir,
                    show_labels=False,
                )
                table_rows = _coating_rows(chunk)
                table_slots = template.table_slots("coating")
                table_slot = table_slots[1] if len(table_slots) > 1 else (Inches(8.01), Inches(1.21), Inches(2.36), Inches(5.77))
                _add_coating_table_picture(
                    slide,
                    table_rows,
                    *table_slot,
                    tmp_dir,
                )
            else:
                _add_image_grid(
                    slide,
                    image_items,
                    input_root,
                    tmp_dir,
                    left=Inches(0.55),
                    top=Inches(1.35),
                    width=Inches(8.15),
                    height=Inches(5.75),
                    cols=cols,
                    rows=rows,
                    show_labels=False,
                )
                table_rows = _coating_rows(chunk)
                table_height = min(Inches(5.75), Inches(0.32 * len(table_rows)))
                table_left, table_top = Inches(9.0), Inches(1.35)
                table_width = Inches(3.55)
                _add_coating_table_picture(
                    slide,
                    table_rows,
                    table_left,
                    table_top,
                    table_width,
                    table_height,
                    tmp_dir,
                )


def _add_report_cover(prs, data):
    from datetime import date
    from pptx.oxml import parse_xml

    metadata = data.get("report_metadata") or {}
    completion = metadata.get("completionDate") or str(data.get("generated_at") or date.today())[:10]
    values = dict(metadata, completionDate=completion)
    from .report_traceability import brief, cover_shapes, traceability_shapes, TRACE_NAME
    samples = [item.get("sample_name", "") for section in
        ("tem_samples","stem_samples","eds_reports","coating_samples") for item in data.get(section,[])]
    values.update(sampleNames=brief(samples), experimentCode=metadata.get("limsExperimentCode", ""),
        sourceSummary="analysis-result.json · 원자료 경로 및 이미지·EDS 대응 목록",
        revision="최초 생성본")
    for name, layout in ((COVER_NAME,cover_shapes),(TRACE_NAME,traceability_shapes)):
        # The supplied TEM deck has fewer layouts than the default Office deck.
        slide = prs.slides.add_slide(prs.slide_layouts[0])
        for shape in list(slide.shapes):
            _remove_shape(shape)
        slide.element.cSld.set("name",name)
        slide.background.fill.solid()
        slide.background.fill.fore_color.rgb = RGBColor(255,255,255)
        specs = layout("TEM", metadata.get("title") or "TEM/STEM/EDS 분석 보고서",
                values, prs.slide_width, prs.slide_height)
        if name == COVER_NAME:
            # Cover the inherited banner; retain the original logo above the
            # full-canvas artwork without changing any existing text shape IDs.
            picture = supplied_cover_picture(prs.slide_width, prs.slide_height)
            _, rid = slide.part.get_or_add_image_part(BytesIO(supplied_cover_asset()))
            artwork = parse_xml(picture.xml(1000, rid))
            locks = artwork.xpath(".//a:picLocks")[0]
            for key in ("noSelect", "noMove", "noResize", "noRot", "noCrop"):
                locks.set(key, "1")
            slide.shapes._spTree.insert_element_before(artwork, "p:extLst")
            logo = supplied_cover_logo(prs.slide_width, prs.slide_height)
            _, logo_rid = slide.part.get_or_add_image_part(BytesIO(brand_assets()[logo.media]))
            slide.shapes._spTree.insert_element_before(parse_xml(logo.xml(1001, logo_rid)), "p:extLst")
        for spec in specs:
            slide.shapes._spTree.insert_element_before(parse_xml(shape_xml(spec)), "p:extLst")


def build_pptx(project: Any, output_path: str | Path) -> Path:
    """Build an AHN PowerPoint report from collected project data."""
    data = project.to_dict() if hasattr(project, "to_dict") else dict(project)
    input_root = Path(data["input_root"])
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)

    template = AhnTemplate(TEMPLATE_PATH) if TEMPLATE_PATH.exists() else None
    if template:
        prs = template.output
    else:
        prs = Presentation()
        prs.slide_width = SLIDE_W
        prs.slide_height = SLIDE_H
        _apply_report_branding(prs)

    _add_report_cover(prs, data)
    with tempfile.TemporaryDirectory(prefix="ahn-pptx-") as tmp:
        tmp_dir = Path(tmp)
        _build_tem(prs, template, data, input_root, tmp_dir)
        _build_stem(prs, template, data, input_root, tmp_dir)
        _build_eds(prs, template, data, input_root, tmp_dir)
        _build_coating(prs, template, data, input_root, tmp_dir)
        if len(prs.slides) == 2:
            if template:
                slide = template.new_slide("tem", "AHN 분석결과")
            else:
                slide = _new_slide(prs)
                _add_header(slide, "AHN 분석결과")
            _add_text(slide, "입력 폴더에서 보고서 생성 대상 데이터를 찾지 못했습니다.", Inches(0.7), Inches(1.6), Inches(8), Inches(0.5))
        prs.save(output)
    return output
