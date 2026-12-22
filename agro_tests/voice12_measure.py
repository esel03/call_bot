"""Общий журнал замеров §12.1. Входы — неизменяемая разметка и метки monotonic_ns.

Не принимает текст расшифровок, реплик, путей или PCM. Наличие события означает
наблюдение на соответствующей стороне, отсутствующее время никогда не равно нулю.
"""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from math import ceil, isfinite
from pathlib import Path
import re
from statistics import median
from threading import RLock
from time import monotonic_ns

CHANNELS = ('engine', 'studio', 'browser')
MODES = 'АБВГДЕ'
LOADS = (1, 3)
SOURCES = ('regular', 'map', 'early_text', 'semantic_audio')
PAIRS = ('БА', 'ДБ', 'ДЕ', 'ГБ', 'ЕБ', 'ДГ')
ID = re.compile(r'[a-zA-Z0-9._/-]{1,128}')
TIMES = ('endpoint', 'rx_start', 'rx_last_voice', 'physical_end', 'detector', 'asr_start', 'final', 'qwen_start', 'qwen_end',
         'piper_start', 'piper_end', 'authorized', 'first_sent', 'heard', 'last_heard',
         'playback_started', 'playback_done', 'playback_aborted', 'cancel', 'resumed', 'stable', 'miss',
         'queue_start', 'queue_end', 'partial', 'flush', 'false_end', 'word_loss',
         'unserved', 'barge_in', 'revoke', 'unpaired_review', 'review_recorded', 'review_replayed', 'fallback', 'candidate_discarded')
COSTS = ('cpu_ms', 'gpu_peak_mib', 'rss_peak_mib', 'provider_usd', 'unconfirmed',
         'wrong_fields', 'correct_fields', 'expected_fields', 'extra_questions',
         'late_reviews', 'requested_reviews', 'false_ends', 'lost_words')


def _number(val):
    if type(val) not in (int, float) or not isfinite(val) or val < 0:
        raise ValueError('Ожидается конечное неотрицательное число')
    return val


def _tag(val):
    if type(val) not in (int, str) or not ID.fullmatch(str(val)):
        raise ValueError('Требуется машинный идентификатор')
    return val


def corpus(path):
    path = Path(path)
    if path.is_dir():
        path = path / 'manifest.json'
    data = json.loads(path.read_text())
    raw = (path.parent / 'expected.json').read_bytes()
    if sha256(raw).hexdigest() != data['expected_sha256']:
        raise ValueError('Нет согласованной разметки')
    rows = data['records']
    expected = json.loads(raw)
    if (len(rows) != len(expected) or len(rows) < 200 or len(set(r['case'] for r in rows)) < 30
            or len(set(r['id'] for r in rows)) != len(rows) or data['min_g2'] < 100
            or data['accepted_answers'] != sum(r['response'] for r in rows)):
        raise ValueError('Неполная контрольная серия')
    for row, ref in zip(rows, expected):
        if (not all(row[k] == v for k, v in ref.items())
                or row['record'] != row['id']+'.wav' or not ID.fullmatch(row['id'])
                or '/' in row['id'] or row['physical_end'] != row['speech_samples'][-1][-1]
                or row['physical_end'] != row['physical_ms'] * 16
                or sha256((path.parent / row['record']).read_bytes()).hexdigest() != row['sha256']):
            raise ValueError('Данные записи или разметка изменены')
    return data


