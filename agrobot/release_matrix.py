"""Frozen A41 → coverage → acceptance, without interpreting a documentary '+' as a pass."""

import re

from .release_contract import SPEC, sha

FROZEN = {
    'coverage': '68c0005706d04a91524b7c05bdcc0501ceb2dcc48932de9dbf3c6a0cb9dc89ff',
    'acceptance': 'ae2d9eff4c68d6f9277594f78dc7aba75980b332095e901ea889e96605d4e199',
    '01-register': '1b219b3995c8ebd55bf0e0f4359e993b3637a446f3a0c6ed7c1a11f477e16878',
    'PRD': '81758e82498d14e5716424b5d453094171f779e9c899e06c5337068292f3bc1a',
}
# Keys are abbreviated exactly as in coverage:3. T, L, R denote Т, Л, Р.
# Multiple rows for a probe require separate evidence, not alternative routes.
LOCAL = {
    'A01': 'profile reopen edit bad-link forbidden cancel', 'A02': 'null zero false empty invalid',
    'A03': 'csv paste duplicate missing cross-campaign', 'A05': 'busy no-answer rejected failed limit',
    'A06': 'E20 changed incomplete outside ambiguous', 'A07': 'ban repeat non-target legacy',
    'A13': 'correct ambiguous missing interrupted', 'A14': 'E18 reversed repeat ambiguous',
    'A15': 'E17-before E17-after replay foreign-result edit ban',
    'A16': 'Б1 Б2 Б3 Б4 Б5 E19 E20 interrupted no-slot slot',
    'A17': 'csv json failure denied', 'A18': 'rental broken-reference',
    'A20': 'install restart profile boundaries calendar', 'A21': 'restart-plan restart-dial',
    'P01': 'inherit forbidden revoked', 'P02': 'migration twice race version unknown',
    'P03': 'required optional correct',
    'P06': 'platform compute owner pbx did manager campaign run decrease combined',
    'P07': 'pause before after repeated', 'P08': 'weights blocked starvation',
    'P09': 'E23 protect cancel', 'P10': 'shared other E21-default E21-edited',
    'P11': 'E22-before E22-after local reimport', 'P12': '200ms 3s late missing lost stale',
    'P13': 'early start last end tomorrow cancelled', 'P14': 'same-turn foreign',
    'P16': 'line-first voice-first replay', 'P17': 'screens export denied',
    'NТ1': 'same', 'NТ2': 'distinct', 'NТ3': 'repeat-default repeat-edited',
    'NТ4': 'E21-default E21-edited zero invalid window cancel', 'NТ5': 'before after',
    'NТ6': 'last-final', 'NТ7': 'early allowed expired window',
    'NТ8': '59s 60s unknown stale', 'NТ9': 'parallel local owner', 'VA-06': 'busy ban',
    'VТ2': 'local-only filtered offline late',
}
LINES = {
    'A04': 'caller-hangup peer-hangup missing-did codec', 'A05': 'busy no-answer late',
    'A07': 'owner local', 'A08': 'speech silence machine', 'A09': 'interrupt stale',
    'A19': 'dual pause shared single-channel', 'A21': 'restart-dial',
    'P04': 'two-contacts', 'P05': 'two-campaigns', 'P10': 'same distinct',
    'P11': 'before after', 'P14': 'overlap', 'P19': 'dual pause single-channel',
    'VA-01': 'duplex', 'VA-02': 'correction', 'VA-03': 'flush stale',
    'VA-06': 'busy ban', 'VТ3': 'pause correction', 'VТ4': 'normal slow',
    **{f'NТ{i}': 'line' for i in range(1, 10)},
}
REST = {
    'A10': 'csv json markdown live empty stale conflict',
    'A11': ' '.join(f'{op}-{ms}-{state}' for op in ('read', 'write')
                    for ms in (990, 1000, 1010, 2990, 3000, 3010, 'lost')
                    for state in ('active', 'ended')),
    'A12': 'replace decline no-id retry', 'A14': 'E18', 'A15': 'E17-before E17-after',
    'A18': 'rental', 'A21': 'restart-effect', 'P01': 'revoke', 'P15': 'reversed late',
    'VA-05': 'late-id', 'VA-08': 'rental',
}
MODES = ('solo', 'contacts', 'campaigns', 'dual')
ROUTES = {
    'UI': LOCAL,
    'T': {**LINES, 'A04': 'echo media models ' + LINES['A04'],
          'VA-04': 'one two overflow', 'VA-07': 'break', 'VТ1': 'plan extra old'},
    'L': {**LINES, 'A04': 'sip api ' + LINES['A04']},
    'R': REST,
    'cloud': {'VТ2': 'synthetic revoked forbidden filter-failure before during slow'},
    'models': {'VA-02': 'stt final-only', 'A08': 'llm tts', 'A09': 'cancel'},
    **{f'audio-{route}': {'P18': ' '.join(MODES), 'A08': 'latency', 'A09': 'stops',
                          'VТ4': 'slow'} for route in ('T', 'L')},
}
# Extra requirements scoped to a variant rather than every row of a shared probe.
SPECIAL = {'R-137': {'restart-plan', 'restart-dial'}, 'R-138': {'restart-effect'},
           'R-151': {'calendar'}, 'R-130': {'install'}, 'R-131': {'install', 'restart'},
           'R-129': {'install', 'profile', 'restart'}, 'M-02': {'boundaries'},
           **{f'R-{i}': {'boundaries'} for i in range(140, 149)}}


