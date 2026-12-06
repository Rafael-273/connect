from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
import json
import shutil
import subprocess
import uuid

from django.conf import settings
from django.db import close_old_connections, connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from website.external_media import segmentation
from website.external_media.ffmpeg_runner import FFmpegRunner
from website.external_media.person_composition import placements, ready_masks, restore_foreground
from website.external_media.preview import TimelineRevisionService
from website.models.media_segmentation import MediaSegmentationReservation
from website.models.processing_costs import ProcessingRate, ProcessingRun
from website.test_editor_persistence import EditorFixture


@override_settings(PERSON_SEGMENTATION_ENABLED=True, RENDER_WORKFLOW_ENABLED=True, USE_S3=True,
                   RENDER_API_KEY='mock-render', RENDER_WORKFLOW_TASK='tests/process_video_work',
                   RENDER_DISPATCH_ENCRYPTION_KEY='mock-dispatch-encryption', PERSON_SEGMENTATION_MONTHLY_USD='10')
class SegmentationAdmissionTests(EditorFixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        if connection.vendor != 'postgresql':
            self.skipTest('Admission requires PostgreSQL')
        identity = patch('website.external_media.source_proxies.SharedSourceProxyService.identity',
                         return_value={'bucket':'test', 'key':'versioned', 'etag':'test', 'version':'fixed'})
        wake = patch('website.external_media.tasks.recover_render_dispatches.apply_async')
        self.identity = identity.start()
        self.wake = wake.start()
        self.addCleanup(identity.stop)
        self.addCleanup(wake.stop)
        self.revision = self.project.current_timeline_revision
        self.clip = self.revision.timeline['clips'][0]
        self.url = reverse('external_media_segmentation_request', args=[self.project.public_id])
        self.edit_url = reverse('external_media_segmentation_edit', args=[self.project.public_id])

    def request_masks(self, start, end):
        return segmentation.request_masks(self.project, self.member, self.revision, self.clip['id'], start, end)

    def payload(self, **values):
        return dict(clip_id=self.clip['id'], start_ms=0, end_ms=5000,
                    revision=self.revision.revision, **values)

    def post_json(self, url, payload, **headers):
        return self.client.post(url, json.dumps(payload), content_type='application/json', **headers)

    def mark_ready(self, request):
        request.masks.update(file='external_media/person-masks/sample.mp4', status='ready',
                             bytes=200, metadata={'frames':150})
        MediaSegmentationReservation.objects.filter(masks__in=request.masks.all()).update(status='ready')

    @override_settings(STORAGES={**settings.STORAGES, 'staticfiles': {
        'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
    }})
    def test_read_only_paths_and_edits_do_not_dispatch(self):
        response = self.client.get(self.url, self.payload())
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['missing_ms'], 5000)
        page = self.client.get(reverse('external_media_project_preview', args=[self.project.public_id]))
        self.assertContains(page, 'external_media_person_cutout.js')
        response = self.post_json(self.url, self.payload(confirmed=False))
        self.assertEqual(response.status_code, 400)
        for index in range(1, 101):
            TimelineRevisionService.create_video_split(self.project, self.member, index*80)
        self.assertFalse(ProcessingRun.objects.filter(operation=segmentation.OPERATION).exists())
        self.wake.assert_not_called()

    @override_settings(USE_S3=False, RENDER_WORKFLOW_ENABLED=False, PERSON_SEGMENTATION_LOCAL_ENABLED=True)
    def test_local_worker_generates_and_reuses_mask(self):
        from django.core.files import File
        from website.external_media.tasks import process_local_segmentation

        self.identity.stop()
        media = self.project.block_media.get()
        with TemporaryDirectory() as temp:
            source = Path(temp) / 'source.mp4'
            subprocess.run([settings.FFMPEG_BINARY, '-v', 'error', '-f', 'lavfi', '-i',
                            'testsrc2=size=320x180:rate=30', '-t', '6', '-c:v', 'libx264',
                            '-pix_fmt', 'yuv420p', str(source)], check=True)
            with source.open('rb') as file:
                media.file.save('local-test.mp4', File(file), save=True)
        revision = self.revision
        revision.source_manifest['sources'][0]['storage_name'] = media.file.name
        revision.save(update_fields=['source_manifest'])
        with patch.object(process_local_segmentation, 'apply_async') as enqueue:
            request = self.request_masks(0, 3000)
            repeated = self.request_masks(0, 3000)
        self.assertEqual(request.pk, repeated.pk)
        enqueue.assert_called_once()
        reservation = request.masks.get().reservation
        self.assertEqual(reservation.run.provider, 'local')
        result = process_local_segmentation.run(reservation.pk, str(reservation.run.intent_id))
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(segmentation.request_state(request)['status'], 'ready')
        mask = request.masks.get()
        self.assertTrue(mask.file.storage.exists(mask.file.name))
        self.assertEqual(mask.metadata['frames'], 90)
        self.assertEqual(process_local_segmentation.run(reservation.pk, str(reservation.run.intent_id)), {'skipped': True})
        mask.file.delete(save=False)
        media.file.delete(save=False)

    def test_twenty_confirmations_share_one_reservation_without_celery(self):
        responses = [self.post_json(self.url, self.payload(confirmed=True)) for _ in range(20)]
        self.assertTrue(all(response.status_code == 202 for response in responses), responses[0].content)
        self.assertEqual(len({response.json()['id'] for response in responses}), 1)
        run = ProcessingRun.objects.get(operation=segmentation.OPERATION)
        self.assertEqual(run.dispatch_task, 'tests/process_person_segmentation')
        self.assertEqual(run.project_id, self.project.pk)
        self.assertEqual(run.media_id, self.project.block_media.get().pk)
        self.assertEqual(run.comparison_context['processed_ms_reserved'], 5000)
        self.wake.assert_not_called()

    def test_cached_reduction_and_extension_charge_only_the_gap(self):
        initial = self.request_masks(1000, 5000)
        self.mark_ready(initial)
        narrow = self.request_masks(1500, 3000)
        self.assertEqual(narrow.processed_ms, 0)
        extend = self.request_masks(1000, 7000)
        self.assertEqual(extend.reused_ms, 4000)
        self.assertEqual(extend.processed_ms, 2000)
        self.assertEqual(set(extend.masks.values_list('start_ms','end_ms')), {(1000,5000),(5000,7000)})
        self.assertEqual(ProcessingRun.objects.filter(operation=segmentation.OPERATION).count(), 2)

    def test_concurrent_overlapping_requests_do_not_duplicate_coverage(self):
        barrier = Barrier(2)
        def submit(interval):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return self.request_masks(*interval)
            except segmentation.SegmentationLimit:
                return None
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(submit, [(0,6000),(2000,6000)])
        self.assertTrue(first or second)
        self.assertEqual(MediaSegmentationReservation.objects.count(), 1)
        if first is None:
            self.mark_ready(second)
            first = self.request_masks(0, 6000)
        ranges = list(first.masks.order_by('start_ms').values_list('start_ms','end_ms'))
        self.assertEqual(sum(end-start for start,end in ranges), 6000)
        self.assertEqual(ranges[0][0], 0)

    def test_concurrent_equal_requests_publish_one_intent(self):
        barrier = Barrier(2)
        def submit():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return self.request_masks(0,5000).pk
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = [pool.submit(submit) for _ in range(2)]
            self.assertEqual(ids[0].result(timeout=10), ids[1].result(timeout=10))
        self.assertEqual(ProcessingRun.objects.filter(operation=segmentation.OPERATION).count(), 1)

    def test_caps_reject_new_work_and_cancellation_keeps_shared_asset(self):
        first = self.request_masks(0,3000)
        status = reverse('external_media_segmentation_status', args=[self.project.public_id, first.pk])
        self.assertEqual(self.post_json(status, {}).json()['status'], 'cancelled')
        duplicate = self.request_masks(0,3000)
        self.assertNotEqual(first.pk, duplicate.pk)
        self.assertEqual(duplicate.processed_ms, 0)
        self.assertEqual(duplicate.masks.get().pk, first.masks.get().pk)
        with self.assertRaisesMessage(segmentation.SegmentationLimit, 'simultâneos'):
            self.request_masks(3000,4500)
        self.mark_ready(duplicate)
        with override_settings(PERSON_SEGMENTATION_USER_DAILY_MS=4000):
            with self.assertRaisesMessage(segmentation.SegmentationLimit, 'acumulado'):
                self.request_masks(3000,4500)

    def test_estimated_budget_includes_the_whole_reservation(self):
        ProcessingRate.objects.create(provider='render', plan=segmentation.PLAN,
            effective_from=timezone.now()-timedelta(days=1), fixed_hour_usd=Decimal('1'), source='https://example.test/tariff')
        with override_settings(PERSON_SEGMENTATION_MONTHLY_USD='0.1'):
            item = self.request_masks(0,1000)
            self.mark_ready(item)
            with self.assertRaisesMessage(segmentation.SegmentationLimit, 'orçamento mensal'):
                self.request_masks(1000,2000)
        self.assertEqual(MediaSegmentationReservation.objects.count(), 1)

    def test_expired_uncertain_dispatch_blocks_replacement(self):
        item = self.request_masks(0,1000)
        ProcessingRun.objects.filter(operation=segmentation.OPERATION).update(dispatch_status='expired')
        with self.assertRaisesMessage(segmentation.SegmentationLimit, 'resultado incerto'):
            self.request_masks(0,1000)
        item.refresh_from_db()
        self.assertEqual(item.masks.get().status, 'uncertain')

    def test_late_worker_never_changes_revision_undo_and_no_implicit_dispatch(self):
        requested = self.request_masks(0,5000)
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_timeline_revision_id, self.revision.pk)
        self.mark_ready(requested)
        self.project.refresh_from_db()
        change = self.payload(action='apply', request_id=requested.pk)
        response = self.post_json(self.edit_url, change, HTTP_X_EDITOR_VERSION=str(self.base),
                                  HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(len(response.json()['timeline']['person_masks']), 1)
        saved = TimelineRevisionService.create_video_split(self.project, self.member, 2500)
        self.assertIn('person_cutouts', saved.timeline)
        self.assertTrue(ready_masks(self.project, saved))
        TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
        previous = TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
        self.assertFalse(previous.timeline.get('person_cutouts'))
        self.assertEqual(ProcessingRun.objects.filter(operation=segmentation.OPERATION).count(), 1)

    def test_removing_mask_preserves_broll_and_undo_restores_mask(self):
        from website.models.external_media import ProjectBrollAsset

        requested = self.request_masks(0, 5000)
        self.mark_ready(requested)
        self.assertEqual(self.post_json(self.edit_url, self.payload(action='apply', request_id=requested.pk)).status_code, 200)
        asset = ProjectBrollAsset.objects.create(
            project=self.project, file='fixture-broll.png', media_type=ProjectBrollAsset.MediaType.IMAGE,
            original_filename='fixture-broll.png',
        )
        revision = TimelineRevisionService.add_broll(self.project, self.member, asset, 1000)
        broll_before = revision.timeline['brolls']
        clip = revision.timeline['clips'][0]
        response = self.post_json(self.edit_url, {
            'action': 'remove', 'clip_id': clip['id'], 'start_ms': 0, 'end_ms': 5000,
            'request_id': requested.pk,
        })
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['timeline']['brolls'], broll_before)
        self.assertEqual(response.json()['timeline']['person_cutouts'], [])
        self.project.refresh_from_db()
        restored = TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
        self.assertEqual(restored.timeline['brolls'], broll_before)
        self.assertEqual(len(restored.timeline['person_cutouts']), 1)
        self.assertEqual(requested.masks.count(), 1)

    def test_removing_part_of_mask_keeps_coverage_on_both_sides(self):
        requested = self.request_masks(0, 5000)
        self.mark_ready(requested)
        self.assertEqual(self.post_json(self.edit_url, self.payload(action='apply', request_id=requested.pk)).status_code, 200)
        response = self.post_json(self.edit_url, {
            'action': 'remove', 'clip_id': self.clip['id'], 'start_ms': 1000, 'end_ms': 3000,
            'request_id': requested.pk,
        })
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([(part['start_ms'], part['end_ms']) for part in response.json()['timeline']['person_cutouts']],
                         [(0, 1000), (3000, 5000)])

    def test_dry_run_excludes_assets_referenced_by_saved_revisions(self):
        from io import StringIO
        from django.core.management import call_command

        item = self.request_masks(0,5000)
        self.mark_ready(item)
        item.masks.update(updated_at=timezone.now()-timedelta(days=45))
        item.__class__.objects.filter(pk=item.pk).update(created_at=timezone.now()-timedelta(days=45))
        before = StringIO()
        call_command('audit_person_masks', stdout=before)
        self.assertEqual(json.loads(before.getvalue())['old_unreferenced'],1)
        response = self.post_json(self.edit_url,self.payload(action='apply',request_id=item.pk))
        self.assertEqual(response.status_code,200,response.content)
        after = StringIO()
        call_command('audit_person_masks', stdout=after)
        self.assertEqual(json.loads(after.getvalue())['old_unreferenced'],0)
        self.assertEqual(item.masks.count(),1)

    def test_text_depth_stays_with_its_split_items(self):
        cut = TimelineRevisionService.mutate_overlay(self.project,self.member,'text-layer',{
            'type':'TEXT','start_ms':1000,'end_ms':4200,'content':{'text':'Texto de teste'},
        },create=True)
        overlay_id = cut.timeline['overlays'][0]['id']
        response = self.post_json(self.edit_url,{'action':'depth','kind':'overlay','id':overlay_id,'position':'behind'})
        self.assertEqual(response.status_code,200,response.content)
        split = TimelineRevisionService.mutate_overlay(self.project,self.member,overlay_id,{'split_at_ms':2600})
        self.assertEqual(len(split.timeline['overlays']),2)
        self.assertEqual(set(split.timeline['person_depth'].values()),{'behind'})
        self.assertEqual(len(split.timeline['person_depth']),2)
        self.wake.assert_not_called()

    def test_worker_failure_is_isolated_from_editor_and_duplicate_execution_is_fenced(self):
        from website.external_media.segmentation_worker import run_segmentation

        item = self.request_masks(0,5000)
        reservation = item.masks.get().reservation
        run = reservation.run
        ProcessingRun.objects.filter(pk=run.pk).update(dispatch_status='confirmed')
        with patch('website.external_media.segmentation_worker.storage_input', side_effect=OSError('private URL')):
            with self.assertLogs('website.external_media.segmentation_worker', level='ERROR') as logs:
                with self.assertRaisesMessage(RuntimeError, 'Falha no processamento do recorte'):
                    run_segmentation(reservation.pk,run.intent_id)
        self.assertIn('stage=source_input error_type=OSError', logs.output[0])
        self.assertNotIn('private URL', '\n'.join(logs.output))
        self.assertEqual(run_segmentation(reservation.pk,run.intent_id),{'skipped':True})
        reservation.refresh_from_db()
        self.assertEqual(reservation.status,'failed')
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_timeline_revision_id,self.revision.pk)
        self.assertEqual(segmentation.request_state(item)['status'],'failed')
        self.assertEqual(ProcessingRun.objects.filter(operation=segmentation.OPERATION).count(),1)

    def test_worker_validates_intent_and_publishes_once(self):
        from website.external_media.segmentation_worker import run_segmentation

        item = self.request_masks(0,5000)
        asset = item.masks.get()
        reservation = asset.reservation
        run = reservation.run
        ProcessingRun.objects.filter(pk=run.pk).update(dispatch_status='confirmed')

        def encode(_matte, _source, _options, _start, _end, output, _dimensions, _deadline, _progress):
            output.write_bytes(b'mock-mask')
            return {'frames':150, 'width':480, 'height':270, 'quality':'available'}

        mocked_stream = {'width':640,'height':360}
        with patch('website.external_media.segmentation_worker.storage_input', return_value=('mock-source', ())), \
             patch('website.external_media.segmentation_worker.probe', return_value={'streams':[mocked_stream]}), \
             patch('website.external_media.segmentation_worker.PersonMatte'), \
             patch('website.external_media.segmentation_worker.write_mask', side_effect=encode) as write, \
             patch.object(asset.file.storage, 'save', return_value='external_media/person-masks/result.mp4') as upload:
            self.assertEqual(run_segmentation(reservation.pk,uuid.uuid4()),{'skipped':True})
            self.assertEqual(run_segmentation(reservation.pk,run.intent_id)['status'],'ready')
            self.assertEqual(run_segmentation(reservation.pk,run.intent_id),{'skipped':True})
        write.assert_called_once()
        upload.assert_called_once()
        asset.refresh_from_db()
        self.assertEqual(asset.status,'ready')
        self.assertEqual(asset.bytes,9)
        run.refresh_from_db()
        self.assertEqual(run.comparison_context['frames'],150)

    def test_unauthorized_mask_and_flag(self):
        item = self.request_masks(0,5000)
        self.mark_ready(item)
        path = reverse('external_media_segmentation_mask', args=[uuid.uuid4(), item.pk, item.masks.get().pk])
        self.assertEqual(self.client.get(path).status_code, 404)
        path = reverse('external_media_segmentation_mask', args=[self.project.public_id, item.pk, item.masks.get().pk])
        self.client.logout()
        self.assertEqual(self.client.get(path).status_code, 302)
        self.client.force_login(self.user)
        with override_settings(PERSON_SEGMENTATION_ENABLED=False):
            self.assertEqual(self.client.get(self.url, self.payload()).status_code, 404)

    def test_missing_mask_blocks_approval_without_inference(self):
        request = self.request_masks(0,5000)
        self.mark_ready(request)
        self.post_json(self.edit_url, self.payload(action='apply', request_id=request.pk))
        request.masks.update(status='failed')
        with self.assertRaisesMessage(segmentation.SegmentationError, 'sem máscara compatível'):
            TimelineRevisionService.approve(self.project, self.member)
        self.assertEqual(ProcessingRun.objects.filter(operation=segmentation.OPERATION).count(), 1)


