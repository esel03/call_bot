"""ПГ-11. Проверка зависимостей без вызова моделей, реальные файлы SQLite."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agrobot.api_reports import Reports
from agrobot.dual import Dual
from agrobot.speed_settings import configure, read_settings, watch, CHANNELS, FLAGS
from agrobot.web import create_app
from dual_support import synthetic


class Settings(unittest.TestCase):
    def setUp(self):
        path = self.path = Path(self.enterContext(TemporaryDirectory()))/'private.sqlite'
        q = self.service = Reports(path)
        self.cid = q.create_campaign(q.create_manager('Илья', 'agro')['id'], 'Образец', 'agro')['id']
        self.d = Dual(path, q.owner)
        self.caps = dict(partial=True, piper=True, qwen=True)

    def test_default_and_restore(self):
        for d in (None, self.d):
            for channel in CHANNELS:
                state = read_settings(d, self.cid, channel, self.caps)
                self.assertEqual('off',state['mode'])
                self.assertFalse(any(state[k] for k in FLAGS))
        for mode in ('observe', 'active'):
            rev = configure(self.d, self.cid, 'studio', mode=mode, **dict.fromkeys(FLAGS, True))
            current = read_settings(Dual(self.path, self.d.owner), self.cid, 'studio', self.caps)
            self.assertEqual((rev, mode),(current['revision'], current['mode']))
            self.assertTrue(all(current[f] for f in FLAGS))
            for d, cid, channel in ((self.d, self.cid, 'browser'),(self.d,'other','studio'),
                                    (Dual(self.path, 'other'), self.cid, 'studio')):
                self.assertFalse(read_settings(d, cid, channel, self.caps)['enabled'])
        configure(self.d, self.cid, 'studio', mode='off')
        self.assertFalse(read_settings(self.d,self.cid,'studio',self.caps)['enabled'])
        with self.service.db() as db:
            self.assertFalse(db.execute('SELECT 1 FROM dual_jobs').fetchone())

    def test_independent_flags_and_missing_models(self):
        def read(**caps):
            return read_settings(self.d,self.cid,'engine',caps)
        def select(**fields):
            configure(self.d,self.cid,'engine',mode='active',**fields)
        select(plan=True,text=True,audio=True)
        a=read(**self.caps)
        self.assertTrue(a['plan'])
        self.assertEqual(2,len(a['reasons']))
        self.assertFalse(a['text'] or a['audio'])
        select(adaptive=True)
        a=read(partial=True)
        self.assertTrue(a['adaptive'])
        self.assertFalse(a['partial'] or a['plan'] or a['text'] or a['audio'])
        select(partial=True,text=True,audio=True)
        self.assertFalse(read(partial=True,qwen=True)['audio'])
        self.assertFalse(read(partial=True,piper=True)['text'])
        self.assertTrue(read(**self.caps)['audio'])
        self.assertFalse(read(partial=1,qwen=True,piper=True)['enabled'])
        for fields in (dict(mode='other'),dict(mode='active',partial=1),dict(mode='active',plan=None)):
            with self.assertRaises(ValueError):
                configure(self.d,self.cid,'engine',**fields)
        self.assertTrue(read(**self.caps)['audio'])

    def test_subscriptions_after_commit_and_policy(self):
        updates=[]
        current=lambda:read_settings(self.d,self.cid,'studio',self.caps)
        unregister=watch(self.d,self.cid,'studio',lambda:updates.append(current()))
        self.addCleanup(unregister)
        other=Dual(self.path,self.d.owner,config=synthetic(self.d.owner,self.cid))
        configure(other,'isolated','studio',mode='active',plan=True)
        self.assertFalse(updates)
        configure(other,self.cid,'studio',mode='observe',plan=True)
        self.assertEqual('observe',updates[0]['mode'])
        op='call_plan'
        other.restrict(op,self.cid,revision=other.options(op,self.cid)['revision'],enabled=False)
        self.assertEqual(2,len(updates))
        self.assertNotEqual(updates[0]['revision'],updates[1]['revision'])
        self.assertEqual('observe',updates[1]['mode'])
        unregister()
        unregister()
        configure(other,self.cid,'studio',mode='off')
        self.assertEqual(2,len(updates))

    def test_demo_cannot_activate(self):
        app=create_app(self.path,dual=self.d)
        configure(self.d,self.cid,'studio',mode='active',plan=True)
        app.state.public_demo=True
        self.assertFalse(read_settings(self.d,self.cid,'studio',self.caps)['enabled'])
        with self.assertRaises(PermissionError):
            configure(self.d,self.cid,'studio',mode='active',plan=True)
