from copy import deepcopy
from pathlib import Path
from xml.etree import ElementTree as ET
import pytest
from app.llm_client import LlmError
from app.report.builders import get_builder
from app.report.editable import document_from_dict, editor_document, transfer_values, apply_edits
from app.report.ftir_compact import initialize
from app.report.ftir_interpretation import prepare, annotate_graphs, section_id
from app.report.ftir_layout import graph_slots
from app.report.saved_graphs import collection_document, write_graph_images
from app.report.renderers import _pptx_slide_payloads, render_pptx
from app.report.direct_edit import edit_pages
from app.report.edited_analysis import analysis_preview
from edge_api_server.tests.test_saved_graphs import parsed_payload


def linked(tmp_path, count=4):
    payload=parsed_payload(count); graphs=payload['reportGraphs']
    job=dict(job_id='test',request_number='',experiment_code='FTIR',equipment_code='',operator_id='')
    builder=get_builder('FTIR')
    document,spec=collection_document(builder,job,graphs,transfer_values(payload),tmp_path)
    write_graph_images(graphs,tmp_path,tmp_path)
    work=prepare(document,builder,job,graphs,spec)
    initialize(document)
    return document,work,spec


def plain(payload):
    return ''.join(ET.fromstring(payload['xml']).itertext())


@pytest.mark.parametrize('count', [1,2,3,4,5,6,7,8,10])
def test_each_page_contains_only_its_graphs_interpretations(tmp_path,count):
    d,work,spec=linked(tmp_path,count)
    for i,f in enumerate(d.figures):
        d.section(section_id(f)).paragraphs=[f'EVIDENCE_{i}_END 고유 해석입니다.']
    d.section('interpretation').paragraphs=['COMMON_RESULT']
    slides=_pptx_slide_payloads(d)
    assert len(slides)==1+(count+3)//4
    seen=[]
    for page in slides[1:]:
        ids=page['editing']['graphIds']; seen+=ids
        text=plain(page)
        for i,f in enumerate(d.figures):
            assert (f'EVIDENCE_{i}_END' in text)==(f.figure_id in ids)
    assert seen==[f.figure_id for f in d.figures]
    assert sum('COMMON_RESULT' in plain(p) for p in slides)==1


def test_three_graphs_tile_full_area_without_fourth_slot(tmp_path):
    d,_,_=linked(tmp_path,3)
    boxes=graph_slots(d.figures)
    assert len(boxes)==3 and any(w==9100000 or h==5480000 for _,_,w,h in boxes)
    for i,(x,y,w,h) in enumerate(boxes):
        for xx,yy,ww,hh in boxes[i+1:]:
            assert x+w<=xx or xx+ww<=x or y+h<=yy or yy+hh<=y


def test_long_prose_keeps_graph_group_and_later_page_identity(tmp_path):
    d,_,_=linked(tmp_path,5)
    for f in d.figures:d.section(section_id(f)).paragraphs=['짧은 해석']
    before=_pptx_slide_payloads(d); later=before[-1]['pageId']
    text='가나다라마바사아자차카타파하'*80+'마지막결론'
    d.section(section_id(d.figures[0])).paragraphs=[text]
    after=_pptx_slide_payloads(d)
    assert len(after)>len(before) and after[-1]['pageId']==later
    collected=[]
    ns={'p':'http://schemas.openxmlformats.org/presentationml/2006/main','a':'http://schemas.openxmlformats.org/drawingml/2006/main'}
    for p in after[1:]:
        for shape in ET.fromstring(p['xml']).findall('p:cSld/p:spTree/p:sp',ns):
            name=shape.find('p:nvSpPr/p:cNvPr',ns).get('name')
            if p['editing']['interpretationBindings'].get(name)==section_id(d.figures[0]):
                assert d.figures[0].figure_id in p['editing']['graphIds']
                collected.append(''.join(n.text or '' for n in shape.findall('.//a:t',ns)))
    assert ''.join(collected)==text


