from datetime import timedelta
from unittest.mock import Mock, patch

import requests
from django.db import transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from website.models.processing_costs import ProcessingAttempt, ProcessingRun
from website.processing_costs.dispatch import create_intent, dispatch_intent, recover_pending, _claim
from website.external_media.render_workflow import enqueue_video_work


@override_settings(RENDER_WORKFLOW_ENABLED=True, USE_S3=True, RENDER_API_KEY='test',
                   RENDER_WORKFLOW_TASK='app/task', RENDER_DISPATCH_ENCRYPTION_KEY='test-secret')
class OutboxTests(TransactionTestCase):
    def intent(self):
        return create_intent('project-preview', 12345, None, 'app/task', ['project-preview', 12345, None])

    def response(self, id='remote-1'):
        return Mock(status_code=202, json=Mock(return_value={'id': id}))

    def test_intent_committed_before_network_and_payload_encrypted(self):
        def post(*args, **kw):
            self.assertFalse(transaction.get_connection().in_atomic_block)
            run = ProcessingRun.objects.get(idempotency_key=kw['json']['idempotencyKey'])
            self.assertEqual(run.dispatch_status, 'uncertain')
            return self.response()
        with patch('website.processing_costs.dispatch.requests.post', side_effect=post):
            self.assertEqual(enqueue_video_work('project-preview', 12345), 'remote-1')
        run = ProcessingRun.objects.get(external_id='remote-1')
        self.assertEqual(run.dispatch_status, 'confirmed')
        self.assertNotIn('project-preview', run.dispatch_payload)
        self.assertEqual(run.dispatch_attempts, 1)

    def test_outer_transaction_defers_dispatch_and_rollback(self):
        with patch('website.processing_costs.dispatch.requests.post', return_value=self.response()) as post:
            with transaction.atomic():
                self.assertIsNone(enqueue_video_work('project-preview', 12345))
                post.assert_not_called()
            self.assertEqual(post.call_count, 1)
            with self.assertRaises(ValueError):
                with transaction.atomic():
                    enqueue_video_work('project-preview', 12345)
                    raise ValueError()
            self.assertEqual(post.call_count, 1)
            self.assertEqual(ProcessingRun.objects.count(), 1)

    def test_timeout_recovery_reuses_key_after_restart(self):
        run = self.intent()
        session = Mock()
        session.post.side_effect = [requests.Timeout(), self.response()]
        self.assertIsNone(dispatch_intent(run.pk, session=session))
        run.refresh_from_db()
        self.assertEqual(run.dispatch_status, 'uncertain')
        ProcessingRun.objects.filter(pk=run.pk).update(dispatch_lease_until=timezone.now()-timedelta(seconds=1))
        self.assertEqual(dispatch_intent(run.pk, session=session), 'remote-1')
        keys = [call.kwargs['json']['idempotencyKey'] for call in session.post.call_args_list]
        self.assertEqual(keys, [str(run.idempotency_key)] * 2)
        run.refresh_from_db()
        self.assertEqual(run.dispatch_attempts, 2)
        self.assertEqual(run.attempts.count(), 0)

    def test_response_then_db_failure_recovers_with_same_key(self):
        run = self.intent()
        session = Mock(post=Mock(return_value=self.response()))
        with patch('website.processing_costs.dispatch._confirm', side_effect=RuntimeError('db down')):
            self.assertIsNone(dispatch_intent(run.pk, session=session))
        ProcessingRun.objects.filter(pk=run.pk).update(dispatch_lease_until=timezone.now()-timedelta(seconds=1))
        self.assertEqual(dispatch_intent(run.pk, session=session), 'remote-1')
        self.assertEqual(session.post.call_args_list[0].kwargs['json'], session.post.call_args_list[1].kwargs['json'])

    def test_abandoned_lease_is_recovered_and_live_claim_is_exclusive(self):
        run = self.intent()
        first = _claim(run.pk)
        self.assertIsNotNone(first)
        self.assertIsNone(_claim(run.pk))
        ProcessingRun.objects.filter(pk=run.pk).update(dispatch_lease_until=timezone.now()-timedelta(seconds=1))
        with patch('website.processing_costs.dispatch.requests.post', return_value=self.response()):
            self.assertEqual(recover_pending(), 1)
        run.refresh_from_db()
        self.assertEqual(run.dispatch_status, 'confirmed')
        from website.processing_costs.dispatch import _confirm
        self.assertIsNone(_confirm(run.pk, first[0], 'old-result'))

    def test_rate_limit_respects_retry_after_without_new_key(self):
        run = self.intent()
        session = Mock(post=Mock(return_value=Mock(status_code=429, headers={'Retry-After': '600'})))
        started = timezone.now()
        self.assertIsNone(dispatch_intent(run.pk, session=session))
        run.refresh_from_db()
        self.assertEqual(run.dispatch_status, 'uncertain')
        self.assertGreaterEqual(run.dispatch_lease_until, started + timedelta(seconds=599))
        self.assertEqual(session.post.call_args.kwargs['json']['idempotencyKey'], str(run.idempotency_key))

    def test_expired_uncertain_not_retried(self):
        run = self.intent()
        ProcessingRun.objects.filter(pk=run.pk).update(dispatch_status='uncertain', dispatch_first_sent_at=timezone.now()-timedelta(hours=24))
        session = Mock()
        self.assertIsNone(dispatch_intent(run.pk, session=session))
        session.post.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.dispatch_status, 'expired')

    def test_withdrawn_unsent_intent_does_not_block_a_new_request(self):
        withdrawn = self.intent()
        ProcessingRun.objects.filter(pk=withdrawn.pk).update(dispatch_status='expired')
        with patch('website.processing_costs.dispatch.requests.post', return_value=self.response()) as post:
            self.assertEqual(enqueue_video_work('project-preview', 12345), 'remote-1')
        self.assertNotEqual(post.call_args.kwargs['json']['idempotencyKey'], str(withdrawn.idempotency_key))

    def test_expired_intent_with_an_attempt_still_blocks_a_new_request(self):
        uncertain = self.intent()
        ProcessingRun.objects.filter(pk=uncertain.pk).update(
            dispatch_status='expired', dispatch_attempts=1, dispatch_first_sent_at=timezone.now(),
        )
        with patch('website.processing_costs.dispatch.requests.post') as post:
            self.assertIsNone(enqueue_video_work('project-preview', 12345))
        post.assert_not_called()
        self.assertEqual(ProcessingRun.objects.count(), 1)

    def test_imported_history_merges_attempts_once(self):
        run = self.intent()
        imported = ProcessingRun.objects.create(provider='render', external_id='remote-1', operation='unidentified', stage='unidentified')
        ProcessingAttempt.objects.create(run=imported, number=0, estimated_usd='1.5')
        self.assertEqual(dispatch_intent(run.pk, session=Mock(post=Mock(return_value=self.response()))), 'remote-1')
        self.assertFalse(ProcessingRun.objects.filter(pk=imported.pk).exists())
        run.refresh_from_db()
        self.assertEqual(run.attempts.count(), 1)
        self.assertEqual(str(run.attempts.get().estimated_usd), '1.5000000000')

    def test_lease_tokens_never_stored_in_plaintext(self):
        run = create_intent('timeline-thumbnail', 777, 'sensitive-lease', 'app/task', ['timeline-thumbnail', 777, 'sensitive-lease'])
        self.assertNotIn('sensitive-lease', run.dispatch_payload)
        self.assertEqual(run.secondary_id, '')

    def test_two_workers_claim_one_outbox_entry(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connection, close_old_connections
        if connection.vendor != 'postgresql':
            self.skipTest('Row locking requires PostgreSQL')
        run = self.intent()
        barrier = Barrier(2)
        def compete():
            close_old_connections()
            barrier.wait(timeout=5)
            result = _claim(run.pk)
            close_old_connections()
            return result
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: compete(), range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)
        run.refresh_from_db()
        self.assertEqual(run.dispatch_attempts, 1)

    def test_historical_import_then_response_reconciles_without_double_cost(self):
        from website.processing_costs.history import import_history
        run = self.intent()
        session = Mock()
        list_response = Mock(status_code=200, json=Mock(return_value=[{'taskRun': {'id': 'remote-1'}, 'cursor': 'c1'}]))
        detail_response = Mock(status_code=200, json=Mock(return_value={
            'id': 'remote-1', 'status': 'completed', 'attempts': [{'attempt': 0, 'status': 'completed'}]}))
        session.get.side_effect = [list_response, detail_response]
        import_history(checkpoint_name='test-history', workflow_id='wf', session=session)
        imported = ProcessingRun.objects.get(external_id='remote-1')
        self.assertEqual(imported.attempts.count(), 1)
        self.assertEqual(dispatch_intent(run.pk, session=Mock(post=Mock(return_value=self.response()))), 'remote-1')
        self.assertEqual(ProcessingRun.objects.filter(external_id='remote-1').count(), 1)
        self.assertEqual(ProcessingAttempt.objects.filter(run_id=run.pk).count(), 1)

    def test_database_failure_before_claim_does_not_send(self):
        run = self.intent()
        session = Mock()
        with patch('website.processing_costs.dispatch._claim', side_effect=RuntimeError('database unavailable')):
            with self.assertRaises(RuntimeError):
                dispatch_intent(run.pk, session=session)
        session.post.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.dispatch_status, 'pending')

    def test_repeated_action_keeps_uncertain_intent_and_key(self):
        with patch('website.processing_costs.dispatch.requests.post', side_effect=requests.Timeout()) as post:
            self.assertIsNone(enqueue_video_work('project-preview', 12345))
            self.assertIsNone(enqueue_video_work('project-preview', 12345))
        self.assertEqual(post.call_count, 1)
        self.assertEqual(ProcessingRun.objects.filter(operation='project-preview', primary_id='12345').count(), 1)

    def test_expired_uncertain_action_cannot_create_replacement(self):
        run = self.intent()
        self.assertIsNotNone(_claim(run.pk))
        ProcessingRun.objects.filter(pk=run.pk).update(
            dispatch_first_sent_at=timezone.now() - timedelta(hours=24), dispatch_lease_until=None,
        )
        self.assertIsNone(_claim(run.pk))
        run.refresh_from_db()
        self.assertEqual(run.dispatch_status, 'expired')
        with patch('website.processing_costs.dispatch.requests.post') as post:
            self.assertIsNone(enqueue_video_work('project-preview', 12345))
        post.assert_not_called()
        self.assertEqual(ProcessingRun.objects.count(), 1)

    def test_parallel_new_requests_share_intent(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connection, close_old_connections
        if connection.vendor != 'postgresql':
            self.skipTest('PostgreSQL advisory locks required')
        barrier = Barrier(2)
        def worker(_):
            close_old_connections()
            barrier.wait(timeout=10)
            result = enqueue_video_work('project-preview', 12345)
            close_old_connections()
            return result
        with patch('website.processing_costs.dispatch.requests.post', side_effect=requests.Timeout()) as post:
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(worker, range(2)))
        self.assertEqual(ProcessingRun.objects.count(), 1)
        self.assertEqual(post.call_count, 1)

    def test_confirmed_failure_can_be_retried_manually(self):
        run = self.intent()
        ProcessingRun.objects.filter(pk=run.pk).update(dispatch_status='confirmed', external_id='failed-run', status='failed')
        with patch('website.processing_costs.dispatch.requests.post', return_value=self.response('retry-run')) as post:
            self.assertEqual(enqueue_video_work('project-preview', 12345), 'retry-run')
        self.assertEqual(ProcessingRun.objects.count(), 2)
        self.assertNotEqual(post.call_args.kwargs['json']['idempotencyKey'], str(run.idempotency_key))

    def test_review_render_identity_includes_review_id(self):
        with patch('website.processing_costs.dispatch.requests.post', side_effect=[self.response('first'), self.response('second')]) as post:
            self.assertEqual(enqueue_video_work('review-render', 54321, 111), 'first')
            self.assertEqual(enqueue_video_work('review-render', 54321, 111), 'first')
            self.assertEqual(enqueue_video_work('review-render', 54321, 222), 'second')
        self.assertEqual(post.call_count, 2)
        self.assertEqual(list(ProcessingRun.objects.order_by('pk').values_list('secondary_id', flat=True)), ['111', '222'])
