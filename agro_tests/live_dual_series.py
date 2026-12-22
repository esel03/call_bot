"""Парный прогон от финального текста до первого реального 20-мс кадра локального Piper.
Без АТС, внешнего номера и записей в рабочую очередь. Данные генерирует только dual_scenarios.
"""
import argparse
from collections import Counter
import hashlib
import json
from math import ceil
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

from agrobot.api_queue import Queue
from agrobot.api_studio import _publish_state
from agrobot.audio_frames import encode_frame, SLIN16
from agrobot.dual import Dual, digest
from agrobot.dual_dialogue import DualDialogue, approved_reply
from agrobot.dual_plan import training_map
from agrobot.dual_final import training_report
from agrobot.qwen import load_qwen
from agrobot.voice_experiment_models import piper_tts
from dual_support import synthetic
from dual_scenarios import examples


def _gpu(reserve=False):
    def query(command):
        return subprocess.check_output(['nvidia-smi', command, '--format=csv,noheader,nounits'],
                                       text=True, timeout=5).strip()
    free, use = map(int, query('--query-gpu=memory.free,utilization.gpu').split(','))
    if reserve and (free < 5500 or use > 5):
        raise SystemExit('GPU busy, not running')
    rows = query('--query-compute-apps=pid,used_memory').splitlines()
    used = max([int(r.split(',')[1]) for r in rows if int(r.split(',')[0]) == os.getpid()] or [0])
    if free < 1900 or used > 3400:
        print('GPU limit', free, used, file=sys.stderr, flush=True)
        os._exit(79)
    return used


def _watch(done):
    while not done.wait(.8):
        try:
            _gpu()
        except (ValueError, OSError, subprocess.SubprocessError):
            os._exit(80)


def _ms(start):
    return round((monotonic()-start)*1000, 3)


def _emit(row):
    print(json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(',', ':')), flush=True)


def _turn(d, view, text, cut, llm, voice):
    stop = Event()
    start = monotonic()
    q = d.final(text)
    for _ in range(2):
        if not q:
            return dict(text=text, error='no_question')
        reply = approved_reply(llm, q, view['profile'], view['blocks']['dialogue'], text, stop)
        if reply != dict(question_id=q['id'], text=q['text']) or d.selected != q:
            raise RuntimeError('unapproved playback')
        if d.before_audio():
            q = d.selected
            continue
        model_ms = _ms(start)
        audio = voice.backend.synthesize(reply['text'], stop)
        first = next(audio)
        if d.before_audio():
            audio.close()
            q = d.selected
            continue
        rid = uuid4().hex
        if not d.sent(q['id'], rid):
            raise RuntimeError('not sent')
        # Начало и конец привязаны к записи PCM в локальный измеритель.
        # Оконечное воспроизведение в браузере здесь не измеряется.
        signal = hashlib.sha256(encode_frame(first, SLIN16))
        first_ms = _ms(start)
        if not d.playback('playback_started', q['id'], rid):
            raise RuntimeError('not started')
        voiced = int(max(map(abs, first)) > 60)
        frames = 1
        for frame in audio:
            signal.update(encode_frame(frame, SLIN16))
            voiced += int(max(map(abs, frame)) > 60)
            frames += 1
            if cut and voiced >= 4:
                audio.close()
                break
        if not voiced:
            raise RuntimeError('silent output')
        if not d.playback('playback_aborted' if cut else 'playback_done', q['id'], rid):
            raise RuntimeError('not drained')
        return dict(text=text, response=reply['text'], path=q['path'], item='A' if q['item_id']=='P1' else 'B',
                    reason=q['reason'], check=bool(q['fields']), cut=cut, first_ms=first_ms, model_ms=model_ms,
                    pcm_sha256=signal.hexdigest(), frames=frames, voiced=voiced)
    raise RuntimeError('second reselection')