def expand(token):
    if re.fullmatch('[AP][0-9]{2}', token):
        return ('AC-F-' if token[0] == 'A' else 'AC-MP-') + token[1:]
    return token


def rows(text, pattern):
    result = {}
    for number, line in enumerate(text.splitlines(), 1):
        cells = line.strip('|').split('|')
        if line.startswith('|') and re.fullmatch(pattern, cells[0]):
            if cells[0] in result:
                raise ValueError('duplicate key')
            result[cells[0]] = (number, cells)
    return result


def group(key):
    if key == 'R-010':
        return 'dual'
    if key == 'M-02' or 'R-140' <= key <= 'R-148':
        return 'boundaries'
    if 'R-136' <= key <= 'R-138':
        return 'bonus'
    return 'MVP' if key.startswith('R-') else 'extensions'


def scenarios():
    """Enumerate the executable route/variant addresses without asserting documentary coverage."""
    cases = {}
    for route, program in ROUTES.items():
        for token, variants in program.items():
            probe = expand(token)
            for variant in variants.split():
                key = f'{route}.{probe}.{variant}'
                if key in cases:
                    raise ValueError('duplicate scenario: ' + key)
                cases[key] = dict(route=route, probe=probe, variant=variant)
    return cases


def registry(files):
    docs = {}
    for name, digest in FROZEN.items():
        data = files[SPEC + name + '-v4.1.md']
        if sha(data) != digest:
            raise ValueError('revision: ' + name)
        docs[name] = data.decode()
    pattern = r'[RNMV]-[0-9]+'
    register = rows(docs['01-register'], pattern)
    coverage = rows(docs['coverage'], pattern)
    acceptance = rows(docs['acceptance'], r'AC-(?:F|MP)-\d\d|VA-\d\d|[NV]Т\d')
    expected = {f'{prefix}-{i:0{width}d}' for prefix, count, width in
                [('R', 152, 3), ('N', 20, 2), ('M', 47, 2), ('V', 28, 2)]
                for i in range(1, count + 1)}
    if register.keys() != expected or coverage.keys() != expected or len(acceptance) != 61:
        raise ValueError('registry')
    ids = {}
    probes = {p: dict(line=n, criteria=c[1:], ids=[], cases=[]) for p, (n, c) in acceptance.items()}
    for key, (line, cells) in coverage.items():
        if key == 'R-139':
            continue
        links = [expand(token) for token in cells[4].split()]
        if not links or len(set(links)) != len(links):
            raise ValueError('links')
        ids[key] = dict(group=group(key), register=register[key][0], coverage=line,
                        prd=cells[2], mechanism=cells[3], observation=cells[6], probes=links)
        for p in links:
            probes[p]['ids'].append(key)
    cases = scenarios()
    for key, case in cases.items():
        probe = probes[case['probe']]
        bound = [i for i in probe['ids'] if i not in SPECIAL or case['variant'] in SPECIAL[i]]
        if not bound:
            raise ValueError('case: ' + key)
        probe['cases'].append(key)
        case['ids'] = bound
    for probe in probes.values():
        bound = {i for key in probe['cases'] for i in cases[key]['ids']}
        if not bound or bound != set(probe['ids']):
            raise ValueError('missing probe link')
    return dict(ids=ids, probes=probes, cases=cases, excluded=['46/R-139'],
                demo=docs['acceptance'].splitlines()[137:143],
                method=docs['acceptance'].splitlines()[121:136])
