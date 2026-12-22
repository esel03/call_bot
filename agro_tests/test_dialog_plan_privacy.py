"""18H · V-05: наружу уходят только временные ссылки, до dial."""
import json
import unittest

import test_dialog_plan as fixture
from agrobot.deepseek import DeepSeekClient


def atoms(value):
    if isinstance(value, dict):
        yield from value.keys()
        for child in value.values():
            yield from atoms(child)
    elif isinstance(value, list):
        for child in value:
            yield from atoms(child)
    elif not isinstance(value, bool):
        yield value


class PlanPrivacyTests(unittest.TestCase):
    def capture(self):
        case = fixture.DialogTests()
        self.addCleanup(case.doCleanups)
        case.setup_job()
        _, scope, cid = case.f.jobs[case.j]
        self.assertIs(type(cid), int)
        with fixture.endpoint(fixture.plan()) as (url, hits):
            client = DeepSeekClient(url, fixture.KEY, timeout=1)
            result = case.prepare(client=client)
            self.assertEqual((result['status'], result['source']), ('ready', 'deepseek'))
            self.assertEqual(case.prepare(client=client), result)
            case.trace(result, True)
        self.assertEqual(len(hits), 1)
        path, headers, raw = hits[0]
        self.assertEqual(path, '/chat/completions')
        body = json.loads(raw)
        payload = json.loads(body['messages'][-1]['content'])
        for part in (body, payload, dict(headers)):
            for atom in atoms(part):
                self.assertNotIn(atom, (cid, str(cid)))
                if isinstance(atom, str):
                    for marker in (*scope.values(), 'local://'):
                        self.assertNotIn(marker, atom)
        self.assertEqual((payload['goal'], payload['subject']), (fixture.GOAL, fixture.PRODUCT))
        ref, = payload['references']
        self.assertEqual(ref['text'], fixture.HELP)
        labels = payload['scope'], ref['ref']
        for label in labels:
            self.assertIsInstance(label, str)
            self.assertTrue(label.strip())
        return labels

    def test_isolated_preparations_hide_ids_and_rotate_labels(self):
        first = self.capture()
        second = self.capture()
        for kind, before, after in zip(('scope', 'reference'), first, second):
            with self.subTest(kind=kind):
                self.assertNotEqual(before, after)
