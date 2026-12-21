"""AC-MP-18. Import aligned evidence, never infer audibility from enqueue/send.

Times are integer nanoseconds in the common capture domain. error_ns is the
upper bound on *duration* uncertainty (including drift and quantization).
One Series is one route/mode/run, including failed episodes. The operator
supplies receiver annotations and clock calibration, not a pass flag.
"""
from collections import Counter
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
from time import monotonic_ns
from uuid import uuid4

from .parallel_stand import MODES, CAMPAIGNS, intersection, line_sessions


PASS = 'пройдено'
FAIL = 'нарушение'
UNKNOWN = 'не подтверждено'
NOT_RUN = 'не запускалось'
ROUTES = ('Т', 'Л')
ORDINARY = ('ordinary', 'knowledge', 'slow_background')
EXCLUDED = ('greeting', 'bridge', 'business_api')
MS = 1_000_000


def _time(value):
    return type(value) is int and value >= 0


def _id(value):
    return type(value) is str and bool(value.strip())


def _names(items):
    return (type(items) is list and all(map(_id, items)) and len(items) == len(set(items)))


def percentile(values):
    if not values:
        return None, None
    rank = (9 * len(values) + 9) // 10
    return rank, sorted(values)[rank - 1]


def latency(samples_ns, error_ns):
    if not _time(error_ns) or not all(map(_time, samples_ns)):
        raise ValueError('duration or uncertainty')
    ordered = sorted(samples_ns)
    rank, p90 = percentile(ordered)
    count = sum(x <= 1500 * MS for x in ordered)
    return dict(sorted_ns=ordered, n=len(ordered), rank=rank, p90_ns=p90,
                within_goal=count, goal_percent=100 * count / len(ordered) if ordered else None,
                status=bound(p90, error_ns, 2000 * MS) if len(ordered) == 30 else UNKNOWN)


def bound(value, error, limit):
    if not _time(value) or not _time(error):
        return UNKNOWN
    if value - error > limit:
        return FAIL
    return PASS if value + error <= limit else UNKNOWN


def aligned_sessions(db, owner_id, annotations, *, anchor_utc, anchor_ns):
    """Join receiver tracks to actual calls in side order. No invented answer.

    annotations: ordered list of {call_id, track_id, speech_ns, did}, where
    DID is the observed route, not a fallback from the campaign profile.
    The synchronized anchor maps persisted UTC to the receiver timeline.
    """
    if not _time(anchor_ns) or anchor_utc.utcoffset() is None or len(annotations) not in (1, 2):
        raise ValueError('alignment')

    def aligned(stamp):
        delta = datetime.fromisoformat(stamp) - anchor_utc
        return anchor_ns + ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1000

    journal = line_sessions(db, owner_id)
    calls = []
    result = []
    for annotation in annotations:
        call, = [c for c in journal if c['call_id'] == annotation['call_id']]
        if (not call['ended_at'] or not call['media_session_id'] or annotation['did'] != call['did']
                or call['routed_did'] is not None and call['routed_did'] != annotation['did']):
            raise ValueError('unverified route')
        calls.append(call)
        result.append(dict(call, answer_ns=aligned(call['answered_at']), end_ns=aligned(call['ended_at']),
                           session_id=call['media_session_id'], track_id=annotation['track_id'],
                           speech_ns=annotation['speech_ns']))
    if len(calls) == 2 and not intersection(*calls):
        raise ValueError('no active overlap')
    return result


