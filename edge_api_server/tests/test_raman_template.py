"""Supplied Raman layout preserves measured facts and author editing end to end."""
from copy import deepcopy
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from PIL import Image
import pytest
from app.report.model import ReportDocument, ReportFigure, ReportSection, ReportTable
from app.report.raman_template import VERSION, SIZE, initialize, peak_groups
from app.report.renderers import render_pptx, _pptx_slide_payloads
from app.report.direct_edit import edit_pages, NS
from app.report.editable import ensure_editable_fields, editor_document, apply_edits
from app.report_editor import ReportEdit, _validate_changes


def document(tmp_path, count=1, peaks=4, ratios=2):
    d=ReportDocument('test','Raman 시험 결과','RAMAN',{},'2026-12-09')
    d.sections=[ReportSection('interpretation','해석',paragraphs=['측정된 피크와 선택 비율을 검토했습니다.'])]
    for g in range(count):
        prefix='' if not g else f'graph-{g+1}-'
        path=tmp_path/f'g{g}.png'; Image.new('RGB',(1000,800),'#e4edf0').save(path)
        d.figures.append(ReportFigure(f'g{g}',f'저장 그래프 {g+1}',str(path),prefix+'caption'))
        d.sections += [ReportSection(prefix+'caption','그래프 설명',paragraphs=[f'그래프 {g+1} 해석']),
            ReportSection(prefix+'raman_samples','시료',table=ReportTable(['시료'],[['A'],['B']])),
            ReportSection(prefix+'raman_peaks','피크',table=ReportTable(['시료','피크명','Position','Intensity'],
                [[('A','B')[i%2],f'피크 {g}-{i}',str(1350+i//2*50),str(0.12+i*.01)] for i in range(peaks)])),
            ReportSection(prefix+'raman_ratios','비율',table=ReportTable(['시료','비율명','분자','분모','비율'],
                [[('A','B')[i%2],'ID / IG','D (1350 cm⁻¹)','G (1580 cm⁻¹)',str(.8+i*.1)] for i in range(ratios)]))]
    ensure_editable_fields(d,{'reportContext':{'client':'시험기관','requester':'의뢰자','equipmentName':'테스트 장비','environment':'22 °C · 40 % RH'},
        'reportConditionFields':[{'target':'공통','label':'파장','value':'532 nm'}]},'RAMAN',
        dict(requestNumber='REQ-TEST',limsExperimentCode='RAMAN',equipmentCode='R-01',operatorId='analyst'))
    initialize(d,{})
    d.traceability['ramanTemplateColors']={f'g{i}':{'A':'FF0000','B':'0000FF'} for i in range(count)}
    return d


def test_template_has_native_a4_cover_conditions_and_results(tmp_path):
    d=document(tmp_path); path=tmp_path/'report.pptx';render_pptx(d,path)
    layout=edit_pages(d,path)
    assert layout['ratio']==pytest.approx(SIZE[0]/SIZE[1])
    assert len(layout['pages'])==3
    with ZipFile(path) as z:
        assert len(z.namelist())==len(set(z.namelist()))
        xml=''.join(z.read(f'ppt/slides/slide{i}.xml').decode() for i in range(1,4))
        for value in ['Raman spectra','REQ-TEST','532 nm','22 °C','피크 0-0','0.12','0.13','0.8','0.9']:
            assert value in xml
        for absent in ['Example','Cu 상','MnNi','Spring Boot','RAMANtouch','531.85','100 %','26.10.22']:
            assert absent not in xml
        rel=z.read('ppt/slides/_rels/slide3.xml.rels').decode()
        assert 'Target="report.html"' in rel and 'Target="raw_data.xlsx"' in rel
        assert 'FF0000' in xml and '0000FF' in xml
    refs=[ref for page in layout['pages'] for region in page['regions'] for ref in region['refs']]
    assert 'title' in refs and 'section/raman_peaks/rows/0/3' in refs
    assert 'section/raman_ratios/rows/0/4' in refs and 'section/interpretation/paragraphs/0' in refs
    assert any(o['kind']=='table' for p in layout['pages'] for o in p['objects'])
    assert all(0<=o['x']<=1 and o['x']+o['w']<=1.001 and o['y']+o['h']<=1.001 for p in layout['pages'] for o in p['objects'])


@pytest.mark.parametrize('count,peaks,ratios',[(1,0,0),(1,0,6),(3,19,7),(7,4,0)])
def test_all_graphs_peaks_ratios_paginated_without_loss(tmp_path,count,peaks,ratios):
    d=document(tmp_path,count,peaks,ratios); pages=_pptx_slide_payloads(d)
    assert len(pages)>=2+count
    found={p['editing'].get('figureId') for p in pages[2:]}
    assert found=={f'g{i}' for i in range(count)}
    refs=[ref for p in pages for cells in p['editing'].get('tables',{}).values() for row in cells for cell in row for ref in cell]
    refs += [ref for p in pages for entries in p['editing'].get('bindings',{}).values() for ref in entries]
    for g in range(count):
        prefix='' if not g else f'graph-{g+1}-'
        for i in range(peaks): assert f'section/{prefix}raman_peaks/rows/{i}/3' in refs
        for i in range(ratios): assert f'section/{prefix}raman_ratios/rows/{i}/4' in refs
    for p in pages[2:]:
        root=ET.fromstring(p['xml'])
        for pic in root.findall('.//p:pic',NS):
            if not pic.find('p:nvPicPr/p:cNvPr',NS).get('name').startswith('저장'):continue
            tr=pic.find('p:spPr/a:xfrm',NS); off=tr.find('a:off',NS);ext=tr.find('a:ext',NS)
            assert int(ext.get('cx'))/int(ext.get('cy'))==pytest.approx(1.25,abs=1e-6)
            assert int(off.get('x'))+int(ext.get('cx'))<=5470000


def test_common_positions_do_not_average_intensities_or_infer_tolerance(tmp_path):
    d=document(tmp_path)
    table=d.section('raman_peaks').table
    table.rows=[['A','D','1350','1'],['B','D','1350','2'],['A','G','1580','3'],['B','G','1580.1','4']]
    groups=peak_groups(d,'')
    assert len(groups)==2
    assert [row[0][2] for row in groups[0][1]]==['1','2']
    assert [row[0][1] for row in groups[1][1]]==['1580','1580.1']
    # A sample with no marked peaks must prevent a false all-sample common match.
    d.section('raman_samples').table.rows.append(['C'])
    assert len(peak_groups(d,''))==1


def edits(d):
    value=editor_document(d)
    for s in value['sections']:s.pop('source');s.pop('columns')
    return value


def test_legacy_switch_revision_undo_and_cross_experiment_rejection(tmp_path):
    d=document(tmp_path); d.traceability.pop('reportLayout')
    legacy=_pptx_slide_payloads(d)
    values=edits(d);values['nativeTemplate']=VERSION
    apply_edits(d,_validate_changes(ReportEdit.model_validate(values),d),'RAMAN')
    assert len(_pptx_slide_payloads(d))==3
    values=edits(d);values['nativeTemplate']='legacy'
    apply_edits(d,_validate_changes(ReportEdit.model_validate(values),d),'RAMAN')
    assert [p['xml'] for p in _pptx_slide_payloads(d)]==[p['xml'] for p in legacy]
    values['nativeTemplate']='ftir-compact-20261208'
    with pytest.raises(ValueError,match='기본 양식'):_validate_changes(ReportEdit.model_validate(values),d)


def test_page_reorder_delete_add_and_table_cell_free_edit_use_a4_geometry(tmp_path):
    d=document(tmp_path);path=tmp_path/'report.pptx';render_pptx(d,path);layout=edit_pages(d,path)
    results=layout['pages'][2];table=next(o for o in results['objects'] if o['kind']=='table')
    d.canvas_edits={results['id']:[dict(id=table['id'],tableCells=[dict(row=1,col=3,text='편집한 피크')])]}
    d.page_edits=dict(hidden=[layout['pages'][0]['id']],added=[dict(id='added-test',after=results['id'],title='검토',body='검토 완료')],order=[results['id'],layout['pages'][1]['id']])
    render_pptx(d,path);updated=edit_pages(d,path)
    assert len(updated['pages'])==3
    assert updated['pages'][0]['id']==results['id']
    with ZipFile(path) as z:
        assert '편집한 피크' in z.read('ppt/slides/slide1.xml').decode()
        assert '검토 완료' in z.read('ppt/slides/slide2.xml').decode()
    assert updated['ratio']==layout['ratio']


def test_long_notes_ratio_details_and_blank_cells_are_not_discarded(tmp_path):
    d=document(tmp_path)
    d.section('interpretation').paragraphs=['상세 분석과 한계입니다. '*150+'마지막 해석']
    d.section('raman_ratios').table.rows[0][2]='D (1350 cm⁻¹)\nIntensity=1.23\n구간 1250–1450 cm⁻¹\n'+'검토사항 '*80+'끝 비율'
    pages=_pptx_slide_payloads(d)
    texts=''.join(''.join(ET.fromstring(p['xml']).itertext()) for p in pages)
    assert '마지막해석' in ''.join(texts.split()) and '끝비율' in ''.join(texts.split())
    # LO otherwise applies an 18pt inherited run to empty cells and grows rows.
    assert '\u00a0' in pages[1]['xml']
