from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as utc
from decimal import Decimal
from threading import Event
from unittest.mock import Mock, patch

import requests
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from website.models.processing_costs import ProcessingRate, ProcessingRun, ProcessingSyncState
from website.processing_costs.sync import request_missing_recheck, reprice_runs, sync_pending


def make_run(remote_id, **fields):
    return ProcessingRun.objects.create(
        provider='render', external_id=remote_id, operation='project-preview', stage='source_media',
        **({'requested_at': timezone.now() - timedelta(days=2)} | fields),
    )


def detail(run, status='succeeded', attempts=(), **fields):
    payload = {'id': run.external_id, 'taskId': 'task-version-a', 'status': status,
               'attempts': list(attempts), **fields}
    return Mock(status_code=200, headers={}, **{'json.return_value': payload})


@override_settings(RENDER_WORKFLOW_READ_API_KEY='read-key-test', RENDER_API_KEY='dispatch-key-test')
class RenderCostSyncTests(TestCase):
    def due(self, run):
        ProcessingRun.objects.filter(pk=run.pk).update(next_sync_at=timezone.now() - timedelta(seconds=1))

    def test_pending_running_and_final_partial_snapshots(self):
        run = make_run('trn-lifecycle', compute_plan='4c-8g', dispatch_status='confirmed', dispatch_attempts=1)
        started = '2026-10-01T12:00:00Z'
        session = Mock()
        session.get.side_effect = [
            detail(run, 'pending'),
            detail(run, 'running', [{'attempt': 0, 'status': 'running', 'startedAt': started}]),
            detail(run, 'succeeded', [{'attempt': 0, 'status': 'succeeded', 'completedAt': '2026-10-01T12:00:01Z'}],
                   startedAt=started, completedAt='2026-10-01T12:00:01Z'),
        ]
        self.assertEqual(sync_pending(session=session)['ok'], 1)
        run.refresh_from_db()
        self.assertEqual(run.status, 'pending')
        self.assertFalse(run.attempts.exists())
        self.due(run)
        self.assertEqual(sync_pending(session=session)['ok'], 1)
        run.refresh_from_db()
        self.assertEqual(run.status, 'running')
        self.assertIsNone(run.attempts.get().estimated_usd)
        self.due(run)
        self.assertEqual(sync_pending(session=session)['ok'], 1)
        run.refresh_from_db()
        attempt = run.attempts.get()
        self.assertEqual(run.status, 'succeeded')
        self.assertEqual(run.provider_task_id, 'task-version-a')
        self.assertIsNotNone(run.last_synced_at)
        self.assertEqual(attempt.started_at, datetime(2026, 10, 1, 12, tzinfo=utc.utc))
        self.assertEqual(attempt.estimated_usd, Decimal('0.0002777778'))
        self.assertIsNone(attempt.confirmed_usd)
        self.assertIsNone(run.next_sync_at)
        self.assertEqual(sync_pending(session=session)['ok'], 0)
        self.assertEqual(session.get.call_count, 3)
        self.assertEqual(session.get.call_args.kwargs['headers']['Authorization'], 'Bearer read-key-test')
        self.assertFalse(session.get.call_args.kwargs['allow_redirects'])

    def test_historical_missing_and_timeout_do_not_block_other_runs(self):
        gone = make_run('trn-gone', requested_at=timezone.now() - timedelta(days=90))
        slow = make_run('trn-slow', requested_at=timezone.now() - timedelta(days=60))
        live = make_run('trn-live')
        session = Mock()
        session.get.side_effect = [
            Mock(status_code=404, headers={}), requests.Timeout('private input'), detail(live, 'failed'),
        ]
        result = sync_pending(session=session)
        self.assertEqual((result['ok'], result['error'], result['remote_missing']), (1, 1, 1))
        gone.refresh_from_db()
        slow.refresh_from_db()
        live.refresh_from_db()
        self.assertEqual(gone.sync_error, 'Render HTTP 404')
        self.assertIsNone(gone.next_sync_at)
        self.assertEqual(gone.status, 'pending')
        self.assertGreater(slow.next_sync_at, timezone.now())
        self.assertNotIn('private input', slow.sync_error)
        self.assertEqual(live.status, 'failed')
        self.assertEqual(request_missing_recheck(), 1)
        self.assertIsNone(request_missing_recheck())
        gone.refresh_from_db()
        self.assertIsNotNone(gone.next_sync_at)

    def test_unauthorized_forbidden_and_rate_limiting_stop_the_shared_runner(self):
        first = make_run('trn-first')
        make_run('trn-second')
        for code, headers in ((401, {}), (403, {}), (429, {'Retry-After': '190'})):
            with self.subTest(code=code):
                ProcessingSyncState.objects.all().update(next_allowed_at=None)
                self.due(first)
                ProcessingRun.objects.exclude(pk=first.pk).update(next_sync_at=timezone.now() + timedelta(minutes=1))
                session = Mock()
                session.get.return_value = Mock(status_code=code, headers=headers)
                self.assertEqual(sync_pending(session=session)['error'], 1)
                self.assertEqual(sync_pending(session=session)['deferred'], 1)
                session.get.assert_called_once()
                state = ProcessingSyncState.objects.get()
                self.assertEqual(state.last_error, f'Render HTTP {code}')
                self.assertGreater(state.next_allowed_at, timezone.now() + timedelta(seconds=180))

    def test_retry_after_as_http_date_and_quota_exhausted_on_success(self):
        from email.utils import format_datetime

        first = make_run('trn-first')
        make_run('trn-second')
        response = detail(first, 'running')
        until = timezone.now() + timedelta(minutes=8)
        response.headers = {'RateLimit-Remaining': '0', 'Retry-After': format_datetime(until, usegmt=True)}
        session = Mock()
        session.get.return_value = response
        self.assertEqual(sync_pending(session=session)['ok'], 1)
        self.assertEqual(sync_pending(session=session)['deferred'], 1)
        session.get.assert_called_once()
        self.assertEqual(ProcessingSyncState.objects.get().next_allowed_at, until.replace(microsecond=0))

    def test_interrupted_batch_and_atomic_retry_without_duplicate_attempts(self):
        first = make_run('trn-first')
        second = make_run('trn-second')
        attempt = {'attempt': 0, 'status': 'succeeded', 'startedAt': '2026-10-01T12:00:00Z',
                   'completedAt': '2026-10-01T12:00:02Z'}
        session = Mock()
        session.get.side_effect = [detail(first, attempts=[attempt]), KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            sync_pending(session=session)
        self.assertEqual(first.attempts.count(), 1)
        session.get.side_effect = None
        session.get.return_value = detail(second, attempts=[attempt])
        with patch('website.processing_costs.sync.price_attempts', side_effect=RuntimeError('interrupted')):
            with self.assertRaises(RuntimeError):
                sync_pending(session=session)
        second.refresh_from_db()
        self.assertIsNone(second.last_synced_at)
        self.assertFalse(second.attempts.exists())
        self.assertEqual(sync_pending(session=session)['ok'], 1)
        self.assertEqual(first.attempts.count(), 1)
        self.assertEqual(second.attempts.count(), 1)

    def test_recovers_196_existing_ids_in_bounded_batches(self):
        older = timezone.now() - timedelta(days=10)
        runs = ProcessingRun.objects.bulk_create([
            ProcessingRun(provider='render', external_id=f'trn-history-{i}', operation='project-preview',
                          stage='source_media', requested_at=older, dispatch_status='confirmed')
            for i in range(196)
        ])
        by_id = {run.external_id: run for run in runs}
        session = Mock()
        session.get.side_effect = lambda url, **kwargs: detail(by_id[url.rsplit('/', 1)[-1]])

        self.assertEqual([sync_pending(session=session)['ok'] for _ in range(5)], [50, 50, 50, 46, 0])
        self.assertEqual(session.get.call_count, 196)
        self.assertEqual(ProcessingRun.objects.filter(status='succeeded', last_synced_at__isnull=False).count(), 196)

    def test_verified_plan_reprices_historical_attempts_without_changing_confirmation(self):
        run = make_run('trn-historical')
        old_end = datetime(2026, 9, 1, tzinfo=utc.utc)
        old = ProcessingRate.objects.create(provider='render', plan='test-history', effective_from=old_end - timedelta(days=30),
                                            effective_until=old_end, fixed_hour_usd=Decimal('0.36'))
        current = ProcessingRate.objects.create(provider='render', plan='test-history', effective_from=old_end,
                                                fixed_hour_usd=Decimal('0.72'))
        session = Mock()
        session.get.return_value = detail(run, 'failed', [
            {'attempt': 0, 'status': 'failed', 'startedAt': '2026-08-31T23:59:58Z',
             'completedAt': '2026-08-31T23:59:59Z', 'error': 'GET https://private.test/video?token=abcd'},
            {'attempt': 1, 'status': 'failed', 'startedAt': '2026-09-01T00:00:01Z',
             'completedAt': '2026-09-01T00:00:02Z'},
        ])
        sync_pending(session=session)
        run.attempts.filter(number=0).update(confirmed_usd=Decimal('0'))
        self.assertEqual(reprice_runs(task_id='task-version-a', verified_plan='test-history'), (1, 0))
        self.assertEqual(reprice_runs(task_id='task-version-a', verified_plan='test-history'), (1, 0))
        self.assertEqual(reprice_runs(task_id='task-version-a', verified_plan='flex'), (0, 1))
        a, b = list(run.attempts.order_by('number'))
        self.assertEqual((a.rate_id, a.estimated_usd, a.confirmed_usd), (old.pk, Decimal('0.0001'), Decimal('0')))
        self.assertEqual((b.rate_id, b.estimated_usd, b.confirmed_usd), (current.pk, Decimal('0.0002'), None))
        self.assertNotIn('abcd', a.error_message)

    def test_flex_missing_metrics_and_stale_terminal_snapshot(self):
        from website.processing_costs.sync import sync_one

        run = make_run('trn-flex', compute_plan='flex-test')
        ProcessingRate.objects.create(provider='render', plan='flex-test',
                                      effective_from=datetime(2026, 9, 1, tzinfo=utc.utc),
                                      cpu_hour_usd=Decimal('0.20'), memory_gb_hour_usd=Decimal('0.05'))
        session = Mock()
        session.get.return_value = detail(run, 'failed', [
            {'attempt': 0, 'status': 'failed', 'startedAt': '2026-10-01T12:00:00Z',
             'completedAt': '2026-10-01T12:00:20Z', 'cpuSeconds': 2, 'cost': 1},
        ])
        sync_pending(session=session)
        session.get.return_value = detail(run, 'running', [])
        sync_one(run, session=session, force=True)
        run.refresh_from_db()
        attempt = run.attempts.get()
        self.assertEqual(run.status, 'failed')
        self.assertEqual(attempt.status, 'failed')
        self.assertIsNone(attempt.cpu_seconds)
        self.assertIsNone(attempt.estimated_usd)
        self.assertIsNone(attempt.confirmed_usd)


@override_settings(RENDER_WORKFLOW_READ_API_KEY='read-key-test')
class RenderSyncConcurrencyTests(TransactionTestCase):
    def test_second_postgres_connection_defers_while_request_is_in_flight(self):
        if connection.vendor != 'postgresql':
            self.skipTest('Requires PostgreSQL session locks')
        run = make_run('trn-concurrent')
        started, finish = Event(), Event()
        first, second = Mock(), Mock()

        def get(*args, **kwargs):
            started.set()
            if not finish.wait(10):
                raise RuntimeError('Test could not release the first runner')
            return detail(run, attempts=[{'attempt': 0, 'status': 'succeeded'}])

        def sync_from_another_connection():
            try:
                return sync_pending(session=first)
            finally:
                connections.close_all()

        first.get.side_effect = get
        with ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(sync_from_another_connection)
            try:
                self.assertTrue(started.wait(10))
                self.assertEqual(sync_pending(session=second)['deferred'], 1)
                second.get.assert_not_called()
            finally:
                finish.set()
            self.assertEqual(result.result(timeout=10)['ok'], 1)
        self.assertEqual(run.attempts.count(), 1)