class Trace:
    def __init__(self, row, *, channel, load, variant, session, attempt, profile, cold=False, series='local_only', setup=None):
        if channel not in CHANNELS or type(load) is not int or load not in LOADS or variant not in tuple(MODES):
            raise ValueError('Нет такой группы')
        self.series = dict(id=row['id'], sha256=row['sha256'], channel=channel, load=load,
                           variant=variant, session=_tag(session), attempt=_tag(attempt),
                           profile=_tag(profile), cold=bool(cold))
        if series not in ('local_only', 'recorded', 'live'):
            raise ValueError('Неизвестный тип проверки')
        self.series['series'] = series
        self.series['setup'] = _tag(setup) if setup else None
        self.events = []
        self._lock = RLock()

    def mark(self, event, t_ns=None, candidate=None, generation=None, source=None,
             turn=None, reason=None, response_id=None, revision=None, chunk=None, **extra):
        # Пропускаем только выбранные технические поля. Не копируем произвольный контекст.
        if event not in TIMES:
            return False
        t_ns = monotonic_ns() if t_ns is None else t_ns
        if type(t_ns) is not int or t_ns <= 0:
            raise ValueError('Нужны целые наносекунды monotonic_ns')
        row = dict(event=event, t_ns=t_ns)
        for k, v in dict(candidate=candidate, generation=generation, source=source,
                         turn=turn, reason=reason, response_id=response_id, revision=revision, chunk=chunk).items():
            if v is not None and v != '':
                row[k] = _tag(v)
        if event=='endpoint':
            if type(extra.get('quiet_ms')) in (int,float):
                row['quiet_ms']=_number(extra['quiet_ms'])
            if type(extra.get('applied')) is bool:
                row['applied']=extra['applied']
        with self._lock:
            self.events.append(row)
        return True

    def begin_control(self):
        """Выделить подтверждённую прелюдию, не смешивать её времена с контрольной репликой."""
        with self._lock:
            if 'preparation' in self.series:
                raise ValueError('Повторная граница измерения')
            self.series['preparation'] = sorted(self.events,key=lambda r:r['t_ns'])
            self.events = []

    def delivery(self, response_id, generation):
        """Отследить фактический ответ проигрывателя до единственного допуска движка."""
        with self._lock:
            rows = [r for r in self.events if r['event']=='authorized'
                    and r.get('response_id')==response_id and r.get('generation')==generation]
            if len(rows)!=1:
                return None
            return {k:v for k,v in rows[0].items() if k in ('candidate','turn','generation','response_id','source')}

    def snapshot(self, *, quality_ok=None, receiver=False, costs=None):
        if quality_ok is not None and type(quality_ok) is not bool:
            raise ValueError('Оценка ответа — булево значение или отсутствие проверки')
        costs = costs or {}
        if set(costs) - set(COSTS):
            raise ValueError('Недопустимый показатель')
        with self._lock:
            events = sorted((r.copy() for r in self.events), key=lambda r:r['t_ns'])
        return dict(self.series, events=events, quality_ok=quality_ok, receiver=receiver is True,
                    costs={k:_number(v) for k,v in costs.items()})


def _delay(t1, t0):
    return round((t1 - t0) / 1e6, 4) if None not in (t1, t0) else None


def _stats(samples):
    data = sorted(v for v in samples if v is not None and v >= 0)
    return dict(n=len(data), median_ms=round(median(data), 3) if data else None,
                p95_ms=round(data[ceil(.95 * len(data)) - 1], 3) if data else None)


