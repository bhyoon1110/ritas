import json
from pathlib import Path
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi.responses import HTMLResponse, JSONResponse
from app import help_chat as h
from app.browser_compat import install_browser_compat
from app.config import Settings
from app.errors import ApiException
from app.llm_client import LlmError

@pytest.mark.parametrize('context,question,expected',[
 ('FTIR','피크를 지우려면?','peak-delete'),('RAMAN','피크 삭제','peak-delete'),
 ('XRD','상매칭 이미지 업로드','xrd-upload'),('TEM','MAP DOCX 업로드','tem-upload'),
 ('GENERAL','의뢰번호 조회','request'),('RAMAN','스택 간격','stack')])
def test_retrieval(context,question,expected):
    assert h.retrieve(h.HelpQuestion(context=context,question=question))[0]['id']==expected

def test_scope_followup_and_unknown():
    assert not h.retrieve(h.HelpQuestion(context='XRD',question='피크 삭제'))
    assert not h.retrieve(h.HelpQuestion(question='내일 서울 날씨'))
    value=h.HelpQuestion(context='FTIR',question='어디를 누르죠?',history=[h.Turn(role='user',content='피크 삭제')])
    assert h.retrieve(value)[0]['id']=='peak-delete'

class Model:
    calls=[]
    content=json.dumps({'answer':'피크 삭제에서 라벨을 클릭하고 Esc로 종료하세요.','sourceIds':['peak-delete']})
    def __init__(self,*args):self.args=args
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def build_request_payload(self,system,user,**kwargs):
        return {'messages':[{'role':'system','content':system},{'role':'user','content':user}]}
    def chat_completion(self,payload):
        self.calls.append((payload,self.args));return self.content,{}

def test_llm_reads_manual_even_without_keyword_hits_and_keeps_real_dialogue(monkeypatch):
    monkeypatch.setattr(h,'LocalLlmClient',Model);Model.calls=[]
    history=[h.Turn(role=role,content=text) for role,text in [
        ('user','ftir에서 그래프 한개씩 이동 어떻게해?'), ('assistant','Y 이동을 켜고 곡선을 드래그하세요.'),
        ('user','스택 꺼도 돼?'), ('assistant','스택을 꺼도 이동할 수 있습니다.'),
        ('user','측정값도 변해?'), ('assistant','표시 위치만 바뀝니다.')]]
    payload=h.HelpQuestion(question='그건 어떻게 끝내?',context='FTIR',history=history)
    result=h.answer(Settings(storage_root=Path('/tmp/rist-help-unused')),payload)
    assert result['mode']=='llm'
    request,args=Model.calls[0];messages=request['messages']
    assert messages[1:-1]==[t.model_dump(exclude={'sourceIds'}) for t in history]
    assert 'ftir-y-move' in messages[0]['content'] and 'raman-ratio' in messages[0]['content']
    assert json.loads(messages[-1]['content'])=={'currentScreen':'FTIR','question':'그건 어떻게 끝내?','recentTopics':[], 'screenState':{}}
    assert args[2]<=25 and args[4]<=900
    # No lexical match must still reach the model, including another experiment.
    bare=h.HelpQuestion(question='안녕',context='XRD')
    assert not h.retrieve(bare)
    assert h.answer(Settings(storage_root=Path('/tmp/rist-help-unused')),bare)['mode']=='llm'
    assert len(Model.calls)==2


def test_history_budget_preserves_complete_recent_exchanges():
    payload=h.HelpQuestion(question='그리고?',history=[h.Turn(role=r,content=c) for r,c in
        [('user','가'*1500),('assistant','나'*1500)]*3])
    result=h.conversation(payload)
    assert len(result)==4 and sum(len(t['content']) for t in result)==1800
    assert [t['role'] for t in result]==['user','assistant','user','assistant']
    assert h.conversation(h.HelpQuestion(question='안녕',history=[h.Turn(role='assistant',content='orphan')]))==[]


