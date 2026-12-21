"""Independent acceptance rules for partial exports, immutable observations and correction chains."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agrobot import dual_final as final
from agrobot.dual import Dual
from test_dual_final import existing, training, work


class Privacy(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.dual,self.scope,self.snapshot = training(self.home/'observations.db')

    def test_partial_permission_is_not_transcript_consent(self):
        opts = self.dual.options('call_review',self.scope['campaign'])
        opts['fields'].remove('offers.price')
        payload,ids,fragments = final._project(self.snapshot,opts,'training')
        self.assertNotIn('offers.price',str(payload))
        self.assertNotIn('пятнадцать',str(payload))
        self.assertNotIn('15 тысяч',str(payload))
        self.assertTrue(payload['partial'])
        self.assertTrue(all(path!='offers.price' for path,_ in ids))

    def test_other_database_same_owner_cannot_review(self):
        case = existing.Finalize()
        self.addCleanup(case.doCleanups)
        dual,scope,snapshot,packet = work(case)
        wrong = Dual(self.home/'other.db',dual.owner,config=dual._config)
        with self.assertRaises(PermissionError):
            final.prepare(case.db,existing.ACTOR,packet,wrong)
        with closing(wrong.connect()) as db:
            self.assertFalse(db.execute('SELECT 1 FROM dual_jobs').fetchone())
