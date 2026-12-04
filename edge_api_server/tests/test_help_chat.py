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
        self.calls.append((system,json.loads(user),self.args));return {}
    def chat_completion(self,payload):return self.content,{}

def test_llm_only_receives_bundled_help_and_bounded_explicit_history(monkeypatch):
    monkeypatch.setattr(h,'LocalLlmClient',Model);Model.calls=[]
    payload=h.HelpQuestion(question='피크 삭제',context='FTIR',history=[h.Turn(role='assistant',content='x'*1400)])
    result=h.answer(Settings(storage_root=Path('/tmp/rist-help-unused')),payload)
    assert result['mode']=='llm';assert result['sources'][0]['id']=='peak-delete'
    system,evidence,args=Model.calls[0]
    assert len(evidence['history'][0]['content'])==300
    assert set(evidence)=={'question','context','history','help'}
    assert args[2]<=25 and args[4]<=800
    assert '도움말에 없는' in system
    assert all(set(row)=={'id','title','text'} for row in evidence['help'])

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
    assert h.answer(Settings(storage_root=Path('/tmp/rist-help-unused')),h.HelpQuestion(question='날씨'))['reason']=='no_match'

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