def _score(e, state, turns):
    rows = state['card']['offers']
    expected = e['expected']
    fields = {k: next((row.get(k[2:]) for row in rows if (row['item_id']=='P1') == (k[0]=='A')), None)
              for k in expected}
    missing = {k: dict(expected=v, actual=fields[k]) for k, v in expected.items() if fields[k] != v}
    extra = []
    for i, (actual, (_, item, field, kind)) in enumerate(zip(turns, e['rows'])):
        if (actual.get('path') != 'offers.' + field or actual.get('item') != item
                or actual.get('check') != (kind in ('check', 'cut'))
                or (kind == 'clarify') != (actual.get('reason') in ('unit', 'ambiguous'))):
            extra.append(i+1)
    wrong = []
    if len(rows) != 2 or [rows[0].get('volume'), rows[0].get('shipment')] != e['preserved']:
        wrong.append('row_or_previous_value')
    heard = {r['response_id'] for r in state['deliveries'] if r['kind']=='playback_done'}
    for change in state['changes']:
        if change['status'] in ('superseded','pending'):
            continue
        source = change['source']
        fragment = state['turns'][source['number']-1]
        if (fragment['role'] != 'subscriber' or fragment['turn_id'] != source['turn_id']
                or fragment['text'][source['start']:source['end']] != source['quote']):
            wrong.append('missing_source')
        if change['field'] in ('offers.volume','offers.price','offers.vat'):
            proof = change.get('confirmation') or {}
            if change['status'] != 'confirmed' or proof.get('response_id') not in heard:
                wrong.append('not_confirmed')
        slot = 'A' if change['item_id'] == 'P1' else 'B'
        if slot + '.' + change['field'].split('.')[-1] not in expected:
            wrong.append('unrequested_write')
    if state['stopped'] != e['terminal'][1]:
        wrong.append('termination')
    return dict(correct=len(expected)-len(missing), total=len(expected), mismatches=missing,
                extra=extra, critical=wrong, actual=fields)


def _case(service, cid, e, view, dual, llm, voice):
    before = monotonic()
    sid = uuid4().hex
    mapping = training_map(service, cid, 1, e['card'], dual=dual, session_id=sid)
    planning_ms = _ms(before)
    scope = dict(campaign=cid, contact='training', attempt=sid, card=mapping['card_version'],
                 profile=mapping['manager_version'], plan=mapping['revision'])
    d = DualDialogue(mapping, scope=scope, dual=dual, session_id=sid)
    turns = []
    for text, _, _, kind in e['rows']:
        turns.append(_turn(d, view, text, kind == 'cut', llm, voice))
    if d.final(e['terminal'][0]) is not None:
        raise RuntimeError('survey continued after stop')
    state = d.close()
    initial_score = _score(e, state, turns)
    mark = monotonic()
    report = training_report(dual, scope, state)
    review_ms = _ms(mark)
    score = _score(e, dict(state, card=report['card']), turns)
    score['critical'] = sorted(set(initial_score['critical'] + score['critical']))
    if report['automatic_callback'] or report['stage'] != 'Б5':
        score['critical'].append('stage_or_callback')
    for change in report['changes']:
        if change['decision'] != 'verified':
            continue
        slot = 'A' if change['item_id'] == 'P1' else 'B'
        addr = slot + '.' + change['field'].split('.')[-1]
        if addr not in e['expected'] or e['expected'][addr] != change['value']:
            score['critical'].append('incorrect_final_write')
    check = report['verification']
    final = dict(state=check['state'], partial=check['partial'], review_ms=review_ms,
                 changes=dict(Counter(c['decision'] for c in report['changes'])), stage=report['stage'],
                 automatic_callback=report['automatic_callback'])
    audit, usage = [], Counter()
    if dual:
        # Измерение закончено. Дожидаемся только технического учёта последних запросов.
        until = monotonic()+4
        with service.db() as db:
            while True:
                pending = db.execute("""SELECT count(*) FROM dual_jobs WHERE state='pending'
                                    AND json_extract(binding, '$.attempt')=?""", (sid,)).fetchone()[0]
                if not pending or monotonic() >= until:
                    break
                db.commit()
                sleep(.025)
            for record in db.execute("""SELECT a.purpose,a.state,a.duration_ms,a.sent,a.usage FROM dual_audit a
                                     JOIN dual_jobs j USING(owner,job) WHERE json_extract(j.binding,'$.attempt')=?
                                     ORDER BY a.id""", (sid,)):
                usage.update(json.loads(record['usage']))
                audit.append(dict(record))
    return dict(kind='measurement', case=e['case'], mode='dual' if dual else 'local', sample=digest(e),
                attempt=sid, profile=mapping['manager_version'], plan=mapping['revision'],
                baseline=digest({k: mapping[k] for k in ('card_version','schema','profile','config_version',
                                'manager_version','card','goal','stage','known','branches','preferences')}),
                initial_score=initial_score, final=final,
                accepted_reviews=len(d._accepted),
                source=mapping['source'], planning_ms=planning_ms, plan_reason=mapping['reason'],
                turns=turns, expected=e['expected'], score=score, stopped=state['stopped'],
                late=state['late'], proposals=state.get('responses', {}), audit=audit, usage=dict(usage))


