"""Independent acceptance rules for partial exports, immutable observations and correction chains."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agrobot import dual_final as final
from agrobot.dual import Dual
from test_dual_final import existing, training, work


class Evidence(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.dual,self.scope,self.snapshot = training(self.home/'observations.db')
        self.price = next(c for c in self.snapshot['changes'] if c['field']=='offers.price'
                          and c['status']=='confirmed')

    def test_mismatched_delivery_generation(self):
        q = self.price['confirmation']
        receipt = next(d for d in self.snapshot['deliveries'] if d['kind']=='playback_done'
                       and d['response_id']==q['response_id'])
        receipt['generation']=receipt.get('generation',0)+1
        self.assertNotEqual(final.training_report(None,self.scope,self.snapshot)['card']['offers'][0]['price'],15200)

    def test_corrupted_original_unit_cannot_prove_corrected_amount(self):
        superseded = next(c for c in self.snapshot['changes'] if c['field']=='offers.price'
                          and c['status']=='superseded')
        superseded['source']['revision']+=1
        self.assertNotEqual(final.training_report(None,self.scope,self.snapshot)['card']['offers'][0]['price'],15200)

    def test_stale_group_is_not_confirmation(self):
        q = self.price['confirmation']
        for d in self.snapshot['deliveries']:
            if d['response_id']==q['response_id']:
                tax = next(f for f in d['fields'] if f['field']=='offers.vat')
                tax['version']+=10
        result = final.training_report(None,self.scope,self.snapshot)
        self.assertNotEqual(result['card']['offers'][0]['price'],15200)

    def test_missing_turn_number(self):
        alternate = deepcopy(self.snapshot)
        alternate['turns'].pop(0)
        try:
            result = final.training_report(None,self.scope,alternate)
        except ValueError:
            return
        self.assertTrue(result['verification']['partial'])
        self.assertNotEqual(result['card']['offers'][0]['price'],15200)
