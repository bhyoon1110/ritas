"""Read-only local-LLM usage help, grounded in versioned, bundled instructions."""
from functools import lru_cache
import json
from hashlib import sha256
from pathlib import Path
from threading import BoundedSemaphore
from typing import Literal

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from .config import Settings
from .errors import ApiException
from .llm_client import LocalLlmClient, LlmError

from .help_screen import validate_screen, describe_screen, asks_about_screen, screen_topic_ids, screen_summary

router = APIRouter()
_slots = BoundedSemaphore(1)
PROMPT = Path(__file__).with_name('help_prompt.txt').read_text(encoding='utf-8')

class Turn(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    role: Literal['user', 'assistant']
    content: str = Field(min_length=1, max_length=1500)
    sourceIds: list[str] = Field(default_factory=list, max_length=4)

class HelpQuestion(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=1000)
    context: Literal['GENERAL', 'FTIR', 'RAMAN', 'TEM', 'XRD'] = 'GENERAL'
    history: list[Turn] = Field(default_factory=list, max_length=20)
    sessionScope: str = Field(default="", max_length=64)
    screen: dict = Field(default_factory=dict)

    @field_validator('screen', mode='before')
    @classmethod
    def screen_is_bounded(cls, value):
        return validate_screen(value)

@lru_cache(maxsize=1)
def topics():
    return json.loads(Path(__file__).with_name('help_topics.json').read_text())['topics']

def normalize(text):
    return ''.join(c for c in text.lower() if c.isalnum())

def retrieve(payload):
    def ranked(text):
        query = normalize(text)
        found = []
        for index, row in enumerate(topics()):
            if row['projects'] and payload.context != 'GENERAL' and payload.context not in row['projects']:
                continue
            score = sum(len(normalize(k)) + 2 for k in row['keywords'] if normalize(k) in query)
            if score:
                found.append((score, -index, row))
        return [row for _, _, row in sorted(found, key=lambda item: item[:2], reverse=True)[:4]]
    direct = ranked(payload.question)
    specific = [row for row in direct if row['id'] != 'start']
    if specific:
        return specific
    if payload.screen and asks_about_screen(payload.question):
        ids = screen_topic_ids(payload.screen, payload.context)
        return [row for key in ids for row in topics() if row['id'] == key]
    if direct:
        return direct
    # Short follow-ups inherit the assistant's last grounded topic, not a generic
    # keyword such as "link" or older report/download questions.
    known = {row['id']: row for row in topics()}
    recent = [known[row['id']] for row in recent_topics(payload)]
    if recent:
        return recent
    return ranked(' '.join(t.content for t in payload.history[-4:] if t.role == 'user'))


def links(rows):
    found = []
    for row in rows:
        for link in row.get('links', []):
            if link['href'] in {'/account#sso-auth', '/account', '/'} and link not in found:
                found.append(link)
    return found[:4]


def sources(rows):
    return [{k: row[k] for k in ('id', 'title', 'text')} for row in rows]

def manual_text():
    # The small, curated manual fits the deployed Gemma4 context. Keywords are
    # only an offline fallback, never a gate to conversational generation.
    return '\n\n'.join('[{id}] {scope} · {title}\n{text}'.format(
        scope='/'.join(row['projects']) or '공통', **row) + (('\n바로가기: ' + ', '.join(link['label'] + ' (' + link['href'] + ')' for link in links([row]))) if links([row]) else '') for row in topics())


def conversation(payload):
    """Keep complete recent exchanges, not orphan assistant instructions."""
    pairs = []
    user = None
    for turn in payload.history[-20:]:
        if turn.role == 'user':
            user = {'role': 'user', 'content': turn.content[:300]}
        elif user is not None:
            pairs.append([user, {'role': 'assistant', 'content': turn.content[:600]}])
            user = None
    kept, size = [], 0
    for pair in reversed(pairs):
        cost = sum(len(turn['content']) for turn in pair)
        if size + cost > 1800:
            break
        kept.insert(0, pair)
        size += cost
    return [turn for pair in kept for turn in pair]


def recent_topics(payload):
    # Topic IDs are context hints, never evidence of completed authentication.
    known = {r['id']: r['title'] for r in topics()}
    for turn in reversed(payload.history):
        if turn.role == 'assistant':
            ids = [key for key in turn.sourceIds if key in known]
            if ids:
                return [{'id': key, 'title': known[key]} for key in dict.fromkeys(ids)]
    return []


def fallback(rows, reason='unavailable', screen=None):
    messages = {
        'busy': '지금 다른 질문에 답변 중입니다. 잠시 후 다시 질문해 주세요.',
        'invalid_response': '답변을 확인하지 못했습니다. 다시 질문해 주세요.',
        'unavailable': '지금 로컬 LLM 대화 연결을 사용할 수 없습니다. 잠시 후 다시 시도하고, 계속되면 관리자에게 연결 상태를 확인해 주세요.',
    }
    answer = messages.get(reason, messages['unavailable'])
    if screen:
        answer = '현재 화면 상태: ' + screen_summary(screen) + '\n\n' + answer
    if rows:
        answer += '\n\n대신 관련 기본 도움말을 안내합니다.\n\n' + '\n\n'.join(row['title'] + '\n' + row['text'] for row in rows[:2])
    return {'answer': answer, 'sources': sources(rows), 'links': links(rows), 'mode': 'manual', 'reason': reason, 'kind': 'fallback'}


def checked_answer(content):
    if len(content) > 10000:
        return None
    try:
        value = json.loads(content.strip().removeprefix('```json').removeprefix('```').removesuffix('```').strip())
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    text, ids, kind = value.get('answer'), value.get('sourceIds'), value.get('kind', 'answer')
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 3000 or kind not in ('answer', 'clarify', 'conversation', 'out_of_scope'):
        return None
    if not isinstance(ids, list) or len(ids) > 4 or (kind == 'answer' and not ids):
        return None
    known = {row['id']: row for row in topics()}
    if any(not isinstance(key, str) or key not in known for key in ids):
        return None
    cited = [known[key] for key in dict.fromkeys(ids)]
    return {'answer': text.strip(), 'sources': sources(cited), 'links': links(cited), 'mode': 'llm', 'reason': '', 'kind': kind}


def navigation_answer(content, rows):
    # If an otherwise valid link-only reply omitted citations, emit our own
    # registered menu guidance. Never display or bless its uncited prose.
    if len(content) > 10000:
        return None
    try:
        value = json.loads(content.strip().removeprefix('```json').removeprefix('```').removesuffix('```').strip())
    except ValueError:
        return None
    if not isinstance(value, dict) or value.get('kind') != 'answer' or value.get('sourceIds') != []:
        return None
    text = value.get('answer')
    if not isinstance(text, str) or not 1 <= len(text) <= 3000:
        return None
    matched = [link for link in links(rows) if link['label'] in text]
    if not matched:
        return None
    cited = [row for row in rows if any(link in matched for link in links([row]))]
    return {'answer': '아래 ' + ', '.join('“' + link['label'] + '”' for link in matched) + ' 버튼을 눌러 해당 화면으로 이동하세요.',
            'sources': sources(cited), 'links': matched, 'mode': 'navigation', 'reason': 'resolved_link', 'kind': 'navigation'}


def answer(settings, payload):
    rows = retrieve(payload)  # Used only if the LLM is unavailable/busy.
    if not _slots.acquire(blocking=False):
        return fallback(rows, 'busy', payload.screen if asks_about_screen(payload.question) else None)
    try:
        if not getattr(settings, 'llm_base_url', ''):
            return fallback(rows, screen=payload.screen if asks_about_screen(payload.question) else None)
        with LocalLlmClient(settings.llm_base_url, settings.llm_model, min(max(settings.llm_timeout_seconds, 1), 25), 0.1,
                            min(max(settings.llm_max_tokens, 128), 900), settings.llm_validate_model) as client:
            request = client.build_request_payload(PROMPT + '\n사용법 자료:\n' + manual_text(),
                json.dumps({'currentScreen': payload.context, 'question': payload.question, 'recentTopics': recent_topics(payload), 'screenState': describe_screen(payload.screen)}, ensure_ascii=False),
                response_format={'type': 'json_object'})
            request['messages'][1:1] = conversation(payload)
            content, _ = client.chat_completion(request)
        return checked_answer(content) or navigation_answer(content, rows) or fallback(rows, 'invalid_response', payload.screen if asks_about_screen(payload.question) else None)
    except (LlmError, ValueError, TypeError, KeyError):
        return fallback(rows, screen=payload.screen if asks_about_screen(payload.question) else None)
    finally:
        _slots.release()

def authorize(request):
    settings = getattr(request.app.state, 'settings', None) or Settings(storage_root=Path('.'))
    context = getattr(request.state, 'auth_context', None)
    if settings.auth_enabled and (context is None or context.status != 'ACTIVE'):
        raise ApiException(401, 'AUTHENTICATION_REQUIRED', '로그인이 필요합니다.')
    return settings

def session_scope(request):
    settings = authorize(request)
    context = getattr(request.state, 'auth_context', None)
    identity = f'{context.user_id}:{context.session_id}' if settings.auth_enabled else 'preview'
    return sha256(('rist-help-v1:' + identity).encode()).hexdigest()


@router.get('/api/v1/help/session')
def session(request: Request):
    return JSONResponse({'storageKey': session_scope(request)}, headers={'Cache-Control': 'no-store'})


@router.post('/api/v1/help/chat')
async def chat(request: Request):
    settings = authorize(request)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 24000:
            raise ApiException(413, 'HELP_INPUT_TOO_LARGE', '질문과 대화 내용을 줄여 주세요.')
    try:
        payload = HelpQuestion.model_validate_json(bytes(raw))
    except ValueError as exc:
        raise ApiException(422, 'HELP_INPUT_INVALID', '질문은 1~1000자, 대화는 최근 20개 이내로 입력하세요.') from exc
    if payload.sessionScope and payload.sessionScope != session_scope(request):
        raise ApiException(409, 'HELP_SESSION_CHANGED', '로그인이 변경되었습니다. 새 대화로 다시 질문하세요.')
    from starlette.concurrency import run_in_threadpool
    result = await run_in_threadpool(answer, settings, payload)
    return JSONResponse(result, headers={'Cache-Control':'no-store'})

@router.get('/assets/help_chat.{kind}', include_in_schema=False)
def asset(kind: str):
    if kind not in {'js', 'css'}:
        return Response(status_code=404)
    return FileResponse(Path(__file__).with_name('help_chat.' + kind), media_type='application/javascript' if kind == 'js' else 'text/css',
                        headers={'Cache-Control':'no-cache', 'X-Content-Type-Options':'nosniff'})

def is_help_page(path):
    return path in {'/', '/account', '/admin/users', '/ftir', '/raman', '/tem', '/xrd', '/voc', '/operations', '/errors', '/report-management', '/my/reports'} or (
        path.startswith(('/api/v1/ftir/report/jobs/', '/api/v1/raman/report/jobs/', '/api/v1/tem/jobs/', '/api/v1/tem/report/jobs/')) and path.endswith('/edit')) or path in {
            '/api/v1/xrd/workbench/', '/api/v1/xrd/workbench/index.html', '/api/v1/xrd/workbench/report.html', '/api/v1/xrd/workbench/analysis.html'}

def with_help_chat(html):
    if 'id="rist-help-assets"' in html:
        return html
    return html.replace('</head>', '<link id="rist-help-assets" rel="stylesheet" href="/assets/help_chat.css"><script defer src="/assets/help_chat.js"></script></head>', 1)