def _metrics(results):
    latency = sorted(t['first_ms'] for r in results for t in r['turns'] if 'first_ms' in t)
    if not latency:
        raise ValueError('no audio')
    usage = sum((Counter(r['usage']) for r in results), Counter())
    price = (.003*usage['prompt_cache_hit_tokens'] + .15*usage['prompt_cache_miss_tokens']
             + .6*usage['completion_tokens'])/1e6
    events = Counter(row['purpose'] + '/' + row['state'] for result in results for row in result['audit'])
    statuses = Counter(x['reason'] for r in results for x in r['late'])
    delayed = sum(statuses[name] for name in ('stale', 'timeout', 'ended'))
    failures = sum(r['mode']=='dual' and r['source']!='deepseek' for r in results)
    accounted = sum(bool(json.loads(row['usage'])) for r in results for row in r['audit'])
    sent = sum(bool(row['sent']) for r in results for row in r['audit'])
    requests = events['turn_review/sent']
    checks = Counter(r['final']['state'] for r in results if 'final' in r)
    final_ms = sorted(r['final']['review_ms'] for r in results if 'final' in r)
    proposals = Counter(action for r in results for entries in r.get('proposals', {}).values() for action in entries)
    return dict(scenarios=len(results), frames_timed=len(latency), median_ms=median(latency),
                final_checks=dict(checks), final_partial=sum(bool(r['final']['partial']) for r in results if 'final' in r),
                review_median_ms=median(final_ms) if final_ms else None,
                review_p95_ms=final_ms[ceil(.95*len(final_ms))-1] if final_ms else None,
                planning_p95_ms=sorted(r['planning_ms'] for r in results)[ceil(.95*len(results))-1],
                reviews_accepted=sum(r['accepted_reviews'] for r in results) if all('accepted_reviews' in r for r in results) else None,
                proposal_outcomes=dict(proposals),
                correct_before_final=sum(r.get('initial_score',r['score'])['correct'] for r in results),
                p95_ms=latency[ceil(.95*len(latency))-1], planning_median_ms=median(r['planning_ms'] for r in results),
                individual=sum(r['source']=='deepseek' for r in results), token_counts=dict(usage),
                planning_fallback=failures, planning_fallback_rate=round(failures/len(results), 5),
                planning_reasons=dict(Counter(r['plan_reason'] for r in results)),
                sends_without_usage=max(0, sent-accounted),
                usd_estimate_per_call=[round(price*v/len(results), 7) for v in (1, 2)],
                provider=dict(events), late=delayed, late_per_sent=round(delayed/requests, 4) if requests else None,
                discarded_reasons=dict(statuses),
                correct=sum(r['score']['correct'] for r in results), total=sum(r['score']['total'] for r in results),
                extra=sum(len(r['score']['extra']) for r in results),
                unconfirmed=sum(r['score']['critical'].count('not_confirmed') for r in results),
                critical=sum(len(r['score']['critical']) for r in results),
                issues=[(r['case'],r['attempt'],r['profile']) for r in results if any(
                    r['score'][k] for k in ('mismatches','extra','critical'))])


