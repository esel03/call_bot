"""Public campaign statistics service and campaign visibility."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from agrobot.api_reports import Reports
from test_web_reports import history


class StatisticsServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'reports.db'
        self.reports, self.cid, self.other, _ = history(self.path)
        self.instant = datetime.now(timezone.utc) + timedelta(days=2)

    def test_journal_and_funnel_have_distinct_scopes(self):
        for days in (7, 30, 90):
            view = self.reports.statistics(self.cid, [('days', str(days))], instant=self.instant)
            self.assertEqual(view['state'], 'ready')
            self.assertEqual(view['days'], days)
            for section in ('current', 'previous'):
                self.assertTrue(all(len(values) == days for values in view[section]['series'].values()))
            totals = view['current']['totals']
            self.assertEqual((totals['calls'], totals['answered'], totals['answer_rate_pct']), (2, 1, 50))
            self.assertEqual((totals['measured'], totals['avg_talk_sec']), (1, 2))
            self.assertEqual((totals['non_target'], totals['refusals']), (1, 1))
            self.assertEqual(totals['eligible'], 1)
            self.assertIsNone(totals['conversion_pct'])
            self.assertEqual(view['review']['total'], 1)
            self.assertEqual(view['review']['rows'][0]['attempt_id'], 'latest')
            self.assertEqual(view['review']['rows'][0]['subject'], '—')
            self.assertEqual(set(view['review']['rows'][0]), {'attempt_id', 'started_at', 'contact', 'subject', 'stage'})
            for sensitive in ('+12025550129', 'Не по адресу', 'private-marker', 'transcript', 'phone_e164'):
                self.assertNotIn(sensitive, json.dumps(view, ensure_ascii=False))

    def test_history_enrichment_is_scoped_to_the_same_attempt_and_campaign(self):
        from agrobot.evidence import list_attempts
        first, last = self.reports.history(self.cid)['rows']
        self.assertEqual(first['enterprise'], 'Деревообработка')
        self.assertEqual(last['phone_e164'], '+12025550129')
        self.assertIs(first['has_refusal'], False)
        self.assertIs(last['has_refusal'], True)
        with self.reports.db() as db:
            private = list_attempts(db, self.reports.actor(self.cid))
            for row in private:
                self.assertFalse({'phone_e164', 'enterprise', 'has_refusal'}.intersection(row))
        with self.assertRaises(PermissionError):
            self.reports.history(self.other, first['contact_id'])
        with self.assertRaises((KeyError, PermissionError)):
            Reports(self.path, owner_id='other').history(self.cid)

    def test_draft_empty_campaign_and_other_owner(self):
        manager = self.reports.create_manager('Инструменты', 'rental')['id']
        cid = self.reports.create_campaign(manager, 'Аренда', 'rental')['id']
        draft = self.reports.statistics(cid, [])
        self.assertEqual(draft['state'], 'unpublished')
        self.assertFalse(draft['review']['rows'])
        self.assertEqual(self.reports.campaign(cid)['published_version'], 0)
        view = self.reports.statistics(self.other, [('goal_stage', 'Новая заявка')], instant=self.instant)
        self.assertEqual(view['days'], 30)
        self.assertEqual(view['review']['total'], 0)
        totals = view['current']['totals']
        self.assertEqual((totals['calls'], totals['goal_hits']), (0, 0))
        for key in ('avg_talk_sec', 'answer_rate_pct', 'conversion_pct'):
            self.assertIsNone(totals[key])
            self.assertEqual(view['current']['series'][key], [None] * 30)
        with self.assertRaises((KeyError, PermissionError)):
            Reports(self.path, owner_id='other').statistics(self.cid, [])

    def test_read_only_and_no_interference_with_frozen_results(self):
        prior = self.reports.results(self.cid, [('snapshot', 'true')])
        params = [('snapshot_version', prior['snapshot_version'])]
        text, mime, filename = self.reports.export(self.cid, params)
        with self.reports.db() as db:
            before = list(db.iterdump())
        self.reports.statistics(self.cid, [], instant=self.instant)
        with self.reports.db() as db:
            self.assertEqual(list(db.iterdump()), before)
        self.assertEqual(self.reports.export(self.cid, params), (text, mime, filename))
        self.assertEqual(self.reports.results(self.cid, [])['rows'], prior['rows'])

    def test_defaults_use_campaign_clock_and_reject_today(self):
        midnight = datetime(2026, 11, 30, 21, tzinfo=timezone.utc)
        now = self.reports.statistics(self.other, [], instant=midnight)
        self.assertEqual((now['current']['start'], now['current']['end']), ('2026-11-01', '2026-11-30'))
        self.assertEqual((now['previous']['start'], now['previous']['end']), ('2026-10-02', '2026-10-31'))
        with self.assertRaisesRegex(ValueError, '^end:'):
            self.reports.statistics(self.other, [('end', '2026-12-01')], instant=midnight)