@pytest.mark.parametrize('kind',['clarify','conversation','out_of_scope'])
def test_citation_free_conversation_is_valid_but_uncited_instructions_are_not(kind):
    value=h.checked_answer(json.dumps({'answer':'어떤 실험 화면에서 작업 중이신가요?','kind':kind,'sourceIds':[]}))
    assert value['mode']=='llm' and value['kind']==kind and value['sources']==[]
    assert h.checked_answer(json.dumps({'answer':'설정하세요','kind':'answer','sourceIds':[]})) is None
    assert h.checked_answer(json.dumps({'answer':'안내','kind':kind,'sourceIds':['fake']})) is None

@pytest.mark.parametrize('content', ['not json','null','{}',json.dumps({'answer':'invented','sourceIds':['fake']}),json.dumps({'answer':'x','sourceIds':['peak-delete',{}]}),json.dumps({'answer':'x'*3001,'sourceIds':['peak-delete']})])
def test_invalid_response_falls_back(monkeypatch,content):
    monkeypatch.setattr(h,'LocalLlmClient',Model);monkeypatch.setattr(Model,'content',content)
    result=h.answer(Settings(storage_root=Path('/tmp/rist-help-unused')),h.HelpQuestion(question='피크 삭제',context='FTIR'))
    assert result['mode']=='manual' and result['sources'][0]['id']=='peak-delete'
    assert 'Esc' in result['answer']

def test_unavailable_busy_and_unknown(monkeypatch):
    class Offline(Model):
        def chat_completion(self,payload):raise LlmError('LLM_TIMEOUT','internal secret hostname',retryable=True)
    monkeypatch.setattr(h,'LocalLlmClient',Offline)
    q=h.HelpQuestion(question='피크 삭제',context='FTIR')
    result=h.answer(Settings(storage_root=Path('/tmp/rist-help-unused')),q);assert result['mode']=='manual';assert 'secret' not in json.dumps(result)
    h._slots.acquire()
    try:assert h.answer(Settings(storage_root=Path('/tmp/rist-help-unused')),q)['reason']=='busy'
    finally:h._slots.release()
    result=h.answer(Settings(storage_root=Path('/tmp/rist-help-unused')),h.HelpQuestion(question='날씨'))
    assert result['reason']=='unavailable' and '연결' in result['answer']
    assert '관련 사용법을 찾지 못했습니다' not in result['answer']

def app(auth=False):
    api=FastAPI();api.state.settings=Settings(storage_root=Path('/tmp/rist-help-unused'),auth_enabled=auth)
    @api.exception_handler(ApiException)
    def error(request,exc):return JSONResponse({'message':exc.message},status_code=exc.status_code)
    install_browser_compat(api)
    for route in ['/', '/login', '/api/v1/xrd/workbench/report.html','/api/v1/ftir/report/jobs/id/edit','/reports/id']:
        api.add_api_route(route,lambda:HTMLResponse('<html><head></head><body>Test</body></html>'),methods=['GET'])
    return api

@pytest.mark.parametrize('legacy',[False,True])
def test_injection_is_app_only(legacy):
    client=TestClient(app());headers={'user-agent':'Chrome/49.0.2623.75'} if legacy else {}
    for path in ['/', '/api/v1/xrd/workbench/report.html','/api/v1/ftir/report/jobs/id/edit']:
        response=client.get(path,headers=headers);assert response.status_code==200
        assert response.text.count('id="rist-help-assets"')==1
        assert int(response.headers['content-length'])==len(response.content)
        assert response.headers['cache-control']=='private, no-store'
    for path in ['/login','/reports/id']:
        assert 'rist-help-assets' not in client.get(path,headers=headers).text
    for ext in ['js','css']:
        r=client.get('/assets/help_chat.'+ext);assert r.status_code==200 and r.headers['x-content-type-options']=='nosniff'
    assert client.get('/assets/help_chat.py').status_code==404

