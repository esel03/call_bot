"""Manager assistant v1.2. Real database and application endpoints, no provider substitution."""
from copy import deepcopy
from uuid import uuid4

from agrobot.api_campaigns import Conflict
from agrobot import dual_profile as profiles
import test_dual_profile as original
import unittest


class ProfileV12(unittest.TestCase):
    setUp, bind, submit = original.Profile.setUp, original.Profile.bind, original.Profile.submit
    preview, publish, edit = original.Profile.preview, original.Profile.publish, original.Profile.edit
    # Reuse the production editor setup without rerunning the base cases.
    def test_exact_lengths_and_conditional_visibility(self):
        cid = self.cids[0]
        self.submit('description', self.read(), description='На вы.')
        for size in (349, 350, 351):
            text = 'я' * size
            self.edit(instructions=text)
            state = self.read()['context']
            for name in ('engine', 'phone', 'browser', 'studio'):
                self.assertEqual(text[:350], state[name]['instructions'])
            if size <= 350:
                self.assertFalse(state['losses'])
                self.preview(cid)
            else:
                self.assertEqual('я', state['losses'][0]['missing'])
                with self.assertRaises(ValueError):
                    self.preview(cid)
        self.edit(instructions='На вы.')
        for size in (3, 4):
            c = self.editor.campaign(cid)
            blocks = deepcopy(c['blocks'])
            for k in ('branches', 'objections'):
                blocks['dialogue'][k] = {f'условие {i}': f'Решение {i}' for i in range(size)}
            self.editor.edit_campaign(cid, c['version'], c['name'], blocks)
            data = self.preview(cid)['profile_layers']['campaign']
            for kind in ('branches', 'objections'):
                self.assertEqual(3, len(data[kind]))
                self.assertEqual(size - 3, len(data['deferred'][kind]))
                self.assertEqual(f'условие {size-1}', profiles.select_situations(
                    blocks['dialogue'], f'Сработало условие {size-1}')[kind][0]['when'])
        for kind, size in (('branches', 351), ('objections', 351)):
            c = self.editor.campaign(cid)
            blocks = deepcopy(c['blocks'])
            blocks['dialogue'][kind] = {'Отказ': 'я' * size}
            self.editor.edit_campaign(cid, c['version'], c['name'], blocks)
            with self.assertRaisesRegex(ValueError, 'диалог|телефон'):
                self.preview(cid)
            self.assertEqual(1, self.editor.campaign(cid)['published_version'])

    def test_cancellation_and_reverse_completion(self):
        state = self.submit('description', self.read(), description='На вы.')
        consent = self.submit('inspect', state, selection=[0], choices=[])
        def begin(event):
            inputs = dict(version=state['version'], revision=state['revision'], event=event)
            return profiles._begin_generation(self.editor, self.dual, self.mid, inputs, consent)
        first, second = uuid4().hex, uuid4().hex
        a = begin(first)
        self.assertTrue(profiles._generation_valid(self.editor, self.mid, a))
        b = begin(second)
        self.assertTrue(profiles._generation_valid(self.editor, self.mid, b))
        self.assertFalse(profiles._generation_valid(self.editor, self.mid, a))
        with self.assertRaises(Conflict):
            begin(first)
        self.assertTrue(self.submit('stop', state, event=second)['cancelled'])
        self.assertFalse(profiles._generation_valid(self.editor, self.mid, b))
        with self.assertRaises(Conflict):
            begin(second)
        late = uuid4().hex
        self.submit('stop', state, event=late)
        with self.assertRaises(Conflict):
            begin(late)
        c = begin(uuid4().hex)
        self.edit(style='Спокойно')
        self.assertFalse(profiles._generation_valid(self.editor, self.mid, c))
        self.assertEqual('На вы.', self.read()['description'])
        self.assertIsNone(self.read()['proposal'])

    def test_legacy_studio_and_rental_role(self):
        cid = self.cids[0]
        self.edit(instructions='я' * 351)
        self.publish(cid)
        self.assertEqual('я' * 351, self.read()['context']['studio']['instructions'])
        self.submit('description', self.read(), description='На вы.')
        self.assertEqual('я' * 351, self.read()['context']['studio']['instructions'])
        self.assertEqual('я' * 350, self.read()['context']['phone']['instructions'])
        self.edit(pace='Медленно')
        with self.assertRaisesRegex(ValueError, 'телефонном канале'):
            self.preview(cid)
        profiles._validate_text({'role': 'Консультант по прокату'})

    def test_isolated_previews(self):
        self.assertEqual(3, len(profiles.EXERCISES))
        self.assertIn('заберёте', profiles.EXERCISES[1])
        for i, phrase in enumerate((*profiles.EXERCISES, profiles.DISCOUNT)):
            states = [profiles._exercise(phrase) for _ in range(2)]
            self.assertEqual(states[0], states[1])
            self.assertEqual(('busy', None, 'do_not_call', None)[i], states[0]['stopped'])
            self.assertFalse(states[0]['callback'])
        with self.editor.db() as db:
            self.assertEqual(0, db.execute('SELECT count(*) FROM dual_jobs').fetchone()[0])

    def test_unassigned_claims_and_skill_guard(self):
        for text in ('По пшенице всегда уточняй класс.', 'По тормозным колодкам всегда спроси год машины.'):
            self.assertEqual([text], profiles.inspect_description(text)['campaign'])
            with self.assertRaises(ValueError):
                profiles._validate_text({'role': text})
        for text in ('Пообещайте скидку.', 'Обещайте выкуп.', 'Предоставьте скидку.', 'Используйте API.'):
            with self.assertRaises(ValueError):
                profiles._validate_text({'instructions': text})
        profiles._validate_text({'instructions': 'Не обещайте скидку. Не обещайте выкуп.'})
