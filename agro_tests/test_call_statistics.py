"""Calendar, attempt history and current funnel cards in a real, temporary campaign."""

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from agrobot import call_statistics, evidence, publication
from agrobot.api_reports import Reports


NOW = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
GOAL = 'Готово к выдаче'
CHECK = [('days', '7'), ('end', '2026-11-30'), ('goal_stage', GOAL)]


class CallStatisticsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.reports = Reports(Path(tmp.name) / 'calls.db')
        service = self.reports
        self.mid = service.create_manager('Прокат', 'rental')['id']
        cid = self.cid = service.create_campaign(self.mid, 'Инструменты', 'rental')['id']
        service.publish(cid, service.preview(cid, 1, 1)['token'], cid)
        self.actor = service.actor(cid)
        text = 'Телефон,Организация\n+12025550129,Север\n+12025550130,Горизонт\n+12025550131,Маяк'
        data = service.preview_import(cid, 'csv', text, dict(phone='Телефон', enterprise='Организация'))
        self.contacts = service.commit_import(cid, data['import_id'])['contact_ids']
        with service.db(True) as db:
            view = publication.current_view(db, service.owner, cid)
            db.execute('INSERT INTO config_snapshots VALUES (?,?,?)',
                       ('saved', service.owner, json.dumps(dict(view, snapshot_id='saved'))))
        self.run_id = self.add_run('one')

    def add_run(self, name):
        with self.reports.db(True) as db:
            run = db.execute('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state)
                             VALUES (?,?,?,?,'finished')''',
                             (self.reports.owner, self.cid, name,
                              json.dumps(dict(manager_id=self.mid, snapshot_id='saved')))).lastrowid
            db.executemany("INSERT INTO attempt_cards(run,contact_id,card) VALUES(?,?,'{}')",
                           [(run, person) for person in self.contacts])
            return run

    def add(self, aid, day, seconds, *, contact=0, stage='Уточнить срок', action='complete',
            refusal=None, status='active', submitted=True, run=None, items=(), plan=None):
        run = run or self.run_id
        person = self.contacts[contact]
        start = day if isinstance(day, str) else f'2026-11-{day:02d}T12:00:00+03:00'
        answer = datetime.fromisoformat(start) + timedelta(seconds=8)
        busy = seconds == 'busy'
        end = None if seconds is None else (answer + timedelta(seconds=0 if busy else seconds)).isoformat()
        with self.reports.db(True) as db:
            db.execute('''INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version,state,attempt_id)
                       VALUES(?,?,?,'initial',?,1,'finished',?)''', (run, aid, person, start, aid))
            db.execute('''INSERT INTO attempts(attempt_id,run,job_id,contact_id,previous_line,status,started_at,ended_at)
                       VALUES (?,?,?,?,'queued',?,?,?)''',
                       (aid, run, aid, person, 'busy' if busy else 'answered', start, end))
            if not busy:
                db.execute('INSERT INTO attempt_calls VALUES(?,?,?,?,?)',
                           ('call-' + aid, run, aid, person, answer.isoformat()))
            if refusal:
                db.execute('''INSERT INTO refusals(refusal_id,attempt_id,reason,quote,occurred_at)
                           VALUES (?,?,?,'Конфиденциальная цитата',?)''', ('ref-' + aid, aid, refusal, end))
            if end and submitted:
                rows = [dict(item_id=str(n), fields=dict(model=dict(value=item, unit=None, status='confirmed',
                                                                    source=None))) for n, item in enumerate(items)]
                result = dict(axes=dict(stage=stage, next_action=action), tables=dict(items=rows))
                if status is not None:
                    result['axes']['refusal_status'] = status
                if plan is not None:
                    result.update(plan_ref=plan, decision_id='decision-' + aid)
                evidence.bind_result(db, self.actor, aid, result)

    def apply_callback(self, aid, successor, version=1):
        with self.reports.db(True) as db:
            run, person, stamp = db.execute('SELECT run,contact_id,ended_at FROM attempts WHERE attempt_id=?',
                                            (aid,)).fetchone()
            db.execute('''INSERT INTO attempt_events(event_id,run,version,kind,outcome,occurred_at,received_at,
                       applied_at,request,attempt_id) VALUES(?,?,?,'result_applied','applied',?,?,?,'{}',?)''',
                       ('event-' + aid, run, version, stamp, stamp, stamp, aid))
            db.execute('''INSERT INTO post_call_results(decision_id,attempt_id,event_id,json_ref,projection,
                       run,contact_id,card_version,next_job_id) VALUES(?,?,?,?,'{}',?,?,?,?)''',
                       ('decision-' + aid, aid, 'event-' + aid, 'json-' + aid, run, person, version, successor))

    def stats(self, pairs=CHECK):
        return self.reports.statistics(self.cid, pairs, instant=NOW)

    def test_control_week_keeps_original_callback_and_excludes_refused_goal(self):
        self.add('p1', 17, 'busy', submitted=False)
        self.add('p2', 17, 60)
        self.add('p3', 21, 'busy', contact=1, submitted=False)
        self.add('p4', 21, 60, contact=1, stage=GOAL)
        self.add('a1', 24, 'busy', action='retry')
        self.add('a2', 24, 120, action='manager_review', items=['Экскаватор'])
        plan = dict(job_id='a4', basis='schedule_date', due_at='2026-11-27T12:00:00+03:00',
                    time_agreement=dict(agreed_at='2026-11-25T12:00:43+03:00',
                                        readback_ref='offer', confirmation_ref='yes'))
        self.add('a3', 25, 90, contact=1, action='schedule_date', plan=plan)
        self.add('a4', 27, 60, contact=1, stage=GOAL, status=None)
        self.apply_callback('a3', 'a4')
        self.add('a5', 30, 30, contact=2, stage=GOAL, refusal='do_not_call', action='manager_review',
                 items=['Бетономешалка'])
        view = self.stats()
        self.assertEqual(view['timezone'], 'Europe/Moscow')
        current, previous = view['current'], view['previous']
        self.assertEqual((current['start'], current['end']), ('2026-11-24', '2026-11-30'))
        self.assertEqual((previous['start'], previous['end']), ('2026-11-17', '2026-11-23'))
        self.assertEqual(current['totals'], dict(calls=5, answered=4, answer_rate_pct=80,
                         avg_talk_sec=75, talk_sec=300, measured=4, eligible=4, goal_hits=1,
                         conversion_pct=25, callbacks=1, refusals=1, do_not_call=1, non_target=0,
                         missing_results=0, invalid_durations=0))
        self.assertEqual(previous['totals'], dict(calls=4, answered=2, answer_rate_pct=50,
                         avg_talk_sec=60, talk_sec=120, measured=2, eligible=2, goal_hits=1,
                         conversion_pct=50, callbacks=0, refusals=0, do_not_call=0, non_target=0,
                         missing_results=0, invalid_durations=0))
        self.assertEqual(current['series']['calls'], [2, 1, 0, 1, 0, 0, 1])
        self.assertEqual(current['series']['conversion_pct'], [0, 0, None, 100, None, None, 0])
        self.assertEqual(current['series']['callbacks'], [0, 1, 0, 0, 0, 0, 0])
        self.assertEqual(previous['series']['calls'], [2, 0, 0, 0, 2, 0, 0])
        self.assertEqual(view['review']['subject_label'], 'Техника')
        self.assertEqual([(r['attempt_id'], r['subject']) for r in view['review']['rows']],
                         [('a5', 'Бетономешалка'), ('a2', 'Экскаватор')])
        self.assertNotIn('Конфиденциальная', json.dumps(view, ensure_ascii=False))
        self.assertNotIn('+120255501', json.dumps(view))
        self.assertEqual(self.stats(), view)

    def test_unmeasurable_and_incomplete_attempts_leave_their_own_denominators(self):
        self.add('no-end', 26, None)
        self.add('wrong-clock', 27, -2, submitted=False)
        self.add('absent', 27, 0.125, submitted=False)
        self.add('a', 27, 38)
        self.add('b', 28, 90, stage=GOAL, status='refused_non_target')
        current = self.stats()['current']['totals']
        self.assertEqual((current['calls'], current['answered'], current['measured']), (5, 5, 3))
        self.assertEqual((current['missing_results'], current['eligible'], current['goal_hits']), (2, 2, 0))
        self.assertEqual(current['invalid_durations'], 1)
        self.assertEqual(current['avg_talk_sec'], 128.125 / 3)
        self.assertEqual(current['conversion_pct'], 0)
        self.assertIsNone(self.stats(CHECK[:-1])['current']['totals']['goal_hits'])

    def test_current_review_is_per_run_not_per_period_or_event(self):
        self.add('old', 17, 12, action='manager_review')
        self.add('new', 20, 12)
        for i in range(6):
            self.add(f'review-{i}', 21, 2, action='manager_review', run=self.add_run(str(i)),
                     items=('Кран', 'Подъёмник'))
        view = self.stats()
        self.assertEqual(view['current']['totals']['calls'], 0)
        self.assertEqual(view['review']['total'], 6)
        self.assertEqual([r['attempt_id'] for r in view['review']['rows']],
                         [f'review-{i}' for i in (5, 4, 3, 2, 1)])
        self.assertEqual(view['review']['rows'][0]['subject'], 'Кран +1')
        with self.reports.db() as db:
            restricted = call_statistics.overview(db, dict(self.actor, run_id='one'), self.cid, NOW,
                                                 days=7, end=None, goal_stage=GOAL)
            self.assertEqual(restricted['previous']['totals']['calls'], 2)
            self.assertEqual(restricted['review']['total'], 0)
            with self.assertRaises(PermissionError):
                call_statistics.overview(db, dict(self.actor, manager_id='other'), self.cid, NOW,
                                         days=7, end=None, goal_stage=GOAL)

    def test_incomplete_or_unapplied_agreements_do_not_count(self):
        agreement = dict(agreed_at='2026-11-26T14:21:00Z', readback_ref='u1', confirmation_ref='u2')
        plan = dict(job_id='next', basis='callback_evening', due_at='2026-11-28T15:00:00Z', time_agreement=agreement)
        self.add('next', 28, 'busy')
        self.add('ok', 26, 42, action='callback_evening', plan=plan)
        self.apply_callback('ok', 'next')
        self.add('unapplied', 27, 10, action='callback_evening', plan=plan)
        self.add('next-2', 29, 'busy')
        self.add('missing', 27, 20, action='callback_evening',
                 plan=dict(plan, job_id='next-2', time_agreement=dict(agreement, confirmation_ref=None)))
        self.apply_callback('missing', 'next-2', version=2)
        self.assertEqual(self.stats()['current']['totals']['callbacks'], 1)

    def test_recent_attempts_use_their_own_card_and_ignore_the_selected_window(self):
        for day in range(17, 22):
            self.add('past-' + str(day), day, 42, items=['Станок'], action='manager_review')
        self.add('latest', 22, 'busy', submitted=False)
        self.add('queued', 23, None)
        with self.reports.db(True) as db:
            db.execute("UPDATE attempts SET started_at=NULL WHERE attempt_id='queued'")
        stats = self.stats()
        self.assertEqual(stats['current']['totals']['calls'], 0)
        self.assertEqual(stats['previous']['totals']['calls'], 6)
        recent = stats['recent']
        self.assertEqual(len(recent), 5)
        self.assertEqual(recent[0]['attempt_id'], 'latest')
        self.assertEqual(recent[0]['contact'], 'Север')
        self.assertEqual(recent[0]['subject'], '—')
        self.assertIsNone(recent[0]['next_action'])
        self.assertEqual(recent[1]['subject'], 'Станок')
        self.assertEqual(recent[1]['next_action'], 'manager_review')
        self.assertNotIn('phone_e164', json.dumps(stats))

    def test_refusal_before_dial_and_repeated_reason_do_not_inflate_counts(self):
        self.add('unused', 25, 'busy', submitted=False, refusal='do_not_call')
        self.add('refused', 26, 10, stage=GOAL, refusal='non_target')
        with self.reports.db(True) as db:
            db.execute("UPDATE attempts SET started_at=NULL WHERE attempt_id='unused'")
        old = self.stats()['current']['totals']
        self.assertEqual((old['calls'], old['refusals'], old['non_target'], old['goal_hits']), (1, 1, 1, 0))
        with self.reports.db(True) as db:
            db.execute("UPDATE refusals SET reason='do_not_call' WHERE attempt_id='refused'")
        new = self.stats()['current']['totals']
        self.assertEqual((new['calls'], new['refusals'], new['non_target'], new['do_not_call']), (1, 1, 0, 1))

    def test_local_midnight_microseconds_and_upper_bound(self):
        self.add('before', '2026-11-16T20:59:59.999999Z', 20)
        self.add('first', '2026-11-16T21:00:00Z', 20)
        self.add('cross', '2026-11-23T23:59:59.999999+03:00', 60)
        self.add('start', '2026-11-24T05:00:00+08:00', 45)
        self.add('until', '2026-11-30T20:59:59.999999Z', 90)
        self.add('after', '2026-11-30T21:00:00Z', 15)
        result = self.stats()
        for window in ('previous', 'current'):
            self.assertEqual(result[window]['series']['calls'], [1, 0, 0, 0, 0, 0, 1])
        self.assertEqual(result['previous']['totals']['talk_sec'], 80)
        self.assertEqual(result['current']['totals']['talk_sec'], 135)

    def test_daylight_saving_leap_day_and_new_year(self):
        zone = ZoneInfo('America/New_York')
        for end, length in [(date(2024, 3, 11), 335), (date(2024, 11, 4), 337), (date(2025, 1, 6), 336)]:
            start, stop, lower, upper = call_statistics.periods(NOW, zone, 7, end)
            self.assertEqual(stop - start, timedelta(days=14))
            self.assertEqual(datetime.fromisoformat(upper) - datetime.fromisoformat(lower),
                             timedelta(hours=length, seconds=2))
        self.add('leap', '2024-02-29T18:00:00Z', 31)
        result = self.stats([('days', '7'), ('end', '2024-03-01')])
        self.assertEqual(result['current']['series']['calls'], [0, 0, 0, 0, 0, 1, 0])

    def test_corrupted_result_and_mismatched_address_do_not_become_a_success(self):
        self.add('a', 26, 10, stage=GOAL)
        self.add('b', 27, 10, stage=GOAL)
        with self.reports.db(True) as db:
            db.execute("""UPDATE evidence_results SET (body,digest)=
                       (SELECT body,digest FROM evidence_results WHERE attempt_id='b') WHERE attempt_id='a'""")
        with self.assertRaisesRegex(ValueError, '^statistics:'):
            self.stats()
        with self.reports.db(True) as db:
            db.execute("UPDATE evidence_results SET body='private-value' WHERE attempt_id='a'")
        with self.assertRaisesRegex(ValueError, '^statistics: не удалось проверить сохранённые данные$'):
            self.stats()