def measure(trace, ref):
    if trace['id'] != ref['id'] or trace['sha256'] != ref['sha256']:
        raise ValueError('Несопоставимые записи')
    events = defaultdict(list)
    for r in sorted(trace['events'], key=lambda v:v['t_ns']):
        events[r['event']].append(r)
    def first(key):
        return events[key][0] if events[key] else {}
    def ts(key):
        return first(key).get('t_ns')
    packet = first('first_sent')
    source = packet.get('source') or first('authorized').get('source', 'unknown')
    if source not in SOURCES:
        source = 'unknown'
    end = ts('physical_end')
    final = ts('final')
    # Внутри числа с паузой детектор может начать проверку, которую
    # следующая порция речи отменит до публикации единственного final.
    checkpoints = [r['t_ns'] for r in events['detector'] if final is None or r['t_ns']<=final]
    detected = checkpoints[-1] if checkpoints else None
    checks = [r['t_ns'] for r in events['asr_start'] if (final is None or r['t_ns']<=final)
              and (detected is None or r['t_ns']>=detected)]
    false_end = (bool(events['false_end']) or len(events['final'])>1 or
                 end is not None and (detected is not None and detected<end or final is not None and final<end))
    recv = ts('heard') if trace['receiver'] else None
    sent = ts('first_sent')
    audible, internal = _delay(recv, end), _delay(sent, final)
    candidate, epoch, turn = (packet.get(k) for k in ('candidate','generation','turn'))
    def matched(key, *, delivery=False):
        rows = [r for r in events[key] if candidate and candidate == r.get('candidate')
                and turn is not None and r.get('turn') == turn
                and (not delivery or epoch is not None and r.get('generation') == epoch)]
        return rows[0]['t_ns'] if len(rows) == 1 else None
    q0, q1, p0, p1 = (matched(k) for k in ('qwen_start','qwen_end','piper_start','piper_end'))
    allowed, heard, done = (matched(k,delivery=True) for k in ('authorized','heard','playback_done'))
    unstable = any(r.get('candidate') == candidate for k in (
        'cancel','revoke','candidate_discarded','playback_aborted') for r in events[k])
    # ПГ-02 разрешает новую стабилизацию после отзыва. Отдельно
    # показываем более жёсткое условие без предшествующих запусков.
    prior_runs=[r for r in events['qwen_start'] if r.get('candidate')!=candidate]
    prior_revoked=all(r.get('candidate') and r.get('turn')==turn and q0 is not None
            and any(c.get('candidate')==r['candidate'] and c.get('turn')==turn
                    and c.get('reason')=='changed' and r['t_ns']<c['t_ns']<q0
                    for c in events['candidate_discarded']) for r in prior_runs)
    timing = (ref['mode'] == 'free' and ref['response'] and not events['word_loss']
              and not events['unserved'] and not false_end
              and source == 'semantic_audio' and recv is not None and not unstable
              and prior_revoked and len(events['first_sent']) == len(events['playback_done'])
              == len(events['authorized']) == len(events['final']) == 1
              and first('final').get('turn') == turn and matched('stable') is not None
              and None not in (q0,q1,p0,p1,end,final,allowed,sent,heard,done)
              and len({r.get('revision') for r in events['partial'] if r.get('turn') == turn
                       and r.get('revision') is not None and r['t_ns'] <= matched('stable')}) >= 2
              and matched('playback_started',delivery=True) is not None
              and sent <= matched('playback_started',delivery=True) <= done
              and matched('stable') <= q0 < end <= final <= allowed < sent <= heard <= done
              and q0 <= q1 <= p0 <= p1 < final)
    reasons = Counter(r.get('reason','unknown') for k in ('miss','cancel','revoke','candidate_discarded')
                      for r in events[k])
    zero = ts('rx_start') or ts('partial') or end
    # Журнал без текста и PCM. Сохраняет и параллельные расчёты отозванного кандидата.
    timeline = [dict(event=r['event'], ms=_delay(r['t_ns'], zero),
                     **{k:r[k] for k in ('candidate','turn','generation','reason','source','response_id','revision','chunk','quiet_ms','applied') if k in r})
                for r in sorted(trace['events'], key=lambda v:v['t_ns'])]
    return dict(id=trace['id'], series=trace.get('series','local_only'), setup=trace.get('setup'),
                timeline=timeline, unpaired_review=bool(events['unpaired_review']), attempt=trace['attempt'], session=trace['session'], profile=trace['profile'],
                source=source, expected=ref['response'], quality=trace['quality_ok'],
                g2_candidate_timing=bool(timing), g2_timing=bool(timing and not prior_runs),
                g2=bool(timing and not prior_runs and trace['quality_ok'] is True), audible_ms=audible, internal_ms=internal,
                qwen_ms=_delay(ts('qwen_end'),ts('qwen_start')), piper_ms=_delay(ts('piper_end'),ts('piper_start')),
                detection_ms=_delay(detected,end), asr_ms=_delay(final,checks[-1] if checks else None),
                superseded_boundaries=max(0,len(checkpoints)-1),
                queue_ms=_delay(ts('queue_end'),ts('queue_start')), check_ms=_delay(ts('authorized'),final),
                delivery_ms=_delay(recv,sent), residual_ms=_delay(ts('last_heard'),ts('resumed')),
                cancelled=sum(len(events[k]) for k in ('cancel','revoke')), reasons=dict(reasons),
                false_end=bool(false_end),
                word_loss=bool(events['word_loss']), barge_in=bool(events['barge_in']),
                preempted=audible is not None and audible < 0,
                unserved=bool(events['unserved']) or (ref['response'] and trace['receiver'] and recv is None),
                missing_receiver=not trace['receiver'], duplicate=len(events['first_sent'])>1,
                costs=trace['costs'])