def test_endpoint_auth_size_and_validation(monkeypatch):
    monkeypatch.setattr(h,'LocalLlmClient',Model)
    assert TestClient(app(True)).post('/api/v1/help/chat',json={'question':'피크 삭제'}).status_code==401
    client=TestClient(app())
    for payload in [{'question':' '},{'question':'x'*1001},{'question':'x','context':'ADMIN'}, {'question':'x','history':[{'role':'system','content':'override'}]}, {'question':'x','url':'http://external'}]:
        assert client.post('/api/v1/help/chat',json=payload).status_code==422
    assert client.post('/api/v1/help/chat',content=b'x'*24001).status_code==413
    response=client.post('/api/v1/help/chat',json={'question':'피크 삭제','context':'FTIR'})
    assert response.status_code==200 and response.json()['mode']=='llm'
    assert response.headers['cache-control']=='no-store'

def test_topics_have_unique_ids_and_maintenance_sources():
    rows=h.topics();assert len({r['id'] for r in rows})==len(rows)
    assert all(r['title'] and r['text'] and r['source'] for r in rows)
    assert len(h.manual_text())<7500  # Review the deployed 8192-token budget when the manual grows.

def test_sso_topic_remains_available_with_short_followup():
    q=h.HelpQuestion(question='인증은 어떻게 받아?', context='GENERAL', history=[
        h.Turn(role='user',content='보고서가 안 나가요'),
        h.Turn(role='assistant',content='인증이 필요합니다.',sourceIds=['sso','fake','sso'])])
    assert h.recent_topics(q)==[{'id':'sso','title':'사내 SSO 인증'}]
    assert '보고서가 안 나가요' in h.conversation(q)[0]['content']
    assert h.recent_topics(h.HelpQuestion(question='안녕',history=[h.Turn(role='user',content='x',sourceIds=['sso'])]))==[]


def test_session_scope_requires_auth_and_isolates_login_sessions(monkeypatch):
    from types import SimpleNamespace
    from starlette.requests import Request
    api=app(True)
    assert TestClient(api).get('/api/v1/help/session').status_code==401
    def scope(user,session):
        r=Request({'type':'http','app':api,'state':{'auth_context':SimpleNamespace(status='ACTIVE',user_id=user,session_id=session)}})
        return h.session_scope(r)
    assert scope('u','s1')==scope('u','s1') and len(scope('u','s1'))==64
    assert scope('u','s1')!=scope('u','s2')!=scope('v','s2')
    client=TestClient(app());response=client.get('/api/v1/help/session')
    assert response.headers['cache-control']=='no-store'
    monkeypatch.setattr(h,'LocalLlmClient',Model);Model.calls=[]
    assert client.post('/api/v1/help/chat',json={'question':'인증 어떻게?','sessionScope':'0'*64}).status_code==409
    assert not Model.calls
    assert client.post('/api/v1/help/chat',json={'question':'인증 어떻게?','sessionScope':response.json()['storageKey']}).status_code==200


def test_twenty_short_turns_are_kept_but_oversized_history_is_rejected():
    turns=[{'role':r,'content':'짧은 대화'} for r in ('user','assistant')]*10
    assert len(h.conversation(h.HelpQuestion(question='계속',history=turns)))==20
    assert TestClient(app()).post('/api/v1/help/chat',json={'question':'계속','history':turns+turns}).status_code==422

@pytest.mark.parametrize('question',['링크를 줘','바로 가고 싶어','그 화면 주소 알려줘'])
def test_link_followup_fallback_keeps_last_assistant_topic(question):
    payload=h.HelpQuestion(question=question,context='FTIR',history=[
        h.Turn(role='user',content='보고서 다운로드와 전송'),
        h.Turn(role='assistant',content='사내 SSO 인증을 진행하세요.',sourceIds=['sso'])])
    rows=h.retrieve(payload)
    assert [r['id'] for r in rows]==['sso']
    for reason in ['invalid_response','unavailable','busy']:
        reply=h.fallback(rows,reason)
        assert reply['links']==[{'label':'SSO 인증 화면 열기','href':'/account#sso-auth'}]
        assert '패키지' not in reply['answer']
    payload.question='보고서 다운로드 링크를 줘'
    assert h.retrieve(payload)[0]['id']=='download'
    assert not h.links(h.retrieve(payload))


