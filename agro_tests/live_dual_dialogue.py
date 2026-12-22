"""Opt-in real DeepSeek test. Only built-in synthetic turns. Pass a test key on stdin."""
from contextlib import closing
from pathlib import Path
import json
import sys
import tempfile
from time import monotonic
from uuid import uuid4

from agrobot.api_reports import Reports
from agrobot.dual import Dual
from agrobot.dual_dialogue import DualDialogue
from agrobot.dual_plan import training_map
from dual_support import synthetic


def main():
    key = sys.stdin.read().strip()
    if not key:
        raise SystemExit('Нужны разрешение на синтетическую проверку и тестовый ключ на stdin')
    with tempfile.TemporaryDirectory() as home:
        path = Path(home)/'voice.sqlite'
        q = Reports(path)
        mid = q.create_manager('Илья', 'agro')['id']
        cid = q.create_campaign(mid, 'Учебная', 'agro')['id']
        q.publish(cid, q.preview(cid, 1, 1)['token'], uuid4().hex)
        cfg = synthetic('local', cid, key, purposes=['turn_review'], extra=['stock'])
        dual = Dual(path, 'local', config=cfg)
        mapping = training_map(q, cid, 1, 'repeat', dual=dual)
        scope = dict(campaign=cid, contact='training', attempt=uuid4().hex, profile=1, card=1, plan=1)
        session = DualDialogue(mapping, scope=scope, dual=dual)
        if sys.argv[1:] == ['field']:
            # A different answer from the current question. It is not accepted
            # by the local slot extractor. Require a real provider, a literal
            # match, a scoped party and the full published label before applying.
            from agrobot.dual_plan import training_example
            sample = training_example('repeat')
            sample['offers'][0].pop('shipment')
            sample['facts'].pop('offers/P1/shipment')
            mapping = training_map(q, cid, 1, sample, dual=dual)
            session = DualDialogue(mapping, scope=scope, dual=dual)
            first = session.final('Условия отгрузки: самовывоз')
            assert first['path'] == 'offers.price'
            assert not session.card['offers'][0].get('shipment')
            (_, worker), = session.jobs.values()
            answer, _ = worker.result(timeout=4)
            session.before_audio()
            print(json.dumps(dict(actions=answer, outcomes=session.snapshot()['responses']), ensure_ascii=False))
            assert session.card['offers'][0]['shipment'] == 'самовывоз'
            assert session.close()['changes'][-1]['source']['quote'] == 'самовывоз'
            return
        utterances = ['Здравствуйте', 'Сейчас 15 тысяч за тонну, без НДС. И ещё есть ячмень',
                      'Нет, пятнадцать двести, тоже без НДС', 'Да, верно', 'Сейчас некогда']
        for n, phrase in enumerate(utterances):
            start = monotonic()
            question = session.final(phrase, turn_id=f'line-{n}')
            latency = round(1000 * (monotonic()-start), 1)
            assert session.final(phrase, turn_id=f'line-{n}') is None
            if not question:
                break
            # Explicitly order arrival relative to the player. The production selector
            # never waits for a future. Late and failed requests retain the local draft.
            jobs = list(session.jobs.values())
            if n == 1:
                for _, worker in jobs:
                    try:
                        worker.result(timeout=4)
                    except (TimeoutError, ValueError):
                        pass
            if session.before_audio():
                question = session.selected
            print(json.dumps(dict(turn=n+1, ms_to_selection=latency, approved=question['text']), ensure_ascii=False))
            response = uuid4().hex
            assert session.sent(question['id'], response)
            assert session.playback('playback_started', question['id'], response)
            if n != 1:
                for _, worker in jobs:
                    try:
                        worker.result(timeout=4)
                    except (TimeoutError, ValueError):
                        pass
            assert session.playback('playback_done', question['id'], response)
        report = session.close()
        fields = report['card']['offers']
        assert len(fields) == 2 and fields[0]['price'] == 15200 and fields[0]['vat'] == 'без НДС'
        assert fields[0]['volume'] == 500 and fields[1]['product'] == 'ячмень' and not fields[1].get('volume')
        assert report['stopped'] == 'busy'
        with closing(dual.connect()) as db:
            stats = [dict(r) for r in db.execute('SELECT state,usage,sent,duration_ms FROM dual_audit ORDER BY id')]
        print(json.dumps(dict(audit=stats, late=report['late'], decisions=report['responses'],
                              card=fields), ensure_ascii=False))
        assert sum(r['sent'] for r in stats) == 4
        assert any(r['state'] == 'done' for r in stats)


if __name__ == '__main__':
    main()