def group(rows, meta):
    expected = [r for r in rows if r['expected']]
    valid = [r for r in expected if not r['unserved'] and not r['preempted']]
    strict = [r for r in valid if r['g2']]
    times = _stats(r['audible_ms'] for r in strict)
    n = meta['accepted_answers']
    faults = {k:sum(bool(r[k]) for r in rows) for k in ('cancelled','preempted','unserved',
              'missing_receiver','false_end','word_loss','barge_in','duplicate','unpaired_review')}
    confidence = times['n'] >= meta['min_g2'] and len(rows) == len(meta['records'])
    costs = {k:[r['costs'][k] for r in rows if k in r['costs']] for k in COSTS}
    by_source = {}
    for kind in (*SOURCES, 'unknown'):
        subset = [r for r in valid if r['source']==kind]
        by_source[kind] = dict(rows=len(subset), audible=_stats(r['audible_ms'] for r in subset),
                               internal=_stats(r['internal_ms'] for r in subset))
    return dict(rows=len(rows), expected=n, by_source=by_source,
                absent=sorted(set(r['id'] for r in meta['records'])-set(r['id'] for r in rows)), available=sum(r['audible_ms'] is not None for r in valid),
                missing=len(meta['records'])-len(rows), quality_verified=sum(r['quality'] is True for r in rows),
                quality_failed=sum(r['quality'] is False for r in rows), faults=faults,
                cancelled=sum(r['cancelled'] for r in rows),
                sources={k:sum(r['source']==k for r in expected) for k in (*SOURCES,'unknown')},
                reasons=dict(sum((Counter(r['reasons']) for r in rows),Counter())),
                costs={k:dict(n=len(v),value=max(v) if k.endswith('_peak_mib') else sum(v)) for k,v in costs.items() if v},
                superseded_boundaries=sum(r['superseded_boundaries'] for r in rows),
                g2_candidate_timing_count=sum(r['g2_candidate_timing'] for r in valid),
                g2_timing_count=sum(r['g2_timing'] for r in valid),g2=times,g2_fraction=round(len(strict)/n,5),g2_target=(
                    'не доказана' if not confidence else 'выполнена'
                    if times['median_ms'] <= 300 and times['p95_ms'] <= 500 else 'не выполнена'),
                metrics={k:_stats(r[k] for r in (expected if k=='internal_ms' else valid)) for k in
                    ('audible_ms','internal_ms','detection_ms','asr_ms','qwen_ms','piper_ms','queue_ms',
                     'check_ms','delivery_ms','residual_ms')},
                omitted=[dict(id=r['id'],attempt=r['attempt'],profile=r['profile'],reason=(
                    'no_receiver' if r['missing_receiver'] else 'unserved' if r['unserved'] else 'interruption'
                    if r['preempted'] else 'missing_time')) for r in expected if r['audible_ms'] is None
                    or r['unserved'] or r['preempted']])


def compare(left,right,metric):
    def usable(rows):
        return {r['id']:r[metric] for r in rows if r['expected'] and not r['unpaired_review'] and r[metric] is not None and r[metric]>=0
                and (metric=='internal_ms' or not r['unserved'])}
    a,b = usable(left),usable(right)
    settings = [{r['id']:(r['series'],r['profile'],r['setup']) for r in side} for side in (left,right)]
    mismatch = {k for k in set(a)&set(b) if settings[0][k]!=settings[1][k]}
    paired = sorted((set(a) & set(b))-mismatch)
    left_ms,right_ms = (_stats(sample[k] for k in paired) for sample in (a,b))
    return dict(n=len(paired),unpaired=sorted((set(a)^set(b))|mismatch),
                mismatched_settings=sorted(mismatch),a=left_ms,b=right_ms,
                median_delta=round(left_ms['median_ms']-right_ms['median_ms'],3) if paired else None,
                p95_delta=round(left_ms['p95_ms']-right_ms['p95_ms'],3) if paired else None)


