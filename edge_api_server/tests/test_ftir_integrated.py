from pathlib import Path
from xml.etree import ElementTree as ET
import pytest

from app.llm_client import LlmError
from app.report.builders import get_builder
from app.report.editable import transfer_values, editor_document, apply_edits
from app.report.saved_graphs import collection_document, write_graph_images
from app.report.ftir_compact import initialize
from app.report.ftir_integrated import prepare, annotate_groups, group_sections, MODE
from app.report.ftir_interpretation import FLAG
from app.report.renderers import _pptx_slide_payloads, render_pptx
from app.report.direct_edit import edit_pages
from app.report.edited_analysis import analysis_preview
from edge_api_server.tests.test_saved_graphs import parsed_payload

NS={'p':'http://schemas.openxmlformats.org/presentationml/2006/main','a':'http://schemas.openxmlformats.org/drawingml/2006/main'}


def integrated(tmp_path,count):
    payload=parsed_payload(count);graphs=payload['reportGraphs'];builder=get_builder('FTIR')
    job=dict(job_id='test',request_number='',experiment_code='FTIR',equipment_code='',operator_id='')
    doc,spec=collection_document(builder,job,graphs,transfer_values(payload),tmp_path)
    write_graph_images(graphs,tmp_path,tmp_path)
    work=prepare(doc,builder,job,graphs,spec);initialize(doc)
    return doc,work


def bodies(page):
    return [s for s in ET.fromstring(page['xml']).findall('p:cSld/p:spTree/p:sp',NS)
            if s.find('p:nvSpPr/p:cNvPr',NS).get('name').startswith('FTIR interpretation')]


@pytest.mark.parametrize('count',[1,2,3,4,5,6,7,8,10])
def test_one_integrated_box_per_page_and_correct_evidence_scope(tmp_path,count):
    doc,work=integrated(tmp_path,count)
    assert doc.traceability[FLAG]==MODE
    assert not any(s.section_id.startswith('ftir-interpretation-') for s in doc.sections)
    for index,(figures,sid,spec) in enumerate(work):
        doc.section(sid).paragraphs=[f'GROUP_{index}_END 통합 해석입니다.']
        assert [p['position_cm-1'] for p in spec.facts['current_peaks']]==[1700+i*100 for i in range(index*4,min(count,index*4+4))]
        assert len(spec.facts['current_peaks'])==len(figures)
    pages=_pptx_slide_payloads(doc)
    assert len(pages)==1+(count+3)//4
    for index,p in enumerate(pages[1:]):
        assert len(bodies(p))==1
        text=''.join(bodies(p)[0].itertext())
        for number in range(len(work)):assert (f'GROUP_{number}_END' in text)==(number==index)
        assert '공통 결론' not in p['xml'] and 'Interpretation heading' not in p['xml']
    path=tmp_path/'report.pptx';render_pptx(doc,path)
    layout=edit_pages(doc,path)
    for i,(_,sid,_) in enumerate(work):
        assert [r['refs'] for r in layout['pages'][i+1]['regions']]==[['section/'+sid+'/paragraphs/0']]


def test_model_called_once_per_group_not_per_graph_and_final_prose_remains_editable(tmp_path):
    doc,work=integrated(tmp_path,6);calls=[]
    def fake(settings,client,spec,*,processed_dir,logs_dir):
        index=len(calls);calls.append(spec)
        assert spec.requested_slots==['interpretation']
        assert '그래프별 제목·번호 목록' in spec.system_prompt
        assert '그래프 개수로 시료 수·측정 횟수·재현성을 추정하지' in spec.system_prompt
        expected=doc.figures[index*4:index*4+4]
        assert len(list(processed_dir.glob('*.png')))==len(expected)
        assert {p.read_bytes() for p in processed_dir.glob('*.png')}=={Path(f.path).read_bytes() for f in expected}
        return {'interpretation':f'묶음 {index+1}에 대한 하나의 통합 해석입니다.'}
    annotate_groups(doc,work,None,None,tmp_path,tmp_path/'logs',fake)
    assert len(calls)==2
    assert len(analysis_preview(doc)['sections'])==2
    old=doc.section(work[1][1]).paragraphs[:]
    value=editor_document(doc)
    for section in value['sections']:
        section.pop('source');section.pop('columns')
        if section['sectionId']=='interpretation':section['paragraphs']=['전체 특징을 종합하여 수정했습니다.']
    apply_edits(doc,value,'FTIR')
    assert doc.section('interpretation').source=='user'
    assert doc.section(work[1][1]).paragraphs==old


def test_long_integrated_prose_keeps_group_and_never_drops_text(tmp_path):
    doc,work=integrated(tmp_path,5)
    later=_pptx_slide_payloads(doc)[-1]['pageId']
    text='가나다라마바사아자차카타파하'*70+'끝문장'
    doc.section('interpretation').paragraphs=[text]
    pages=_pptx_slide_payloads(doc)
    selected=[p for p in pages[1:] if 'interpretation' in p['editing']['interpretationBindings'].values()]
    assert len(selected)>1 and pages[-1]['pageId']==later
    assert ''.join(n.text or '' for p in selected for n in bodies(p)[0].findall('.//a:t',NS))==text
    assert all(p['editing']['graphIds']==[f.figure_id for f in doc.figures[:4]] for p in selected)


def test_failure_retains_safe_integrated_observations_and_stops_repeated_service_calls(tmp_path):
    doc,work=integrated(tmp_path,5);calls=[]
    def down(*args,**kwargs):
        calls.append(1);raise LlmError('LLM_TIMEOUT','offline',retryable=True)
    annotate_groups(doc,work,None,None,tmp_path,tmp_path/'logs',down)
    assert len(calls)==1 and not doc.llm_used
    assert all(doc.section(sid).source=='rule' for _,sid,_ in work)
    assert '1700' in doc.section(work[0][1]).paragraphs[0]
    assert '2100' in doc.section(work[1][1]).paragraphs[0]