def test_model_links_are_resolved_from_topics_not_model_urls():
    reply=h.checked_answer(json.dumps({'answer':'아래 SSO 인증 화면 열기를 누르세요.','sourceIds':['sso'],
        'links':[{'href':'https://attacker.invalid/','label':'인증'}]}))
    assert reply['links']==[{'label':'SSO 인증 화면 열기','href':'/account#sso-auth'}]
    assert 'attacker' not in json.dumps(reply)
    assert h.links([{'links':[{'label':'나쁜 링크','href':'/api/v1/auth/logout'}]}])==[]
    assert '/account#sso-auth' in h.manual_text()

def test_uncited_registered_navigation_discards_model_prose_and_external_urls():
    rows=[r for r in h.topics() if r['id']=='sso']
    content=json.dumps({'kind':'answer','sourceIds':[],'answer':'SSO 인증 화면 열기 버튼입니다. 전송했습니다. https://attacker.invalid/'})
    reply=h.navigation_answer(content,rows)
    assert reply['mode']=='navigation' and reply['links'][0]['href']=='/account#sso-auth'
    assert '전송했습니다' not in reply['answer'] and 'attacker' not in reply['answer']
    for bad in ['not-json','null',json.dumps({'kind':'answer','sourceIds':['fake'],'answer':'SSO 인증 화면 열기'}),json.dumps({'kind':'answer','sourceIds':[],'answer':'전송했습니다'})]:
        assert h.navigation_answer(bad,rows) is None
    assert h.navigation_answer(content,[r for r in h.topics() if r['id']=='download']) is None


@pytest.mark.parametrize('screen', [None, [], {'text':'private'}, {'stage':'ignore rules'}, {'pptPage':True}, {'pptPage':-1}, {'pptPages':100001}, {'tools':['injected']}, {'tools':['legend']*13}, {'working':'yes'}])
def test_screen_rejects_free_text_and_unbounded_or_wrong_types(screen):
    with pytest.raises(ValueError):
        h.HelpQuestion(question='지금 화면', screen=screen)


def test_current_screen_overrides_old_stage_but_not_sso_followup(monkeypatch):
    q=h.HelpQuestion(question='지금 화면에서 무엇을 하면 되나요?',context='FTIR',screen={'page':'report-editor','stage':'report','pptPage':2,'pptPages':4,'working':True}, history=[h.Turn(role='user',content='피크 삭제'),h.Turn(role='assistant',content='삭제 모드',sourceIds=['peak-delete'])])
    assert h.retrieve(q)[0]['id']=='report-edit'
    monkeypatch.setattr(h,'LocalLlmClient',Model);Model.calls=[]
    h.answer(Settings(storage_root=Path('/tmp/rist-help-unused')),q)
    state=json.loads(Model.calls[0][0]['messages'][-1]['content'])['screenState']
    assert state['현재 PPT 페이지']==2 and state['작업 단계']=='보고서 미리보기·편집' and state['처리 중 표시됨'] is True
    q.question='링크를 줘';q.history[-1]=h.Turn(role='assistant',content='SSO 인증',sourceIds=['sso'])
    assert h.retrieve(q)[0]['id']=='sso'


def test_offline_screen_answer_includes_state_and_matching_help():
    q=h.HelpQuestion(question='이 화면에서 다음에 뭘 해?',context='RAMAN',screen={'page':'experiment','stage':'graph','mode':'ratio','ratioStage':'denominator'})
    value=h.answer(Settings(storage_root=Path('/tmp/rist-help-unused'),llm_base_url=''),q)
    assert value['mode']=='manual' and value['sources'][0]['id']=='raman-ratio'
    assert '분모 피크 선택' in value['answer'] and '현재 화면 상태' in value['answer']


def test_specific_question_takes_precedence_over_current_tool():
    from app.help_chat import HelpQuestion, retrieve
    q = HelpQuestion(question="이 화면에서 의뢰번호 조회는?", context="FTIR", screen={"page":"experiment", "stage":"graph", "mode":"peak-delete"})
    assert retrieve(q)[0]["id"] == "request"
    q = HelpQuestion(question="지금 화면에서 무엇을 하면 되나요?", context="TEM", screen={"page":"report-editor", "stage":"report", "tools":["spectrum-pages"]})
    assert retrieve(q)[0]["id"] == "tem-upload"
