"""Bounded UI hints, never document text, identity, authorization or action results."""
import json
from pathlib import Path
SCHEMA = json.loads(Path(__file__).with_name('help_screen_schema.json').read_text())


def validate_screen(value):
    if not isinstance(value, dict) or any(key not in SCHEMA for key in value):
        raise ValueError('지원하지 않는 화면 상태입니다.')
    for key, item in value.items():
        field = SCHEMA[key]
        kind = field['type']
        valid = (kind == 'bool' and type(item) is bool
                 or kind == 'count' and type(item) is int and 0 <= item <= 100000
                 or kind == 'choice' and isinstance(item, str) and item in field['choices']
                 or kind == 'choices' and isinstance(item, list) and len(item) <= 12
                 and all(isinstance(v, str) and v in field['choices'] for v in item))
        if not valid:
            raise ValueError('지원하지 않는 화면 상태 값입니다.')
    return value


def describe_screen(value):
    result = {}
    for key, item in value.items():
        field = SCHEMA[key]
        if field['type'] == 'choice': item = field['choices'][item]
        elif field['type'] == 'choices': item = [field['choices'][v] for v in item]
        result[field['label']] = item
    return result


def asks_about_screen(question):
    text = ''.join(c for c in question.lower() if c.isalnum())
    return any(s in text for s in ('지금화면', '이화면', '현재화면', '다음에뭘', '다음에무엇', '이제뭐'))


def screen_topic_ids(screen, context):
    if not screen: return []
    if screen.get('page') == 'account': return ['sso', 'account']
    if screen.get('page') == 'operations': return ['account']
    if screen.get('page') == 'voc': return ['voc']
    tools = screen.get('tools', [])
    if 'history' in tools: return ['history']
    if 'spectrum-pages' in tools: return ['tem-upload', 'pages']
    mode = screen.get('mode')
    mode_topics = {'legend':'legend','peak-delete':'peak-delete','peak-add':'peak-add',
        'peak-coordinate':'peak-add','peak-recommend':'peak-llm','ratio':'raman-ratio',
        'axis-settings':'axis','axis-scale':'axis','zoom':'axis','crop':'axis',
        'y-drag':'ftir-y-move' if context == 'FTIR' else 'stack'}
    if mode in mode_topics: return [mode_topics[mode]]
    if screen.get('tab') == 'classes': return ['xrd-phase']
    if screen.get('stage') == 'upload':
        return [{'FTIR':'ftir-upload','RAMAN':'raman-upload','TEM':'tem-upload','XRD':'xrd-upload'}.get(context,'start')]
    return {'graph':['graphs','axis'],'viewer':['xrd-phase'],'analysis':['xrd-upload'],
            'report':['report-edit','pages'],'save':['download','mail']}.get(screen.get('stage'), ['start'])


def screen_summary(value):
    def display(item):
        if type(item) is bool: return '예' if item else '아니요'
        if isinstance(item, list): return ', '.join(item) or '없음'
        return str(item)
    return ' · '.join(key + ': ' + display(item) for key, item in describe_screen(value).items())
