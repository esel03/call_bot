"""R-060, 20f: первый отказ закрепляет тело события на своей линии."""
import hashlib
import json
import unittest
from datetime import datetime, timedelta
from itertools import product

import test_ari_evidence as ari


class AriRejections(unittest.TestCase):
    def unchanged(self, t, before):
        after = t.state()
        def effects(state):
            return (state['attempts'][0]['status'], sum(j['basis'] == 'retry' for j in state['jobs']),
                    state['run']['spent'], state['version'])

        self.assertEqual(effects(after), effects(before), 'status, retry, spent, version')
        for key in ('version', 'run', 'attempts', 'calls', 'jobs', 'cards', 'resources', 'reservations'):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual((after['run']['spent'], len(t.pbx.requests('POST'))), (1, 1))

    def reserve(self, t, busy, allowed):
        jid = ari.retry(t, 'BUSY')
        t.f.now = datetime.fromisoformat(busy['timestamp']) + timedelta(minutes=5)
        result = t.f.execute(jid, t.f.command(jid))
        decision = t.state()['admission_decisions'][-1]
        if allowed:
            self.assertEqual(result['outcome'], 'applied')
        else:
            self.assertEqual((decision['decision'], decision['reason'], decision['limiter']),
                             ('hold', 'reconciliation', 'reconciliation'))
            self.assertNotEqual(result['outcome'], 'applied')
        t.places(int(allowed))
        self.assertEqual(len(t.pbx.requests('POST')), 1)

    def batch(self, t, frames, late):
        # Барьер в том же WS отличает потерю кадра от сбоя стенда.
        for frame in frames:
            t.pbx.emit(frame)
        barrier = (t.frame('ChannelStateChange', 'barrier', 'Ringing') if late else
                   t.frame('Dial', 'barrier', 'Down', dialstatus='PROGRESS'))
        t.pbx.emit(barrier)
        replies = []
        while True:
            event, receipt = t.events.get(timeout=3)
            if event.get('event_id') == 'barrier':
                self.assertEqual(receipt['outcome'], 'late' if late else 'ignored')
                return replies
            replies.append(receipt)

    def rejected(self, t, bad, busy, order, status):
        first_busy = order != 'bad-first'
        if first_busy:
            t.receive(busy, 'busy')
        before = t.state()
        # Повторяем только исходное тело ключа; спор не должен заменить его.
        frames = {'bad-first': [bad, bad, busy, bad], 'busy-first': [bad, busy],
                  'new-id': [bad, bad]}[order]
        replies = self.batch(t, frames, first_busy)
        with self.subTest(effect='journal'):
            expected = ['X', 'X'] if not first_busy else [bad['event_id']]
            self.assertEqual(ari.disputes(t), expected)
            entries = [e for e in t.state()['journal'] if e['outcome'] == 'reconcile']
            entry = entries[0]
            raw = json.dumps(bad, sort_keys=True, separators=(',', ':')).encode()
            request = entry['request']
            self.assertEqual((entry['attempt_id'], entry['line_id'], request['status'],
                              request['frame_digest']),
                             (t.aid, t.channel, status, hashlib.sha256(raw).hexdigest()))
            self.assertIn(request.get('occurred_at'), (bad['timestamp'], None)
                          if 'occurred_at' in bad else (bad['timestamp'],))
            self.assertEqual(replies[0], {k: entry[k] for k in ('event_id', 'version', 'outcome')})
            self.assertEqual(len(replies), len(frames))
            if order == 'busy-first':
                original = next(e for e in before['journal'] if e['request'].get('event_id') == 'X')
                self.assertEqual(replies[-1]['event_id'], original['event_id'])
            else:
                self.assertEqual(replies[-1], replies[0])
                self.assertTrue(entry['request_key'])
                if not first_busy:
                    self.assertEqual(replies[1], replies[0])
                    self.assertEqual(replies[2]['outcome'], 'reconcile')
                    self.assertEqual(entries[1]['request']['status'], 'busy')
        with self.subTest(effect='transition'):
            self.unchanged(t, before)
        if first_busy:
            self.reserve(t, busy, False)

    def test_invalid_sequence_key_loss(self):
        for seq, order in product((-1, False, True, '2', 2**63), ('bad-first', 'busy-first')):
            with self.subTest(sequence=seq, order=order), ari.call() as t:
                bad = t.frame('Dial', 'X', 'Down', dialstatus='PROGRESS', sequence=seq)
                busy = t.frame('Dial', 'X', 'Down', dialstatus='BUSY', sequence=2)
                self.rejected(t, bad, busy, order, 'progress')

        for seq, named in product((2, 2**63 - 1), (False, True)):
            with self.subTest(valid=seq, named=named), ari.call() as t:
                busy = t.frame('Dial', 'X', 'Down', dialstatus='BUSY', sequence=seq)
                if not named:
                    del busy['event_id']
                foreign = dict(busy, peer=dict(busy['peer'], id='other'), sequence=-1)
                replies = self.batch(t, [foreign, busy, busy], True)
                self.assertEqual(len(replies), 2)
                self.assertEqual(replies[0]['outcome'], 'applied')
                self.assertEqual(replies[0], replies[1])
                self.assertEqual(ari.disputes(t), [])
                self.reserve(t, busy, True)

    def test_malformed_status_reconcile(self):
        for field, value in (('dialstatus', []), ('dialstatus', {}), ('state', []), ('state', {}),
                             ('dialstatus', False), ('dialstatus', None), ('status', 'answered'),
                             ('occurred_at', '2020-01-01T00:00:00+00:00')):
            for order in ('busy-first', 'bad-first', 'new-id'):
                with self.subTest(field=field, value=value, order=order), ari.call() as t:
                    busy = t.frame('Dial', 'X', 'Down', dialstatus='BUSY')
                    bad = (t.frame('ChannelStateChange', 'X', value) if field == 'state'
                           else dict(busy, **{field: value}))
                    if order == 'new-id':
                        bad['event_id'] = 'Y'
                    self.rejected(t, bad, busy, order, 'unknown')

        for field in ('peer', 'scope', 'profile_id', 'source', 'attempt_id', 'line_id', 'to', 'callerId'):
            with self.subTest(foreign=field), ari.call() as t:
                busy = t.frame('Dial', 'X', 'Down', dialstatus='BUSY')
                t.receive(busy, 'busy')
                before = t.state()
                foreign = dict(busy, dialstatus=[])
                foreign[field] = dict(busy['peer'], id='other') if field == 'peer' else 'other'
                conflict = dict(foreign, dialstatus='BUSY', status='answered')
                progress = t.frame('Dial', 'Y', 'Down', dialstatus='PROGRESS')
                replies = self.batch(t, [foreign, conflict, progress], True)
                self.assertEqual([r['outcome'] for r in replies], ['ignored'])
                self.assertEqual(ari.disputes(t), [])
                self.unchanged(t, before)
                self.reserve(t, busy, True)