class SegmentationCompositionTests(SimpleTestCase):
    @skipUnless(shutil.which(settings.FFMPEG_BINARY), 'FFmpeg unavailable')
    def test_mask_extends_only_one_missing_frame_after_clean_decode(self):
        import numpy as np
        from time import monotonic
        from website.external_media.segmentation_worker import write_mask

        class Matte:
            def reset(self):
                pass

            def frame(self, _raw, width, height):
                return np.full((height, width), 180, dtype=np.uint8)

        with TemporaryDirectory() as directory:
            directory = Path(directory)
            for frames in (154, 153):
                source = directory / f'{frames}.mp4'
                subprocess.run([settings.FFMPEG_BINARY, '-v', 'error', '-y', '-f', 'lavfi',
                                '-i', 'color=red:s=64x64:r=30', '-frames:v', str(frames),
                                '-c:v', 'libx264', str(source)], check=True)
                output = directory / f'mask-{frames}.mp4'
                if frames == 154:
                    result = write_mask(Matte(), source, (), 0, 5200, output, (64, 64), monotonic() + 30)
                    self.assertEqual(result['frames'], 156)
                else:
                    with self.assertRaisesMessage(ValueError, 'duração da máscara'):
                        write_mask(Matte(), source, (), 0, 5200, output, (64, 64), monotonic() + 30)

    def test_edited_clock_overlap_and_alternate_camera(self):
        timeline = {'clips':[{'asset_id':'take','timeline_in_ms':4000,'timeline_out_ms':6000,
                             'source_in_ms':10000,'source_out_ms':14000}],
                    'camera_segments':[{'start_ms':4700,'end_ms':4800}]}
        data = list(placements(timeline, {'take':[(11000,13000,object())]}))
        self.assertEqual([(item['start'],item['end'],item['source_start']) for item in data],
                         [(4500,4700,11000),(4800,5500,11600)])

    @skipUnless(shutil.which(settings.FFMPEG_BINARY), 'FFmpeg unavailable')
    @override_settings(USE_S3=False)
    def test_ffmpeg_matte_preserves_half_open_bounds_and_alpha(self):
        with TemporaryDirectory() as directory:
            directory = Path(directory)
            for name, source in [('rear','color=blue'),('original','color=red'),
                                 ('mask','color=black,split[l][r];[l]crop=32:64:0:0[a];'
                                         '[r]crop=32:64:0:0,negate[b];[a][b]hstack')]:
                if name == 'mask':
                    source = 'color=black:s=64x64:r=30'+source[len('color=black'):]
                else:
                    source += ':s=64x64:r=30'
                subprocess.run([settings.FFMPEG_BINARY,'-v','error','-f','lavfi','-i',source,
                                '-t','1','-c:v','libx264',str(directory/f'{name}.mp4')],check=True)
            file = SimpleNamespace(name='mask.mp4',path=directory/'mask.mp4')
            mask = SimpleNamespace(file=file,start_ms=0,metadata={
                'source_geometry':{'display_width':64,'display_height':64},
            })
            result = restore_foreground(FFmpegRunner(),directory/'rear.mp4',directory/'original.mp4',
                directory/'output.mp4',[dict(start=200,end=800,source_start=0,rate=1,mask=mask,
                                              plan=None,contain=False,transform=None)],64,64)
            def pixel(at, x):
                frame = subprocess.check_output([settings.FFMPEG_BINARY,'-v','error','-ss',str(at),
                    '-i',str(result),'-frames:v','1','-pix_fmt','rgb24','-f','rawvideo','pipe:1'])
                index = (32*64+x)*3
                return frame[index:index+3]
            self.assertGreater(pixel(.1,48)[2], 180)
            self.assertGreater(pixel(.4,16)[2], 180)
            self.assertGreater(pixel(.4,48)[0], 180)
            self.assertGreater(pixel(.9,48)[2], 180)