def test_graph_local_model_evidence_images_fallback_and_editing(tmp_path):
    d,work,spec=linked(tmp_path,3)
    original=[deepcopy(s.facts) for _,s in work]; calls=[]
    def fake(settings,client,item,*,processed_dir,logs_dir):
        calls.append(item)
        assert item.requested_slots==['interpretation']
        if logs_dir.name=='common':
            assert not list(processed_dir.glob('*.png'))
            return {'interpretation':'공통검토'}
        index=int(logs_dir.name.split('-')[1])-1
        assert item.facts==original[index]
        assert [p['position_cm-1'] for p in item.facts['current_peaks']]==[1700+100*index]
        assert (processed_dir/'graph.png').read_bytes()==Path(d.figures[index].path).read_bytes()
        if index==1:raise LlmError('LLM_RESPONSE_INVALID','invalid',retryable=False)
        return {'interpretation':f'개별해석-{index}'}
    fallback=d.section(section_id(d.figures[1])).paragraphs[:]
    annotate_graphs(d,work,spec,None,None,tmp_path,tmp_path/'logs',fake)
    assert len(calls)==4
    assert d.section(section_id(d.figures[0])).paragraphs==['개별해석-0']
    assert d.section(section_id(d.figures[1])).paragraphs==fallback
    assert d.section(section_id(d.figures[1])).source=='rule'
    assert d.section(section_id(d.figures[2])).paragraphs==['개별해석-2']
    assert d.section('interpretation').paragraphs==['공통검토']
    assert d.llm_error=='비교 그래프 2: LLM_RESPONSE_INVALID'
    restored=document_from_dict(d.to_dict(),image_path=Path(d.figures[0].path)); restored.figures=d.figures
    ppt=tmp_path/'test.pptx';render_pptx(restored,ppt)
    refs=[r['refs'] for p in edit_pages(restored,ppt)['pages'][1:] for r in p['regions']]
    for f in d.figures: assert ['section/'+section_id(f)+'/paragraphs/0'] in refs
    result=analysis_preview(d)
    assert all(any(s['heading']==f.title+' · 해석' for s in result['sections']) for f in d.figures)
    edited=editor_document(d)
    for s in edited['sections']:
        s.pop('source');s.pop('columns')
        if s['sectionId']==section_id(d.figures[2]):s['paragraphs']=['분석자 수정']
    apply_edits(d,edited,'FTIR')
    assert d.section(section_id(d.figures[2])).source=='user'
    assert d.section(section_id(d.figures[0])).paragraphs==['개별해석-0']


def test_service_outage_stops_repeated_calls_and_retains_fallbacks(tmp_path):
    d,work,spec=linked(tmp_path,5); calls=[]
    def down(*args,**kwargs):
        calls.append(1);raise LlmError('LLM_CONNECTION_FAILED','offline',retryable=True)
    annotate_graphs(d,work,spec,None,None,tmp_path,tmp_path/'logs',down)
    assert len(calls)==1 and not d.llm_used
    assert all(d.section(section_id(f)).paragraphs for f in d.figures)
    assert all(d.section(section_id(f)).source=='rule' for f in d.figures)


def test_no_peaks_and_same_titles_keep_distinct_sections(tmp_path):
    d,work,spec=linked(tmp_path,2)
    d.figures[0].title=d.figures[1].title='같은 이름'
    assert section_id(d.figures[0])!=section_id(d.figures[1])
    for _,item in work:item.facts.update(current_peaks=[],visible_peak_count=0,included_peak_count=0)
    def empty(settings,client,item,**kwargs):
        if kwargs['logs_dir'].name!='common':
            assert not item.facts['current_peaks'] and '피크가 없으면' in item.system_prompt
        return {'interpretation':'피크 기반 해석 근거가 없습니다.'}
    annotate_graphs(d,work,spec,None,None,tmp_path,tmp_path/'logs',empty)
    assert all('근거가 없습니다' in d.section(section_id(f)).paragraphs[0] for f in d.figures)


@pytest.mark.parametrize('count',[1,2,3,4,5])
def test_linked_pictures_and_text_fit_slide_without_distortion(tmp_path,count):
    from PIL import Image
    d,_,_=linked(tmp_path,count)
    for i,f in enumerate(d.figures):
        Image.new('RGB',(300+150*i,600 if i%2 else 240),'navy').save(f.path)
        d.section(section_id(f)).paragraphs=['좌표와 피크를 확인했습니다.']
    ns={'p':'http://schemas.openxmlformats.org/presentationml/2006/main','a':'http://schemas.openxmlformats.org/drawingml/2006/main'}
    for p in _pptx_slide_payloads(d)[1:]:
        boxes=[];root=ET.fromstring(p['xml'])
        for pic in root.findall('p:cSld/p:spTree/p:pic',ns):
            name=pic.find('p:nvPicPr/p:cNvPr',ns).get('name')
            if not name.startswith('비교 그래프'):continue
            f=next(f for f in d.figures if f.title==name)
            tr=pic.find('p:spPr/a:xfrm',ns);off,ext=tr.find('a:off',ns),tr.find('a:ext',ns)
            x,y,w,h=[int(v) for v in (off.get('x'),off.get('y'),ext.get('cx'),ext.get('cy'))]
            iw,ih=Image.open(f.path).size
            assert w/h==pytest.approx(iw/ih,abs=1e-5)
            assert x>=280000 and y>=950000 and x+w<=9380000 and y+h<=6430000
            for xx,yy,ww,hh in boxes:assert x+w<=xx or xx+ww<=x or y+h<=yy or yy+hh<=y
            boxes.append((x,y,w,h))
        for shape in root.findall('p:cSld/p:spTree/p:sp',ns):
            name=shape.find('p:nvSpPr/p:cNvPr',ns).get('name')
            if not name.startswith(('FTIR interpretation','Interpretation heading')):continue
            tr=shape.find('p:spPr/a:xfrm',ns);off,ext=tr.find('a:off',ns),tr.find('a:ext',ns)
            assert int(off.get('y'))+int(ext.get('cy'))<=6430000