class Series:
    def __init__(self, route, mode, metadata, *, variant='base'):
        if route not in ROUTES or mode not in MODES or variant not in ('base', 'early', 'slow'):
            raise ValueError('series')
        self.data = dict(run_id=uuid4().hex, route=route, mode=mode, variant=variant,
                         metadata=deepcopy(metadata), episodes=[], marks=[])

    def mark(self, kind, **identity):
        stamp = monotonic_ns()
        self.data['marks'].append(dict(at_ns=stamp, kind=kind, identity=deepcopy(identity)))
        return stamp

    def capture_pipeline(self, pipeline):
        """Snapshot on the owning loop at interruption/drain, before ring eviction."""
        stats = pipeline.stats()
        return self.mark('pipeline', session_id=pipeline.session_id,
                         max_read_delay_ms=stats.max_read_delay_ms, missing_marks=stats.missing_marks,
                         errors=list(stats.errors), events=[asdict(t) for t in stats.trace],
                         synthesis=asdict(stats.synthesis) if stats.synthesis else None)

    def add(self, episode_id, kind, session_id, *, start_ns, sessions, outcome,
            first_content_ns=None, interruption=None, active_workers=None, buffers=None,
            clock_offset_ns=None, cloud_wait=None):
        """start_ns: receiver speech END for ordinary, ONSET for interruptions.

        sessions: route-ordered aligned_sessions() output. active_workers and
        buffers come from the inventory at onset, not just completed tasks.
        For interruption, pass the pipeline InterruptionTrace after drainage.
        """
        row = dict(episode_id=episode_id, kind=kind, session_id=session_id, start_ns=start_ns,
                   sessions=deepcopy(sessions), outcome=outcome, first_content_ns=first_content_ns,
                   cloud_wait=cloud_wait, recorded_ns=monotonic_ns())
        if kind == 'interrupt':
            row.update(offset_ns=clock_offset_ns)
            if interruption is not None:
                report = interruption.report()
                names = set(report['at_ms']) | set(report['missing'])
                if active_workers is None:
                    active_workers = sorted(names & {'llm', 'tts'})
                if buffers is None:
                    buffers = sorted(names & {'tx', 'gateway', 'synthesis'})
                row.update(key=asdict(report['key']), at_ms=report['at_ms'],
                           captured_ms=report['speech_started_ms'], missing=report['missing'],
                           last_audible_ms=report['last_audible_ms'])
            row.update(workers=list(active_workers or ()), buffers=list(buffers or ()))
        self.data['episodes'].append(row)

    def save(self, directory):
        path = Path(directory) / (self.data['run_id'] + '.json')
        encoded = json.dumps(self.data, allow_nan=False, ensure_ascii=False)
        with path.open('x', encoding='utf-8') as stream:
            stream.write(encoded)
        return path


def _calibration(meta):
    if not isinstance(meta, dict) or not all(_id(meta.get(k)) for k in (
            'corpus', 'build', 'hardware', 'models', 'codec', 'load', 'settings', 'adapter')):
        return False
    if not _time(meta.get('warmup_ns')) or not _time(meta.get('error_ns')):
        return False
    clocks = meta.get('clocks')
    if not isinstance(clocks, dict) or not {'worker', 'gateway', 'receiver'} <= clocks.keys():
        return False
    for clock in clocks.values():
        if not isinstance(clock, dict) or not all(_time(clock.get(k)) for k in ('start_ns', 'end_ns')):
            return False
        if clock['end_ns'] <= clock['start_ns'] or type(clock.get('drift_ns')) is not int:
            return False
    return True


def _interval(row, mode):
    sessions = row.get('sessions')
    if not isinstance(sessions, list) or len(sessions) != len(MODES[mode]):
        return None
    for s, campaign in zip(sessions, MODES[mode]):
        if (not isinstance(s, dict) or not _id(s.get('campaign_id')) or not _id(s.get('manager_id'))
                or (s['campaign_id'] in CAMPAIGNS and (s['campaign_id'] != campaign
                    or s['manager_id'] != CAMPAIGNS[campaign][0]))
                or (s['campaign_id'] not in CAMPAIGNS and (not _id(s.get('owner_id'))
                    or not _id(s.get('reservation_id')) or s.get('media_session_id') != s.get('session_id')))
                or not all(_id(s.get(k)) for k in ('session_id', 'track_id', 'did', 'attempt_id', 'call_id', 'job_id', 'run_id'))
                or s.get('routed_did') is not None and s['routed_did'] != s['did']
                or not all(_time(s.get(k)) for k in ('answer_ns', 'end_ns', 'speech_ns'))):
            return None
    if len(sessions) == 2:
        a, b = sessions
        if (any(a[k] == b[k] for k in ('track_id', 'session_id', 'attempt_id', 'call_id', 'job_id'))
                or a.get('owner_id') != b.get('owner_id')
                or (a['campaign_id'] == b['campaign_id']) != (mode == 'same')
                or (a['manager_id'] != b['manager_id']) != (mode == 'dual')
                or (a['run_id'] == b['run_id']) != (mode == 'same')
                or (a['did'] != b['did']) != (mode == 'dual')):
            return None
    start = max(s['answer_ns'] for s in sessions)
    end = min(s['end_ns'] for s in sessions)
    if not all(start <= s['speech_ns'] < end for s in sessions):
        return None
    if not _time(row.get('start_ns')) or not start <= row['start_ns'] < end:
        return None
    for side, s in enumerate(sessions):
        if s['session_id'] == row.get('session_id'):
            return side, end
    return None