def assemble(meta, records):
    reference = {r['id']:r for r in meta['records']}
    rows=defaultdict(list)
    seen=set()
    cold=[]
    series=set()
    for trace in records:
        series.add(trace.get('series','local_only'))
        if len(series)>1:
            raise ValueError('Нельзя смешивать локальную, записанную и живую серии')
        key=trace['channel'],trace['load'],trace['variant']
        if key[0] not in CHANNELS or key[1] not in LOADS or key[2] not in tuple(MODES):
            raise ValueError('Неизвестный режим замера')
        row=measure(trace,reference[trace['id']])
        if trace['cold']:
            cold.append(dict(row,channel=key[0],load=key[1],variant=key[2]))
            continue
        if (*key,row['id']) in seen:
            raise ValueError('Повтор измерения той же записи')
        seen.add((*key,row['id']))
        rows[key].append(row)
    result=[]
    for channel in CHANNELS:
        for load in LOADS:
            modes={v:rows[channel,load,v] for v in MODES}
            groups={v:group(modes[v],meta) for v in MODES}
            pairs={pair:{name:compare(modes[pair[0]],modes[pair[1]],metric) for name,metric
                         in [('internal','internal_ms'),('audible','audible_ms')]} for pair in PAIRS}
            ready=all(not g['missing'] and g['quality_verified']==g['rows'] and not g['quality_failed']
                      and g['available']==g['expected'] and not any(g['faults'][k] for k in
                          ('missing_receiver','preempted','word_loss','duplicate','unpaired_review')) for g in groups.values())
            throughput=all(pairs[k]['audible']['n']==meta['accepted_answers'] and pairs[k]['audible']['median_delta']<0
                           and pairs[k]['audible']['p95_delta']<=0 for k in ('ДБ','ДЕ'))
            original={r['id'] for r in modes['Б'] if r['false_end']}
            no_new=all(r['id'] in original for v in ('Г','Д','Е') for r in modes[v] if r['false_end'])
            bb=pairs['БА']['internal']
            complete=series=={'recorded'} and all(
                r['setup'] for rows in modes.values() for r in rows)
            base=complete and bb['n']==meta['accepted_answers'] and bb['p95_delta']<=200
            result.append(dict(channel=channel,load=load,groups=groups,comparison=pairs,
                               internal_goal=base,assessed_observations=ready,full_effect=bool(
                                ready and throughput and no_new and base and groups['Д']['g2_target']=='выполнена'),
                               measurements=modes))
    return dict(series=next(iter(series),None),groups=result,cold=cold)


def adjudicate(records, verdict=None):
    """Свяжите ручное решение с конкретной попыткой, сохраняя исходный журнал."""
    if verdict is None:
        return records

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('Несколько решений для одной попытки')
        return obj

    opinions = json.loads(Path(verdict).read_text(),object_pairs_hook=unique)
    if type(opinions) is not dict or not opinions or any(type(v) is not bool for v in opinions.values()):
        raise ValueError('Нужны оценки true или false по идентификаторам попыток')
    out = []
    seen = set()
    for shot in records:
        attempt = shot['attempt']
        if attempt in seen:
            raise ValueError('Повторная попытка измерения')
        seen.add(attempt)
        if attempt in opinions:
            if shot['quality_ok'] is not None and shot['quality_ok']!=opinions[attempt]:
                raise ValueError('Исходное решение по попытке нельзя изменить')
            shot = dict(shot,quality_ok=opinions[attempt])
        out.append(shot)
    if set(opinions)-seen:
        raise ValueError('Оценка относится к другому запуску')
    return out


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest',type=Path)
    parser.add_argument('traces',nargs='*',type=Path)
    parser.add_argument('--verdict',type=Path)
    opt=parser.parse_args()
    meta=corpus(opt.manifest)
    records=(json.loads(line) for path in opt.traces for line in path.read_text().splitlines() if line.strip())
    print(json.dumps(assemble(meta,adjudicate(records,opt.verdict)),ensure_ascii=False,allow_nan=False))


if __name__=='__main__':
    main()
