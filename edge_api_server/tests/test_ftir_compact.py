from io import BytesIO
import base64
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from PIL import Image
import pytest

from app.report.model import ReportDocument, ReportFigure, ReportSection, ReportTable
from app.report.ftir_compact import initialize, capture_page, VERSION, FILES
from app.report.renderers import render_pptx, _pptx_slide_payloads
from app.report.direct_edit import edit_pages
from app.report.ftir_mail import prepare_capture, delivery_payload, CAPTURE
from app.report.package import build_report_package
from app.report.editable import ensure_editable_fields
from app.report_mail import validate_envelope


def document(tmp_path, count=4):
    figures = []
    for i in range(count):
        path = tmp_path / f"g{i}.png"
        Image.new("RGB", (800 + 80*i, 500), (20*i, 60, 130)).save(path)
        figures.append(ReportFigure(f"g{i}", f"그래프 {i}", str(path)))
    d = ReportDocument("test", "FT-IR 시료 분석 결과", "FT-IR", {}, "2026-12-08",
        figures=figures, sections=[ReportSection("interpretation", "분석 결과 해석", paragraphs=["분석자가 검토한 결과입니다."])])
    ensure_editable_fields(d, {"reportContext": {"equipmentName": "시험 장비", "environment": "23 °C"},
        "reportConditionFields": [{"target": "공통", "label": "분해능", "value": "4 cm⁻¹"}]}, "FTIR", {"requestNumber":"TEST-1", "limsExperimentCode":"FTIR", "equipmentCode":"", "operatorId":""})
    initialize(d)
    return d


@pytest.mark.parametrize("count,pages", [(1,2),(2,2),(3,2),(4,2),(5,3),(10,4)])
def test_graphs_fit_without_crop_loss_or_overlap(tmp_path, count, pages):
    d = document(tmp_path, count); path = tmp_path / "report.pptx"
    render_pptx(d, path)
    layout = edit_pages(d, path)
    assert len(layout["pages"]) == pages
    assert any("section/experiment_conditions/rows/0/2" in r["refs"] for r in layout["pages"][0]["regions"])
    assert any("section/interpretation/paragraphs/0" in r["refs"] for r in layout["pages"][1]["regions"])
    ns = {"p":"http://schemas.openxmlformats.org/presentationml/2006/main", "a":"http://schemas.openxmlformats.org/drawingml/2006/main"}
    found = 0
    with ZipFile(path) as archive:
        for i in range(2, pages+1):
            xml = ET.fromstring(archive.read(f"ppt/slides/slide{i}.xml"))
            boxes = []
            for pic in xml.findall(".//p:pic", ns):
                name = pic.find("p:nvPicPr/p:cNvPr", ns).get("name")
                if not name.startswith("그래프 "): continue
                index = int(name.split()[-1]); found += 1
                tr = pic.find("p:spPr/a:xfrm", ns); off, ext = tr.find("a:off", ns), tr.find("a:ext", ns)
                x,y,w,h = int(off.get("x")),int(off.get("y")),int(ext.get("cx")),int(ext.get("cy"))
                assert w/h == pytest.approx((800+80*index)/500, abs=1e-5)
                assert x>=0 and y>=950000 and x+w<=9600000 and y+h<=6430000
                for xx,yy,ww,hh in boxes:
                    assert x+w<=xx or xx+ww<=x or y+h<=yy or yy+hh<=y
                boxes.append((x,y,w,h))
            assert b'rist-logo.png' in archive.read(f"ppt/slides/_rels/slide{i}.xml.rels")
    assert found == count


def test_old_layout_and_other_experiments_are_not_migrated_implicitly(tmp_path):
    d = document(tmp_path)
    d.traceability.pop("reportLayout")
    old = _pptx_slide_payloads(d)
    assert all(p["editing"]["kind"] != "ftir-results" for p in old)
    d.experiment_code = "RAMAN"
    assert len(_pptx_slide_payloads(d)) > 2


def test_long_interpretation_is_continued_without_discarding_text(tmp_path):
    d = document(tmp_path)
    text = "긴 해석과 주의 사항을 누락하지 않습니다. "*200 + "끝 문장"
    d.section("interpretation").paragraphs = [text]
    slides = _pptx_slide_payloads(d)
    assert len(slides)>2
    rendered = "".join(
        "".join(ET.fromstring(p["xml"]).itertext()).replace(" ", "").replace("\n", "") for p in slides[1:])
    assert "".join(text.split()) == rendered.replace("FT-IR분석결과", "")