def _interruption(row, end, error):
    workers, buffers = row.get('workers'), row.get('buffers')
    at, offset, key = row.get('at_ms'), row.get('offset_ns'), row.get('key')
    if (not _names(workers) or not workers or not _names(buffers)
            or any(w.split(':')[0] not in ('llm', 'tts') for w in workers)
            or not {'gateway', 'tx'} <= set(buffers) or set(workers) & set(buffers)
            or not isinstance(at, dict) or type(offset) is not int or not isinstance(key, dict)
            or key.get('session_id') != row.get('session_id') or not _time(key.get('playback_epoch'))
            or not all(_id(key.get(k)) for k in ('response_id', 'turn_id'))):
        return None
    start = row['start_ns']
    captured = row.get('captured_ms')
    issues = []
    if not _time(captured) or abs(captured * MS + offset - start) > error:
        issues.append('onset')
    if row.get('missing') != [] or set(at) != set(workers + buffers):
        issues.append('inventory')
    elapsed = {}
    for name, value in at.items():
        if not _id(name) or not _time(value) or value * MS + offset < start:
            issues.append('invalid:' + str(name))
            continue
        delta = value * MS + offset - start
        if value * MS + offset >= end or (name in workers and (not delta or value == captured)):
            issues.append('outside:' + name)
        elapsed[name] = delta
    tail = row.get('last_audible_ms')
    if tail is not None:
        if not _time(tail) or not start <= tail * MS + offset < end:
            issues.append('tail')
            tail = None
        else:
            tail = tail * MS + offset - start
    return dict(episode_id=row['episode_id'], key=key, issues=issues, elapsed_ns=elapsed,
                stop_ns=max((elapsed[n] for n in workers if n in elapsed), default=None),
                clear_ns=max((elapsed[n] for n in buffers if n in elapsed), default=None), tail_ns=tail)