def report(paths):
    rows, attempts = {}, set()
    models = None
    for path in paths:
        header = False
        for line in Path(path).read_text().splitlines():
            if not line.startswith('{'):
                continue
            row = json.loads(line)
            if row.get('kind') == 'models':
                if header or (models is not None and models != row):
                    raise ValueError('Несовместимые модели или исходники')
                models, header = row, True
                continue
            if row.get('kind') != 'measurement':
                continue
            if not header or not row.get('attempt') or row['attempt'] in attempts:
                raise ValueError('Нет версии стенда либо повтор попытки')
            attempts.add(row['attempt'])
            key = row['case'], row['mode']
            if key in rows:
                raise ValueError('повтор результата')
            rows[key] = row
    if not rows:
        raise ValueError('нет измерений')
    cases = sorted({case for case, _ in rows})
    catalogue = {e['case']: e for e in examples()}
    if set(cases) != set(catalogue) or len(rows) != len(catalogue)*2:
        raise ValueError('Нужны все 30 пар')
    comparison = []
    for case in cases:
        detail = {}
        for mode in ('local', 'dual'):
            r = rows[case, mode]
            e = catalogue[case]
            if (r['sample'] != digest(e) or len(r['turns']) != len(e['rows'])
                    or any('first_ms' not in t or not t['voiced'] or not t['pcm_sha256']
                           or t['text'] != ref[0] for t, ref in zip(r['turns'], e['rows']))):
                raise ValueError('Нарушена привязка замеров и эталонной разметки')
            metrics = _metrics([r])
            detail[mode] = dict(attempt=r['attempt'], profile=r['profile'], source=r['source'],
                                p95_ms=metrics['p95_ms'], planning_ms=r['planning_ms'],
                                correct=metrics['correct'], total=metrics['total'], extra=metrics['extra'],
                                critical=metrics['critical'], unconfirmed=metrics['unconfirmed'],
                                late=metrics['late'], late_per_sent=metrics['late_per_sent'],
                                final=r.get('final'), reviews_accepted=metrics['reviews_accepted'],
                                plan_reason=r['plan_reason'], provider=metrics['provider'],
                                usd_estimate_per_call=metrics['usd_estimate_per_call'], usage=r['usage'],
                                sends_without_usage=metrics['sends_without_usage'])
        comparison.append(dict(case=case, **detail))
        for k in ('sample', 'profile', 'plan', 'baseline'):
            if rows[case, 'dual'].get(k) != rows[case, 'local'].get(k):
                raise ValueError('разные входы')
    result = {mode: _metrics([rows[case, mode] for case in cases]) for mode in ('local', 'dual')}
    result['p95_delta_ms'] = round(result['dual']['p95_ms'] - result['local']['p95_ms'], 3)
    result['models'] = models
    result['pairs'] = comparison
    _emit(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qwen')
    parser.add_argument('--piper')
    parser.add_argument('--gpu', action='store_true')
    parser.add_argument('--local-only', action='store_true')
    parser.add_argument('--first', type=int, default=1)
    parser.add_argument('--last', type=int, default=30)
    parser.add_argument('--report', nargs='+')
    opts = parser.parse_args()
    if opts.report:
        return report(opts.report)
    if not opts.qwen or not opts.piper or not 1 <= opts.first <= opts.last <= 30:
        raise SystemExit('Обязательны --qwen и --piper, номера от 1 до 30')
    key = '' if opts.local_only else sys.stdin.read().strip()
    if not key and not opts.local_only:
        raise SystemExit('Нужны разрешение и тестовый ключ через stdin')
    done = Event()
    if opts.gpu:
        from agrobot.qwen_schedule import SLOTS, CONTEXT, BATCH
        if (SLOTS, CONTEXT, BATCH) != (1, 2048, 128):
            raise SystemExit('Требуется изолированное окружение с 1 слотом 2048/128')
        _gpu(reserve=True)
        Thread(target=_watch, args=(done,), daemon=True).start()
    try:
        llm = load_qwen(opts.qwen, gpu_layers=-1 if opts.gpu else 0)
        if not opts.gpu:
            llm._llama._ctx.set_n_threads(4,4)
        voice = piper_tts(opts.piper)
        paths = ('agrobot.dual_plan', 'agrobot.dual_dialogue', 'agrobot.dual_quotes', 'agrobot.dual',
                 'agrobot.dual_profile', 'agrobot.qwen', 'agrobot.qwen_schedule', 'agrobot.voice_experiment_models',
                 'agrobot.dual_final', 'agrobot.deepseek', 'agrobot.data_policy', 'dual_scenarios')
        import importlib.util
        sources = {k: hashlib.sha256(Path(importlib.util.find_spec(k).origin).read_bytes()).hexdigest() for k in paths}
        _emit(dict(kind='models', qwen=llm.capabilities(), voice=voice.backend.capabilities(), gpu=opts.gpu,
                   sources=sources))
        with tempfile.TemporaryDirectory() as folder:
            service = Queue(Path(folder)/'training.sqlite')
            mid = service.create_manager('Илья', 'agro')['id']
            cid = service.create_campaign(mid, 'Испытания плана', 'agro')['id']
            service.publish(cid, service.preview(cid,1,1)['token'],uuid4().hex)
            view = _publish_state(service,cid,1)
            dual = Dual(service.path, service.owner, config=synthetic(
                service.owner,cid,key,purposes=['call_plan', 'turn_review', 'call_review'],extra=['stock'])) if key else None
            for index,e in enumerate(examples(),1):
                if not opts.first <= index <= opts.last:
                    continue
                # Чередование первого режима уменьшает влияние прогрева и фоновой нагрузки.
                for controller in ([None] if not key else ([dual,None] if index%2==0 else [None,dual])):
                    row = _case(service,cid,e,view,controller,llm,voice)
                    _emit(row)
                    if row['score']['critical']:
                        raise SystemExit('Критическое расхождение, дальнейшие запросы прекращены')
            if service.queue(cid)['jobs']:
                raise RuntimeError('Учебный прогон создал задания')
    finally:
        done.set()


if __name__ == '__main__':
    main()
