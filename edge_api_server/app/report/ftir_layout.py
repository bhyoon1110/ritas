"""Adaptive FTIR result pages with graph-local interpretation bindings."""
from html import escape
from pathlib import Path

from reportlab.lib.utils import ImageReader

from .ftir_interpretation import section_id

WIDTH, HEIGHT = 9100000, 5480000
RIGHT_X, RIGHT_W = 9600000, 2300000
LINE_HEIGHT, MAX_LINES = 145000, 36


def graph_slots(figures):
    """Choose the arrangement with the largest fitted graph area, without cropping."""
    gap, title_h = 160000, 300000
    w, h = (WIDTH-gap)//2, (HEIGHT-gap)//2
    count = len(figures)
    if count == 1:
        return [(0, 0, WIDTH, HEIGHT)]
    if count == 2:
        candidates = [[(0,0,w,HEIGHT),(w+gap,0,w,HEIGHT)],
                      [(0,0,WIDTH,h),(0,h+gap,WIDTH,h)]]
    elif count == 3:
        wide, tall = int((WIDTH-gap)*.6), int((HEIGHT-gap)*.6)
        narrow, short = WIDTH-gap-wide, HEIGHT-gap-tall
        candidates = [[(0,0,wide,HEIGHT),(wide+gap,0,narrow,h),(wide+gap,h+gap,narrow,h)],
                      [(0,0,WIDTH,tall),(0,tall+gap,w,short),(w+gap,tall+gap,w,short)]]
    else:
        return [(i%2*(w+gap),i//2*(h+gap),w,h) for i in range(count)]
    sizes = [ImageReader(f.path).getSize() for f in figures]
    def area(slots):
        return sum(iw*ih*min(w/iw,(h-title_h)/ih)**2 for (_,_,w,h),(iw,ih) in zip(slots,sizes))
    return max(candidates, key=area)


def _text(section):
    return "\n\n".join(section.paragraphs + section.bullets) if section else ""


def result_pages(document):
    from .ftir_compact import _lines
    from .ftir_integrated import MODE, group_sections
    from .ftir_interpretation import FLAG
    if document.traceability.get(FLAG) == MODE:
        for group, sid in group_sections(document):
            lines = _lines(_text(document.section(sid)), 12)
            for offset in range(0, len(lines), 25):
                yield group, [dict(sid=sid, heading=[], body=lines[offset:offset+25], row=0, integrated=True)]
        return
    figures = list(document.figures)
    for start in range(0, len(figures), 4):
        group = figures[start:start+4]
        entries = []
        for index, figure in enumerate(group):
            sid = section_id(figure)
            entries.append((sid, f"{start+index+1}. {figure.title}", _lines(_text(document.section(sid)), 14)))
        # One editable common conclusion, never substitute it for graph-local prose.
        if start == 0:
            entries.append(("interpretation", "공통 결론", _lines(_text(document.section("interpretation")), 14)))
        blocks, used = [], 0
        for sid, title, lines in entries:
            heading = _lines(title, 14)
            overhead = len(heading) + 1
            # Keep a short graph explanation intact if it fits on a fresh page.
            if used and used + overhead + len(lines) > MAX_LINES and overhead + len(lines) <= MAX_LINES:
                yield group, blocks
                blocks, used = [], 0
            while lines:
                available = MAX_LINES - used - overhead
                if available < 1:
                    yield group, blocks
                    blocks, used = [], 0
                    available = MAX_LINES - overhead
                take, lines = lines[:available], lines[available:]
                blocks.append(dict(sid=sid, heading=heading, body=take, row=used))
                used += overhead + len(take)
                if lines:
                    yield group, blocks
                    blocks, used = [], 0
        if blocks:
            yield group, blocks


def payloads(document):
    from . import renderers as r
    from .ftir_compact import _lines
    from ahn.report_cover import supplied_cover_logo
    from ahn.report_branding import LOGO_NAME
    slides = [r._pptx_title_payload(document)]
    numbers = {f.figure_id:i+1 for i,f in enumerate(document.figures)}
    for page, (group, blocks) in enumerate(result_pages(document)):
        shapes = [r._pptx_posco_banner_title(document), supplied_cover_logo().xml(1001, "rId10").decode("utf-8")]
        rels = r._pptx_slide_rels().replace("</Relationships>", '<Relationship Id="rId10" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/' + LOGO_NAME + '"/></Relationships>')
        media, bindings = [], {}
        for index, (figure, (sx,sy,w,h)) in enumerate(zip(group, graph_slots(group))):
            path = Path(figure.path)
            title = f"{numbers[figure.figure_id]}. {figure.title}"
            title_lines = _lines(title, max(14, int(w/140000)))
            title_h = max(300000, len(title_lines)*140000)
            shapes.append(r._pptx_shape(200+index,"Graph heading "+figure.figure_id,
                x=280000+sx,y=950000+sy,cx=w,cy=title_h,text=title_lines,
                font_size=1000,color="243B53",inset=0,space_after_pts=0))
            iw,ih = ImageReader(str(path)).getSize()
            scale = min(w/iw,(h-title_h)/ih)
            cx,cy = round(iw*scale),round(ih*scale)
            x,y = 280000+sx+(w-cx)//2,950000+sy+title_h+(h-title_h-cy)//2
            rid,name = f"rId{index+2}",f"ftir-result-{page}-{index}{path.suffix.lower()}"
            rels = rels.replace("</Relationships>", '<Relationship Id="'+rid+'" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/'+name+'"/></Relationships>')
            media.append((name,path))
            shapes.append(f'<p:pic><p:nvPicPr><p:cNvPr id="{20+index}" name="{escape(figure.title,quote=True)}"/><p:cNvPicPr/><p:nvPr/></p:nvPicPr><p:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></p:blipFill><p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>')
        for index, block in enumerate(blocks):
            name = "FTIR interpretation "+str(index)
            if block.get('integrated'):
                shapes.append(r._pptx_shape(301+index*2,name,x=RIGHT_X,y=950000,cx=RIGHT_W,
                    cy=HEIGHT,text=block['body'],font_size=1250,color="243B53",fill="F5F8FA",line="D6E1E6",
                    inset=150000,anchor="ctr",space_after_pts=0,line_spacing_pct=112000))
                bindings[name] = block['sid']
                continue
            y = 950000+block['row']*LINE_HEIGHT
            heading_h = len(block['heading'])*LINE_HEIGHT
            shapes.append(r._pptx_shape(300+index*2,"Interpretation heading "+str(index),
                x=RIGHT_X,y=y,cx=RIGHT_W,cy=heading_h,text=block['heading'],
                font_size=1050,color="176477",inset=0,space_after_pts=0,line_spacing_pct=105000))
            shapes.append(r._pptx_shape(301+index*2,name,x=RIGHT_X,y=y+heading_h,cx=RIGHT_W,
                cy=max(LINE_HEIGHT,len(block['body'])*LINE_HEIGHT),text=block['body'],
                font_size=1050,color="243B53",inset=0,space_after_pts=0,line_spacing_pct=105000))
            bindings[name] = block['sid']
        # Group identity does not depend on prose length, so edits in earlier groups
        # never move the stored page edits of subsequent graphs onto another group.
        group_id = "ftir-group-" + "-".join(f.figure_id for f in group)
        slides.append(dict(xml=r._pptx_frame(shapes,document=document),rels=rels,media=media,
            editing=dict(kind="ftir-results",sectionId=group_id,interpretationBindings=bindings,
                         graphIds=[f.figure_id for f in group])))
    return slides
