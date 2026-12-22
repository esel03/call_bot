"""N-09, P2/P4/P5: общий L при возврате обещания другой кампании."""
import unittest
from contextlib import closing
from datetime import datetime

from agrobot.delivery import update_time
from test_promises import policy, settings
from test_queue_fairness import fixture
from test_queue_time_regress import poll
from test_time_settings import at


class PromiseReturnTests(unittest.TestCase):
    def test_owner_time_on_return(self):
        for path in ('pause', 'release', 'limit', 'cancel', 'sent'):
            for old, new in ((2, 5), (5, 2), (5, 5)):
                with self.subTest(path=path, old=old, new=new):
                    f = fixture(self, manager=2)
                    if path == 'limit':
                        peer, = f.group('peer', [3], 'C')
                        f.ok(peer)
                        f.dispatch(peer)
                        f.line(peer, 'dial_started')
                    b, = f.group('b', [2], 'B', slot=at(18, 40), delivery=policy(),
                                 lateness_minutes=5)
                    f.now = at(18, 40)
                    original = f.snap(b)['cards'][0]['time_agreement']
                    self.assertEqual(datetime.fromisoformat(original['D']), at(18, 45))
                    self.assertEqual(poll(f, b, settings(old))['decision'], 'ready')
                    f.ok(b)
                    if path == 'sent':
                        f.dispatch(b)
                    elif path == 'cancel':
                        f.ok(b, 'admit')
                    with closing(f.connect(f.path)) as db:
                        deadline, = db.execute("""SELECT json_extract(timing_policy,'$.deadline')
                            FROM scheduler_state WHERE job_id=?""", (b,)).fetchone()
                    self.assertEqual(datetime.fromisoformat(deadline), at(18, 40 + old))
                    a, = f.group('a', [1], 'A', delivery=policy())
                    f.now = at(18, 41)
                    fresh = update_time(settings(old), {'lateness_minutes': new}, 4)
                    poll(f, a, fresh)
                    f.ok(a, 'pause')
                    self.assertEqual(f.claim(b)[0], f.jobs[b][2])
                    f.now = at(18, 42)
                    if path == 'pause':
                        f.ok(b, 'pause', level='campaign')
                    elif path == 'release':
                        f.release(b)
                    elif path == 'limit':
                        f.change(b, 1)
                        self.assertEqual(f.claim(peer)[0], f.jobs[peer][2])
                    else:
                        f.ok(b, 'cancel_before_start', proven=True)

                    snap = f.snap(b)
                    card, = snap['cards']
                    self.assertIsNone(f.claim(b)[0])
                    self.assertIsNone(f.job(b)['reservation_id'])
                    self.assertEqual(snap['run']['spent'], 0)
                    self.assertFalse(snap['calls'])
                    self.assertEqual(card['time_agreement'], original)
                    with closing(f.connect(f.path)) as db:
                        plans = [tuple(row) for row in db.execute(
                            'SELECT job_id,plan_version FROM active_plans WHERE contact_id=?',
                            (f.jobs[b][2],))]
                    # Переданную команду нельзя продлить за её собственный D.
                    expired = new == 2 or (path == 'sent' and old == 2)
                    self.assertEqual((f.job(b)['state'], plans, card['action'], bool(card.get('urgent'))),
                                     ('cancelled', [], 'manager_review', True) if expired else
                                     ('waiting', [(b, 1)], 'callback_evening', False))
                    if path == 'pause':
                        f.ok(b, 'resume', level='campaign')
                    elif path == 'limit':
                        f.change(b, 2)
                    if expired:
                        f.deny(b, reservation_id='late')
                    else:
                        f.now = at(18, 44, 59)
                        f.ok(b, reservation_id='fresh')
                        f.now = at(18, 45)
                        f.release(b)
                        self.assertEqual(f.job(b)['state'], 'cancelled')
                        self.assertTrue(f.snap(b)['cards'][0]['urgent'])
