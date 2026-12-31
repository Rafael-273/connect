import json
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from fontTools.ttLib import TTFont

from website.external_media.caption_design import caption_font_family, resolve_caption_style
from website.external_media.preview import TimelineRevisionService
from website.external_media.services import RenderService, SubtitleService
from website.external_media.text_library import import_face
from website.models.external_media import SubtitleCue, SubtitleTrack
from website.test_editor_persistence import EditorFixture


class CaptionEditingTests(EditorFixture, TestCase):
    def test_pulsing_glow_is_saved_and_rendered_behind_the_text(self):
        changes = {
            'glow_enabled': True, 'glow_color': '#ff6600', 'glow_opacity': 90,
            'glow_radius': 16, 'glow_period_ms': 800, 'background_enabled': True, 'shadow_opacity': 0,
        }
        revision = TimelineRevisionService.update_caption_design(self.project, self.member, {
            'track_id': self.cue.track_id, 'scope': 'all', 'design': changes,
        })
        for role in ('source', 'translated'):
            saved = revision.timeline['caption_styles'][role]
            self.assertEqual({key: saved[key] for key in changes}, changes)
        style = resolve_caption_style(self.project.render_job, revision, 'source')
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'captions.ass'
            SubtitleService().write_ass(self.cue.track, path, style)
            rows = [row for row in path.read_text(encoding='utf-8-sig').splitlines() if row.startswith('Dialogue:')]
            self.assertIn('Dialogue: 0,0:00:01.00,0:00:02.00,DefaultBG,', rows[0])
            self.assertIn('Dialogue: 1,0:00:01.00,0:00:01.20,DefaultGlow,', rows[1])
            self.assertIn(r'\1c&H0066ff&\3c&H0066ff&\bord2\blur8\shad0', rows[1])
            self.assertIn(r'\t(0,200,\1a&H1A&\3a&H1A&)', rows[1])
            self.assertTrue(any('Dialogue: 2,0:00:01.00,0:00:02.00,Default,' in row for row in rows))
            restored = TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
            SubtitleService().write_ass(self.cue.track, path, resolve_caption_style(self.project.render_job, restored, 'source'))
            self.assertNotIn('DefaultGlow', path.read_text(encoding='utf-8-sig'))

    def test_library_font_is_pinned_and_supplied_to_the_renderer(self):
        font_file = Path(settings.BASE_DIR) / 'static/fonts/subtitles/Montserrat-SemiBold.ttf'
        face = import_face(font_file.read_bytes(), self.member, source='upload', license_text='')
        metadata = self.client.get(reverse('external_media_graphic_fonts'), {'face': face.pk, 'caption': '1'}).json()['font']
        self.assertEqual(metadata['weight'], 600)
        self.assertGreater(metadata['font_em_scale'], 0)
        payload = {'track_id': self.cue.track_id, 'scope': 'all', 'font_face_id': face.pk}
        revision = TimelineRevisionService.update_caption_design(self.project, self.member, payload)
        for role in ('source', 'translated'):
            self.assertEqual(revision.timeline['caption_styles'][role]['font_face'], metadata)
        face.is_active = False
        face.save(update_fields=['is_active'])
        style = resolve_caption_style(self.project.render_job, revision, 'source')
        with TemporaryDirectory() as workdir:
            directory = Path(workdir)
            runner = Mock()
            runner.run.side_effect = ['{"streams":[{"width":1920,"height":1080}]}', '']
            RenderService(runner).render_tracks(
                directory / 'input.mp4', [self.cue.track], directory / 'output.mp4',
                self.preset, style, directory,
            )
            alias = caption_font_family(face.pk)
            self.assertIn(f'Style: Default,{alias},', (directory / 'pt.ass').read_text(encoding='utf-8-sig'))
            with TTFont(directory / 'caption-fonts' / f'{alias}.ttf') as rendered_font:
                self.assertEqual(rendered_font['name'].getBestFamilyName(), alias)
                self.assertEqual(rendered_font['OS/2'].usWeightClass, 600)
            command = runner.run.call_args.args[0]
            self.assertIn(str(directory / 'caption-fonts'), command[command.index('-vf') + 1])
        cleared = TimelineRevisionService.update_caption_design(self.project, self.member, {
            **payload, 'font_face_id': None, 'design': {'font': 'Arial'},
        })
        self.assertIsNone(cleared.timeline['caption_styles']['source'].get('font_face'))
        with self.assertRaisesMessage(ValueError, 'não está disponível'):
            TimelineRevisionService.update_caption_design(self.project, self.member, payload)

    def test_apply_character_limit_splits_both_tracks_and_restores_with_history(self):
        english = SubtitleTrack.objects.create(job=self.project.render_job, language='en')
        translated = SubtitleCue.objects.create(
            track=english, cue_index=1, start_ms=1000, end_ms=2000, text='One two'
        )
        TimelineRevisionService.update_subtitle(self.project, self.member, self.cue.pk, text='Um dois três')
        self.project.refresh_from_db()
        payload = {
            'track_id': self.cue.track_id, 'scope': 'all', 'split_captions': True,
            'design': {'max_characters': 4},
        }
        response = self.client.post(
            reverse('external_media_project_preview_caption_design', args=[self.project.public_id]),
            json.dumps(payload), content_type='application/json',
            HTTP_X_EDITOR_VERSION=str(self.project.editorial_version),
            HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 200, response.content)
        captions = response.json()['timeline']['captions']
        source = [cue for cue in captions if cue['track_id'] == self.cue.track_id and cue['start_ms'] < 2000]
        target = [cue for cue in captions if cue['track_id'] == english.pk]
        self.assertEqual([cue['text'] for cue in source], ['Um', 'dois', 'três'])
        self.assertEqual([cue['text'] for cue in target], ['One', 'two'])
        for cues in (source, target):
            self.assertEqual(cues[0]['start_ms'], 1000)
            self.assertEqual(cues[-1]['end_ms'], 2000)
            self.assertEqual([cue['end_ms'] for cue in cues[:-1]], [cue['start_ms'] for cue in cues[1:]])
        with TemporaryDirectory() as directory:
            output = Path(directory) / 'captions.ass'
            service = SubtitleService()
            service.write_dual_ass([self.cue.track, english], output, self.style, 1920, 1080)
            rows = output.read_text(encoding='utf-8-sig').splitlines()
            for cue in (*source, *target):
                start, end = (service._ass_time(cue[key]) for key in ('start_ms', 'end_ms'))
                self.assertTrue(any(f',{start},{end},' in row and row.endswith(cue['text']) for row in rows))
        counts = self.project.timeline_revisions.count()
        TimelineRevisionService.update_caption_design(self.project, self.member, payload)
        self.assertEqual(self.project.timeline_revisions.count(), counts)
        TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
        self.cue.refresh_from_db()
        self.assertEqual((self.cue.text, self.cue.end_ms), ('Um dois três', 2000))
        self.assertTrue(SubtitleCue.objects.filter(pk=translated.pk).exists())
        TimelineRevisionService.navigate_history(self.project, self.member, 'redo')
        self.assertEqual(SubtitleCue.objects.filter(track=english).count(), 2)

    def test_character_limit_leaves_the_other_track_unchanged(self):
        TimelineRevisionService.update_subtitle(self.project, self.member, self.cue.pk, text='Um dois')
        english = SubtitleTrack.objects.create(job=self.project.render_job, language='en')
        translated = SubtitleCue.objects.create(
            track=english, cue_index=1, start_ms=1000, end_ms=2000, text='One two'
        )
        revision = TimelineRevisionService.update_caption_design(self.project, self.member, {
            'track_id': self.cue.track_id, 'split_captions': True, 'design': {'max_characters': 4},
        })
        self.assertEqual(list(english.cues.values_list('pk', 'text', 'start_ms', 'end_ms')), [
            (translated.pk, 'One two', 1000, 2000),
        ])
        split = [cue for cue in revision.timeline['captions'] if cue['track_id'] == self.cue.track_id and cue['start_ms'] < 2000]
        self.assertEqual([cue['text'] for cue in split], ['Um', 'dois'])
        self.assertNotIn(translated.cue_index, [cue['cue_index'] for cue in split])

    def test_character_limit_that_cannot_fit_is_atomic(self):
        TimelineRevisionService.update_subtitle(
            self.project, self.member, self.other.pk, text='Muitas letras', end_ms=3033,
        )
        count = self.project.timeline_revisions.count()
        with self.assertRaisesMessage(ValueError, 'Há uma legenda curta demais'):
            TimelineRevisionService.update_caption_design(self.project, self.member, {
                'track_id': self.cue.track_id, 'split_captions': True, 'design': {'max_characters': 1},
            })
        self.assertEqual(self.project.timeline_revisions.count(), count)
        self.cue.refresh_from_db()
        self.assertEqual((self.cue.text, self.cue.end_ms), ('Um', 2000))

    def test_split_creates_two_independently_editable_cues_and_survives_reload(self):
        revision, right_id = TimelineRevisionService.split_subtitle(self.project, self.member, self.cue.pk, 1500)
        left, right = SubtitleCue.objects.get(pk=self.cue.pk), SubtitleCue.objects.get(pk=right_id)
        self.assertEqual((left.start_ms, left.end_ms, left.text), (1000, 1500, 'Um'))
        self.assertEqual((right.start_ms, right.end_ms, right.text), (1500, 2000, 'Um'))
        TimelineRevisionService.update_subtitle(self.project, self.member, right.pk, text='Outra frase')
        left.refresh_from_db()
        self.assertEqual(left.text, 'Um')
        self.assertIn(right_id, [cue['id'] for cue in revision.timeline['captions']])
        page = self.client.get(reverse('external_media_project_preview', args=[self.project.public_id]))
        self.assertContains(page, 'Outra frase')

    def test_synchronized_bilingual_pair_is_split_at_the_same_time(self):
        english = SubtitleTrack.objects.create(job=self.project.render_job, language='en')
        translated = SubtitleCue.objects.create(track=english, cue_index=1, start_ms=1000, end_ms=2000, text='One')
        _, right_id = TimelineRevisionService.split_subtitle(self.project, self.member, self.cue.pk, 1500)
        right = SubtitleCue.objects.get(pk=right_id)
        translated.refresh_from_db()
        self.assertEqual(translated.end_ms, 1500)
        peer = SubtitleCue.objects.get(track=english, cue_index=right.cue_index)
        self.assertEqual((peer.start_ms, peer.end_ms, peer.text), (1500, 2000, 'One'))

    def test_split_requires_one_frame_on_each_side_and_is_atomic(self):
        count = self.project.timeline_revisions.count()
        for point in (1000, 1010, 1999, 2000, 3000):
            with self.subTest(point=point), self.assertRaises(ValueError):
                TimelineRevisionService.split_subtitle(self.project, self.member, self.cue.pk, point)
        self.assertEqual(self.project.timeline_revisions.count(), count)
        self.cue.refresh_from_db()
        self.assertEqual(self.cue.end_ms, 2000)

    def test_paste_creates_distinct_cues_without_changing_the_original(self):
        ids = []
        for start in (5000, 6500):
            revision, cue_id = TimelineRevisionService.create_subtitle(
                self.project, self.member, self.cue.track_id, self.cue.text, start, 1000,
            )
            ids.append(cue_id)
            self.assertIn(cue_id, [cue['id'] for cue in revision.timeline['captions']])
        self.assertEqual(len(set(ids)), 2)
        TimelineRevisionService.update_subtitle(self.project, self.member, ids[0], text='Nova legenda')
        self.cue.refresh_from_db()
        self.assertEqual((self.cue.text, self.cue.start_ms, self.cue.end_ms), ('Um', 1000, 2000))
        self.assertEqual(SubtitleCue.objects.get(pk=ids[1]).text, 'Um')

    def test_paste_refuses_overlap_and_invalid_positions_without_overwriting(self):
        count = self.project.timeline_revisions.count()
        for start, duration in [(1000, 1000), (1500, 1000), (-1, 1000), (10000, 1000), (5000, 1)]:
            with self.subTest(start=start), self.assertRaises(ValueError):
                TimelineRevisionService.create_subtitle(self.project, self.member, self.cue.track_id, 'Cópia', start, duration)
        self.assertEqual(self.project.timeline_revisions.count(), count)
        self.assertEqual(SubtitleCue.objects.filter(track=self.cue.track).count(), 2)

    def test_split_and_paste_have_undo_redo_and_do_not_reuse_deleted_indexes(self):
        _, split_id = TimelineRevisionService.split_subtitle(self.project, self.member, self.cue.pk, 1500)
        TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
        self.assertFalse(SubtitleCue.objects.filter(pk=split_id).exists())
        self.cue.refresh_from_db()
        self.assertEqual(self.cue.end_ms, 2000)
        TimelineRevisionService.navigate_history(self.project, self.member, 'redo')
        self.assertTrue(SubtitleCue.objects.filter(pk=split_id).exists())
        _, pasted_id = TimelineRevisionService.create_subtitle(self.project, self.member, self.cue.track_id, 'Cópia', 5000, 1000)
        TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
        self.assertFalse(SubtitleCue.objects.filter(pk=pasted_id).exists())
        TimelineRevisionService.navigate_history(self.project, self.member, 'redo')
        self.assertTrue(SubtitleCue.objects.filter(pk=pasted_id).exists())

    def test_pasted_translation_is_included_in_bilingual_render(self):
        english = SubtitleTrack.objects.create(job=self.project.render_job, language='en')
        _, cue_id = TimelineRevisionService.create_subtitle(self.project, self.member, english.pk, 'Pasted English', 5000, 1000)
        with TemporaryDirectory() as directory:
            output = Path(directory) / 'captions.ass'
            SubtitleService().write_dual_ass([self.cue.track, english], output, self.style, 1920, 1080)
            self.assertIn('Pasted English', output.read_text(encoding='utf-8-sig'))

    def test_api_split_paste_retry_and_track_scope(self):
        split_url = reverse('external_media_project_preview_subtitle', args=[self.project.public_id, self.cue.pk])
        headers = {'HTTP_X_EDITOR_VERSION': str(self.base), 'HTTP_X_EDITOR_OPERATION': str(uuid.uuid4())}
        response = self.client.post(split_url, json.dumps({'split_at_ms': 1500}), content_type='application/json', **headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['created_cue_id'])
        url = reverse('external_media_project_preview_subtitle_create', args=[self.project.public_id])
        headers = {'HTTP_X_EDITOR_VERSION': str(response.json()['editorial_version']), 'HTTP_X_EDITOR_OPERATION': str(uuid.uuid4())}
        body = json.dumps({'track_id': self.cue.track_id, 'text': 'Colada', 'start_ms': 5000, 'duration_ms': 1000})
        first = self.client.post(url, body, content_type='application/json', **headers)
        self.assertEqual(first.status_code, 200)
        retry = self.client.post(url, body, content_type='application/json', **headers)
        self.assertEqual(first.json(), retry.json())
        foreign = SubtitleTrack.objects.create(job=self.make_job(), language='pt')
        body = json.dumps({'track_id': foreign.pk, 'text': 'Outra', 'start_ms': 7000, 'duration_ms': 1000})
        headers = {'HTTP_X_EDITOR_VERSION': str(first.json()['editorial_version']), 'HTTP_X_EDITOR_OPERATION': str(uuid.uuid4())}
        self.assertEqual(self.client.post(url, body, content_type='application/json', **headers).status_code, 404)
