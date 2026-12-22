"""27.7: processed завершает доставку, но не разрешает адрес U3."""
import unittest
from copy import deepcopy

from agrobot.question_session import QuestionSession
from test_fact_evidence27 import ambiguous, lots
from test_fact_review27 import deliver, planned
from test_fact_transitions27 import enqueue, outcome, pending
from test_facts27 import SCOPE


def callback(c, n):
    c.addr.update(attempt_id=f'A{n}', session_id=f'S{n}', line_id=f'L{n}')
    c.session = QuestionSession(owner_id='O', previous=c.session.snapshot(), **dict(SCOPE, **c.addr))
    c.state.update(c.addr)


class FactCallback(unittest.TestCase):
    def test_address_processed_callback_recovery(self):
        for end in ('queued', 'failed', 'processed', 'playback_aborted', 'delivery_unknown'):
            for retry in ((False, True) if end == 'processed' else (end in ('queued', 'failed'),)):
                with self.subTest(end=end, repeat_before_answer=retry):
                    c = lots(self)
                    for row in c.state['card']['offers']:
                        row.update(shipment='Самовывоз', vat='без НДС')
                    expected = deepcopy(c.result()['card'])
                    old = c.price(turn='U1', yes='U2', second=20)
                    ambiguous(c, 'U3')
                    origin = planned(c, 'price')
                    if end == 'queued':
                        enqueue(c, origin)
                    else:
                        link = deliver(c, origin, 'По какой партии цена?')
                        if end == 'failed':
                            c.submit(outcome(c, link))
                            enqueue(c, planned(c, 'price'))
                        elif end != 'processed':
                            c.reject(c.price(end=end))
                    prior_id = planned(c, 'price')['question_id']
                    callback(c, 19)
                    c.reject(dict(old, **c.addr, base_version=c.state['version']))
                    if retry:
                        # Дать apply_fact доступ к снимку очереди без нового наблюдения цены.
                        ref = c.event('price', 10000, '₽/т', dict(tool_call_id='KB1'), 'reference')
                        c.submit(dict(ref, **c.addr))
                        for n in (19, 20):
                            if n == 20:
                                callback(c, n)
                            self.assertEqual(len(pending(c)), 1)
                            q = pending(c)[0]
                            if n == 19:
                                retry_id = q['question_id']
                                if end == 'processed':
                                    enqueue(c, origin)
                                    self.assertEqual(c.session.state.statuses[prior_id], 'processed')
                                    enqueue(c, q)
                                else:
                                    self.assertEqual(retry_id, prior_id)
                            self.assertEqual((q['question_id'], q['attempt_id']), (retry_id, f'A{n}'))
                            if n == 19:
                                first_open = c.session.state.open_ids()
                            self.assertEqual(c.result()['reason'], 'unfinished')
                        self.assertEqual((first_open, c.session.state.open_ids()), ((retry_id,), (retry_id,)))
                        if end != 'queued':
                            self.assertNotEqual(retry_id, origin['question_id'])
                        selected = c.session.select(set()).active
                        self.assertEqual(selected.question_id, retry_id)
                        self.assertTrue(c.session.commit_audio(selected, ('again', 20), set(),
                                                               lambda: True, text='По какой партии цена?'))
                        for action in ('playback_started', 'playback_done', 'processed'):
                            c.send(action, dict(question_id=retry_id, response_id='again', generation=20))
                        c.reject(dict(c.price(end='playback_aborted', second=54), **c.addr))
                    self.assertEqual(c.result()['card'], expected)
                    self.assertEqual(c.result()['facts'], {})
                    fresh = dict(c.price(turn='U7', yes='U8', second=60), **c.addr)
                    fact = c.confirmed(fresh)
                    self.assertEqual(fact['clarifications'], 0)
                    expected['offers'][1]['price'] = 14500
                    results = [c.result()]
                    callback(c, 21 if retry else 20)
                    results.append(c.result())
                    decisions = [(r['next_action'], r['reason'],
                                  [q['status'] for q in r['questions'] if q['event_id'] == origin['event_id']])
                                 for r in results]
                    self.assertEqual(decisions, [('complete', 'complete', ['resolved'])] * 2)
                    for result in results:
                        self.assertEqual(result['card'], expected)
                        self.assertEqual(list(result['facts']), ['offers/P2/price'])
                        rows = result['questions']
                        self.assertEqual(sum(r.get('outcome') == 'failed' for r in rows), int(end == 'failed'))
                        self.assertFalse(any(r['status'] == 'planned' for r in rows))
                        resolved = [r for r in rows if r['status'] == 'resolved']
                        self.assertEqual(len(resolved), 1)
                        for key in ('event_id', 'source', 'table_key', 'item_id', 'field'):
                            self.assertEqual(resolved[0][key], origin[key])
                        self.assertEqual(resolved[0]['resolved_item_id'], 'P2')
