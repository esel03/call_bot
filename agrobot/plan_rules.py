"""Публикуемые условия плана. Карточка и ответ модели не могут расширить права."""
from copy import deepcopy
import re

from .field_values import needs_spoken


def plan_rules(blocks):
    dialogue = blocks['dialogue']
    fields = {}
    for parent in blocks['schema']['fields']:
        if parent['type'] == 'array<object>':
            for field in parent['fields']:
                fields[parent['key']+'.'+field['key']] = field
        else:
            fields[parent['key']] = parent
    free = not any(f.get('ask_in_call') or f.get('required_for_completion') for f in fields.values())
    purpose = dialogue.get('plan_purpose', 'free' if free and dialogue.get('collect') else 'survey')
    if purpose not in ('survey', 'free', 'agreed'):
        raise ValueError('dialogue.plan_purpose')
    groups = dialogue.get('confirmation_groups', [])
    if type(groups) is not list:
        raise ValueError('dialogue.confirmation_groups')
    used = set()
    for group in groups:
        if (type(group) is not list or not 2 <= len(group) <= 8
                or any(type(path) is not str or path not in fields or path in used
                       or not fields[path].get('ask_in_call') or not needs_spoken(fields[path]) for path in group)
                or len(set(group)) != len(group) or len({path.rpartition('.')[0] for path in group}) != 1):
            raise ValueError('dialogue.confirmation_groups')
        used.update(group)
    optional = dialogue.get('optional_questions', [])
    if type(optional) is not list or len(optional) > 32:
        raise ValueError('dialogue.optional_questions')
    seen = set()
    for q in optional:
        if type(q) is not dict or set(q) != {'path', 'text', 'priority', 'trigger_terms'}:
            raise ValueError('dialogue.optional_questions')
        path, text, terms = q['path'], q['text'], q['trigger_terms']
        field = fields.get(path) if type(path) is str else None
        if (not field or path in seen or not field.get('ask_in_call') or field.get('required_for_completion')
                or type(text) is not str or text != field.get('question') or not 4 <= len(text) <= 240
                or not text.isprintable() or not text.endswith('?') or text.count('?') != 1
                or type(q['priority']) is not int or not 0 <= q['priority'] <= 100
                or type(terms) is not list or not 1 <= len(terms) <= 12
                or any(type(k) is not str or not re.fullmatch(r'[\w -]{2,64}', k)
                       or not k.strip() for k in terms)):
            raise ValueError('dialogue.optional_questions')
        seen.add(path)
    return dict(purpose_kind=purpose, confirmation_groups=deepcopy(groups),
                optional_questions=deepcopy(optional))