def analyze(series):
    """No pooling. A missing episode is not proof of a system omission."""
    mode, meta = series['mode'], series.get('metadata')
    if mode not in MODES or series['route'] not in ROUTES:
        raise ValueError('cell')
    valid = _calibration(meta)
    error = meta['error_ns'] if valid else 0
    rows = series['episodes']
    counts, ids, keys, onsets = Counter(), set(), set(), set()
    bindings = {}
    responses = set()
    routes = {}
    lost, missed, violations, excluded, cuts, replies = [], [], [], [], [], {}
    if not valid:
        lost.append('calibration')
    for mark in series.get('marks', []):
        if mark.get('kind') == 'pipeline' and mark['identity'].get('missing_marks'):
            lost.append('pipeline_marks')
    for row in rows:
        if not isinstance(row, dict):
            lost.append('invalid_row')
            continue
        eid, kind = row.get('episode_id'), row.get('kind')
        if kind in EXCLUDED:
            excluded.append(eid)
            continue
        if row.get('outcome') == 'system_miss' and kind in (*ORDINARY, 'interrupt'):
            missed.append(eid)
            continue
        if not _id(eid) or eid in ids or kind not in (*ORDINARY, 'interrupt'):
            lost.append('identity')
            continue
        ids.add(eid)
        interval = _interval(row, mode)
        if not interval or row.get('outcome') != 'observed':
            lost.append(eid)
            continue
        side, end = interval
        onset = row['session_id'], row['start_ns']
        if onset in onsets:
            lost.append(eid)
        onsets.add(onset)
        for index, session in enumerate(row['sessions']):
            route = (session.get('owner_id'), session['campaign_id'], session['manager_id'], session['did'])
            if routes.setdefault(index, route) != route:
                lost.append(eid)
            binding = (index, session['track_id'], session['did'], session['answer_ns'], session['end_ns'],
                       session['attempt_id'], session['call_id'], session['job_id'], session['run_id'])
            if bindings.setdefault(session['session_id'], binding) != binding:
                lost.append(eid)
        if kind in ORDINARY:
            sound = row.get('first_content_ns')
            if not _time(sound) or not row['start_ns'] <= sound < end:
                lost.append(eid)
                continue
            answer = row['session_id'], sound
            if answer in responses:
                lost.append(eid)
                continue
            responses.add(answer)
            replies[eid] = sound - row['start_ns']
            counts['reply', side] += 1
        else:
            cut = _interruption(row, end, error)
            if cut is None:
                lost.append(eid)
                continue
            token = tuple(cut['key'][k] for k in ('session_id', 'turn_id', 'response_id', 'playback_epoch'))
            if cut['issues'] or token in keys:
                lost.append(eid)
            keys.add(token)
            cuts.append(cut)
            for name, delta in cut['elapsed_ns'].items():
                status = bound(delta, error, 500 * MS) if valid else UNKNOWN
                if status != PASS:
                    (violations if status == FAIL else lost).append((eid, name))
            counts['interrupt', side] += 1
    sides = len(MODES[mode])
    if any(counts[kind, side] != total // sides for side in range(sides)
           for kind, total in (('reply', 30), ('interrupt', 10))):
        lost.append('sample_size_or_balance')
    summary = latency(list(replies.values()), error)
    if not valid:
        summary['status'] = UNKNOWN
    if summary['status'] != PASS:
        (violations if summary['status'] == FAIL else lost).append('p90')
    state = FAIL if missed or violations else UNKNOWN if lost else PASS
    if not rows and not series.get('marks'):
        state = NOT_RUN
    return dict(status=state, latency=summary, replies_ns=replies, interruptions=cuts,
                system_misses=missed, unconfirmed=lost, violations=violations, excluded=excluded,
                stop_max_ns=max((c['stop_ns'] for c in cuts if c['stop_ns'] is not None), default=None),
                clear_max_ns=max((c['clear_ns'] for c in cuts if c['clear_ns'] is not None), default=None))


def matrix(runs):
    """All eight base cells, first protocol and repeats in input order."""
    table = {route: {mode: dict(status=NOT_RUN, runs=[]) for mode in MODES} for route in ROUTES}
    seen = set()
    for run in runs:
        rid = run['run_id']
        if run['variant'] != 'base' or not _id(rid) or rid in seen:
            raise ValueError('not an independent baseline run')
        seen.add(rid)
        cell = table[run['route']][run['mode']]
        result = analyze(run)
        if not cell['runs']:
            cell['status'] = result['status']
        cell['runs'].append(dict(run_id=rid, **result))
    return table


def paired(base, other):
    """VТ4 / ADR-003. No invented tolerance for the paired differences."""
    if (base['variant'] != 'base' or other['variant'] not in ('early', 'slow')
            or base['run_id'] == other['run_id'] or any(base[k] != other[k] for k in ('route', 'mode'))
            or any(base['metadata'].get(k) != other['metadata'].get(k) for k in (
                'corpus', 'hardware', 'codec', 'models', 'adapter', 'build'))):
        raise ValueError('unpaired protocols')
    left, right = analyze(base), analyze(other)
    if any(r['unconfirmed'] or r['system_misses'] for r in (left, right)):
        raise ValueError('incomplete evidence')
    def differences(a, b):
        if a.keys() != b.keys():
            raise ValueError('different corpus items')
        return {k: b[k] - a[k] if a[k] is not None and b[k] is not None else None for k in a}
    def tails(result):
        return {c['episode_id']: c['tail_ns'] for c in result['interruptions']}
    return dict(base=left, compared=right, reply_delta_ns=differences(left['replies_ns'], right['replies_ns']),
                tail_delta_ns=differences(tails(left), tails(right)),
                no_cloud_wait=all(row.get('cloud_wait') is False for run in (base, other)
                                  for row in run['episodes'] if row['kind'] not in EXCLUDED))