def test_mail_capture_tracks_final_pages_edits_and_embeds_no_external_url(tmp_path, monkeypatch):
    from app.report import direct_edit
    d = document(tmp_path)
    pages = _pptx_slide_payloads(d)
    d.page_edits = {"order": [pages[1]["pageId"], pages[0]["pageId"]], "hidden": [], "added": []}
    (tmp_path/"report-from-pptx.pdf").write_bytes(b"test")
    calls=[]
    def capture(path, time, page):
        calls.append(page); output=BytesIO(); Image.new("RGB", (1281, 720), "navy").save(output, format="JPEG"); return output.getvalue()
    monkeypatch.setattr(direct_edit, "slide_image", capture)
    prepare_capture(d, tmp_path)
    assert calls == [0] and capture_page(d) == 0
    d.delivery_email = {"signature":"시험 담당자", "cc":"colleague@rist.re.kr"}
    envelope=delivery_payload(d.to_dict(),tmp_path)
    assert envelope["to"] == [] and envelope["cc"] == ["colleague@rist.re.kr"]
    assert envelope["inlineImages"][0]["sizeBytes"] <= 256*1024
    assert 'data:image/jpeg;base64,' in envelope["htmlBody"]
    assert 'src="cid:' in envelope["bodyHtml"] and "시험 담당자" in envelope["bodyText"]
    assert validate_envelope(envelope)==envelope
    d.page_edits["hidden"]=[pages[1]["pageId"]]
    prepare_capture(d,tmp_path)
    assert not (tmp_path/CAPTURE).exists()
    assert not delivery_payload(d.to_dict(),tmp_path)["inlineImages"]


def test_package_exact_three_public_files_and_missing_file_fails(tmp_path):
    for name in (*FILES, "report.pdf", "email_body.html", "ftir-raw-all.html", CAPTURE, "report.json"):
        (tmp_path/name).write_bytes(name.encode())
    package=build_report_package(tmp_path,tmp_path,include_raw_files=True,delivery_files=FILES)
    with ZipFile(package) as archive:
        assert set(archive.namelist())==set(FILES)
    (tmp_path/FILES[-1]).unlink()
    with pytest.raises(FileNotFoundError,match="raw_data.xlsx"):
        build_report_package(tmp_path,tmp_path,include_raw_files=False,delivery_files=FILES)


def test_native_template_switch_and_undo_keep_content_and_graphs(tmp_path):
    from app.report.editable import editor_document, apply_edits
    from app.report_editor import ReportEdit, _validate_changes
    d=document(tmp_path); d.traceability.pop('reportLayout')
    original=_pptx_slide_payloads(d)
    value=editor_document(d)
    for section in value['sections']:
        section.pop('source'); section.pop('columns')
    value['nativeTemplate']=VERSION
    changes=_validate_changes(ReportEdit.model_validate(value),d)
    apply_edits(d,changes,'FTIR')
    assert len(_pptx_slide_payloads(d))==2
    assert len(d.figures)==4 and d.section('interpretation').paragraphs==['분석자가 검토한 결과입니다.']
    value['nativeTemplate']='legacy'
    apply_edits(d,_validate_changes(ReportEdit.model_validate(value),d),'FTIR')
    assert len(_pptx_slide_payloads(d))==len(original)


def test_capture_reserves_one_mail_image_slot_before_rendering(tmp_path):
    from app.report.ftir_mail import validate_capture_budget
    d=document(tmp_path)
    source='data:image/png;base64,'+base64.b64encode(Path(d.figures[0].path).read_bytes()).decode()
    d.delivery_email={'bodyHtml':('<img src="'+source+'">')*3,'signatureImage':source}
    with pytest.raises(ValueError,match='합계 3장'):
        validate_capture_budget(d)
    d.delivery_email.pop('signatureImage')
    validate_capture_budget(d)
    d.page_edits={'hidden':[_pptx_slide_payloads(d)[1]['pageId']]}
    d.delivery_email['signatureImage']=source
    validate_capture_budget(d)
