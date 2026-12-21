"""30/05–06,08: принадлежность справок и порядок выдачи на одну линию."""
import asyncio
import unittest
from itertools import product
from unittest.mock import patch

from agrobot.read_references import knowledge_reference
from test_read_dialogue30 import WAIT, doc, raw, until
from test_read_tools30 import Bench, DATA, quote


class ReadRegress(Bench, unittest.IsolatedAsyncioTestCase):
    async def output(self, r, count):
        r.state['can_speak'] = True
        for _ in range(8):
            await asyncio.sleep(.015)  # Пропустить опрос свободной линии (10 мс).
            await r.clock.advance(30)
        self.assertEqual((len(r.tts.calls), len(r.wire.sent)), (count, count * 2), r.tts.calls)
        self.assertEqual([pcm for _, pcm in r.wire.sent], [raw(31), raw(32)] * count)
        if count == 2:
            self.assertLess(r.wire.sent[1][0], r.wire.sent[2][0])

    def lookup(self, r, topic, query, commercial=False):
        return r.reads.lookup(r.final, topic_id=topic, address=r.address,
                              query=query, commercial=commercial)

    async def test_nonprice_period(self):
        for priced, month, mismatch in product((True, False), ('май', 'июнь'), ('none', 'period', 'unit')):
            with self.subTest(priced=priced, month=month, mismatch=mismatch):
                row = dict(DATA, period=month, stock=5)
                if mismatch == 'period':
                    row['period'] = 'май' if month == 'июнь' else 'июнь'
                elif mismatch == 'unit':
                    row['unit'] = 'руб/кг'
                if not priced:
                    del row['price']
                paths = {key: 'data.' + key for key in row}
                tool = quote(self.web.url + '/stock', result_paths=dict(paths, status='state'))
                async with self.rig(tool=tool) as r:
                    r.final['text'] = f'Какое наличие K-7 за {month} в рублях за тонну?'
                    self.web.reply(dict(state='ready', data=row))
                    out = await self.read(r)
                    end = self.web.log[-1]
                    self.assertEqual((end['kind'], end['tool_call_id']), ('tool_finished', out['tool_call_id']))
                    self.assertEqual(end['reference'], out['reference'])
                    if mismatch == 'none':
                        self.assertEqual({k: out['reference'][k] for k in row}, row)
                        self.assertTrue(out['reference']['link'])
                        await self.output(r, 1)
                        self.assertIn(month, r.tts.calls[0])
                        self.assertRegex(r.tts.calls[0], r'\b5\b')
                    else:
                        with self.subTest(check='evidence'):
                            self.denied(out)
                            self.assertIsNone(end['reference'])
                            self.assertEqual(end['reason'], out['reason'])
                        await self.output(r, 0)

    async def test_knowledge_conflicts(self):
        hours = 'Склад открыт до 16 часов.'
        later = 'Склад открыт до 17 часов.'
        place = 'Склад находится в Самаре.'
        other = 'Склад расположен в Казани.'
        office = 'Офис открыт до 17 часов.'
        same = 'По справочнику склад открыт до 16:00.'
        self.kb.publish('manager', 'M1', 0, [doc(hours + '\n\n' + place, commercial=False)])
        self.kb.publish('campaign', 'C1', 0, [doc('\n\n'.join((later, other, office, same)), commercial=False)])
        when = 'До скольких открыт склад?'
        cases = [(hours, same, when, 'equal'), (hours, office, 'Что указано в справочнике?', 'peer'),
                 (hours, later, when, 'cancel'), (hours, later, when, 'revision'),
                 (hours, later, when, 'sessions'), (hours, later, when, 'conflict'),
                 (place, other, 'Где склад?', 'conflict')]
        for (a, b, question, mode), reverse in product(cases, (False, True)):
            x, y = (b, a) if reverse else (a, b)
            with self.subTest(mode=mode, first=x, second=y):
                async with self.rig() as r, self.rig('B') as peer:
                    dest = peer if mode == 'sessions' else r
                    for line in (r, dest):
                        line.final['text'] = question
                        line.state['can_speak'] = False
                    first = await self.lookup(r, 'one', x)
                    self.assertEqual(first['status'], 'ok', first)
                    self.assertEqual(first['reference']['fragment'], x)
                    if mode == 'cancel':
                        await r.reads.cancel('one')
                    if mode == 'revision':
                        r.state['revision'] += 1  # Старый final больше не актуален.
                        self.denied(await self.lookup(r, 'two', y))
                        await self.output(r, 0)
                        continue
                    second = await self.lookup(dest, 'two', y)
                    if mode == 'conflict':
                        with self.subTest(check='result'):
                            self.denied(second)
                            self.assertEqual(second['reason'], 'conflict_or_stale')
                        await self.output(r, 0)
                    else:
                        self.assertEqual(second['status'], 'ok', second)
                        self.assertEqual(second['reference']['fragment'], y)
                        self.assertNotEqual(first['reference']['scope'], second['reference']['scope'])
                        if mode == 'sessions':
                            await self.output(r, 1)
                            self.assertIn(x, r.tts.calls[0])
                        await self.output(dest, 1 if mode in ('cancel', 'sessions') else 2)
                        self.assertIn(y, ' '.join(dest.tts.calls))
                        if mode in ('equal', 'peer'):
                            self.assertIn(x, ' '.join(dest.tts.calls))
        self.assertFalse(self.web.requests)

    async def test_kb_absent_name(self):
        tool = quote(self.web.url + '/named')
        tool['result_paths']['name'] = 'data.name'
        question = 'Какая цена K-7 за июнь в рублях за тонну?'
        rows = [('Колос', 15000), ('Злак', 15000), ('', 15270), ('', 15000)]
        docs = [doc(' '.join(filter(None, ('K-7 июнь', name, str(price), 'руб/т'))), key=f'price{i}')
                for i, (name, price) in enumerate(rows)]
        self.kb.publish('campaign', 'C1', 0, docs)
        for (name, price), source in zip(rows, docs):
            text = source['content']
            hits = self.kb.search('K-7', manager_id='M1', manager_version=1, campaign_id='C1',
                                  campaign_version=1, commercial=True, source_id=source['id'])
            ref, phrase = knowledge_reference(hits, question, True)
            with self.subTest(producer=text):
                self.assertEqual(phrase, text)
                if name:
                    self.assertEqual(ref['name'], name)
                else:
                    self.assertNotIn('name', ref)
            for reverse in (False, True):
                with self.subTest(text=text, rest_first=reverse):
                    async with self.rig(tool=tool, source=source['id']) as r:
                        r.final['text'] = question
                        r.state['can_speak'] = False
                        self.web.reply(dict(state='ready', data=dict(DATA, name='Колос')))
                        operations = [lambda: self.lookup(r, 'kb', 'K-7', True), lambda: self.read(r, 'api')]
                        if reverse:
                            operations.reverse()
                        first, second = await operations[0](), await operations[1]()
                        self.assertEqual(first['status'], 'ok', first)
                        if name == 'Злак' or price != 15000:
                            self.denied(second)
                            self.assertEqual(second['reason'], 'conflict_or_stale')
                            await self.output(r, 0)
                        else:
                            self.assertEqual(second['status'], 'ok', second)
                            kb, api = (second, first) if reverse else (first, second)
                            self.assertEqual(kb['reference'], ref)
                            self.checked(api)
                            self.assertEqual(api['reference']['name'], 'Колос')
                            await self.output(r, 2)
                            self.assertIn(text, ' '.join(r.tts.calls))
                            self.assertTrue(all('15000' in s.replace(' ', '') for s in r.tts.calls))

    async def test_cancelled_evidence(self):
        for first, second in ((15000, 15270), (15270, 15000)):
            for cancel in (False, True):
                with self.subTest(first=first, second=second, cancel=cancel):
                    async with self.rig() as r:
                        r.state['can_speak'] = False
                        self.web.ok(first)
                        prior = self.checked(await self.read(r, 'one'), first)
                        if cancel:
                            await r.reads.cancel('one')
                            await r.reads.cancel('one')
                        self.assertFalse(r.tts.calls or r.wire.sent)
                        self.web.ok(second)
                        out = await self.read(r, 'two')
                        self.assertNotEqual(prior, out['tool_call_id'])
                        end = self.web.log[-1]
                        self.assertEqual((end['topic_id'], end['reference']), ('two', out['reference']))
                        if cancel:
                            self.checked(out, second)
                            await self.output(r, 1)
                            spoken = r.tts.calls[0].replace(' ', '')
                            self.assertIn(str(second), spoken)
                            self.assertNotIn(str(first), spoken)
                        else:
                            self.denied(out)
                            self.assertEqual(out['reason'], 'conflict_or_stale')
                            await self.output(r, 0)

    async def test_prompt_order(self):
        for lead, outcome in product(('first', 'second'), ('reply', 'cancel', 'pending')):
            with self.subTest(wake=lead, outcome=outcome):
                async with self.rig() as r:
                    await self.ordered(r, lead, outcome)

    async def ordered(self, r, lead, outcome):
        # Только порядок возврата из реального ожидания, без подмены ответа и таймера.
        original = asyncio.wait
        parked = {t: asyncio.Event() for t in ('first', 'second')}
        release = {t: asyncio.Event() for t in parked}
        cycle = asyncio.Event()

        async def ordered_wait(*args, **kwargs):
            result = await original(*args, **kwargs)
            for op in list(r.reads._reads.values()):
                if op.transport is asyncio.current_task():
                    if not parked[op.topic].is_set():
                        parked[op.topic].set()
                        await asyncio.wait_for(release[op.topic].wait(), 1)
                    elif op.topic == lead:
                        cycle.set()
                    break
            return result

        gates = []
        with patch.object(asyncio, 'wait', ordered_wait):
            try:
                first, one = await self.begin(r, 'first')
                gates.append(one)
                second, two = await self.begin(r, 'second')
                gates.append(two)
                for event in parked.values():
                    await asyncio.wait_for(event.wait(), 1)
                sent = [(e['topic_id'], e['sent_ms'], e['deadline_ms']) for e in self.web.log
                        if e['kind'] == 'tool_sent']
                self.assertEqual(sent[-2:], [('first', 0, 3000), ('second', 0, 3000)])
                r.clock.now = 1001
                release[lead].set()
                await asyncio.wait_for(cycle.wait(), 1)
                for event in release.values():
                    event.set()
                await until(lambda: bool(r.wire.sent))
                self.assertEqual(r.tts.calls, [WAIT])
                if outcome == 'reply':
                    two.set()
                    self.checked(await second)
                elif outcome == 'cancel':
                    await r.reads.cancel('second')
                    self.denied(await second)
                expected = ['first'] if outcome == 'cancel' else ['first', 'second']
                with self.subTest(check='audio'):
                    await self.output(r, len(expected))
                    self.assertEqual(r.tts.calls.count(WAIT), 2 if outcome == 'pending' else 1)
                    if outcome == 'reply':
                        self.assertIn('15000', r.tts.calls[-1].replace(' ', ''))
                commits = [e.response_id for e in r.pipe.stats().trace if e.kind == 'commit']
                owners = {key: op.topic for op in r.reads._reads.values() for key in op.voices}
                self.assertEqual([owners.get(key) for key in commits], expected)
                self.assertEqual(len(set(commits)), len(expected))
                self.assertFalse(first.done())
                self.assertEqual(second.done(), outcome != 'pending')
            finally:
                for event in (*release.values(), *gates):
                    event.set()
