import json
import base64
import io
import math
import re
import struct
import subprocess
import tempfile
import wave
import zipfile
import httpx
from openai import APITimeoutError
from html import unescape
from decimal import Decimal
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import AsyncRequestFactory, Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from safedelete.models import HARD_DELETE

from website.external_media.exceptions import ExternalMediaError
from website.external_media.media_input import RemoteMediaSource
from website.external_media.audio_mastering import AudioMasteringService, MasteringTarget
from website.external_media.audio_mixing import (
    AudioMixingService,
    DuckingSettings, build_dynamic_ducking_envelope,
    SpeechBlock,
    build_ducking_envelope,
    combine_gain_envelopes,
    ducking_options,
    normalize_volume_keyframes,
    resolved_ducking_config,
    build_spectral_windows,
    clip_blocks_against_protected_ranges,
    group_speech_blocks,
)
from website.external_media.audio_noise import (
    AudioCleanupService,
    AudioNoiseAnalysisService,
    NoiseAnalysisPlan,
    NoiseCleanupSettings,
    NoiseEvent,
    NoiseReductionDecisionBuilder,
    NoiseReductionDecision,
    NoiseType,
    RecommendedAction,
    ReductionMode,
    ReductionStrength,
)
from website.external_media.auto_reframe import AutoReframePlan, AutoReframeService, ReframeKeyframe, limit_keyframes_for_ffmpeg
from website.external_media.background_voice import BackgroundVoiceRemovalService, QuietUtterance
from website.external_media.broll import BrollRenderService, BrollTimelineService
from website.external_media.quality_control import MediaQualityService
from website.external_media.speaker_diarization import SpeakerTurn
from website.external_media.dialogue_processing import (
    DialogueProcessor,
    DialogueSettings,
    build_leveling_envelope,
)
from website.external_media.speech_edit import SpeechCut, SpeechEditAnalyzer, SpeechEditPlan, SpeechEditService
from website.external_media.subtitle_reviews import SubtitleReviewService
from website.external_media.premiere_export import (
    ExportValidationService,
    PremiereExporter,
    PremierePackageService,
    PremiereTransformAdapter,
    json_compatible,
)
from website.external_media.timeline import InternalTimelineBuilder, KeyframeSimplifier, TimelineSource
from website.external_media.canonical import (
    EditDecisionSetBuilder,
    ProjectProcessingState,
    SourceManifestBuilder,
    normalize_edit_ranges,
)
from website.external_media.content_review import OffContextAnalyzer, build_utterances
from website.external_media.preview import ProjectProxyService, PreviewCompositionService, TimelineRevisionService
from website.external_media.tasks import (
    _execution_is_current,
    _premiere_archive_filename,
    create_project_preview,
    render_reviewed_subtitles,
)
from website.external_media.services import (
    AudioChunk,
    AssemblySource,
    ExternalMediaPipeline,
    ExternalMediaProjectPipeline,
    FFmpegRunner,
    LUTService,
    ProjectService,
    RenderService,
    SubtitleService,
    TemplateService,
    TranscriptionSegment,
    TranscriptionService,
    TranslationService,
    VideoAssemblyService,
    VideoMetadata,
)
from website.forms.admin_external_media import AdminMediaTemplateBlockForm
from website.forms.external_media import ExternalMediaProjectForm
from website.views.external_media import protected_file_response
from website.models.external_media import (
    BackgroundMusicTrack,
    ColorLUT,
    ExternalMediaJob,
    ExternalMediaProject,
    ExternalMediaProjectExport,
    GlossaryTerm,
    MasteringProfile,
    MediaAsset,
    MediaTemplate,
    MediaTemplateBlock,
    MediaTemplatePlugin,
    MediaTemplateVersion,
    ProjectPipelineStep,
    ProjectBlockMedia,
    ProjectBrollAsset,
    ProjectCustomBlock,
    ProjectSourceProxy,
    PreviewSession,
    ProxyProfile,
    RenderPreset,
    SubtitleCue,
    SubtitleReviewSession,
    SubtitleRevision,
    SubtitleStyle,
    SubtitleSuggestion,
    SubtitleTrack,
    SubtitleVideoVersion,
    TimelineMutation,
    TimelineRevision,
)
from website.models import Member, Ministry, MinistryMembership, User
from website.models.external_media import external_media_project_upload_path
from website.models.processing_costs import ProcessingRun
from website.ai.exceptions import AIServiceError


class ExternalMediaFixtureMixin:
    def setUp(self):
        self.user = User.objects.create_user('media@example.com', 'secret')
        self.member = Member.objects.create(user=self.user, name='Pessoa da Mídia')
        self.ministry, _ = Ministry.objects.get_or_create(
            code='midia_externa', defaults={'name': 'Mídia Externa'},
        )
        self.preset, _ = RenderPreset.objects.get_or_create(
            code='test-original', defaults={'name': 'Teste Original'},
        )
        self.style, _ = SubtitleStyle.objects.get_or_create(name='Teste')

    def tearDown(self):
        for item in ProjectBlockMedia.objects.all():
            if item.file:
                item.file.delete(save=False)
        for job in ExternalMediaJob.objects.all():
            if job.original_video:
                job.original_video.delete(save=False)
        super().tearDown()

    def make_job(self, status=ExternalMediaJob.Status.FINISHED):
        return ExternalMediaJob.objects.create(
            name='Culto de domingo',
            created_by=self.member,
            original_video=SimpleUploadedFile('culto.mp4', b'fake-video', content_type='video/mp4'),
            original_language='pt',
            output_languages=['pt', 'en'],
            preset=self.preset,
            subtitle_style=self.style,
            status=status,
        )


class ExternalMediaPermissionTests(ExternalMediaFixtureMixin, TestCase):
    def test_member_without_admin_access_does_not_loop_on_admin_dashboard(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse('admin_dashboard'))

        self.assertRedirects(response, reverse('redirect_after_login'), fetch_redirect_response=False)

    def test_member_outside_ministry_is_redirected(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('external_media_dashboard'))
        self.assertRedirects(response, reverse('member_dashboard'))

    def test_active_ministry_member_can_open_module(self):
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        self.client.force_login(self.user)
        response = self.client.get(reverse('external_media_dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Histórico de processamentos')

    def test_all_module_pages_render(self):
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        job = self.make_job()
        self.client.force_login(self.user)
        urls = [
            reverse('external_media_create'),
            reverse('external_media_glossary'),
            reverse('external_media_detail', args=[job.public_id]),
            reverse('external_media_editor', args=[job.public_id]),
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_glossary_duplicate_returns_a_form_error(self):
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        GlossaryTerm.objects.create(
            source_language='pt', target_language='en',
            source_text='Termo duplicado de cobertura', translated_text='Coverage duplicate term',
        )
        self.client.force_login(self.user)
        response = self.client.post(reverse('external_media_glossary'), {
            'source_language': 'pt',
            'target_language': 'en',
            'source_text': 'Termo duplicado de cobertura',
            'translated_text': 'Another translation',
            'notes': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Este termo já existe para este par de idiomas.')
        self.assertEqual(GlossaryTerm.objects.filter(source_text='Termo duplicado de cobertura').count(), 1)

    def test_glossary_term_can_be_recreated_after_deletion(self):
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        term = GlossaryTerm.objects.create(
            source_language='pt', target_language='en',
            source_text='Termo removível', translated_text='First translation',
        )
        self.client.force_login(self.user)
        response = self.client.post(reverse('external_media_glossary_delete', args=[term.pk]))
        self.assertRedirects(response, reverse('external_media_glossary'))
        self.assertFalse(GlossaryTerm.all_objects.filter(pk=term.pk).exists())

        response = self.client.post(reverse('external_media_glossary'), {
            'source_language': 'pt',
            'target_language': 'en',
            'source_text': 'Termo removível',
            'translated_text': 'Replacement translation',
            'notes': '',
        })
        self.assertRedirects(response, reverse('external_media_glossary'))
        recreated = GlossaryTerm.objects.get(
            source_language='pt', target_language='en', source_text='Termo removível',
        )
        self.assertEqual(recreated.translated_text, 'Replacement translation')


class SubtitleIntegrityTests(ExternalMediaFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.job = self.make_job()
        self.track = SubtitleTrack.objects.create(job=self.job, language='pt', is_source=True)
        self.cues = [
            SubtitleCue.objects.create(
                track=self.track, cue_index=1, start_ms=1200, end_ms=4800,
                text='Olá, igreja!',
            ),
            SubtitleCue.objects.create(
                track=self.track, cue_index=2, start_ms=5000, end_ms=8200,
                text='Vamos adorar ao Senhor.',
            ),
        ]

    def test_uppercase_applies_independently_to_each_rendered_language(self):
        translation = SubtitleTrack.objects.create(job=self.job, language='en', is_source=False)
        SubtitleCue.objects.create(
            track=translation, cue_index=1, start_ms=1200, end_ms=4800, text='Hello, church!',
        )
        self.style.uppercase = True
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'captions.ass'
            service.write_ass(self.track, path, self.style)
            self.assertIn('OLÁ, IGREJA!', path.read_text(encoding='utf-8-sig'))

            service.write_dual_ass([self.track, translation], path, self.style,
                                   translated_style=SubtitleStyle(uppercase=False))
            output = path.read_text(encoding='utf-8-sig')
            self.assertIn('OLÁ, IGREJA!', output)
            self.assertIn('Hello, church!', output)
        self.cues[0].refresh_from_db()
        self.assertEqual(self.cues[0].text, 'Olá, igreja!')

    def test_ass_fits_long_lines_without_changing_short_caption_size(self):
        self.style.font_name = 'Montserrat'
        self.style.font_size = 72
        self.style.max_characters = 200
        self.style.max_lines = 1
        service = SubtitleService()
        long_text = 'Uma legenda muito longa com palavras que não devem ultrapassar as laterais do vídeo ' * 3
        self.assertLess(service._fit_horizontal_scale(long_text, self.style, 1080), 100)
        self.assertEqual(service._fit_horizontal_scale('Legenda curta', self.style, 1080), 100)
        self.cues[0].text = long_text
        self.cues[0].save(update_fields=['text'])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'captions.ass'
            service.write_ass(self.track, path, self.style, 1080, 1920)
            rows = [line for line in path.read_text(encoding='utf-8-sig').splitlines() if line.startswith('Dialogue:')]
        self.assertIn(r'\fscx', rows[0])
        self.assertNotIn(r'\fscx', rows[-1])
        self.assertIn('Uma legenda muito longa', rows[0])

    def test_dual_ass_fits_long_lines_in_every_visual_layer(self):
        self.style.font_name = 'Montserrat'
        self.style.font_size = 72
        self.style.background_enabled = True
        self.style.background_height_percent = 70
        self.style.shadow = 3
        self.cues[0].text = 'Uma legenda muito longa que precisa caber na tela ' * 6
        self.cues[0].save(update_fields=['text'])
        translated = SubtitleTrack.objects.create(job=self.job, language='en')
        SubtitleCue.objects.create(track=translated, cue_index=1, start_ms=1200, end_ms=4800, text='Short translation')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'dual.ass'
            SubtitleService().write_dual_ass([self.track, translated], path, self.style, 1080, 1920)
            rows = [line for line in path.read_text(encoding='utf-8-sig').splitlines() if line.startswith('Dialogue:')]
        original = [row for row in rows if ',Original' in row and 'Uma legenda muito longa' in row]
        self.assertGreaterEqual(len(original), 2)
        scales = [row.split(r'\fscx', 1)[1].split('}', 1)[0] for row in original]
        self.assertEqual(len(set(scales)), 1)
        translated_rows = [row for row in rows if ',Translated' in row]
        self.assertTrue(translated_rows)
        self.assertTrue(all(r'\fscx' not in row for row in translated_rows))

    def test_translation_preserves_every_timestamp(self):
        ai = Mock()
        ai.generate_text.return_value = (
            '{"cues":[{"cue_id":1,"text":"Hello, church!"},'
            '{"cue_id":2,"text":"Let us worship the Lord."}]}'
        )
        target = TranslationService(ai_service=ai).translate_track(
            self.track, 'en', 'gpt-4.1-mini',
        )
        translated = list(target.cues.all())
        self.assertEqual(
            [(cue.start_ms, cue.end_ms) for cue in translated],
            [(cue.start_ms, cue.end_ms) for cue in self.cues],
        )
        self.assertEqual([cue.cue_index for cue in translated], [1, 2])

    def test_translation_never_overwrites_a_human_reviewed_track(self):
        translated = SubtitleTrack.objects.create(
            job=self.job, language='en', human_reviewed=True,
        )
        cue = SubtitleCue.objects.create(
            track=translated, cue_index=1, start_ms=1200, end_ms=4800,
            text='Human approved translation',
        )
        ai = Mock()

        result = TranslationService(ai_service=ai).translate_track(
            self.track, 'en', 'gpt-4.1-mini',
        )

        cue.refresh_from_db()
        result.refresh_from_db()
        self.assertEqual(cue.text, 'Human approved translation')
        self.assertEqual(result.translation_status, SubtitleTrack.TranslationStatus.SOURCE_CHANGED)
        ai.generate_text.assert_not_called()

    def test_translation_removes_ellipsis_and_continuation_hyphens(self):
        ai = Mock()
        ai.generate_text.return_value = (
            '{"cues":[{"cue_id":1,"text":"Hello, church... --"},'
            '{"cue_id":2,"text":"Let us worship the Lord…"}]}'
        )
        target = TranslationService(ai_service=ai).translate_track(
            self.track, 'en', 'gpt-4.1-mini',
        )
        self.assertEqual(
            list(target.cues.order_by('cue_index').values_list('text', flat=True)),
            ['Hello, church', 'Let us worship the Lord'],
        )

    def test_translation_rejects_missing_cue(self):
        ai = Mock()
        ai.generate_text.return_value = '{"cues":[{"cue_id":1,"text":"Hello!"}]}'
        with self.assertRaises(ExternalMediaError):
            TranslationService(ai_service=ai).translate_track(
                self.track, 'en', 'gpt-4.1-mini',
            )
        self.assertEqual(ai.generate_text.call_count, 5)

    def test_translation_falls_back_to_single_cues_when_batch_is_incomplete(self):
        ai = Mock()
        ai.generate_text.side_effect = [
            '{"cues":[{"cue_id":1,"text":"Hello, church!"}]}',
            '{"cues":[{"cue_id":1,"text":"Hello, church!"}]}',
            'Hello, church!',
            'Let us worship the Lord.',
        ]
        target = TranslationService(ai_service=ai).translate_track(
            self.track, 'en', 'gpt-4.1-mini',
        )
        translated = list(target.cues.order_by('cue_index'))
        self.assertEqual([cue.text for cue in translated], ['Hello, church!', 'Let us worship the Lord.'])
        self.assertEqual(ai.generate_text.call_count, 4)

    def test_translation_splits_large_invalid_batch_before_single_cues(self):
        ai = Mock()
        translations = {
            1: 'Hello, church!',
            2: 'Let us worship the Lord.',
            3: 'Peace be with you.',
            4: 'Amen.',
        }
        other_cue = SubtitleCue.objects.create(
            track=self.track, cue_index=3, start_ms=9000, end_ms=11000, text='Paz do Senhor.',
        )
        SubtitleCue.objects.create(
            track=self.track, cue_index=4, start_ms=11200, end_ms=12600, text='Amém.',
        )

        def fake_translate(prompt, **_kwargs):
            payload = json.loads(prompt)
            cues = payload['cues']
            if len(cues) > 1:
                return '{"cues":[{"cue_id":1,"text":"Hello, church!"}]}'
            cue_id = cues[0]['cue_id']
            return translations[cue_id]

        ai.generate_text.side_effect = fake_translate

        target = TranslationService(ai_service=ai).translate_track(
            self.track, 'en', 'gpt-4.1-mini',
        )

        translated = list(target.cues.order_by('cue_index'))
        self.assertEqual(
            [cue.text for cue in translated],
            ['Hello, church!', 'Let us worship the Lord.', 'Peace be with you.', 'Amen.'],
        )
        self.assertEqual(ai.generate_text.call_count, 10)

    def test_translation_accepts_same_cues_out_of_order(self):
        ai = Mock()
        ai.generate_text.return_value = (
            '{"cues":['
            '{"cue_id":2,"text":"Let us worship the Lord."},'
            '{"cue_id":1,"text":"Hello, church!"}'
            ']}'
        )
        target = TranslationService(ai_service=ai).translate_track(
            self.track, 'en', 'gpt-4.1-mini',
        )
        translated = list(target.cues.order_by('cue_index'))
        self.assertEqual([cue.text for cue in translated], ['Hello, church!', 'Let us worship the Lord.'])

    def test_translation_accepts_json_wrapped_with_extra_text(self):
        ai = Mock()
        ai.generate_text.return_value = (
            'Segue o JSON:\n'
            '{"cues":['
            '{"cue_id":1,"translated_text":"Hello, church!"},'
            '{"cue_id":2,"translated_text":"Let us worship the Lord."}'
            ']}'
        )
        target = TranslationService(ai_service=ai).translate_track(
            self.track, 'en', 'gpt-4.1-mini',
        )
        translated = list(target.cues.order_by('cue_index'))
        self.assertEqual([cue.text for cue in translated], ['Hello, church!', 'Let us worship the Lord.'])

    def test_translation_restores_protected_brand_terms(self):
        ai = Mock()
        ai.generate_text.return_value = (
            '{"cues":[{"cue_id":1,"text":"Welcome to __TERM_1__."},'
            '{"cue_id":2,"text":"Join us at __TERM_2__ this Sunday."}]}'
        )
        self.cues[0].text = 'Bem-vindo à Igreja Filadélfia.'
        self.cues[0].save(update_fields=['text'])
        self.cues[1].text = 'Participe da Filadélfia neste domingo.'
        self.cues[1].save(update_fields=['text'])

        target = TranslationService(ai_service=ai).translate_track(
            self.track, 'en', 'gpt-4.1-mini',
        )

        prompt = json.loads(ai.generate_text.call_args.args[0])
        self.assertEqual(
            prompt['protected_terms'],
            [
                {'token': '__TERM_1__', 'text': 'Igreja Filadélfia'},
                {'token': '__TERM_2__', 'text': 'Filadélfia'},
            ],
        )
        self.assertEqual(prompt['cues'][0]['text'], 'Bem-vindo à __TERM_1__.')
        self.assertEqual(prompt['cues'][1]['text'], 'Participe da __TERM_2__ neste domingo.')

        translated = list(target.cues.order_by('cue_index'))
        self.assertEqual(
            [cue.text for cue in translated],
            ['Welcome to Igreja Filadélfia.', 'Join us at Filadélfia this Sunday.'],
        )

    def test_editor_never_accepts_timestamp_fields(self):
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('external_media_editor', args=[self.job.public_id]),
            {
                f'cue_{self.cues[0].pk}': 'Texto corrigido\ncom quebra',
                f'cue_{self.cues[1].pk}': self.cues[1].text,
                'start_ms': '999999',
                'end_ms': '1000000',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.cues[0].refresh_from_db()
        self.assertEqual(self.cues[0].text, 'Texto corrigido\ncom quebra')
        self.assertEqual((self.cues[0].start_ms, self.cues[0].end_ms), (1200, 4800))

    def test_srt_and_vtt_have_expected_timestamps(self):
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            srt = Path(directory) / 'legenda.srt'
            vtt = Path(directory) / 'legenda.vtt'
            service.write_srt(self.track, srt, self.style)
            service.write_vtt(self.track, vtt, self.style)
            self.assertIn('00:00:01,200 --> 00:00:04,800', srt.read_text())
            self.assertIn('00:00:01.200 --> 00:00:04.800', vtt.read_text())

    def test_dual_ass_uses_single_line_original_and_translation(self):
        translated = SubtitleTrack.objects.create(job=self.job, language='en')
        SubtitleCue.objects.create(
            track=translated, cue_index=1, start_ms=1200, end_ms=4800,
            text='Hello church this is a long translated',
        )
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'dual.ass'
            service.write_dual_ass([translated, self.track], ass, self.style, 1920, 1080, 'pt')
            content = ass.read_text(encoding='utf-8-sig')
        self.assertIn('Style: Original', content)
        self.assertIn('Style: Translated', content)
        self.assertIn(r'{\q2}', content)
        self.assertIn('Olá, igreja!', content)
        self.assertIn('Hello church this is a long translated', content)
        self.assertNotIn(r'\N', content)
        original_style = next(line for line in content.splitlines() if line.startswith('Style: Original,'))
        translated_style = next(line for line in content.splitlines() if line.startswith('Style: Translated,'))
        original_margin = int(original_style.split(',')[-2])
        translated_margin = int(translated_style.split(',')[-2])
        # Sem translated_style distinto, as duas usam o mesmo estilo → mesma margem.
        self.assertEqual(original_margin, translated_margin)

    def test_dual_ass_keeps_long_bilingual_pair_in_the_same_time_window(self):
        # Legendas bilíngues devem exibir o mesmo trecho nos dois idiomas, mesmo
        # quando uma tradução for maior que o limite de caracteres configurado.
        self.style.max_characters = 20
        self.style.background_enabled = False
        self.style.shadow = 0
        self.style.save()
        translated = SubtitleTrack.objects.create(job=self.job, language='en')
        SubtitleCue.objects.create(
            track=translated, cue_index=1, start_ms=1200, end_ms=4800,
            text='This translated line is way longer than the configured limit',
        )
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'dual_split.ass'
            service.write_dual_ass([translated, self.track], ass, self.style, 1920, 1080, 'pt')
            content = ass.read_text(encoding='utf-8-sig')
        translated_rows = [
            row for row in content.splitlines()
            if row.startswith('Dialogue:') and ',Translated,' in row
        ]
        original_rows = [
            row for row in content.splitlines()
            if row.startswith('Dialogue:') and ',Original,' in row
        ]
        self.assertEqual(len(original_rows), 2)
        self.assertEqual(len(translated_rows), 1)
        self.assertIn('This translated line is way longer than the configured limit', translated_rows[0])
        self.assertEqual(original_rows[0].split(',', 3)[1:3], translated_rows[0].split(',', 3)[1:3])
        self.assertNotIn('…', translated_rows[0])
        self.assertNotIn(r'\N', content)

    def test_ass_background_style_uses_configured_padding(self):
        self.style.background_enabled = True
        self.style.background_color = '#101820'
        self.style.background_opacity = 65
        self.style.background_padding_x = 22
        self.style.background_padding_y = 7
        self.style.background_height_percent = 100
        self.style.outline_width = 3
        self.style.shadow = 0
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'single.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            content = ass.read_text(encoding='utf-8-sig')
        style_line = next(line for line in content.splitlines() if line.startswith('Style: Default,'))
        fields = style_line.split(',')
        # BorderStyle=4 desenha uma única caixa para o evento inteiro (em vez de uma por linha),
        # evitando que o alpha semi-transparente "some" e escureça o fundo em legendas com
        # múltiplas linhas (libass issue #821). A cor/opacidade da caixa vem de overrides
        # \4c/\4a no texto do Dialogue, não mais do campo BackColour do estilo.
        self.assertEqual(fields[15], '4')
        self.assertEqual(fields[16], '3')
        self.assertIn('&H59', fields[6])
        dialogue_line = next(line for line in content.splitlines() if line.startswith('Dialogue:'))
        self.assertIn(r'\4c&H201810&', dialogue_line)
        self.assertIn(r'\4a&H59&', dialogue_line)
        self.assertIn(r'\xshad22', dialogue_line)
        self.assertIn(r'\yshad7', dialogue_line)
        # \yshad estende a caixa para cima/baixo do texto sem mover o MarginV (libass não
        # desloca o texto por causa do \shad de BorderStyle=4), então o MarginV emitido
        # precisa ser inflado pelo padding vertical para a BORDA da caixa (não o texto)
        # terminar no margin_bottom configurado, batendo com o preview (CSS `bottom`).
        self.assertEqual(int(fields[-2]), self.style.margin_bottom + 7)

    def test_ass_shadow_uses_angle_distance_on_shadow_layer(self):
        self.style.background_enabled = False
        self.style.shadow = 10
        self.style.shadow_angle = 0  # direita → xshad=10, yshad=0
        self.style.shadow_size = 0
        self.style.shadow_blur = 0
        self.style.shadow_opacity = 50
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'shadow.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            content = ass.read_text(encoding='utf-8-sig')
        self.assertIn('Style: DefaultShadow', content)
        dialogues = [line for line in content.splitlines() if line.startswith('Dialogue:')]
        self.assertIn('DefaultShadow', dialogues[0])
        self.assertIn(r'\1a&H80&', dialogues[0])
        self.assertIn(r'\1c&H000000&', dialogues[0])
        self.assertIn(r'\xshad10', dialogues[0])
        self.assertIn(r'\yshad0', dialogues[0])

    def test_ass_shadow_size_stacks_undeformed_copies_along_the_angle(self):
        self.style.background_enabled = False
        self.style.shadow = 6
        self.style.shadow_angle = 90  # baixo
        self.style.shadow_size = 4
        self.style.shadow_blur = 0
        self.style.shadow_opacity = 40
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'sized_shadow.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            content = ass.read_text(encoding='utf-8-sig')
        shadow_dialogues = [
            line for line in content.splitlines()
            if line.startswith('Dialogue:') and 'DefaultShadow' in line
        ]
        # "Tamanho" nunca usa \bord/\fscx (deformavam acentos e deslocavam a sombra); em vez
        # disso, empilha cópias nítidas (mesmo glifo) cada vez mais longe no mesmo ângulo —
        # a mesma técnica de múltiplos `text-shadow` do preview.
        self.assertGreater(len(shadow_dialogues), 1)
        for dialogue in shadow_dialogues:
            self.assertNotIn(r'\fscx', dialogue)
            self.assertNotIn(r'\fscy', dialogue)
            self.assertIn(r'\bord0', dialogue)
        self.assertIn(r'\xshad0', shadow_dialogues[0])
        self.assertIn(r'\yshad6', shadow_dialogues[0])
        last_yshad = float(re.search(r'\\yshad([\d.]+)', shadow_dialogues[-1]).group(1))
        self.assertGreater(last_yshad, 6)

    def test_ass_shadow_blur_only_when_requested(self):
        self.style.background_enabled = False
        self.style.shadow = 6
        self.style.shadow_angle = 90
        self.style.shadow_size = 0
        self.style.shadow_blur = 3
        self.style.shadow_opacity = 40
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'blur_shadow.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            content = ass.read_text(encoding='utf-8-sig')
        shadow_dialogues = [
            line for line in content.splitlines()
            if line.startswith('Dialogue:') and 'DefaultShadow' in line
        ]
        # Sem tamanho, é uma única cópia nítida com blur por cue (2 cues no fixture) —
        # sem \fscx e sem \bord.
        self.assertEqual(len(shadow_dialogues), 2)
        self.assertIn(r'\blur3', shadow_dialogues[0])
        self.assertNotIn(r'\fscx', shadow_dialogues[0])
        self.assertNotIn(r'\bord4', shadow_dialogues[0])

    def test_ass_background_with_shadow_emits_shadow_layer(self):
        self.style.background_enabled = True
        self.style.background_padding_x = 0
        self.style.background_padding_y = 0
        self.style.shadow = 4
        self.style.shadow_angle = 45
        self.style.shadow_opacity = 40
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'bg_shadow.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            content = ass.read_text(encoding='utf-8-sig')
        self.assertIn('Style: DefaultShadow', content)
        dialogues = [line for line in content.splitlines() if line.startswith('Dialogue:')]
        self.assertGreaterEqual(len(dialogues), 2)
        shadow_dialogue = next(row for row in dialogues if 'DefaultShadow' in row)
        self.assertIn(r'\1a&H99&', shadow_dialogue)
        self.assertIn(r'\1c&H000000&', shadow_dialogue)
        # 45° com distância 4 → ~2.83 em x e y
        self.assertIn(r'\xshad2.83', shadow_dialogue)
        self.assertIn(r'\yshad2.83', shadow_dialogue)

    def test_ass_background_draws_behind_shadow_which_draws_behind_text(self):
        # Se o fundo fosse desenhado por cima da sombra (ou na mesma camada do texto),
        # a caixa "engoliria" a sombra visualmente — regressão relatada pelo usuário.
        self.style.background_enabled = True
        self.style.background_padding_x = 6
        self.style.background_padding_y = 6
        self.style.background_height_percent = 100
        self.style.shadow = 4
        self.style.shadow_angle = 45
        self.style.shadow_opacity = 90
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'bg_behind_shadow.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            content = ass.read_text(encoding='utf-8-sig')
        # Altura 100% normalmente não precisaria de camada própria, mas com sombra ativa
        # precisa: senão a caixa embutida no evento do texto (camada mais alta) cobriria
        # a sombra por completo.
        self.assertIn('Style: DefaultBG', content)
        dialogues = [line for line in content.splitlines() if line.startswith('Dialogue:')]
        layer_by_role = {}
        for row in dialogues:
            layer = int(row.split(',')[0].split(':')[1])
            role = row.split(',')[3]
            layer_by_role.setdefault(role, layer)
        self.assertLess(layer_by_role['DefaultBG'], layer_by_role['DefaultShadow'])
        self.assertLess(layer_by_role['DefaultShadow'], layer_by_role['Default'])

    def test_ass_background_height_percent_uses_scaled_bg_layer(self):
        self.style.background_enabled = True
        self.style.background_padding_x = 0
        self.style.background_padding_y = 0
        self.style.background_height_percent = 70
        self.style.shadow = 0
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'bg_height.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            content = ass.read_text(encoding='utf-8-sig')
        self.assertIn('Style: DefaultBG', content)
        dialogues = [line for line in content.splitlines() if line.startswith('Dialogue:')]
        self.assertGreaterEqual(len(dialogues), 2)
        self.assertIn('DefaultBG', dialogues[0])
        self.assertIn(r'\fscy70', dialogues[0])
        self.assertIn(r'\1a&HFF&', dialogues[0])

    def test_ass_background_zero_padding_hugs_text(self):
        self.style.background_enabled = True
        self.style.background_padding_x = 0
        self.style.background_padding_y = 0
        self.style.background_height_percent = 100
        self.style.shadow = 0
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'tight.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            content = ass.read_text(encoding='utf-8-sig')
        dialogue_line = next(line for line in content.splitlines() if line.startswith('Dialogue:'))
        self.assertIn(r'\xshad0', dialogue_line)
        self.assertIn(r'\yshad0', dialogue_line)
        style_line = next(line for line in content.splitlines() if line.startswith('Style: Default,'))
        self.assertEqual(int(style_line.split(',')[-2]), self.style.margin_bottom)

    def test_ass_margin_v_ignores_padding_without_background(self):
        self.style.background_enabled = False
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'single.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            content = ass.read_text(encoding='utf-8-sig')
        style_line = next(line for line in content.splitlines() if line.startswith('Style: Default'))
        fields = style_line.split(',')
        self.assertEqual(int(fields[-2]), self.style.margin_bottom)

    def test_dual_ass_compacts_excessive_margin_between_subtitles(self):
        translated = SubtitleTrack.objects.create(job=self.job, language='en')
        SubtitleCue.objects.create(
            track=translated, cue_index=1, start_ms=1200, end_ms=4800,
            text='Hello church this is a long translated subtitle',
        )
        translated_style, _ = SubtitleStyle.objects.get_or_create(name='TesteTraduzida')
        translated_style.background_enabled = True
        translated_style.background_padding_y = 10
        translated_style.background_height_percent = 100
        translated_style.margin_bottom = 40
        translated_style.shadow = 0
        translated_style.save()
        self.style.background_enabled = False
        self.style.margin_bottom = 120
        self.style.shadow = 0
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'dual.ass'
            service.write_dual_ass(
                [translated, self.track], ass, self.style, 1920, 1080, 'pt',
                translated_style=translated_style,
            )
            content = ass.read_text(encoding='utf-8-sig')
        original_style_line = next(line for line in content.splitlines() if line.startswith('Style: Original,'))
        translated_style_line = next(line for line in content.splitlines() if line.startswith('Style: Translated,'))
        original_margin_v = int(original_style_line.split(',')[-2])
        translated_margin_v = int(translated_style_line.split(',')[-2])
        logical_original, logical_translated = SubtitleService._dual_style_margins(self.style, translated_style)
        # A margem inferior (tradução) é preservada; a outra é compactada logo acima.
        self.assertEqual(logical_original, 119)
        self.assertEqual(logical_translated, 40)
        self.assertEqual(original_margin_v, SubtitleService._ass_margin_v(self.style, 119))
        self.assertEqual(translated_margin_v, SubtitleService._ass_margin_v(translated_style, 40))

    def test_dual_ass_dialogues_use_pos_for_pixel_perfect_margins(self):
        translated = SubtitleTrack.objects.create(job=self.job, language='en')
        SubtitleCue.objects.create(
            track=translated, cue_index=1, start_ms=1200, end_ms=4800,
            text='Hello church',
        )
        translated_style, _ = SubtitleStyle.objects.get_or_create(name='TesteTradPos')
        translated_style.background_enabled = True
        translated_style.background_padding_y = 2
        translated_style.margin_bottom = 164
        translated_style.shadow = 0
        translated_style.save()
        self.style.background_enabled = True
        self.style.background_padding_y = 0
        self.style.margin_bottom = 90
        self.style.shadow = 0
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'dual_pos.ass'
            service.write_dual_ass(
                [translated, self.track], ass, self.style, 3840, 1200, 'pt',
                translated_style=translated_style,
            )
            content = ass.read_text(encoding='utf-8-sig')
        original_dialogue = next(
            line for line in content.splitlines()
            if line.startswith('Dialogue:') and ',Original,' in line and 'OriginalBG' not in line and 'OriginalShadow' not in line
        )
        translated_dialogue = next(
            line for line in content.splitlines()
            if line.startswith('Dialogue:') and ',Translated,' in line and 'TranslatedBG' not in line and 'TranslatedShadow' not in line
        )
        self.assertIn(r'{\an2\pos(1920,1110)}', original_dialogue)
        self.assertIn(r'{\an2\pos(1920,1049)}', translated_dialogue)

    def test_dual_ass_uses_separate_layers_to_avoid_collision_push(self):
        translated = SubtitleTrack.objects.create(job=self.job, language='en')
        SubtitleCue.objects.create(
            track=translated, cue_index=1, start_ms=1200, end_ms=4800,
            text='Hello church',
        )
        translated_style, _ = SubtitleStyle.objects.get_or_create(name='TesteTradLayer')
        translated_style.shadow = 0
        translated_style.save()
        self.style.shadow = 0
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'dual_layers.ass'
            service.write_dual_ass(
                [translated, self.track], ass, self.style, 1920, 1080, 'pt',
                translated_style=translated_style,
            )
            content = ass.read_text(encoding='utf-8-sig')
        original_layers = {
            int(line.split(',')[0].split(':')[1])
            for line in content.splitlines()
            if line.startswith('Dialogue:') and ',Original' in line
        }
        translated_layers = {
            int(line.split(',')[0].split(':')[1])
            for line in content.splitlines()
            if line.startswith('Dialogue:') and ',Translated' in line
        }
        self.assertTrue(all(layer < 10 for layer in original_layers))
        self.assertTrue(all(layer >= 10 for layer in translated_layers))

    def test_render_filters_use_subtitle_fonts_dir_when_available(self):
        preset = SimpleNamespace(width=3840, height=1200)
        filters = RenderService.build_video_filters(
            preset, '/tmp/subtitles.ass', VideoMetadata(),
        )
        ass_filter = next(item for item in filters if item.startswith('ass='))
        fonts_dir = RenderService.subtitle_fonts_dir()
        if fonts_dir.is_dir() and any(fonts_dir.glob('*.[ot]tf')):
            self.assertIn('fontsdir=', ass_filter)
        else:
            self.assertNotIn('fontsdir=', ass_filter)

    def test_ass_header_enables_scaled_border_and_shadow(self):
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'scaled.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            content = ass.read_text(encoding='utf-8-sig')
        self.assertIn('ScaledBorderAndShadow: yes', content)

    def test_render_play_res_prefers_preset_output_dimensions(self):
        preset = SimpleNamespace(width=1080, height=1920)
        metadata = VideoMetadata(width=3840, height=2160)
        width, height = RenderService.ass_play_res(preset, metadata)
        self.assertEqual((width, height), (1080, 1920))

    def test_ass_invalid_alignment_falls_back_to_bottom_center(self):
        self.style.alignment = 0
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'single.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            content = ass.read_text(encoding='utf-8-sig')
        style_line = next(line for line in content.splitlines() if line.startswith('Style: Default'))
        fields = style_line.split(',')
        self.assertEqual(fields[18], '2')

    def test_ass_font_weight_maps_to_bold_flag(self):
        self.style.font_weight = 400
        self.style.save()
        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'regular.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            regular_fields = next(
                line for line in ass.read_text(encoding='utf-8-sig').splitlines()
                if line.startswith('Style: Default')
            ).split(',')
        self.assertEqual(regular_fields[7], '0')

        self.style.font_weight = 700
        self.style.save()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'bold.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            bold_fields = next(
                line for line in ass.read_text(encoding='utf-8-sig').splitlines()
                if line.startswith('Style: Default')
            ).split(',')
        self.assertEqual(bold_fields[7], '-1')

    def test_ass_reflects_every_configured_style_parameter_together(self):
        # Golden test: combines font weight, alignment, colors, a scaled-down background,
        # and an angled/sized/blurred shadow at once, guaranteeing the render never drifts
        # from whatever the admin saved, even when several fields interact.
        self.style.font_weight = SubtitleStyle.FontWeight.SEMIBOLD
        self.style.alignment = SubtitleStyle.Alignment.TOP_RIGHT
        self.style.primary_color = '#112233'
        self.style.background_enabled = True
        self.style.background_color = '#445566'
        self.style.background_opacity = 55
        self.style.background_padding_x = 5
        self.style.background_padding_y = 3
        self.style.background_height_percent = 60
        self.style.outline_color = '#000000'
        self.style.outline_width = 2
        self.style.shadow = 6
        self.style.shadow_angle = 90
        self.style.shadow_size = 2
        self.style.shadow_blur = 1
        self.style.shadow_opacity = 40
        self.style.margin_bottom = 77
        self.style.save()

        service = SubtitleService()
        with tempfile.TemporaryDirectory() as directory:
            ass = Path(directory) / 'golden.ass'
            service.write_ass(self.track, ass, self.style, 1920, 1080)
            content = ass.read_text(encoding='utf-8-sig')

        main_style = next(line for line in content.splitlines() if line.startswith('Style: Default,'))
        shadow_style = next(line for line in content.splitlines() if line.startswith('Style: DefaultShadow,'))
        bg_style = next(line for line in content.splitlines() if line.startswith('Style: DefaultBG,'))
        main_fields = main_style.split(',')

        # Font weight -> Bold flag; alignment maps 1:1 to ASS numpad alignment.
        self.assertEqual(main_fields[7], '-1')
        self.assertEqual(main_fields[18], '9')
        # Primary color is BGR-swapped and fully opaque (text opacity isn't user-exposed).
        self.assertEqual(main_fields[3], '&H00332211')
        self.assertEqual(main_fields[5], '&H00000000')
        # Background scaled below 100% forces a dedicated BG layer, so MarginV is padded
        # on every layer by the saved background_padding_y on top of margin_bottom.
        for style_line in (main_style, shadow_style, bg_style):
            self.assertTrue(style_line.endswith(',80,1'), style_line)

        rows = [line for line in content.splitlines() if line.startswith('Dialogue:')]
        # 2 cues x (2 stacked shadow copies for shadow_size=2 + background + main) layers.
        self.assertEqual(len(rows), 8)
        shadow_rows = [row for row in rows if ',DefaultShadow,' in row]
        bg_row = next(row for row in rows if ',DefaultBG,' in row)
        main_row = next(row for row in rows if row.count(',Default,'))

        # Shadow: 40% opacity, angle 90° (straight down) at distance 6. "Tamanho" stacks
        # undeformed copies (never \bord/\fscx, which deform accents and shift position)
        # progressively further along the same angle; blur is only added because
        # shadow_blur > 0.
        self.assertEqual(len(shadow_rows), 4)  # 2 cues x 2 stacked copies
        base_shadow_row = shadow_rows[0]
        self.assertIn(r'\1a&H99&', base_shadow_row)
        self.assertIn(r'\1c&H000000&', base_shadow_row)
        self.assertNotIn(r'\fscx', base_shadow_row)
        self.assertIn(r'\bord0', base_shadow_row)
        self.assertIn(r'\blur1', base_shadow_row)
        self.assertIn(r'\xshad0', base_shadow_row)
        self.assertIn(r'\yshad6', base_shadow_row)

        # Background: 55% opacity, BGR-swapped box color, configured padding as extra
        # width/height, and fscy60 to hug the text at 60% of the default box height.
        self.assertIn(r'\4c&H665544&', bg_row)
        self.assertIn(r'\4a&H73&', bg_row)
        self.assertIn(r'\fscy60', bg_row)
        self.assertIn(r'\xshad5', bg_row)
        self.assertIn(r'\yshad3', bg_row)

        self.assertIn('Olá, igreja!', main_row)

    def test_pipeline_can_resolve_job_by_public_id(self):
        found = ExternalMediaPipeline._get_job(str(self.job.public_id))
        self.assertEqual(found.pk, self.job.pk)

    def test_translated_project_renders_one_video_with_two_subtitle_tracks(self):
        template = MediaTemplate.objects.create(
            name='Template traduzido', slug='template-traduzido', category=MediaTemplate.Category.TRANSLATION,
        )
        version = MediaTemplateVersion.objects.create(
            template=template, version=1, status=MediaTemplateVersion.Status.PUBLISHED,
            preset=self.preset, subtitle_style=self.style, original_language='pt',
            output_languages=['pt', 'en'],
            default_settings={'language_mode': 'translated', 'translated_language': 'en'},
        )
        ExternalMediaProject.objects.create(
            name='Projeto traduzido', template_version=version, created_by=self.member,
            render_job=self.job,
        )
        translated = SubtitleTrack.objects.create(job=self.job, language='en')
        SubtitleCue.objects.create(
            track=translated, cue_index=1, start_ms=1200, end_ms=4800, text='Hello, church!',
        )
        pipeline = ExternalMediaPipeline()
        pipeline.storage = Mock()
        pipeline.renderer = Mock()
        pipeline.quality = Mock()
        pipeline.quality.validate_media.return_value = Mock(metrics={'duration_ms': 5000})
        pipeline.renderer.render_tracks.side_effect = lambda *args: Path(args[2]).write_bytes(b'video')
        pipeline.renderer.render.side_effect = AssertionError('single-language render should not be used')

        pipeline.render_outputs(self.job.pk)

        pipeline.renderer.render_tracks.assert_called_once()
        rendered_tracks = pipeline.renderer.render_tracks.call_args.args[1]
        self.assertEqual([track.language for track in rendered_tracks], ['pt', 'en'])
        video_assets = [
            call.args
            for call in pipeline.storage.save_asset.call_args_list
            if call.args[1] == MediaAsset.Kind.VIDEO
        ]
        self.assertEqual(len(video_assets), 1)
        self.assertEqual(video_assets[0][2], 'pt')

    def test_save_source_track_replaces_old_cues_without_unique_conflict(self):
        service = ExternalMediaPipeline()
        segments = [
            TranscriptionSegment(start_ms=0, end_ms=1000, text='Primeiro bloco'),
            TranscriptionSegment(start_ms=1100, end_ms=2200, text='Segundo bloco'),
        ]
        service._save_source_track(self.job, segments)
        track = self.job.subtitle_tracks.get(language='pt')
        track.cues.all().delete()
        self.assertEqual(SubtitleCue.all_objects.filter(track=track).count(), 2)
        updated = [
            TranscriptionSegment(start_ms=0, end_ms=900, text='Bloco atualizado'),
        ]
        track = service._save_source_track(self.job, updated)
        cues = list(track.cues.order_by('cue_index'))
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0].cue_index, 1)
        self.assertEqual(cues[0].text, 'Bloco atualizado')
        self.assertEqual(SubtitleCue.all_objects.filter(track=track).count(), 1)


class ExternalMediaProjectTests(ExternalMediaFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        self.template = MediaTemplate.objects.create(
            name='Template de teste', slug='template-de-teste', category=MediaTemplate.Category.TRANSLATION,
        )
        self.version = MediaTemplateVersion.objects.create(
            template=self.template, version=1, status=MediaTemplateVersion.Status.PUBLISHED,
            preset=self.preset, subtitle_style=self.style, output_languages=['pt', 'en'],
        )
        self.block = MediaTemplateBlock.objects.create(
            version=self.version, key='video', name='Vídeo', order=1,
            is_required=True, min_occurrences=1, max_occurrences=1,
        )
        MediaTemplatePlugin.objects.create(
            version=self.version, code=MediaTemplatePlugin.Code.SUBTITLE_PT, order=1,
        )
        MediaTemplatePlugin.objects.create(
            version=self.version, code=MediaTemplatePlugin.Code.TRANSLATION_EN, order=2,
        )
        self.client.force_login(self.user)

    def make_project(self):
        return ExternalMediaProject.objects.create(
            name='Projeto de agosto', template_version=self.version, created_by=self.member,
        )

    def test_dashboard_orders_active_projects_before_errors_and_finished(self):
        def project(name, status):
            return ExternalMediaProject.objects.create(
                name=name, status=status, template_version=self.version, created_by=self.member,
            )

        older_active = project('Ativo antigo', ExternalMediaProject.Status.DRAFT)
        finished = project('Finalizado', ExternalMediaProject.Status.FINISHED)
        error = project('Erro', ExternalMediaProject.Status.ERROR)
        newer_active = project('Ativo recente', ExternalMediaProject.Status.AWAITING_REVIEW)

        response = self.client.get(reverse('external_media_dashboard'))

        self.assertEqual(
            list(response.context['projects']),
            [newer_active, older_active, error, finished],
        )

    def test_dashboard_open_uses_editor_only_for_projects_awaiting_review(self):
        review = self.make_project()
        review.status = ExternalMediaProject.Status.AWAITING_REVIEW
        review.save(update_fields=['status'])
        draft = ExternalMediaProject.objects.create(
            name='Rascunho', template_version=self.version, created_by=self.member,
            status=ExternalMediaProject.Status.DRAFT,
        )
        response = self.client.get(reverse('external_media_dashboard'))
        preview = reverse('external_media_project_preview', args=[review.public_id])
        detail = reverse('external_media_project_detail', args=[draft.public_id])
        self.assertContains(response, f'href="{preview}" aria-label="Abrir projeto')
        self.assertContains(response, f'href="{detail}" aria-label="Abrir projeto')

    def test_dashboard_status_tabs_filter_actual_project_states(self):
        draft = self.make_project()
        review = ExternalMediaProject.objects.create(
            name='Em revisão', template_version=self.version, created_by=self.member,
            status=ExternalMediaProject.Status.AWAITING_REVIEW,
        )
        finished = ExternalMediaProject.objects.create(
            name='Concluído', template_version=self.version, created_by=self.member,
            status=ExternalMediaProject.Status.FINISHED,
        )
        for status, expected in [('preparation', draft), ('review', review), ('finished', finished)]:
            with self.subTest(status=status):
                response = self.client.get(reverse('external_media_dashboard'), {'status': status})
                self.assertEqual(list(response.context['projects']), [expected])

    def test_project_explains_why_generate_is_blocked_even_with_uploaded_video(self):
        project = self.make_project()
        ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='take.mp4',
            file=SimpleUploadedFile('take.mp4', b'video'),
        )
        self.version.lut_file.name = 'missing-template-grade.cube'
        self.version.save(update_fields=['lut_file'])
        url = reverse('external_media_project_detail', args=[project.public_id])
        response = self.client.get(url)
        self.assertContains(response, 'take.mp4')
        self.assertContains(response, 'O arquivo LUT do template não está disponível.')
        self.assertContains(response, 'aria-describedby="project-validation-errors"')
        self.version.lut_file = ''
        self.version.save(update_fields=['lut_file'])
        response = self.client.get(url)
        self.assertNotContains(response, 'id="project-validation-errors"')
        self.assertContains(response, 'Gerar vídeo')

    def make_default_scene(self, key, order):
        block = MediaTemplateBlock.objects.create(
            version=self.version, key=key, name=key, order=order,
            default_video=SimpleUploadedFile(f'{key}.mp4', b'default-video'),
        )
        self.addCleanup(block.default_video.delete, save=False)
        return block

    def test_reorder_visible_scenes_preserves_hidden_default_scenes(self):
        project = self.make_project()
        opening = self.make_default_scene('opening', 0)
        closing = self.make_default_scene('closing', 2)
        custom = ProjectCustomBlock.objects.create(project=project, name='Extra', position=1)
        template_media = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='template.mp4',
            file=SimpleUploadedFile('template.mp4', b'template'),
        )
        custom_media = ProjectBlockMedia.objects.create(
            project=project, custom_block=custom, position=1, original_filename='custom.mp4',
            file=SimpleUploadedFile('custom.mp4', b'custom'),
        )
        original_order = [f't-{opening.pk}', f't-{self.block.pk}', f'c-{custom.pk}', f't-{closing.pk}']
        project.configuration = {'block_order': original_order, 'other_setting': True}
        project.save(update_fields=['configuration', 'update_at'])
        detail_url = reverse('external_media_project_detail', args=[project.public_id])
        page = self.client.get(detail_url)
        self.assertEqual([item['definition'].pk for item in page.context['blocks']], [self.block.pk, custom.pk])

        response = self.client.post(
            reverse('external_media_project_custom_block_reorder', args=[project.public_id]),
            {'item_ids[]': [f'c-{custom.pk}', f't-{self.block.pk}']},
        )

        self.assertEqual(response.status_code, 200)
        project.refresh_from_db()
        expected = [f't-{opening.pk}', f'c-{custom.pk}', f't-{self.block.pk}', f't-{closing.pk}']
        self.assertEqual(project.configuration, {'block_order': expected, 'other_setting': True})
        page = self.client.get(detail_url)
        self.assertEqual([item['definition'].pk for item in page.context['blocks']], [custom.pk, self.block.pk])
        manifest = SourceManifestBuilder.build(project)
        self.assertEqual(
            [item['id'] for item in manifest['sources']],
            [f'template-default-{opening.pk}', f'project-media-{custom_media.pk}',
             f'project-media-{template_media.pk}', f'template-default-{closing.pk}'],
        )

    def test_reorder_visible_scenes_without_previous_order_keeps_default_slots(self):
        project = self.make_project()
        opening = self.make_default_scene('opening', 0)
        custom = ProjectCustomBlock.objects.create(project=project, name='Extra', position=1)

        response = self.client.post(
            reverse('external_media_project_custom_block_reorder', args=[project.public_id]),
            {'item_ids[]': [f'c-{custom.pk}', f't-{self.block.pk}']},
        )

        self.assertEqual(response.status_code, 200)
        project.refresh_from_db()
        self.assertEqual(project.configuration['block_order'], [f't-{opening.pk}', f'c-{custom.pk}', f't-{self.block.pk}'])

    def test_reorder_still_accepts_the_complete_scene_list(self):
        project = self.make_project()
        custom = ProjectCustomBlock.objects.create(project=project, name='Extra', position=1)
        url = reverse('external_media_project_custom_block_reorder', args=[project.public_id])
        order = [f'c-{custom.pk}', f't-{self.block.pk}']
        response = self.client.post(url, {'item_ids[]': order})
        self.assertEqual(response.status_code, 200)
        project.refresh_from_db()
        self.assertEqual(project.configuration['block_order'], order)

        opening = self.make_default_scene('opening', 0)
        order = [f't-{self.block.pk}', f't-{opening.pk}', f'c-{custom.pk}']
        response = self.client.post(url, {'item_ids[]': order})
        self.assertEqual(response.status_code, 200)
        project.refresh_from_db()
        self.assertEqual(project.configuration['block_order'], order)

    def test_reorder_requires_default_scenes_whose_files_are_missing(self):
        project = self.make_project()
        missing = MediaTemplateBlock.objects.create(
            version=self.version, key='missing', name='Missing', order=2,
            default_video='missing/default.mp4',
        )
        url = reverse('external_media_project_custom_block_reorder', args=[project.public_id])
        response = self.client.post(url, {'item_ids[]': [f't-{self.block.pk}']})
        self.assertEqual(response.status_code, 400)
        order = [f't-{missing.pk}', f't-{self.block.pk}']
        response = self.client.post(url, {'item_ids[]': order})
        self.assertEqual(response.status_code, 200)
        project.refresh_from_db()
        self.assertEqual(project.configuration['block_order'], order)

    def test_reorder_rejects_invalid_or_incomplete_visible_scene_lists(self):
        project = self.make_project()
        self.make_default_scene('opening', 0)
        custom = ProjectCustomBlock.objects.create(project=project, name='Extra', position=1)
        url = reverse('external_media_project_custom_block_reorder', args=[project.public_id])
        invalid_orders = [
            [], [f'c-{custom.pk}'], [f't-{self.block.pk}'],
            [f't-{self.block.pk}', f'c-{custom.pk}', f'c-{custom.pk}'],
            [f't-{self.block.pk}', f'c-{custom.pk}', 'c-999999'],
        ]
        for order in invalid_orders:
            with self.subTest(order=order):
                response = self.client.post(url, {'item_ids[]': order})
                self.assertEqual(response.status_code, 400)
                project.refresh_from_db()
                self.assertNotIn('block_order', project.configuration or {})

    def test_source_manifest_resolves_custom_blocks_and_configured_order(self):
        project = self.make_project()
        custom = ProjectCustomBlock.objects.create(project=project, name='Extra', position=2)
        template_media = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='template.mov',
            file=SimpleUploadedFile('template.mov', b'template'), trim_start_ms=120, trim_end_ms=900,
        )
        custom_media = ProjectBlockMedia.objects.create(
            project=project, custom_block=custom, position=1, original_filename='custom.mov',
            file=SimpleUploadedFile('custom.mov', b'custom'),
        )
        project.configuration = {'block_order': [f'c-{custom.pk}', f't-{self.block.pk}']}
        project.save(update_fields=['configuration', 'update_at'])

        manifest = SourceManifestBuilder.build(project)

        self.assertEqual([item['id'] for item in manifest['sources']], [
            f'project-media-{custom_media.pk}', f'project-media-{template_media.pk}',
        ])
        self.assertEqual(manifest['sources'][1]['trim'], {'start_ms': 120, 'end_ms': 900})
        self.assertEqual(manifest['sources'][0]['block_type'], 'custom')
        self.assertEqual(
            [source.asset_id for source in InternalTimelineBuilder()._sources(project)],
            [f'project-media-{custom_media.pk}', f'project-media-{template_media.pk}'],
        )

    def test_source_manifest_preserves_extra_cameras_without_rendering_them_sequentially(self):
        project = self.make_project()
        primary = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, camera_order=1,
            camera_role=ProjectBlockMedia.CameraRole.PRIMARY,
            camera_label='Câmera aberta', original_filename='wide.mov',
            file=SimpleUploadedFile('wide.mov', b'wide'),
        )
        extra = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, camera_order=2,
            camera_role=ProjectBlockMedia.CameraRole.SECONDARY,
            camera_label='Convidada', camera_hint=ProjectBlockMedia.CameraHint.SPEAKER_B,
            original_filename='guest.mov', file=SimpleUploadedFile('guest.mov', b'guest'),
        )

        manifest = SourceManifestBuilder.build(project)

        self.assertEqual(len(manifest['sources']), 2)
        self.assertEqual(manifest['multicam_groups'][0]['reference_source_id'], f'project-media-{primary.pk}')
        self.assertEqual(manifest['multicam_groups'][0]['source_ids'], [
            f'project-media-{primary.pk}', f'project-media-{extra.pk}',
        ])
        self.assertFalse(manifest['sources'][1]['metadata']['render_enabled'])
        self.assertEqual(
            [source.asset_id for source in InternalTimelineBuilder()._sources(project)],
            [f'project-media-{primary.pk}'],
        )

    def test_decision_snapshot_maps_speech_cuts_back_after_background_voice(self):
        project = self.make_project()
        project.configuration = {
            'background_voice_plan': {'duration_ms': 1000, 'cuts': [{'start_ms': 100, 'end_ms': 200, 'kind': 'background_voice'}]},
            'speech_edit_plan': {'duration_ms': 900, 'cuts': [{'start_ms': 250, 'end_ms': 350, 'kind': 'silence'}]},
        }
        snapshot = EditDecisionSetBuilder.build(project, SourceManifestBuilder.build(project))
        cuts = [item for item in snapshot['operations'] if item['type'] == 'remove_segment']

        self.assertEqual([(item['source_in_ms'], item['source_out_ms']) for item in cuts], [(100, 200), (350, 450)])

    def test_decision_snapshot_marks_off_context_cuts_disabled_by_default(self):
        project = self.make_project()
        project.configuration = {
            'off_context_plan': {
                'duration_ms': 1000,
                'cuts': [
                    {'start_ms': 100, 'end_ms': 200, 'kind': 'off_context', 'label': 'Possível erro de fala: teste'},
                ],
            },
        }
        snapshot = EditDecisionSetBuilder.build(project, SourceManifestBuilder.build(project))
        off_context_ops = [item for item in snapshot['operations'] if item['producer'] == 'off_context_detection']

        self.assertEqual(len(off_context_ops), 1)
        operation = off_context_ops[0]
        self.assertEqual(operation['type'], 'remove_segment')
        self.assertEqual((operation['source_in_ms'], operation['source_out_ms']), (100, 200))
        # A suggestion must never cut anything until a member explicitly approves it.
        self.assertFalse(operation['enabled'])
        self.assertIsNone(operation['confidence'])
        self.assertIn('Possível erro de fala', operation['reason'])

    def test_preview_compose_resolves_which_take_a_master_timeline_cut_belongs_to(self):
        # remove_segment/audio_noise_reduction decisions are recorded against the
        # virtual 'project-master' timeline. The review screen needs to trace
        # each one back to the actual take so clicking it on the timeline only
        # shows the adjustments that belong to that take.
        project = self.make_project()
        second_block = MediaTemplateBlock.objects.create(
            version=self.version, key='segundo', name='Segundo', order=2,
            is_required=True, min_occurrences=1, max_occurrences=1,
        )
        first_media = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='first.mov',
            file=SimpleUploadedFile('first.mov', b'first'), duration_ms=5000,
        )
        second_media = ProjectBlockMedia.objects.create(
            project=project, block=second_block, position=1, original_filename='second.mov',
            file=SimpleUploadedFile('second.mov', b'second'), duration_ms=5000,
        )
        # Positioned at 6000-6500ms in the pre-cut master clock, i.e. inside the
        # second take's 5000-10000ms span.
        project.configuration = {
            'speech_edit_plan': {'duration_ms': 10000, 'cuts': [{'start_ms': 6000, 'end_ms': 6500, 'kind': 'silence'}]},
            'noise_reduction_decisions': [{
                'start_ms': 500, 'end_ms': 900, 'kind': 'background_noise', 'confidence': 0.4,
            }],
        }
        project.save(update_fields=['configuration', 'update_at'])

        revision = TimelineRevisionService.ensure_initial(project, self.member)
        operations = revision.timeline['decisions']
        cut = next(item for item in operations if item['type'] == 'remove_segment')
        noise = next(item for item in operations if item['type'] == 'audio_noise_reduction')

        self.assertEqual(cut['source_id'], 'project-master')
        self.assertEqual(cut['related_source_id'], f'project-media-{second_media.pk}')
        self.assertEqual(noise['related_source_id'], f'project-media-{first_media.pk}')

    def test_preview_revision_restores_an_automatic_cut_without_reanalysis(self):
        project = self.make_project()
        media = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='take.mov',
            file=SimpleUploadedFile('take.mov', b'video'), duration_ms=10_000,
        )
        manifest = SourceManifestBuilder.build(project)
        decisions = {
            'schema': 'connect.edit_decisions.v1',
            'operations': [{
                'id': 'speech-edit-1', 'type': 'remove_segment', 'source_id': 'project-master',
                'source_in_ms': 2000, 'source_out_ms': 3000, 'reason': 'silence',
                'metadata': {'kind': 'silence'}, 'enabled': True,
            }],
        }
        project.configuration = {'source_manifest': manifest, 'edit_decision_set': decisions}
        job = self.make_job()
        job.processing_project = project
        job.save(update_fields=['processing_project', 'update_at'])
        project.render_job = job
        project.save(update_fields=['configuration', 'render_job', 'update_at'])
        track = SubtitleTrack.objects.create(job=job, language='pt', is_source=True)
        cue = SubtitleCue.objects.create(
            track=track, cue_index=1, start_ms=4000, end_ms=5000, text='Depois do corte',
        )

        initial = TimelineRevisionService.ensure_initial(project, self.member)
        restored = TimelineRevisionService.mutate_decision(
            project, self.member, 'speech-edit-1', False,
        )

        self.assertEqual(initial.revision, 1)
        self.assertEqual(restored.revision, 2)
        self.assertEqual(initial.timeline['sequence']['duration_ms'], 9000)
        self.assertEqual(restored.timeline['sequence']['duration_ms'], 10000)
        self.assertFalse(restored.edit_decision_set['operations'][0]['enabled'])
        cue.refresh_from_db()
        self.assertEqual((cue.start_ms, cue.end_ms), (5000, 6000))
        project.refresh_from_db()
        self.assertTrue(project.preview_dirty)
        self.assertTrue(project.final_render_outdated)
        self.assertEqual(PreviewSession.objects.get(project=project).undo_stack, [initial.pk])
        TimelineRevisionService.navigate_history(project, self.member, 'undo')
        cue.refresh_from_db()
        self.assertEqual((cue.start_ms, cue.end_ms), (4000, 5000))
        self.assertEqual(
            TimelineRevisionService.history_state(project, self.member),
            {'can_undo': False, 'can_redo': True},
        )
        TimelineRevisionService.navigate_history(project, self.member, 'redo')
        cue.refresh_from_db()
        self.assertEqual((cue.start_ms, cue.end_ms), (5000, 6000))
        self.assertEqual(
            TimelineRevisionService.history_state(project, self.member),
            {'can_undo': True, 'can_redo': False},
        )
        media.delete(force_policy=HARD_DELETE)

    def test_manual_cut_shifts_preview_captions_exactly_once(self):
        project = self.make_project()
        media = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='take.mov',
            file=SimpleUploadedFile('take.mov', b'video'), duration_ms=10_000,
        )
        manifest = SourceManifestBuilder.build(project)
        project.configuration = {
            'source_manifest': manifest,
            'edit_decision_set': {'schema': 'connect.edit_decisions.v1', 'operations': []},
        }
        job = self.make_job()
        job.processing_project = project
        job.save(update_fields=['processing_project', 'update_at'])
        project.render_job = job
        project.save(update_fields=['configuration', 'render_job', 'update_at'])
        track = SubtitleTrack.objects.create(job=job, language='pt', is_source=True)
        cue = SubtitleCue.objects.create(
            track=track, cue_index=1, start_ms=6000, end_ms=7000, text='Depois do corte',
        )

        initial = TimelineRevisionService.ensure_initial(project, self.member)
        revision = TimelineRevisionService.create_manual_cut(
            project, self.member, 2000, 3000,
        )

        cue.refresh_from_db()
        self.assertEqual(initial.timeline['captions'][0]['start_ms'], 6000)
        self.assertEqual(initial.timeline['caption_clock'], 'edited')
        self.assertEqual((cue.start_ms, cue.end_ms), (5000, 6000))
        self.assertEqual(revision.timeline['sequence']['duration_ms'], 9000)
        self.assertEqual(
            (revision.timeline['captions'][0]['start_ms'], revision.timeline['captions'][0]['end_ms']),
            (5000, 6000),
        )
        media.delete(force_policy=HARD_DELETE)

    def test_restoring_manual_cut_recovers_speech_used_to_duck_music(self):
        project = self.make_project()
        ProjectBlockMedia.objects.create(
            project=project, block=self.block, original_filename='take.mov',
            file=SimpleUploadedFile('take.mov', b'video'), duration_ms=10000,
        )
        project.render_job = self.make_job()
        project.save(update_fields=['render_job'])
        track = SubtitleTrack.objects.create(job=project.render_job, language='pt', is_source=True)
        speech = SubtitleCue.objects.create(
            track=track, cue_index=1, start_ms=2100, end_ms=2800, text='Fala restaurada',
        )
        TimelineRevisionService.ensure_initial(project, self.member)
        cut = TimelineRevisionService.create_manual_cut(project, self.member, 2000, 3000)
        self.assertFalse(cut.timeline['captions'])

        decision = next(item for item in cut.edit_decision_set['operations'] if item['type'] == 'remove_segment')
        restored = TimelineRevisionService.mutate_decision(project, self.member, decision['id'], False)
        self.assertEqual([(item['id'], item['start_ms'], item['end_ms']) for item in restored.timeline['captions']],
                         [(speech.pk, 2100, 2800)])
        speech.refresh_from_db()
        self.assertIsNone(speech.deleted)

    def test_preview_subtitle_timing_and_delete_are_undoable(self):
        project = self.make_project()
        media = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='take.mov',
            file=SimpleUploadedFile('take.mov', b'video'), duration_ms=10_000,
        )
        project.configuration = {
            'source_manifest': SourceManifestBuilder.build(project),
            'edit_decision_set': {'schema': 'connect.edit_decisions.v1', 'operations': []},
        }
        job = self.make_job()
        job.processing_project = project
        job.save(update_fields=['processing_project', 'update_at'])
        project.render_job = job
        project.save(update_fields=['configuration', 'render_job', 'update_at'])
        track = SubtitleTrack.objects.create(job=job, language='pt', is_source=True)
        cue = SubtitleCue.objects.create(
            track=track, cue_index=1, start_ms=1000, end_ms=2000, text='Legenda editável',
        )

        TimelineRevisionService.ensure_initial(project, self.member)
        moved = TimelineRevisionService.update_subtitle(
            project, self.member, cue.pk, start_ms=1500, end_ms=2600,
        )
        cue.refresh_from_db()
        self.assertEqual((cue.start_ms, cue.end_ms), (1500, 2600))
        self.assertEqual(
            (moved.timeline['captions'][0]['start_ms'], moved.timeline['captions'][0]['end_ms']),
            (1500, 2600),
        )

        other_cue = SubtitleCue.objects.create(
            track=track, cue_index=2, start_ms=3000, end_ms=4000, text='Outra legenda',
        )
        with self.assertRaisesMessage(ValueError, 'As legendas da mesma faixa não podem se sobrepor.'):
            TimelineRevisionService.update_subtitle(
                project, self.member, cue.pk, start_ms=2500, end_ms=3500,
            )
        cue.refresh_from_db()
        self.assertEqual((cue.start_ms, cue.end_ms), (1500, 2600))
        other_cue.delete()

        removed = TimelineRevisionService.update_subtitle(project, self.member, cue.pk, delete=True)
        self.assertEqual(removed.timeline['captions'], [])
        self.assertFalse(SubtitleCue.objects.filter(pk=cue.pk).exists())

        TimelineRevisionService.navigate_history(project, self.member, 'undo')
        restored = SubtitleCue.objects.get(pk=cue.pk)
        self.assertEqual((restored.start_ms, restored.end_ms), (1500, 2600))
        TimelineRevisionService.navigate_history(project, self.member, 'redo')
        self.assertFalse(SubtitleCue.objects.filter(pk=cue.pk).exists())
        media.delete(force_policy=HARD_DELETE)

    def test_manual_cut_trims_or_removes_captions_linked_to_removed_video(self):
        project = self.make_project()
        media = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='take.mov',
            file=SimpleUploadedFile('take.mov', b'video'), duration_ms=10_000,
        )
        project.configuration = {
            'source_manifest': SourceManifestBuilder.build(project),
            'edit_decision_set': {'schema': 'connect.edit_decisions.v1', 'operations': []},
        }
        job = self.make_job()
        job.processing_project = project
        job.save(update_fields=['processing_project', 'update_at'])
        project.render_job = job
        project.save(update_fields=['configuration', 'render_job', 'update_at'])
        cues = {}
        for language, start, end, text in (
            ('pt', 1500, 2500, 'Começa antes do corte'),
            ('en', 2200, 2800, 'Inteira no corte'),
            ('es', 2500, 3600, 'Termina depois do corte'),
            ('fr', 1500, 3500, 'Atravessa o corte'),
        ):
            track = SubtitleTrack.objects.create(job=job, language=language, is_source=language == 'pt')
            cues[language] = SubtitleCue.objects.create(
                track=track, cue_index=1, start_ms=start, end_ms=end, text=text,
            )

        TimelineRevisionService.ensure_initial(project, self.member)
        revision = TimelineRevisionService.create_manual_cut(project, self.member, 2000, 3000)

        self.assertEqual(
            (SubtitleCue.objects.get(pk=cues['pt'].pk).start_ms, SubtitleCue.objects.get(pk=cues['pt'].pk).end_ms),
            (1500, 2000),
        )
        self.assertFalse(SubtitleCue.objects.filter(pk=cues['en'].pk).exists())
        self.assertIsNotNone(SubtitleCue.all_objects.get(pk=cues['en'].pk).deleted)
        self.assertEqual(
            (SubtitleCue.objects.get(pk=cues['es'].pk).start_ms, SubtitleCue.objects.get(pk=cues['es'].pk).end_ms),
            (2000, 2600),
        )
        self.assertEqual(
            (SubtitleCue.objects.get(pk=cues['fr'].pk).start_ms, SubtitleCue.objects.get(pk=cues['fr'].pk).end_ms),
            (1500, 2500),
        )
        self.assertEqual({cue['language'] for cue in revision.timeline['captions']}, {'pt', 'es', 'fr'})

        TimelineRevisionService.navigate_history(project, self.member, 'undo')
        self.assertEqual(
            (SubtitleCue.objects.get(pk=cues['en'].pk).start_ms, SubtitleCue.objects.get(pk=cues['en'].pk).end_ms),
            (2200, 2800),
        )
        TimelineRevisionService.navigate_history(project, self.member, 'redo')
        self.assertFalse(SubtitleCue.objects.filter(pk=cues['en'].pk).exists())
        media.delete(force_policy=HARD_DELETE)

    def test_video_split_after_a_cut_uses_the_original_master_clock(self):
        project = self.make_project()
        media = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='take.mov',
            file=SimpleUploadedFile('take.mov', b'video'), duration_ms=10_000,
        )
        manifest = SourceManifestBuilder.build(project)
        project.configuration = {
            'source_manifest': manifest,
            'edit_decision_set': {'schema': 'connect.edit_decisions.v1', 'operations': [{
                'id': 'existing-cut', 'type': 'remove_segment', 'source_id': 'project-master',
                'source_in_ms': 2000, 'source_out_ms': 3000, 'enabled': True,
            }]},
        }
        project.save(update_fields=['configuration', 'update_at'])

        TimelineRevisionService.ensure_initial(project, self.member)
        revision = TimelineRevisionService.create_video_split(project, self.member, 9500)

        self.assertEqual(revision.edit_decision_set['video_splits_ms'], [9500])
        self.assertEqual(
            [(clip['master_in_ms'], clip['master_out_ms']) for clip in revision.timeline['clips']],
            [(0, 2000), (3000, 9500), (9500, 10_000)],
        )
        self.assertEqual(
            [(clip['timeline_in_ms'], clip['timeline_out_ms']) for clip in revision.timeline['clips']],
            [(0, 2000), (2000, 8500), (8500, 9000)],
        )
        media.delete(force_policy=HARD_DELETE)

    def test_zoom_after_video_split_is_scoped_to_the_selected_take(self):
        project = self.make_project()
        media = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='take.mov',
            file=SimpleUploadedFile('take.mov', b'video'), duration_ms=10_000,
        )
        manifest = SourceManifestBuilder.build(project)
        source_id = manifest['sources'][0]['id']
        project.configuration = {
            'source_manifest': manifest,
            'edit_decision_set': {
                'schema': 'connect.edit_decisions.v1',
                'operations': [{
                    'id': 'base-reframe', 'type': 'reframe', 'source_id': source_id,
                    'enabled': True, 'origin': 'AUTO', 'metadata': {},
                }],
            },
        }
        project.save(update_fields=['configuration', 'update_at'])

        TimelineRevisionService.ensure_initial(project, self.member)
        TimelineRevisionService.create_video_split(project, self.member, 5000)
        first = TimelineRevisionService.update_transform(project, self.member, 'base-reframe', {
            'scale': 1.35, 'x': -.2, 'y': .1,
            'segment_start_ms': 0, 'segment_end_ms': 5000,
        })

        operations = first.edit_decision_set['operations']
        base = next(item for item in operations if item['id'] == 'base-reframe')
        scoped = [item for item in operations if item['id'].startswith('reframe-segment-')]
        self.assertNotIn('manual_transform', base.get('metadata') or {})
        self.assertEqual(len(scoped), 1)
        self.assertEqual(
            (scoped[0]['metadata']['segment_start_ms'], scoped[0]['metadata']['segment_end_ms']),
            (0, 5000),
        )
        self.assertEqual(scoped[0]['metadata']['manual_transform']['scale'], 1.35)
        self.assertEqual(len(first.timeline['clips']), 2)
        self.assertEqual(first.timeline['clips'][0]['effects'][0]['scale'], 1.35)
        self.assertEqual(first.timeline['clips'][1]['effects'], [])

        second = TimelineRevisionService.update_transform(project, self.member, 'base-reframe', {
            'scale': 1.1, 'x': .15, 'y': 0,
            'segment_start_ms': 5000, 'segment_end_ms': 10_000,
        })
        scoped = sorted(
            (
                item for item in second.edit_decision_set['operations']
                if item['id'].startswith('reframe-segment-')
            ),
            key=lambda item: item['metadata']['segment_start_ms'],
        )
        self.assertEqual(len(scoped), 2)
        self.assertEqual([item['metadata']['manual_transform']['scale'] for item in scoped], [1.35, 1.1])
        self.assertEqual(
            [clip['effects'][0]['scale'] for clip in second.timeline['clips']],
            [1.35, 1.1],
        )

        restored = TimelineRevisionService.update_transform(project, self.member, scoped[0]['id'], {
            'restore_original': True,
            'segment_start_ms': 0, 'segment_end_ms': 5000,
        })
        self.assertEqual(restored.timeline['clips'][0]['effects'], [])
        self.assertEqual(restored.timeline['clips'][1]['effects'][0]['scale'], 1.1)
        media.delete(force_policy=HARD_DELETE)

    def test_each_of_many_video_takes_keeps_its_own_transform(self):
        project = self.make_project()
        media = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='take.mov',
            file=SimpleUploadedFile('take.mov', b'video'), duration_ms=20_000,
        )
        manifest = SourceManifestBuilder.build(project)
        source_id = manifest['sources'][0]['id']
        project.configuration = {
            'source_manifest': manifest,
            'edit_decision_set': {'schema': 'connect.edit_decisions.v1', 'operations': [{
                'id': 'base-reframe', 'type': 'reframe', 'source_id': source_id,
                'enabled': True, 'origin': 'AUTO', 'metadata': {},
            }]},
        }
        project.save(update_fields=['configuration', 'update_at'])

        TimelineRevisionService.ensure_initial(project, self.member)
        TimelineRevisionService.create_video_split(project, self.member, 4_000)
        TimelineRevisionService.create_video_split(project, self.member, 8_000)
        TimelineRevisionService.create_video_split(project, self.member, 12_000)
        TimelineRevisionService.create_video_split(project, self.member, 16_000)
        revision = None
        for start, end, scale in (
            (0, 4_000, 1.12), (4_000, 8_000, 1.28), (8_000, 12_000, 1.46),
            (12_000, 16_000, 1.61), (16_000, 20_000, 1.79),
        ):
            revision = TimelineRevisionService.update_transform(project, self.member, 'base-reframe', {
                'scale': scale, 'x': 0, 'y': 0,
                'segment_start_ms': start, 'segment_end_ms': end,
            })

        self.assertEqual(
            [(clip['master_in_ms'], clip['master_out_ms']) for clip in revision.timeline['clips']],
            [(0, 4_000), (4_000, 8_000), (8_000, 12_000), (12_000, 16_000), (16_000, 20_000)],
        )
        self.assertEqual(
            [clip['effects'][0]['scale'] for clip in revision.timeline['clips']],
            [1.12, 1.28, 1.46, 1.61, 1.79],
        )
        media.delete(force_policy=HARD_DELETE)

    def test_legacy_preview_revision_uses_current_edited_caption_clock(self):
        project = self.make_project()
        job = self.make_job()
        job.processing_project = project
        job.save(update_fields=['processing_project', 'update_at'])
        project.render_job = job
        project.save(update_fields=['render_job', 'update_at'])
        track = SubtitleTrack.objects.create(job=job, language='pt', is_source=True)
        cue = SubtitleCue.objects.create(
            track=track, cue_index=1, start_ms=5000, end_ms=6000, text='Tempo oficial',
        )
        legacy_timeline = {
            'captions': [{
                'id': cue.pk, 'track_id': track.pk, 'language': 'pt',
                'start_ms': 4000, 'end_ms': 5000, 'text': 'Tempo antigo', 'is_source': True,
            }],
        }

        PreviewCompositionService.hydrate_legacy_caption_clock(project, legacy_timeline)

        self.assertEqual(legacy_timeline['caption_clock'], 'edited')
        self.assertEqual(
            (legacy_timeline['captions'][0]['start_ms'], legacy_timeline['captions'][0]['end_ms']),
            (5000, 6000),
        )
        self.assertEqual(legacy_timeline['captions'][0]['text'], 'Tempo oficial')

    def test_preview_applies_all_pending_noise_reductions_in_one_revision(self):
        project = self.make_project()
        manifest = SourceManifestBuilder.build(project)
        decisions = {
            'schema': 'connect.edit_decisions.v1',
            'operations': [
                {'id': 'noise-1', 'type': 'audio_noise_reduction', 'enabled': False},
                {'id': 'noise-2', 'type': 'audio_noise_reduction', 'enabled': False},
                {'id': 'noise-3', 'type': 'audio_noise_reduction', 'enabled': True},
            ],
        }
        project.configuration = {'source_manifest': manifest, 'edit_decision_set': decisions}
        project.save(update_fields=['configuration', 'update_at'])
        initial = TimelineRevisionService.ensure_initial(project, self.member)
        revision = TimelineRevisionService.apply_all_noise_reductions(project, self.member)

        self.assertEqual(revision.revision, initial.revision + 1)
        self.assertTrue(all(item['enabled'] for item in revision.edit_decision_set['operations']))
        self.assertEqual(
            TimelineMutation.objects.filter(
                to_revision=revision, operation_type='APPLY_ALL_NOISE_REDUCTIONS',
            ).count(), 1,
        )

    def test_approval_pins_the_current_timeline_revision(self):
        project = self.make_project()
        manifest = {'schema': 'connect.source_manifest.v1', 'sources': []}
        decisions = {'schema': 'connect.edit_decisions.v1', 'operations': []}
        project.configuration = {'source_manifest': manifest, 'edit_decision_set': decisions}
        project.save(update_fields=['configuration', 'update_at'])
        revision = TimelineRevisionService.ensure_initial(project, self.member)

        approved = TimelineRevisionService.approve(project, self.member)

        project.refresh_from_db()
        self.assertEqual(approved, revision)
        self.assertEqual(project.current_timeline_revision, revision)
        self.assertEqual(project.approved_timeline_revision, revision)
        self.assertFalse(project.preview_dirty)
        self.assertTrue(project.final_render_outdated)

    @override_settings(RENDER_WORKFLOW_ENABLED=True, USE_S3=True, RENDER_API_KEY='test',
                       RENDER_WORKFLOW_READ_API_KEY='test-read', RENDER_WORKFLOW_TASK='app/task',
                       RENDER_DISPATCH_ENCRYPTION_KEY='test-secret')
    def test_approval_of_finished_project_waits_for_old_run_and_queues_new_revision(self):
        project = self.make_project()
        previous = TimelineRevision.objects.create(
            project=project, revision=1, created_by=self.member, timeline={},
            source_manifest={}, edit_decision_set={},
        )
        edited = TimelineRevision.objects.create(
            project=project, revision=2, parent=previous, created_by=self.member, timeline={},
            source_manifest={}, edit_decision_set={},
        )
        project.status = project.Status.FINISHED
        project.current_timeline_revision = edited
        project.approved_timeline_revision = previous
        project.preview_dirty = True
        project.started_at = project.finished_at = timezone.now()
        project.celery_task_id = 'old-run'
        project.save()
        old_run = ProcessingRun.objects.create(
            provider='render', operation='project-render', stage='final_render',
            project=project, primary_id=str(project.pk), external_id='old-run',
            dispatch_status='confirmed', status='running',
        )
        url = reverse('external_media_project_preview_approve', args=[project.public_id])
        headers = {
            'HTTP_X_EDITOR_OPERATION': 'e5746fe5-59a5-4355-8e7b-58538ec0d49f',
            'HTTP_X_EDITOR_VERSION': str(project.editorial_version),
        }
        atomic_depth = len(connection.atomic_blocks)
        provider_status = 'running'

        def get_remote_run(*args, **kwargs):
            self.assertEqual(len(connection.atomic_blocks), atomic_depth)
            return Mock(status_code=200, headers={}, json=Mock(return_value={
                'id': 'old-run', 'status': provider_status, 'attempts': [],
            }))

        with patch('website.processing_costs.sync.requests.Session') as session:
            session.return_value.__enter__.return_value.get.side_effect = get_remote_run
            with self.captureOnCommitCallbacks() as callbacks:
                blocked = self.client.post(url, '{}', content_type='application/json', **headers)
                self.assertEqual(blocked.status_code, 400, blocked.content)
                project.refresh_from_db()
                edited.refresh_from_db()
                self.assertEqual(project.status, project.Status.FINISHED)
                self.assertEqual(project.approved_timeline_revision_id, previous.pk)
                self.assertIsNone(edited.approved_at)
                self.assertEqual(project.processing_runs.count(), 1)

                provider_status = 'completed'
                ProcessingRun.objects.filter(pk=old_run.pk).update(next_sync_at=None)
                approved = self.client.post(url, '{}', content_type='application/json', **headers)
                self.assertEqual(approved.status_code, 200, approved.content)
                replay = self.client.post(url, '{}', content_type='application/json', **headers)
                self.assertEqual(replay.json(), approved.json())

        self.assertEqual(len(callbacks), 1)
        project.refresh_from_db()
        self.assertEqual(project.status, project.Status.PENDING)
        self.assertEqual(project.approved_timeline_revision_id, edited.pk)
        self.assertIsNone(project.started_at)
        self.assertIsNone(project.finished_at)
        self.assertEqual(project.celery_task_id, '')
        self.assertEqual(project.processing_runs.exclude(pk=old_run.pk).get().dispatch_status, 'pending')

    def test_render_refuses_a_revision_that_changed_after_approval(self):
        project = self.make_project()
        approved = TimelineRevision.objects.create(
            project=project, revision=1, created_by=self.member,
            timeline={'sequence': {'duration_ms': 1000}}, source_manifest={}, edit_decision_set={},
        )
        current = TimelineRevision.objects.create(
            project=project, revision=2, parent=approved, created_by=self.member,
            timeline={'sequence': {'duration_ms': 900}}, source_manifest={}, edit_decision_set={},
        )
        project.status = ExternalMediaProject.Status.AWAITING_REVIEW
        project.current_timeline_revision = current
        project.approved_timeline_revision = approved
        project.preview_dirty = True
        project.save(update_fields=[
            'status', 'current_timeline_revision', 'approved_timeline_revision',
            'preview_dirty', 'update_at',
        ])

        response = self.client.post(reverse('external_media_project_render', args=[project.public_id]))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('external_media_project_preview', args=[project.public_id]))
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.AWAITING_REVIEW)
        self.assertEqual(project.current_timeline_revision, current)
        self.assertEqual(project.approved_timeline_revision, approved)

    def test_music_choice_is_revisioned_and_undoable(self):
        project = self.make_project()
        project.configuration = {
            'source_manifest': {'schema': 'connect.source_manifest.v1', 'sources': []},
            'edit_decision_set': {'schema': 'connect.edit_decisions.v1', 'operations': []},
            # Existing projects may have this legacy value; the first edit must
            # migrate away from it so it cannot override an undo later.
            'music_override_track_id': 999,
        }
        project.save(update_fields=['configuration', 'update_at'])
        initial = TimelineRevisionService.ensure_initial(project, self.member)

        selected = TimelineRevisionService.update_music(project, self.member, 123)

        self.assertEqual(selected.timeline['music_override_track_id'], 123)
        project.refresh_from_db()
        self.assertNotIn('music_override_track_id', project.configuration)
        self.assertEqual(
            TimelineMutation.objects.filter(to_revision=selected, operation_type='UPDATE_MUSIC').count(), 1,
        )
        restored = TimelineRevisionService.navigate_history(project, self.member, 'undo')
        self.assertEqual(restored.pk, initial.pk)
        self.assertNotIn('music_override_track_id', restored.timeline)

    def test_explicit_music_transition_persists_and_supports_undo_redo_removal(self):
        project = self.make_project()
        initial = TimelineRevisionService.ensure_initial(project, self.member)
        tracks = [
            {'track_id': 123, 'start_ms': 0, 'end_ms': 4000},
            {'track_id': 124, 'start_ms': 4000, 'end_ms': 8000, 'source_in_ms': 1000,
             'audio_transition': {'id': 'join', 'type': 'CONSTANT_POWER', 'from_track_id': 123, 'duration_ms': 2000}},
        ]
        revision = TimelineRevisionService.update_music_tracks(project, self.member, tracks)
        self.assertEqual(revision.timeline['music_tracks'][1]['audio_transition'], tracks[1]['audio_transition'])
        self.assertEqual(revision.timeline['music_tracks'][1]['start_ms'], 4000)
        self.assertTrue(all(track['transition'] == 'NONE' for track in revision.timeline['music_tracks']))
        self.assertEqual(TimelineRevisionService.navigate_history(project, self.member, 'undo').pk, initial.pk)
        self.assertEqual(TimelineRevisionService.navigate_history(project, self.member, 'redo').pk, revision.pk)
        tracks[1]['audio_transition'] = None
        removed = TimelineRevisionService.update_music_tracks(project, self.member, tracks)
        self.assertIsNone(removed.timeline['music_tracks'][1]['audio_transition'])
        restored = TimelineRevisionService.navigate_history(project, self.member, 'undo')
        self.assertEqual(restored.timeline['music_tracks'][1]['audio_transition']['duration_ms'], 2000)

    def test_music_joins_follow_timeline_order_after_repositioning(self):
        project = self.make_project()
        TimelineRevisionService.ensure_initial(project, self.member)
        revision = TimelineRevisionService.update_music_tracks(project, self.member, [
            {'track_id': 124, 'start_ms': 4000, 'end_ms': 8000, 'source_in_ms': 1000,
             'audio_transition': {'type': 'CONSTANT_POWER', 'from_track_id': 123, 'duration_ms': 2000}},
            {'track_id': 123, 'start_ms': 0, 'end_ms': 4000},
        ])
        self.assertEqual([track['track_id'] for track in revision.timeline['music_tracks']], [123, 124])
        self.assertEqual(revision.timeline['music_tracks'][1]['audio_transition']['from_track_id'], 123)

    def test_new_music_defaults_to_no_transition_and_invalid_specs_are_safe(self):
        project = self.make_project()
        TimelineRevisionService.ensure_initial(project, self.member)
        revision = TimelineRevisionService.update_music_tracks(project, self.member, [
            {'track_id': 123}, {'track_id': 124, 'audio_transition': {'type': 'CONSTANT_POWER', 'duration_ms': 'bad'}},
        ])
        left, right = revision.timeline['music_tracks']
        self.assertEqual(left['end_ms'], right['start_ms'])
        self.assertEqual(right['transition'], 'NONE')
        self.assertIsNone(right['audio_transition'])

    def test_interactive_preview_page_uses_the_persisted_timeline(self):
        project = self.make_project()
        project.status = ExternalMediaProject.Status.AWAITING_REVIEW
        project.configuration = {
            'source_manifest': {'schema': 'connect.source_manifest.v1', 'sources': []},
            'edit_decision_set': {'schema': 'connect.edit_decisions.v1', 'operations': []},
        }
        project.save(update_fields=['status', 'configuration', 'update_at'])
        revision = TimelineRevisionService.ensure_initial(project, self.member)

        response = self.client.get(reverse('external_media_project_preview', args=[project.public_id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Revisar edição')
        self.assertContains(response, f'Revisão {revision.revision}')
        self.assertContains(response, 'connect.internal_timeline.v1')
        self.assertContains(response, 'id="review-panel"')
        self.assertContains(response, 'id="close-review-panel"')
        self.assertContains(response, 'id="music-select-modal"')
        self.assertContains(response, 'id="text-element-modal"')
        self.assertNotContains(response, 'Escolha a trilha pelo número')
        self.assertNotContains(response, 'prompt(')

    def test_finished_project_preview_uses_source_proxies(self):
        project = self.make_project()
        job = self.make_job()
        media = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='source.mp4',
            file=SimpleUploadedFile('source.mp4', b'source', content_type='video/mp4'),
            trim_ranges=[{'start_ms': 1000, 'end_ms': 3000}],
        )
        profile = ProxyProfile.objects.create(code='test-preview', name='Preview de teste')
        ProjectSourceProxy.objects.create(
            project=project, source_id=f'project-media-{media.pk}', profile=profile,
            source_storage_name=media.file.name,
            proxy_file=SimpleUploadedFile('proxy.mp4', b'proxy', content_type='video/mp4'),
            status=ProjectSourceProxy.Status.READY, duration_ms=5000,
        )
        project.render_job = job
        project.status = ExternalMediaProject.Status.FINISHED
        project.save(update_fields=['render_job', 'status', 'update_at'])
        TimelineRevisionService.ensure_initial(project, self.member)

        response = self.client.get(reverse('external_media_project_preview', args=[project.public_id]))

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['timeline']['review_master_url'])
        self.assertEqual(response.context['timeline']['sequence']['duration_ms'], 2000)

    def test_revision_proxy_status_uses_source_after_failed_continuous_preview(self):
        project = self.make_project()
        project.configuration = {
            'source_manifest': {'schema': 'connect.source_manifest.v1', 'sources': []},
            'edit_decision_set': {'schema': 'connect.edit_decisions.v1', 'operations': []},
        }
        project.save(update_fields=['configuration', 'update_at'])
        revision = TimelineRevisionService.ensure_initial(project, self.member)
        profile = ProxyProfile.objects.create(code='revision-proxy-status', name='Status de proxy')
        ProjectSourceProxy.objects.create(
            project=project,
            source_id=ProjectProxyService.timeline_review_proxy_id(revision),
            profile=profile,
            source_storage_name='master.mp4',
            status=ProjectSourceProxy.Status.ERROR,
            error_message='Áudio do proxy não inicia sincronizado.',
        )

        response = self.client.get(
            reverse('external_media_project_preview_revision_proxy', args=[project.public_id]),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            'status': 'SOURCE', 'revision': revision.revision,
        })

    @patch('website.external_media.preview.TimelineRevisionService._enqueue_timeline_review_proxy', return_value=True)
    def test_retry_revision_proxy_uses_source_without_enqueueing(self, enqueue):
        project = self.make_project()
        job = self.make_job()
        profile = ProjectProxyService._profile(project)
        project.render_job = job
        project.configuration = {
            'source_manifest': {'schema': 'connect.source_manifest.v1', 'sources': []},
            'edit_decision_set': {'schema': 'connect.edit_decisions.v1', 'operations': []},
        }
        project.save(update_fields=['render_job', 'configuration', 'update_at'])
        revision = TimelineRevisionService.ensure_initial(project, self.member)
        proxy = ProjectSourceProxy.objects.create(
            project=project,
            source_id=ProjectProxyService.timeline_review_proxy_id(revision),
            profile=profile,
            source_storage_name=job.original_video.name,
            status=ProjectSourceProxy.Status.ERROR,
            error_message='Falha anterior.',
        )

        response = self.client.post(
            reverse('external_media_project_preview_revision_proxy', args=[project.public_id]),
            data='{}', content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'SOURCE')
        proxy.refresh_from_db()
        self.assertEqual(proxy.status, ProjectSourceProxy.Status.ERROR)
        enqueue.assert_not_called()

    def test_revision_proxy_claim_reuses_active_lease_and_recovers_stale_lease(self):
        project = self.make_project()
        job = self.make_job()
        profile = ProxyProfile.objects.create(code='revision-proxy-lease', name='Lease de proxy')
        project.render_job = job
        project.configuration = {
            'source_manifest': {'schema': 'connect.source_manifest.v1', 'sources': []},
            'edit_decision_set': {'schema': 'connect.edit_decisions.v1', 'operations': []},
        }
        project.save(update_fields=['render_job', 'configuration', 'update_at'])
        revision = TimelineRevisionService.ensure_initial(project, self.member)
        proxy = ProjectSourceProxy.objects.create(
            project=project,
            source_id=ProjectProxyService.timeline_review_proxy_id(revision),
            profile=profile,
            source_storage_name=job.original_video.name,
            status=ProjectSourceProxy.Status.PENDING,
            metadata={'generation_lease': 'worker-a'},
        )

        claimed, lease = ProjectProxyService._claim_timeline_review_proxy(project, revision, profile)

        self.assertEqual(claimed.pk, proxy.pk)
        self.assertIsNone(lease)
        ProjectSourceProxy.objects.filter(pk=proxy.pk).update(
            update_at=timezone.now() - timedelta(minutes=16),
        )
        recovered, replacement_lease = ProjectProxyService._claim_timeline_review_proxy(
            project, revision, profile,
        )

        self.assertEqual(recovered.pk, proxy.pk)
        self.assertIsNotNone(replacement_lease)
        recovered.refresh_from_db()
        self.assertEqual(recovered.metadata['generation_lease'], replacement_lease)

    def make_reviewable_project(self):
        project = self.make_project()
        job = self.make_job()
        job.processing_project = project
        job.save(update_fields=['processing_project', 'update_at'])
        project.render_job = job
        project.status = ExternalMediaProject.Status.FINISHED
        project.progress = 100
        project.save(update_fields=['render_job', 'status', 'progress', 'update_at'])
        pt = SubtitleTrack.objects.create(job=job, language='pt', is_source=True)
        en = SubtitleTrack.objects.create(job=job, language='en')
        pt_cue = SubtitleCue.objects.create(
            track=pt, cue_index=1, start_ms=1000, end_ms=3000, text='Um encontro com Jesus',
        )
        en_cue = SubtitleCue.objects.create(
            track=en, cue_index=1, start_ms=1000, end_ms=3000, text='One experience with Jesus',
        )
        return project, job, pt, en, pt_cue, en_cue

    def test_review_link_is_hashed_and_public_page_exposes_only_allowed_tracks(self):
        project, _job, _pt, _en, _pt_cue, _en_cue = self.make_reviewable_project()
        review, token = SubtitleReviewService.create_session(
            project, self.member, ['en'], reviewer_name='John',
        )

        self.assertGreaterEqual(len(token), 64)
        self.assertNotEqual(review.token_hash, token)
        self.assertTrue(SubtitleRevision.objects.filter(track__language='en', revision=1).exists())

        response = self.client.get(reverse('public_subtitle_review', args=[token]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'One experience with Jesus')
        self.assertNotContains(response, 'Um encontro com Jesus')

    def test_internal_review_hub_renders_tracks_and_received_reviews(self):
        project, _job, _pt, _en, _pt_cue, en_cue = self.make_reviewable_project()
        review, _token = SubtitleReviewService.create_session(
            project, self.member, ['en'], reviewer_name='John',
        )
        SubtitleReviewService.autosave(review, en_cue.pk, 'One encounter with Jesus')
        SubtitleReviewService.submit(review)

        response = self.client.get(
            reverse('external_media_project_subtitle_reviews', args=[project.public_id]),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Legendas e revisões')
        self.assertContains(response, 'John')
        self.assertContains(response, 'Aguardando aprovação')

    def test_external_autosave_never_changes_the_official_cue(self):
        project, _job, _pt, _en, _pt_cue, en_cue = self.make_reviewable_project()
        review, token = SubtitleReviewService.create_session(project, self.member, ['en'])

        response = self.client.post(
            reverse('public_subtitle_review_autosave', args=[token]),
            data=json.dumps({
                'cue_id': en_cue.pk,
                'suggested_text': 'One encounter with Jesus',
                'comment': 'Encounter sounds more natural.',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        en_cue.refresh_from_db()
        self.assertEqual(en_cue.text, 'One experience with Jesus')
        suggestion = review.suggestions.get()
        self.assertEqual(suggestion.suggested_text, 'One encounter with Jesus')
        self.assertEqual(suggestion.status, SubtitleSuggestion.Status.PENDING)

    def test_submitted_review_cannot_be_edited_again(self):
        project, _job, _pt, _en, _pt_cue, en_cue = self.make_reviewable_project()
        review, token = SubtitleReviewService.create_session(project, self.member, ['en'])
        SubtitleReviewService.autosave(review, en_cue.pk, 'One encounter with Jesus')
        SubtitleReviewService.submit(review, 'Everything else looks good.')

        response = self.client.post(
            reverse('public_subtitle_review_autosave', args=[token]),
            data=json.dumps({
                'cue_id': en_cue.pk,
                'suggested_text': 'Another version',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(review.suggestions.get().suggested_text, 'One encounter with Jesus')

    def test_reviewer_can_restore_original_text_and_suggest_again(self):
        project, _job, _pt, _en, _pt_cue, en_cue = self.make_reviewable_project()
        review, _token = SubtitleReviewService.create_session(project, self.member, ['en'])
        SubtitleReviewService.autosave(review, en_cue.pk, 'One encounter with Jesus')

        SubtitleReviewService.autosave(review, en_cue.pk, en_cue.text)
        recreated = SubtitleReviewService.autosave(review, en_cue.pk, 'An encounter with Jesus')

        self.assertEqual(review.suggestions.count(), 1)
        self.assertEqual(recreated.suggested_text, 'An encounter with Jesus')

    def test_reviewer_can_submit_a_review_without_changes(self):
        project, _job, _pt, _en, _pt_cue, _en_cue = self.make_reviewable_project()
        review, _token = SubtitleReviewService.create_session(project, self.member, ['en'])

        SubtitleReviewService.submit(review, 'Everything looks good.')

        review.refresh_from_db()
        self.assertEqual(review.status, SubtitleReviewSession.Status.SUBMITTED)
        self.assertEqual(review.general_comment, 'Everything looks good.')

    def test_public_submit_accepts_null_origin_when_token_is_valid(self):
        project, _job, _pt, _en, _pt_cue, _en_cue = self.make_reviewable_project()
        _review, token = SubtitleReviewService.create_session(project, self.member, ['en'])

        response = Client(enforce_csrf_checks=True).post(
            reverse('public_subtitle_review_submit', args=[token]),
            {'general_comment': 'Everything looks good.'},
            HTTP_ORIGIN='null',
        )

        self.assertEqual(response.status_code, 302)

    def test_approved_suggestion_versions_and_marks_only_its_track_dirty(self):
        project, _job, pt, en, _pt_cue, en_cue = self.make_reviewable_project()
        review, _token = SubtitleReviewService.create_session(project, self.member, ['en'])
        suggestion = SubtitleReviewService.autosave(
            review, en_cue.pk, 'One encounter with Jesus',
        )
        SubtitleReviewService.submit(review)

        SubtitleReviewService.decide(suggestion, self.member, approve=True)

        en_cue.refresh_from_db()
        en.refresh_from_db()
        pt.refresh_from_db()
        self.assertEqual(en_cue.text, 'One encounter with Jesus')
        self.assertEqual(en.revision, 2)
        self.assertTrue(en.human_reviewed)
        self.assertTrue(en.subtitle_dirty)
        self.assertFalse(pt.subtitle_dirty)
        self.assertTrue(SubtitleRevision.objects.filter(track=en, revision=2).exists())

    def test_changed_official_cue_becomes_a_conflict_instead_of_being_overwritten(self):
        project, _job, _pt, _en, _pt_cue, en_cue = self.make_reviewable_project()
        review, _token = SubtitleReviewService.create_session(project, self.member, ['en'])
        suggestion = SubtitleReviewService.autosave(
            review, en_cue.pk, 'One encounter with Jesus',
        )
        en_cue.text = 'A new official version'
        en_cue.save(update_fields=['text', 'update_at'])

        result = SubtitleReviewService.decide(suggestion, self.member, approve=True)

        en_cue.refresh_from_db()
        self.assertEqual(result.status, SubtitleSuggestion.Status.CONFLICT)
        self.assertEqual(en_cue.text, 'A new official version')

    def test_changing_portuguese_marks_translation_as_outdated(self):
        project, _job, _pt, en, pt_cue, _en_cue = self.make_reviewable_project()
        review, _token = SubtitleReviewService.create_session(project, self.member, ['pt'])
        suggestion = SubtitleReviewService.autosave(review, pt_cue.pk, 'Um encontro real com Jesus')

        SubtitleReviewService.decide(suggestion, self.member, approve=True)

        en.refresh_from_db()
        self.assertEqual(en.translation_status, SubtitleTrack.TranslationStatus.SOURCE_CHANGED)

    def test_revoked_review_link_stops_working_immediately(self):
        project, _job, _pt, _en, _pt_cue, _en_cue = self.make_reviewable_project()
        review, token = SubtitleReviewService.create_session(project, self.member, ['en'])
        review.revoked_at = timezone.now()
        review.save(update_fields=['revoked_at', 'update_at'])

        response = self.client.get(reverse('public_subtitle_review', args=[token]))

        self.assertEqual(response.status_code, 404)

    @patch.object(ExternalMediaPipeline, 'render_outputs')
    def test_applying_review_renders_only_subtitle_outputs(self, render_outputs):
        project, job, _pt, en, _pt_cue, _en_cue = self.make_reviewable_project()
        en.subtitle_dirty = True
        en.save(update_fields=['subtitle_dirty', 'update_at'])
        project.status = ExternalMediaProject.Status.PENDING
        project.celery_task_id = 'review-render-task'
        project.save(update_fields=['status', 'celery_task_id', 'update_at'])

        result = render_reviewed_subtitles.apply(
            args=[project.pk], task_id='review-render-task', throw=True,
        )

        project.refresh_from_db()
        en.refresh_from_db()
        self.assertTrue(result.successful())
        render_outputs.assert_called_once_with(job.pk)
        self.assertEqual(project.status, ExternalMediaProject.Status.FINISHED)
        self.assertFalse(en.subtitle_dirty)
        self.assertTrue(SubtitleVideoVersion.objects.filter(project=project, version=1).exists())

    @patch('website.views.subtitle_review.render_reviewed_subtitles.apply_async')
    def test_applying_approved_review_queues_subtitle_render_without_outer_join_lock(self, apply_async):
        project, _job, _pt, en, _pt_cue, _en_cue = self.make_reviewable_project()
        en.subtitle_dirty = True
        en.save(update_fields=['subtitle_dirty', 'update_at'])
        review, _token = SubtitleReviewService.create_session(project, self.member, ['en'])

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse(
                'external_media_project_subtitle_review_render', args=[project.public_id, review.pk],
            ))

        self.assertRedirects(response, reverse('external_media_project_detail', args=[project.public_id]))
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.PENDING)
        apply_async.assert_called_once()

    def test_worker_rejects_a_stale_execution_identifier(self):
        project = self.make_project()
        project.status = ExternalMediaProject.Status.PENDING
        project.celery_task_id = 'current-task'
        project.save(update_fields=['status', 'celery_task_id', 'update_at'])

        self.assertTrue(_execution_is_current(project.pk, 'current-task'))
        self.assertFalse(_execution_is_current(project.pk, 'old-task'))

    def test_create_project_freezes_selected_template_version(self):
        response = self.client.post(reverse('external_media_create'), {
            'template_version': self.version.pk,
            'name': 'Anúncio Agosto',
        })
        project = ExternalMediaProject.objects.get(name='Anúncio Agosto')
        self.assertRedirects(response, reverse('external_media_project_detail', args=[project.public_id]))
        self.assertEqual(project.template_version, self.version)

    def test_project_form_uses_current_template_without_publication_step(self):
        self.version.status = MediaTemplateVersion.Status.DRAFT
        self.version.save(update_fields=['status', 'update_at'])

        form = ExternalMediaProjectForm()

        self.assertIn(self.version, list(form.fields['template_version'].queryset))

    def test_extra_camera_can_arrive_before_the_primary_video(self):
        project = self.make_project()
        url = reverse('external_media_project_upload', args=[project.public_id, self.block.pk])
        detail_url = reverse('external_media_project_detail', args=[project.public_id])
        self.assertContains(self.client.get(detail_url), 'Adicionar câmera extra')

        response = self.client.post(url, {
            'camera_role': 'SECONDARY', 'camera_position': '0', 'camera_label': 'Lateral',
            'file': SimpleUploadedFile('lateral.mp4', b'video', content_type='video/mp4'),
        })
        self.assertEqual(response.status_code, 302)
        camera = ProjectBlockMedia.objects.get(project=project)
        self.assertEqual(camera.position, 0)
        self.assertContains(self.client.get(detail_url), 'Aguardando vídeo principal')
        self.assertTrue(ProjectService.validate_uploads(project))

        response = self.client.post(url, {
            'file': SimpleUploadedFile('principal.mp4', b'video', content_type='video/mp4'),
        })
        self.assertEqual(response.status_code, 302)
        primary = ProjectBlockMedia.objects.get(project=project, camera_role='PRIMARY')
        camera.refresh_from_db()
        self.assertEqual(camera.position, primary.position)
        self.assertEqual(ProjectService.validate_uploads(project), [])
        manifest = SourceManifestBuilder.build(project)
        self.assertTrue(any(len(group['source_ids']) == 2 for group in manifest['multicam_groups']))

    def test_upload_is_attached_to_the_correct_block(self):
        project = self.make_project()
        response = self.client.post(
            reverse('external_media_project_upload', args=[project.public_id, self.block.pk]),
            {'file': SimpleUploadedFile('aviso.mp4', b'video', content_type='video/mp4')},
        )
        self.assertEqual(response.status_code, 302)
        upload = ProjectBlockMedia.objects.get(project=project)
        self.assertEqual(upload.block, self.block)
        self.assertEqual(upload.position, 1)

    def test_template_without_scenes_accepts_a_direct_project_video(self):
        self.block.delete()
        self.version.intro_video.save('abertura.mp4', ContentFile(b'intro'), save=False)
        self.version.outro_video.save('encerramento.mp4', ContentFile(b'outro'), save=True)
        project = self.make_project()

        response = self.client.post(
            reverse('external_media_project_direct_upload', args=[project.public_id]),
            {'file': SimpleUploadedFile('principal.mp4', b'video', content_type='video/mp4')},
        )

        self.assertEqual(response.status_code, 302)
        upload = ProjectBlockMedia.objects.get(project=project)
        self.assertIsNone(upload.block)
        self.assertIsNone(upload.custom_block)
        self.assertEqual(upload.camera_label, 'Vídeo principal')
        manifest = SourceManifestBuilder.build(project)
        self.assertEqual(
            [source['kind'] for source in manifest['sources']],
            ['template_intro', 'project_upload', 'template_outro'],
        )
        self.assertEqual(manifest['sources'][1]['source_reference'], str(upload.pk))
        self.version.outro_enabled = False
        self.version.save(update_fields=['outro_enabled', 'update_at'])
        self.assertEqual(
            [source['kind'] for source in SourceManifestBuilder.build(project)['sources']],
            ['template_intro', 'project_upload'],
        )
        self.assertEqual(ProjectService.validate_uploads(project), [])
        detail = self.client.get(reverse('external_media_project_detail', args=[project.public_id]))
        self.assertContains(detail, 'Vídeo principal')
        self.assertNotContains(detail, 'Adicionar cena personalizada')

    @override_settings(RENDER_WORKFLOW_ENABLED=True, EXTERNAL_MEDIA_TAKE_SUGGESTIONS_ENABLED=True)
    def test_template_controls_processing_when_uploading_and_generating(self):
        modes = MediaTemplateVersion.UploadProcessing
        for mode, operations in (
            (modes.FULL, ['project-preview', 'take-analysis']),
            (modes.PREVIEW_ONLY, ['project-preview']),
            (modes.ON_GENERATE, []),
        ):
            with self.subTest(mode=mode):
                self.version.upload_processing = mode
                self.version.save(update_fields=['upload_processing'])
                project = self.make_project()
                with patch('website.views.external_media.enqueue_video_work') as preview, patch(
                    'website.external_media.render_workflow.enqueue_video_work',
                ) as analysis:
                    response = self.client.post(
                        reverse('external_media_project_upload', args=[project.public_id, self.block.pk]),
                        {'file': SimpleUploadedFile('aviso.mp4', b'video', content_type='video/mp4')},
                        HTTP_X_REQUESTED_WITH='XMLHttpRequest',
                    )
                self.assertEqual(response.status_code, 200)
                item = project.block_media.get()
                self.assertEqual(
                    [call.args[0] for mock in (preview, analysis) for call in mock.call_args_list],
                    operations,
                )
                self.assertEqual(item.take_analysis_status, 'pending' if mode == modes.FULL else 'unavailable')
                if mode == modes.ON_GENERATE:
                    self.assertEqual(response.json()['preview_status'], ProjectBlockMedia.PreviewStatus.DEFERRED)
                    detail = self.client.get(reverse('external_media_project_detail', args=[project.public_id]))
                    self.assertContains(detail, 'Prévia ao gerar vídeo')
                    with patch('website.views.external_media.ExternalMediaProjectRunView._enqueue') as enqueue:
                        response = self.client.post(reverse('external_media_project_run', args=[project.public_id]))
                    self.assertEqual(response.status_code, 302)
                    enqueue.assert_called_once_with(project.pk)

    def test_project_detail_checks_each_uploaded_file_once(self):
        self.block.delete()
        project = self.make_project()
        media = ProjectBlockMedia.objects.create(
            project=project, original_filename='principal.mp4',
            file=SimpleUploadedFile('principal.mp4', b'video', content_type='video/mp4'),
        )
        original_check = ProjectService.file_exists
        with patch.object(ProjectService, 'file_exists', wraps=original_check) as check:
            response = self.client.get(reverse('external_media_project_detail', args=[project.public_id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(sum(call.args[0].name == media.file.name for call in check.call_args_list
                             if call.args and call.args[0]), 1)
        self.assertNotContains(response, 'Envie o vídeo principal do projeto.')

    def test_template_without_scenes_accepts_multiple_direct_project_videos(self):
        self.block.delete()
        project = self.make_project()

        response = self.client.post(
            reverse('external_media_project_direct_upload', args=[project.public_id]),
            {'file': [
                SimpleUploadedFile('parte-1.mp4', b'video-1', content_type='video/mp4'),
                SimpleUploadedFile('parte-2.mp4', b'video-2', content_type='video/mp4'),
            ]},
        )

        self.assertEqual(response.status_code, 302)
        uploads = list(ProjectBlockMedia.objects.filter(project=project).order_by('position'))
        self.assertEqual([item.original_filename for item in uploads], ['parte-1.mp4', 'parte-2.mp4'])
        self.assertEqual([item.position for item in uploads], [1, 2])
        self.assertTrue(all(item.camera_role == ProjectBlockMedia.CameraRole.PRIMARY for item in uploads))

    def test_direct_project_video_accepts_elements_and_extra_cameras(self):
        self.block.delete()
        project = self.make_project()
        primary = ProjectBlockMedia.objects.create(
            project=project,
            file=SimpleUploadedFile('principal.mp4', b'video', content_type='video/mp4'),
            original_filename='principal.mp4', file_size=5, position=1,
            camera_role=ProjectBlockMedia.CameraRole.PRIMARY, camera_key='primary', camera_order=1,
        )
        png = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
        )

        element_response = self.client.post(
            reverse('external_media_project_direct_broll_upload', args=[project.public_id]),
            {
                'description': 'QR Code para inscrição', 'duration_seconds': '5',
                'file': SimpleUploadedFile(
                    'qr.png', png, content_type='image/png',
                ),
            },
        )
        camera_response = self.client.post(
            reverse('external_media_project_direct_upload', args=[project.public_id]),
            {
                'camera_role': 'SECONDARY', 'camera_position': str(primary.position),
                'camera_label': 'Câmera lateral',
                'file': SimpleUploadedFile('lateral.mp4', b'video', content_type='video/mp4'),
            },
        )

        self.assertEqual(element_response.status_code, 302)
        self.assertEqual(camera_response.status_code, 302)
        element = ProjectBrollAsset.objects.get(project=project)
        self.assertIsNone(element.block)
        self.assertIsNone(element.custom_block)
        camera = ProjectBlockMedia.objects.get(project=project, camera_role=ProjectBlockMedia.CameraRole.SECONDARY)
        self.assertEqual(camera.position, primary.position)
        self.assertEqual(camera.camera_label, 'Câmera lateral')

    def test_preview_task_skips_media_deleted_before_worker_start(self):
        result = create_project_preview.run(999999)

        self.assertEqual(result, {'skipped': True, 'reason': 'media-deleted'})

    def test_project_media_can_be_reordered_before_processing(self):
        project = self.make_project()
        custom = ProjectCustomBlock.objects.create(project=project, name='Extra', position=1)
        targets = (
            ('external_media_project_media_reorder', self.block, {'block': self.block}),
            ('external_media_project_custom_block_media_reorder', custom, {'custom_block': custom}),
        )

        for route, block, owner in targets:
            with self.subTest(route=route):
                first, removed, last = [
                    ProjectBlockMedia.objects.create(
                        project=project, **owner, position=position, original_filename=filename,
                        file=SimpleUploadedFile(filename, b'video', content_type='video/mp4'),
                    )
                    for position, filename in enumerate(('primeiro.mp4', 'removido.mp4', 'ultimo.mp4'), start=1)
                ]
                removed.delete()

                response = self.client.post(
                    reverse(route, args=[project.public_id, block.pk]),
                    {'media_ids[]': [str(last.pk), str(first.pk)]},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    list(project.block_media.filter(**owner).order_by('position').values_list('pk', flat=True)),
                    [last.pk, first.pk],
                )
                reloaded = self.client.get(reverse('external_media_project_detail', args=[project.public_id]))
                block_data = next(scene for scene in reloaded.context['blocks'] if scene['definition'] == block)
                self.assertEqual(block_data['primary_media'], [last, first])

    def test_project_detail_page_renders_blocks_and_plugins(self):
        project = self.make_project()
        response = self.client.get(reverse('external_media_project_detail', args=[project.public_id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Gerar vídeo')
        self.assertContains(response, 'Adicionar cena personalizada')
        self.assertContains(response, 'data-project-submit-overlay')
        self.assertContains(response, "document.addEventListener('submit'")
        self.assertContains(response, 'Aguarde e não feche esta página.')

    def test_preview_keeps_source_mode_after_reloading_a_manual_transform(self):
        """A missing proxy in another take cannot hide a saved zoom."""
        project = self.make_project()
        job = self.make_job()
        project.render_job = job
        project.status = ExternalMediaProject.Status.AWAITING_REVIEW
        project.save(update_fields=['render_job', 'status', 'update_at'])
        decisions = {
            'operations': [{
                'id': 'reframe-take-1',
                'type': 'reframe',
                'source_id': 'take-1',
                'enabled': True,
                'metadata': {'manual_transform': {'scale': 1.35, 'x': .2, 'y': -.1}},
            }],
        }
        timeline = {
            'sequence': {'duration_ms': 5_000},
            'assets': [
                {'id': 'take-1', 'name': 'Take com proxy', 'duration_ms': 5_000},
                {'id': 'take-2', 'name': 'Take sem proxy', 'duration_ms': 1_000},
            ],
            'clips': [{
                'id': 'clip-1', 'asset_id': 'take-1', 'timeline_in_ms': 0,
                'timeline_out_ms': 5_000, 'source_in_ms': 0, 'source_out_ms': 5_000,
            }],
            'decisions': decisions['operations'],
        }
        revision = TimelineRevision.objects.create(
            project=project,
            revision=1,
            timeline=timeline,
            source_manifest={'sources': []},
            edit_decision_set=decisions,
            created_by=self.member,
        )
        project.current_timeline_revision = revision
        project.save(update_fields=['current_timeline_revision', 'update_at'])

        response = self.client.get(reverse('external_media_project_preview', args=[project.public_id]))

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['timeline']['review_master_url'])
        self.assertEqual(response.context['timeline']['review_proxy_status'], 'SOURCE')

    def test_media_trim_restores_all_saved_ranges_in_the_edit_modal(self):
        project = self.make_project()
        media = ProjectBlockMedia.objects.create(
            project=project,
            block=self.block,
            position=1,
            original_filename='mensagem.mp4',
            file=SimpleUploadedFile('mensagem.mp4', b'video', content_type='video/mp4'),
            preview_status=ProjectBlockMedia.PreviewStatus.READY,
        )
        ranges = [
            {'start_seconds': 2, 'end_seconds': 18},
            {'start_seconds': 31.25, 'end_seconds': 49.5},
        ]

        save_response = self.client.post(
            reverse('external_media_project_media_trim', args=[project.public_id, media.pk]),
            {
                'trim_start_seconds': '2',
                'trim_end_seconds': '18',
                'trim_ranges': json.dumps(ranges),
            },
        )

        self.assertEqual(save_response.status_code, 200)
        media.refresh_from_db()
        expected_ranges = [
            {'start_ms': 2000, 'end_ms': 18000},
            {'start_ms': 31250, 'end_ms': 49500},
        ]
        self.assertEqual(media.trim_ranges, expected_ranges)
        self.assertEqual(save_response.json(), {
            'ok': True, 'trim_start_ms': 2000, 'trim_end_ms': 18000,
            'trim_ranges': expected_ranges,
        })

        detail_response = self.client.get(
            reverse('external_media_project_detail', args=[project.public_id]),
        )
        rendered = detail_response.content.decode()
        match = re.search(r'data-media-trim-ranges="([^"]+)"', rendered)

        self.assertIsNotNone(match)
        self.assertEqual(json.loads(unescape(match.group(1))), expected_ranges)

    def test_media_trim_accepts_exact_duration_and_rejects_end_after_it(self):
        project = self.make_project()
        media = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1,
            original_filename='mensagem.mp4', file='mensagem.mp4', duration_ms=4001,
            preview_status=ProjectBlockMedia.PreviewStatus.READY,
        )
        url = reverse('external_media_project_media_trim', args=[project.public_id, media.pk])
        data = {'trim_start_seconds': '0', 'trim_end_seconds': '4.001',
                'trim_ranges': json.dumps([{'start_seconds': 0, 'end_seconds': 4.001}])}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['trim_end_ms'], 4001)

        data['trim_end_seconds'] = '4.010'
        data['trim_ranges'] = json.dumps([{'start_seconds': 0, 'end_seconds': 4.010}])
        self.assertEqual(self.client.post(url, data).status_code, 400)

    def test_project_duration_minutes_rounds_up(self):
        project = self.make_project()
        project.started_at = project.created_at
        project.finished_at = project.created_at + timedelta(seconds=1857)
        project.save(update_fields=['started_at', 'finished_at', 'update_at'])

        self.assertEqual(project.duration_minutes, 31)

    def test_project_status_returns_live_elapsed_time_and_historical_eta(self):
        project = self.make_project()
        now = timezone.now()
        previous = self.make_job()
        previous.processing_project = project
        previous.started_at = now - timedelta(minutes=22)
        previous.finished_at = now - timedelta(minutes=2)
        previous.save(update_fields=['processing_project', 'started_at', 'finished_at', 'update_at'])
        project.status = ExternalMediaProject.Status.PROCESSING
        project.progress = 50
        project.started_at = now - timedelta(minutes=10)
        project.save(update_fields=['status', 'progress', 'started_at', 'update_at'])
        ProjectPipelineStep.objects.create(
            project=project, code='assembly', label='Montando blocos', order=2,
            status=ProjectPipelineStep.Status.RUNNING, progress=20,
        )

        response = self.client.get(reverse('external_media_project_status', args=[project.public_id]))

        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(response.json()['elapsed_seconds'], 600)
        self.assertIsNotNone(response.json()['estimated_remaining_seconds'])
        self.assertIn('histórico', response.json()['estimate_source'])
        self.assertEqual(response.json()['steps'][0]['code'], 'assembly')
        self.assertEqual(response.json()['steps'][0]['status'], ProjectPipelineStep.Status.RUNNING)

    def test_finished_project_has_no_remaining_estimate_or_pending_eta_copy(self):
        project = self.make_project()
        project.status = ExternalMediaProject.Status.FINISHED
        project.progress = 100
        project.started_at = timezone.now() - timedelta(minutes=3)
        project.finished_at = timezone.now()
        project.save(update_fields=['status', 'progress', 'started_at', 'finished_at', 'update_at'])

        status_response = self.client.get(
            reverse('external_media_project_status', args=[project.public_id]),
        )
        self.assertTrue(status_response.json()['is_terminal'])
        self.assertIsNone(status_response.json()['estimated_remaining_seconds'])
        self.assertIsNone(status_response.json()['estimate_source'])

        detail_response = self.client.get(
            reverse('external_media_project_detail', args=[project.public_id]),
        )
        self.assertContains(detail_response, 'Tempo decorrido')
        self.assertNotContains(detail_response, 'Status final')
        self.assertNotContains(detail_response, 'Calculando previsão...')

    def test_project_status_and_page_use_current_stage_clock(self):
        project = self.make_project()
        now = timezone.now()
        project.status = ExternalMediaProject.Status.PROCESSING
        project.started_at = now - timedelta(hours=2)
        project.stage_started_at = now - timedelta(seconds=12)
        project.save(update_fields=['status', 'started_at', 'stage_started_at', 'update_at'])

        status = self.client.get(reverse('external_media_project_status', args=[project.public_id])).json()
        self.assertGreaterEqual(status['elapsed_seconds'], 12)
        self.assertLess(status['elapsed_seconds'], 30)
        page = self.client.get(reverse('external_media_project_detail', args=[project.public_id]))
        match = re.search(r'data-elapsed="(\d+)"', page.content.decode())
        self.assertIsNotNone(match)
        self.assertLess(int(match.group(1)), 30)

    def test_project_can_be_renamed_from_the_edit_screen(self):
        project = self.make_project()

        response = self.client.post(
            reverse('external_media_project_edit', args=[project.public_id]),
            {'name': 'Anúncios de setembro'},
        )

        self.assertRedirects(response, reverse('external_media_project_detail', args=[project.public_id]))
        project.refresh_from_db()
        self.assertEqual(project.name, 'Anúncios de setembro')

    def test_finished_project_can_return_to_video_editing_without_losing_uploads(self):
        project = self.make_project()
        upload = ProjectBlockMedia.objects.create(
            project=project, block=self.block,
            file=SimpleUploadedFile('aviso.mp4', b'video', content_type='video/mp4'),
            original_filename='aviso.mp4', file_size=5,
        )
        job = self.make_job()
        job.processing_project = project
        job.save(update_fields=['processing_project', 'update_at'])
        project.render_job = job
        project.status = ExternalMediaProject.Status.FINISHED
        project.progress = 100
        project.save(update_fields=['render_job', 'status', 'progress', 'update_at'])

        response = self.client.post(
            reverse('external_media_project_resume_editing', args=[project.public_id]),
        )

        self.assertRedirects(response, reverse('external_media_project_detail', args=[project.public_id]))
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.DRAFT)
        self.assertIsNone(project.render_job_id)
        self.assertTrue(ProjectBlockMedia.objects.filter(pk=upload.pk, project=project).exists())
        self.assertTrue(ExternalMediaJob.objects.filter(pk=job.pk, processing_project=project).exists())

    def test_editing_mode_can_restore_the_previous_processed_result(self):
        project = self.make_project()
        job = self.make_job()
        job.processing_project = project
        job.status = ExternalMediaJob.Status.FINISHED
        job.save(update_fields=['processing_project', 'status', 'update_at'])
        project.status = ExternalMediaProject.Status.DRAFT
        project.configuration = {
            '_editable_previous_render_job_id': job.pk,
            '_editable_previous_steps': [],
        }
        project.save(update_fields=['status', 'configuration', 'update_at'])

        response = self.client.post(
            reverse('external_media_project_restore_processed_result', args=[project.public_id]),
        )

        self.assertRedirects(response, reverse('external_media_project_detail', args=[project.public_id]))
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.FINISHED)
        self.assertEqual(project.render_job_id, job.pk)
        self.assertNotIn('_editable_previous_render_job_id', project.configuration)

    def test_terminal_project_can_be_deleted_from_the_dashboard(self):
        project = self.make_project()
        job = self.make_job()
        previous_job = self.make_job()
        previous_job.processing_project = project
        previous_job.save(update_fields=['processing_project', 'update_at'])
        project.render_job = job
        project.status = ExternalMediaProject.Status.FINISHED
        project.save(update_fields=['render_job', 'status', 'update_at'])

        response = self.client.post(reverse('external_media_project_delete', args=[project.public_id]))

        self.assertRedirects(response, reverse('external_media_dashboard'))
        self.assertFalse(ExternalMediaProject.all_objects.filter(pk=project.pk).exists())
        self.assertFalse(ExternalMediaJob.all_objects.filter(pk=job.pk).exists())
        self.assertFalse(ExternalMediaJob.all_objects.filter(pk=previous_job.pk).exists())

    def test_deleting_project_removes_review_suggestions_and_premiere_archive(self):
        project = self.make_project()
        job = self.make_job()
        job.processing_project = project
        job.save(update_fields=['processing_project', 'update_at'])
        project.render_job = job
        project.status = ExternalMediaProject.Status.FINISHED
        project.save(update_fields=['render_job', 'status', 'update_at'])
        track = SubtitleTrack.objects.create(job=job, language='pt', is_source=True)
        cue = SubtitleCue.objects.create(track=track, cue_index=1, start_ms=0, end_ms=1000, text='Teste')
        session = SubtitleReviewSession.objects.create(
            project=project, job=job, token_hash='a' * 64, token_prefix='teste', languages=['pt'],
            base_revisions={'pt': 1}, expires_at=timezone.now() + timedelta(days=1), created_by=self.member,
        )
        suggestion = SubtitleSuggestion.objects.create(
            session=session, cue=cue, language='pt', original_text='Teste', suggested_text='Revisado',
        )
        export = ExternalMediaProjectExport.objects.create(
            project=project, created_by=self.member,
            archive=SimpleUploadedFile('projeto-premiere.zip', b'premiere-package'),
            timeline_json=SimpleUploadedFile('timeline.json', b'{}'),
        )
        archive_storage, archive_name = export.archive.storage, export.archive.name
        timeline_storage, timeline_name = export.timeline_json.storage, export.timeline_json.name

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('external_media_project_delete', args=[project.public_id]))

        self.assertRedirects(response, reverse('external_media_dashboard'))
        self.assertFalse(SubtitleSuggestion.all_objects.filter(pk=suggestion.pk).exists())
        self.assertFalse(ExternalMediaProjectExport.all_objects.filter(pk=export.pk).exists())
        self.assertFalse(archive_storage.exists(archive_name))
        self.assertFalse(timeline_storage.exists(timeline_name))

    def test_project_detail_hides_processing_diagnostics(self):
        project = self.make_project()
        previous_job = self.make_job()
        previous_job.processing_project = project
        previous_job.save(update_fields=['processing_project', 'update_at'])
        project.configuration = {
            'speech_edit_preview': {
                'silence_count': 2,
                'filler_count': 1,
                'saved_seconds': 3,
            },
        }
        project.save(update_fields=['configuration', 'update_at'])

        response = self.client.get(reverse('external_media_project_detail', args=[project.public_id]))

        self.assertNotContains(response, 'Histórico de processamentos')
        self.assertNotContains(response, 'Edição inteligente de fala')

    def test_finished_project_detail_avoids_edit_validation_and_keeps_output_actions(self):
        project = self.make_project()
        job = self.make_job()
        project.render_job = job
        project.status = project.Status.FINISHED
        project.save(update_fields=['render_job', 'status', 'update_at'])
        video = MediaAsset.objects.create(job=job, kind=MediaAsset.Kind.VIDEO, language='pt', file='final.mp4')
        thumbnail = MediaAsset.objects.create(job=job, kind=MediaAsset.Kind.THUMBNAIL, language='pt', file='thumbnail.jpg')

        with patch.object(ProjectService, 'file_exists', side_effect=AssertionError('unexpected storage check')):
            with patch('website.views.external_media.OverlayTimelineService.ensure_project_overlays', side_effect=AssertionError('unexpected overlay setup')):
                response = self.client.get(reverse('external_media_project_detail', args=[project.public_id]))

        self.assertContains(response, 'Seu vídeo está')
        self.assertContains(response, reverse('external_media_asset', args=[job.public_id, video.pk]))
        self.assertContains(response, f'poster="{reverse("external_media_asset", args=[job.public_id, thumbnail.pk])}?preview=1"')
        self.assertContains(response, 'Reprocessar vídeo')

    def test_processing_project_can_be_deleted(self):
        project = self.make_project()
        project.status = ExternalMediaProject.Status.PROCESSING
        project.save(update_fields=['status', 'update_at'])

        response = self.client.post(reverse('external_media_project_delete', args=[project.public_id]))

        self.assertRedirects(response, reverse('external_media_dashboard'))
        self.assertFalse(ExternalMediaProject.all_objects.filter(pk=project.pk).exists())

    def test_error_project_can_be_deleted(self):
        project = self.make_project()
        project.status = ExternalMediaProject.Status.ERROR
        project.error_message = 'Falha simulada'
        project.save(update_fields=['status', 'error_message', 'update_at'])

        response = self.client.post(reverse('external_media_project_delete', args=[project.public_id]))

        self.assertRedirects(response, reverse('external_media_dashboard'))
        self.assertFalse(ExternalMediaProject.all_objects.filter(pk=project.pk).exists())

    @patch('website.views.external_media.export_premiere_project.delay')
    def test_finished_project_can_queue_editable_premiere_export(self, delay):
        delay.return_value.id = 'premiere-export-123'
        project = self.make_project()
        job = self.make_job()
        project.render_job = job
        project.status = ExternalMediaProject.Status.FINISHED
        project.save(update_fields=['render_job', 'status', 'update_at'])

        response = self.client.post(
            reverse('external_media_project_export_premiere', args=[project.public_id]),
        )

        self.assertRedirects(response, reverse('external_media_project_detail', args=[project.public_id]))
        export = ExternalMediaProjectExport.objects.get(project=project)
        self.assertEqual(export.status, ExternalMediaProjectExport.Status.PREPARING)
        self.assertEqual(export.celery_task_id, 'premiere-export-123')
        detail = self.client.get(reverse('external_media_project_detail', args=[project.public_id]))
        self.assertContains(detail, 'Exportar projeto')
        self.assertContains(detail, 'Adobe Premiere')

    @patch('website.views.external_media.export_premiere_project.delay')
    def test_failed_premiere_export_is_reused_on_retry(self, delay):
        delay.return_value.id = 'premiere-export-retry-123'
        project = self.make_project()
        job = self.make_job()
        project.render_job = job
        project.status = ExternalMediaProject.Status.FINISHED
        project.save(update_fields=['render_job', 'status', 'update_at'])
        export = ExternalMediaProjectExport.objects.create(
            project=project,
            created_by=self.member,
            status=ExternalMediaProjectExport.Status.ERROR,
            progress=78,
            current_step='Exportação interrompida',
            error_message='Falha ao validar a exportação.',
        )

        response = self.client.post(
            reverse('external_media_project_export_premiere', args=[project.public_id]),
        )

        self.assertRedirects(response, reverse('external_media_project_detail', args=[project.public_id]))
        self.assertEqual(ExternalMediaProjectExport.objects.filter(project=project).count(), 1)
        export.refresh_from_db()
        self.assertEqual(export.status, ExternalMediaProjectExport.Status.PREPARING)
        self.assertEqual(export.progress, 2)
        self.assertEqual(export.current_step, 'Nova tentativa adicionada à fila')
        self.assertEqual(export.error_message, '')
        self.assertEqual(export.celery_task_id, 'premiere-export-retry-123')

    def test_export_status_endpoint_returns_async_progress(self):
        project = self.make_project()
        export = ExternalMediaProjectExport.objects.create(
            project=project, created_by=self.member,
            status=ExternalMediaProjectExport.Status.VALIDATING,
            progress=78, current_step='Validando XML',
        )
        response = self.client.get(reverse(
            'external_media_project_export_status', args=[project.public_id, export.public_id],
        ))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['progress'], 78)
        self.assertFalse(response.json()['is_terminal'])

    def test_reupload_after_delete_does_not_reuse_soft_deleted_position(self):
        project = self.make_project()
        first = ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='primeiro.mp4',
            file=SimpleUploadedFile('primeiro.mp4', b'video', content_type='video/mp4'), file_size=5,
        )
        self.client.post(reverse('external_media_project_media_delete', args=[project.public_id, first.pk]))
        self.client.post(
            reverse('external_media_project_upload', args=[project.public_id, self.block.pk]),
            {'file': SimpleUploadedFile('segundo.mp4', b'video', content_type='video/mp4')},
        )
        self.assertEqual(ProjectBlockMedia.objects.get(project=project).position, 2)

    @patch('website.views.external_media.run_external_media_project.apply_async')
    def test_valid_project_can_enter_the_async_queue(self, apply_async):
        project = self.make_project()
        ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='video.mp4',
            file=SimpleUploadedFile('video.mp4', b'video', content_type='video/mp4'), file_size=5,
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('external_media_project_run', args=[project.public_id]))
        self.assertEqual(response.status_code, 302)
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.PENDING)
        self.assertTrue(project.celery_task_id)
        self.assertEqual(apply_async.call_args.kwargs['task_id'], project.celery_task_id)

    def test_required_block_prevents_pipeline_without_upload(self):
        project = self.make_project()
        response = self.client.post(reverse('external_media_project_run', args=[project.public_id]))
        self.assertEqual(response.status_code, 302)
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.DRAFT)

    @patch('website.views.external_media.run_external_media_project.apply_async')
    def test_project_can_be_retried_after_error(self, apply_async):
        project = self.make_project()
        project.status = ExternalMediaProject.Status.ERROR
        project.error_message = 'Falhou na tradução'
        project.started_at = timezone.now() - timedelta(minutes=44)
        project.finished_at = timezone.now() - timedelta(minutes=1)
        project.save(update_fields=[
            'status', 'error_message', 'started_at', 'finished_at', 'update_at',
        ])
        ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='video.mp4',
            file=SimpleUploadedFile('video.mp4', b'video', content_type='video/mp4'), file_size=5,
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('external_media_project_run', args=[project.public_id]))
        self.assertRedirects(response, reverse('external_media_project_detail', args=[project.public_id]))
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.PENDING)
        self.assertTrue(project.celery_task_id)
        self.assertIsNone(project.started_at)
        self.assertIsNone(project.finished_at)
        self.assertEqual(apply_async.call_args.kwargs['task_id'], project.celery_task_id)

    @override_settings(RENDER_WORKFLOW_ENABLED=True)
    @patch('website.views.external_media.enqueue_render_project', return_value='workflow-id')
    def test_finished_project_can_be_reprocessed_with_existing_uploads(self, enqueue):
        project = self.make_project()
        project.status = ExternalMediaProject.Status.FINISHED
        project.started_at = timezone.now() - timedelta(minutes=44)
        project.finished_at = timezone.now() - timedelta(minutes=1)
        project.save(update_fields=['status', 'started_at', 'finished_at', 'update_at'])
        ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='video.mp4',
            file=SimpleUploadedFile('video.mp4', b'video', content_type='video/mp4'), file_size=5,
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('external_media_project_run', args=[project.public_id]))
        self.assertRedirects(response, reverse('external_media_project_detail', args=[project.public_id]))
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.PENDING)
        self.assertTrue(project.celery_task_id)
        self.assertIsNone(project.started_at)
        self.assertIsNone(project.finished_at)
        enqueue.assert_called_once_with(project.pk, 'run', require_new=True)
        self.assertEqual(project.celery_task_id, 'workflow-id')
        self.assertEqual(project.block_media.count(), 1)

    @override_settings(RENDER_WORKFLOW_ENABLED=True)
    @patch('website.views.external_media.enqueue_render_project', return_value='workflow-id')
    def test_review_project_can_be_reprocessed_from_the_interactive_editor(self, enqueue):
        project = self.make_project()
        project.status = ExternalMediaProject.Status.AWAITING_REVIEW
        project.current_step = 'Revise e aprove a edição antes de finalizar'
        project.save(update_fields=['status', 'current_step', 'update_at'])
        ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='video.mp4',
            file=SimpleUploadedFile('video.mp4', b'video', content_type='video/mp4'), file_size=5,
        )
        seed = {'id': 'broll-templo', 'asset_id': 'templo', 'start_ms': 1000, 'end_ms': 4000, 'source': 'AI'}
        removed = {**seed, 'id': 'broll-removido', 'asset_id': 'removido'}
        edited = {**seed, 'start_ms': 5000, 'end_ms': 8000, 'layer': 2, 'auto': seed}
        project.configuration = {**(project.configuration or {}), 'broll_decisions': [seed, removed]}
        project.current_timeline_revision = TimelineRevision.objects.create(
            project=project, revision=1, timeline={'brolls': [edited]}, created_by=self.member,
        )
        project.save(update_fields=['configuration', 'current_timeline_revision'])

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('external_media_project_run', args=[project.public_id]))

        self.assertRedirects(response, reverse('external_media_project_detail', args=[project.public_id]))
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.PENDING)
        self.assertEqual(project.current_step, 'Projeto adicionado à fila')
        self.assertTrue(project.celery_task_id)
        enqueue.assert_called_once_with(project.pk, 'run', require_new=True)
        self.assertEqual(project.celery_task_id, 'workflow-id')
        self.assertIsNone(project.current_timeline_revision_id)
        self.assertEqual(project.configuration['broll_decisions'], [
            {**edited, 'source': 'USER', 'time_basis': 'edited'}, {'asset_id': 'removido', 'removed': True},
        ])

    @override_settings(RENDER_WORKFLOW_ENABLED=True)
    def test_reprocessing_keeps_the_project_editable_while_a_previous_render_run_blocks_dispatch(self):
        from website.external_media.render_workflow import RenderWorkflowError

        project = self.make_project()
        ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='video.mp4',
            file=SimpleUploadedFile('video.mp4', b'video', content_type='video/mp4'), file_size=5,
        )
        with patch('website.views.external_media.enqueue_render_project', side_effect=RenderWorkflowError('Execução anterior ativa.')) as enqueue:
            response = self.client.post(reverse('external_media_project_run', args=[project.public_id]), follow=True)

        enqueue.assert_called_once_with(project.pk, 'run', require_new=True)
        self.assertContains(response, 'Execução anterior ativa.')
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.DRAFT)
        self.assertEqual(project.progress, 0)

    def test_finished_project_can_reopen_interactive_review_without_reprocessing(self):
        project = self.make_project()
        revision = TimelineRevision.objects.create(
            project=project, revision=1, created_by=self.member,
            timeline={'sequence': {'duration_ms': 1000}}, source_manifest={}, edit_decision_set={},
        )
        later_revision = TimelineRevision.objects.create(
            project=project, revision=2, parent=revision, created_by=self.member,
            timeline={'sequence': {'duration_ms': 900}}, source_manifest={}, edit_decision_set={},
        )
        project.status = ExternalMediaProject.Status.FINISHED
        project.progress = 100
        project.current_timeline_revision = later_revision
        project.approved_timeline_revision = revision
        project.save(update_fields=[
            'status', 'progress', 'current_timeline_revision', 'approved_timeline_revision', 'update_at',
        ])

        response = self.client.post(reverse('external_media_project_reopen_review', args=[project.public_id]))

        self.assertRedirects(response, reverse('external_media_project_preview', args=[project.public_id]))
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.AWAITING_REVIEW)
        self.assertEqual(project.progress, 66)
        self.assertEqual(project.current_timeline_revision_id, revision.id)
        self.assertEqual(project.approved_timeline_revision_id, revision.id)
        self.assertTrue(project.configuration['_reopened_for_review'])

    @patch('website.external_media.preview.TimelineRevisionService.ensure_initial')
    @patch('website.external_media.preview.ProjectProxyService.prepare')
    @patch.object(ExternalMediaProjectPipeline, 'render')
    @patch.object(ExternalMediaPipeline, 'prepare_subtitle_tracks')
    @patch.object(ExternalMediaProjectPipeline, '_create_render_job')
    @patch.object(ExternalMediaProjectPipeline, '_create_proxies')
    @patch.object(ExternalMediaProjectPipeline, '_materialize')
    @patch.object(VideoAssemblyService, '_duration_ms', return_value=1000)
    @patch.object(VideoAssemblyService, 'assemble')
    def test_project_pipeline_waits_for_interactive_review_after_subtitles(
        self, assemble_mock, _duration_mock, materialize_mock, proxies_mock, create_job_mock,
        prepare_tracks_mock, render_mock, prepare_preview_mock, ensure_revision_mock,
    ):
        project = self.make_project()
        ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='video.mp4',
            file=SimpleUploadedFile('video.mp4', b'video', content_type='video/mp4'), file_size=5,
        )
        job = ExternalMediaJob.objects.create(
            name=project.name, created_by=self.member,
            original_video=SimpleUploadedFile('proxy.mp4', b'video', content_type='video/mp4'),
            original_language='pt', output_languages=['pt', 'en'],
            preset=self.preset, subtitle_style=self.style,
            status=ExternalMediaJob.Status.PENDING,
        )
        materialize_mock.return_value = ([Mock()], None, None)
        proxies_mock.return_value = [Mock()]
        assemble_mock.return_value = False
        create_job_mock.return_value = job

        ExternalMediaProjectPipeline().run(project.pk)

        prepare_tracks_mock.assert_called_once_with(job.pk)
        prepare_preview_mock.assert_called_once()
        ensure_revision_mock.assert_called_once()
        render_mock.assert_not_called()
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.AWAITING_REVIEW)

    def test_prepare_subtitle_tracks_never_pauses_for_review(self):
        job = self.make_job(status=ExternalMediaJob.Status.PENDING)
        pipeline = ExternalMediaPipeline()
        pipeline.storage = Mock()
        pipeline.audio = Mock()
        pipeline.transcription = Mock()
        pipeline.translation = Mock()
        pipeline.speech_analyzer = Mock()
        pipeline.speech_editor = Mock()
        pipeline.storage.copy_to_local.return_value = None
        pipeline.audio.extract.return_value = []
        pipeline.transcription.transcribe_detailed.return_value = []
        pipeline.transcription.exclude_protected_ranges.side_effect = lambda items, _ranges: items
        pipeline.transcription.group_for_subtitles.return_value = []
        pipeline._save_source_track = Mock(return_value=Mock())
        pipeline._apply_speech_edit = Mock(side_effect=lambda _job, _video, _workdir, detailed: detailed)
        pipeline._block_boundaries_ms = Mock(return_value=[])

        pipeline.prepare_subtitle_tracks(job.pk)

        job.refresh_from_db()
        self.assertNotEqual(job.status, ExternalMediaJob.Status.AWAITING_REVIEW)
        self.assertEqual(job.current_step, 'Legendas prontas')

    def test_pipeline_runs_silence_analysis_with_captions_disabled_and_clears_the_old_plan(self):
        self.version.subtitles_enabled = False
        self.version.translated_subtitles_enabled = False
        self.version.interactive_preview_enabled = False
        self.version.save(update_fields=['subtitles_enabled', 'translated_subtitles_enabled', 'interactive_preview_enabled'])
        MediaTemplatePlugin.objects.create(version=self.version, code=MediaTemplatePlugin.Code.SILENCE_REMOVAL, order=3)
        project = self.make_project()
        project.configuration = {'speech_edit_plan': SpeechEditPlan((SpeechCut(0, 900, 'silence'),), 2000).as_dict()}
        project.save(update_fields=['configuration'])
        ProjectBlockMedia.objects.create(
            project=project, block=self.block, position=1, original_filename='take.mp4', duration_ms=2000,
            file=SimpleUploadedFile('take.mp4', b'video'),
        )
        job = self.make_job()
        pipeline = ExternalMediaProjectPipeline()
        pipeline._materialize = Mock(return_value=([], None, None))
        pipeline._create_render_job = Mock(return_value=job)
        pipeline.assembly.assemble = Mock(return_value=False)
        pipeline.assembly._duration_ms = Mock(return_value=2000)
        pipeline.render = Mock()
        with patch.object(ExternalMediaPipeline, 'prepare_subtitle_tracks') as analysis:
            pipeline.run(project.pk)

        analysis.assert_called_once_with(job.pk, optional_transcription=True)
        pipeline.render.assert_called_once_with(project.pk)
        project.refresh_from_db()
        self.assertNotIn('speech_edit_plan', project.configuration)

    def test_proxy_speech_edit_stores_plan_without_rendering_master_video(self):
        MediaTemplatePlugin.objects.create(
            version=self.version, code=MediaTemplatePlugin.Code.FILLER_REMOVAL, order=3,
        )
        project = self.make_project()
        project.configuration = {'proxy_pipeline': True}
        job = self.make_job()
        project.render_job = job
        project.save(update_fields=['configuration', 'render_job', 'update_at'])
        pipeline = ExternalMediaPipeline()
        pipeline.speech_editor = Mock()
        pipeline.speech_editor.duration_ms.return_value = 2000
        pipeline.speech_analyzer = Mock()
        pipeline.speech_analyzer.analyze.return_value = SpeechEditPlan(
            (SpeechCut(500, 900, 'filler', 'hum'),), 2000, 40,
        )
        detailed = [TranscriptionSegment(1000, 1300, 'Depois', 'word')]

        remapped = pipeline._apply_speech_edit(job, Path('/tmp/proxy.mp4'), Path('/tmp'), detailed)

        pipeline.speech_editor.apply.assert_not_called()
        project.refresh_from_db()
        self.assertIn('speech_edit_plan', project.configuration)
        self.assertEqual(project.configuration['speech_edit_preview']['filler_count'], 1)
        self.assertEqual(remapped[0].start_ms, 600)

    def test_off_context_detection_skips_when_plugin_disabled(self):
        project = self.make_project()
        job = self.make_job()
        project.render_job = job
        project.save(update_fields=['render_job', 'update_at'])
        pipeline = ExternalMediaPipeline()
        pipeline.off_context_analyzer = Mock()

        pipeline._apply_off_context_detection(
            job, Path('/tmp/video.mp4'), [TranscriptionSegment(0, 300, 'Amém', 'word')],
        )

        pipeline.off_context_analyzer.analyze.assert_not_called()
        project.refresh_from_db()
        self.assertNotIn('off_context_plan', project.configuration)

    def test_off_context_detection_legacy_plugin_is_ignored(self):
        MediaTemplatePlugin.objects.create(
            version=self.version, code=MediaTemplatePlugin.Code.OFF_CONTEXT_DETECTION, order=4,
        )
        project = self.make_project()
        job = self.make_job()
        project.render_job = job
        project.save(update_fields=['render_job', 'update_at'])
        ProjectPipelineStep.objects.create(
            project=project, code=MediaTemplatePlugin.Code.OFF_CONTEXT_DETECTION,
            label='Detectando trechos fora de contexto', order=1,
        )
        pipeline = ExternalMediaPipeline()
        pipeline.speech_editor = Mock()
        pipeline.speech_editor.duration_ms.return_value = 5000
        pipeline.off_context_analyzer = Mock()
        pipeline.off_context_analyzer.analyze.return_value = SpeechEditPlan(
            (SpeechCut(1000, 2000, 'off_context', 'Possível erro de fala: teste'),), 5000,
        )
        detailed = [
            TranscriptionSegment(0, 300, 'Amém', 'word'),
            TranscriptionSegment(1000, 1300, 'De novo', 'word'),
        ]

        pipeline._apply_off_context_detection(job, Path('/tmp/video.mp4'), detailed)

        project.refresh_from_db()
        self.assertNotIn('off_context_plan', project.configuration)
        step = ProjectPipelineStep.objects.get(
            project=project, code=MediaTemplatePlugin.Code.OFF_CONTEXT_DETECTION,
        )
        self.assertEqual(step.status, ProjectPipelineStep.Status.PENDING)
        decisions = EditDecisionSetBuilder.build(project)
        off_context_ops = [
            item for item in decisions['operations'] if item['producer'] == 'off_context_detection'
        ]
        self.assertEqual(off_context_ops, [])

    def test_off_context_detection_survives_a_failed_ai_call(self):
        MediaTemplatePlugin.objects.create(
            version=self.version, code=MediaTemplatePlugin.Code.OFF_CONTEXT_DETECTION, order=4,
        )
        project = self.make_project()
        job = self.make_job()
        project.render_job = job
        project.save(update_fields=['render_job', 'update_at'])
        ProjectPipelineStep.objects.create(
            project=project, code=MediaTemplatePlugin.Code.OFF_CONTEXT_DETECTION,
            label='Detectando trechos fora de contexto', order=1,
        )
        pipeline = ExternalMediaPipeline()
        pipeline.speech_editor = Mock()
        pipeline.speech_editor.duration_ms.return_value = 5000
        pipeline.off_context_analyzer = Mock()
        pipeline.off_context_analyzer.analyze.side_effect = AIServiceError('indisponível')
        detailed = [
            TranscriptionSegment(0, 300, 'Amém', 'word'),
            TranscriptionSegment(1000, 1300, 'De novo', 'word'),
        ]

        pipeline._apply_off_context_detection(job, Path('/tmp/video.mp4'), detailed)

        project.refresh_from_db()
        self.assertNotIn('off_context_plan', project.configuration)
        step = ProjectPipelineStep.objects.get(
            project=project, code=MediaTemplatePlugin.Code.OFF_CONTEXT_DETECTION,
        )
        self.assertEqual(step.status, ProjectPipelineStep.Status.PENDING)

    def test_speech_edit_remaps_block_ranges_to_the_edited_timeline(self):
        MediaTemplatePlugin.objects.create(
            version=self.version, code=MediaTemplatePlugin.Code.FILLER_REMOVAL, order=3,
        )
        project = self.make_project()
        project.configuration = {
            'proxy_pipeline': True,
            'block_ranges': [
                {'start_ms': 0, 'end_ms': 1000, 'block_key': 'a'},
                {'start_ms': 1000, 'end_ms': 2000, 'block_key': 'b'},
            ],
        }
        job = self.make_job()
        project.render_job = job
        project.save(update_fields=['configuration', 'render_job', 'update_at'])
        pipeline = ExternalMediaPipeline()
        pipeline.speech_editor = Mock()
        pipeline.speech_editor.duration_ms.return_value = 2000
        pipeline.speech_analyzer = Mock()
        # A single 400ms filler cut squarely inside block "a" shortens it and shifts every
        # later boundary (including block "b") back by 400ms in the edited timeline.
        pipeline.speech_analyzer.analyze.return_value = SpeechEditPlan(
            (SpeechCut(500, 900, 'filler', 'hum'),), 2000, 40,
        )
        detailed = [TranscriptionSegment(1000, 1300, 'Depois', 'word')]

        pipeline._apply_speech_edit(job, Path('/tmp/proxy.mp4'), Path('/tmp'), detailed)

        project.refresh_from_db()
        ranges = project.configuration['block_ranges']
        self.assertEqual(ranges[0]['start_ms'], 0)
        self.assertEqual(ranges[0]['end_ms'], 600)
        self.assertEqual(ranges[0]['block_key'], 'a')
        self.assertEqual(ranges[1]['start_ms'], 600)
        self.assertEqual(ranges[1]['end_ms'], 1600)
        self.assertEqual(ranges[1]['block_key'], 'b')

    def test_project_upload_path_stays_short_even_with_long_block_name(self):
        long_block = MediaTemplateBlock.objects.create(
            version=self.version,
            key='encontro-dos-homens-forja-com-um-nome-bem-grande-para-validar',
            name='Bloco longo',
            order=2,
            is_required=False,
            min_occurrences=1,
            max_occurrences=1,
        )
        item = ProjectBlockMedia(
            project=self.make_project(),
            block=long_block,
            position=1,
            original_filename='VIDEO_SUPER_LONGO_DO_IPHONE.mov',
            file=SimpleUploadedFile('VIDEO_SUPER_LONGO_DO_IPHONE.mov', b'video', content_type='video/quicktime'),
            file_size=5,
        )
        path = external_media_project_upload_path(item, item.file.name)
        self.assertLess(len(path), 100)
        self.assertTrue(path.endswith('.mov'))

    def test_enabled_plugins_derive_translation_from_version_languages(self):
        project = self.make_project()
        self.version.output_languages = ['pt']
        self.version.save(update_fields=['output_languages', 'update_at'])
        plugins = TemplateService.enabled_plugins(project)
        plugin_codes = {plugin.code for plugin in plugins}
        self.assertIn(MediaTemplatePlugin.Code.SUBTITLE_PT, plugin_codes)
        self.assertNotIn(MediaTemplatePlugin.Code.TRANSLATION_EN, plugin_codes)

    def test_enabled_plugins_respect_template_without_subtitles(self):
        project = self.make_project()
        self.version.subtitles_enabled = False
        self.version.translated_subtitles_enabled = False
        self.version.save(update_fields=['subtitles_enabled', 'translated_subtitles_enabled', 'update_at'])

        plugin_codes = {plugin.code for plugin in TemplateService.enabled_plugins(project)}

        self.assertNotIn(MediaTemplatePlugin.Code.SUBTITLE_PT, plugin_codes)
        self.assertNotIn(MediaTemplatePlugin.Code.TRANSLATION_EN, plugin_codes)

    def test_catalog_lut_has_priority_over_legacy_template_file(self):
        catalog_lut = ColorLUT.objects.create(
            name='Warm Film',
            default_intensity=65,
            lut_file=SimpleUploadedFile('warm.cube', b'TITLE "Warm"\nLUT_3D_SIZE 2\n'),
        )
        self.version.color_lut = catalog_lut
        self.version.lut_file = SimpleUploadedFile('legacy.cube', b'TITLE "Legacy"\nLUT_3D_SIZE 2\n')
        self.version.save(update_fields=['color_lut', 'lut_file', 'update_at'])

        selected = LUTService.selected_file(self.version, {MediaTemplatePlugin.Code.LUT})

        self.assertEqual(selected.name, catalog_lut.lut_file.name)
        self.assertEqual(catalog_lut.default_intensity, 65)


class AdminExternalMediaTemplateTests(ExternalMediaFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.admin_user = User.objects.create_superuser('admin-media@example.com', 'secret')
        self.client.force_login(self.admin_user)
        self.template = MediaTemplate.objects.create(
            name='Template Admin', slug='template-admin', category=MediaTemplate.Category.TRANSLATION,
        )
        self.version = MediaTemplateVersion.objects.create(
            template=self.template, version=1, status=MediaTemplateVersion.Status.DRAFT,
            preset=self.preset, subtitle_style=self.style, output_languages=['pt', 'en'],
        )

    def _version_edit_payload(self, **overrides):
        data = {
            'name': self.template.name,
            'description': self.template.description or '',
            'is_active': 'on' if self.template.is_active else '',
            'preset': self.preset.pk,
            'subtitle_style': self.style.pk,
            'original_language': 'pt',
            'language_mode': 'translated',
            'translated_language': 'en',
            'default_settings_raw': '{}',
            'allowed_overrides_raw': '[]',
            'blocks-TOTAL_FORMS': '0',
            'blocks-INITIAL_FORMS': '0',
            'blocks-MIN_NUM_FORMS': '0',
            'blocks-MAX_NUM_FORMS': '1000',
        }
        data.update(overrides)
        return data

    def _version_edit_payload(self, **overrides):
        data = {
            'name': self.template.name,
            'description': self.template.description or '',
            'is_active': 'on' if self.template.is_active else '',
            'preset': self.preset.pk,
            'subtitle_style': self.style.pk,
            'original_language': 'pt',
            'language_mode': 'translated',
            'translated_language': 'en',
            'default_settings_raw': '{}',
            'allowed_overrides_raw': '[]',
            'blocks-TOTAL_FORMS': '0',
            'blocks-INITIAL_FORMS': '0',
            'blocks-MIN_NUM_FORMS': '0',
            'blocks-MAX_NUM_FORMS': '1000',
        }
        data.update(overrides)
        return data

    def test_admin_panel_media_template_pages_render(self):
        urls = [
            (reverse('admin_external_media_templates'), 200),
            (reverse('admin_external_media_glossary'), 200),
            (reverse('admin_external_media_template_detail', args=[self.template.pk]), 200),
            (reverse('admin_external_media_template_create'), 200),
            (reverse('admin_external_media_version_edit', args=[self.version.pk]), 200),
        ]
        for url, expected_status in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, expected_status)

        response = self.client.get(reverse('admin_external_media_template_edit', args=[self.template.pk]))
        self.assertRedirects(response, reverse('admin_external_media_version_edit', args=[self.version.pk]))

    def test_deleting_unused_template_releases_name_and_slug_for_reuse(self):
        template = MediaTemplate.objects.create(
            name='Reels', slug='reels', category=MediaTemplate.Category.REELS,
        )
        MediaTemplateVersion.objects.create(
            template=template, version=1, status=MediaTemplateVersion.Status.DRAFT,
            preset=self.preset, subtitle_style=self.style, output_languages=['pt'],
        )

        response = self.client.post(
            reverse('admin_external_media_template_delete', args=[template.pk]),
        )

        self.assertRedirects(response, reverse('admin_external_media_templates'))
        self.assertFalse(MediaTemplate.all_objects.filter(pk=template.pk).exists())
        recreated = MediaTemplate.objects.create(
            name='Reels', slug='reels', category=MediaTemplate.Category.REELS,
        )
        self.assertEqual(recreated.name, 'Reels')

    def test_create_releases_legacy_soft_deleted_template_name(self):
        archived = MediaTemplate.objects.create(
            name='Reels', slug='reels', category=MediaTemplate.Category.REELS,
        )
        archived.delete()

        response = self.client.post(
            reverse('admin_external_media_template_create'),
            self._version_edit_payload(name='Reels'),
        )

        self.assertEqual(response.status_code, 302)
        recreated = MediaTemplate.objects.get(name='Reels')
        self.assertEqual(recreated.slug, 'reels')
        self.assertFalse(MediaTemplate.all_objects.filter(pk=archived.pk).exists())

    def test_admin_can_edit_glossary_term(self):
        term = GlossaryTerm.objects.create(
            source_language='pt', target_language='en',
            source_text='Culto administrativo de teste', translated_text='Service',
        )

        response = self.client.post(
            reverse('admin_external_media_glossary_edit', args=[term.pk]),
            {
                'source_language': 'pt',
                'target_language': 'en',
                'source_text': 'Culto de domingo',
                'translated_text': 'Sunday Service',
            },
        )

        self.assertRedirects(response, reverse('admin_external_media_glossary'))
        term.refresh_from_db()
        self.assertEqual(term.source_text, 'Culto de domingo')
        self.assertEqual(term.translated_text, 'Sunday Service')

    def test_admin_panel_can_create_media_template(self):
        response = self.client.post(reverse('admin_external_media_template_create'), {
            'name': 'Stories de Testemunho',
            'description': 'Modelo para cortes verticais.',
            'is_active': 'on',
            'preset': self.preset.pk,
            'subtitle_style': self.style.pk,
            'original_language': 'pt',
            'language_mode': 'translated',
            'translated_language': '',
            'default_settings_raw': '{}',
            'allowed_overrides_raw': '[]',
            'blocks-TOTAL_FORMS': '1',
            'blocks-INITIAL_FORMS': '0',
            'blocks-MIN_NUM_FORMS': '0',
            'blocks-MAX_NUM_FORMS': '1000',
        })
        template = MediaTemplate.objects.get(slug='stories-de-testemunho')
        self.assertRedirects(
            response,
            reverse('admin_external_media_template_detail', args=[template.pk]),
        )

    def test_admin_panel_can_delete_media_template_without_projects(self):
        template = MediaTemplate.objects.create(
            name='Template Descartável',
            slug='template-descartavel',
            category=MediaTemplate.Category.OTHER,
        )
        response = self.client.post(reverse('admin_external_media_template_delete', args=[template.pk]))
        self.assertRedirects(response, reverse('admin_external_media_templates'))
        self.assertFalse(MediaTemplate.objects.filter(pk=template.pk).exists())

    def test_admin_panel_cannot_delete_media_template_with_projects(self):
        ExternalMediaProject.objects.create(
            name='Projeto vinculado',
            template_version=self.version,
            created_by=self.member,
        )
        response = self.client.post(reverse('admin_external_media_template_delete', args=[self.template.pk]))
        self.assertRedirects(response, reverse('admin_external_media_templates'))
        self.assertTrue(MediaTemplate.objects.filter(pk=self.template.pk).exists())

    def test_new_block_form_defaults_to_unlimited_videos(self):
        form = AdminMediaTemplateBlockForm()
        self.assertTrue(form.fields['allows_multiple'].initial)
        self.assertEqual(form.fields['min_occurrences'].initial, 1)
        self.assertEqual(form.fields['max_occurrences'].initial, 0)
        self.assertIn('skip_extra_processing', form.fields)
        self.assertIn('remove_background_voice', form.fields)

    def test_admin_panel_can_publish_draft_version(self):
        MediaTemplateBlock.objects.create(
            version=self.version, key='video', name='Vídeo', order=1,
            is_required=True, min_occurrences=1, max_occurrences=1,
        )
        response = self.client.post(reverse('admin_external_media_version_publish', args=[self.version.pk]))
        self.assertRedirects(
            response,
            reverse('admin_external_media_template_detail', args=[self.template.pk]),
        )
        self.version.refresh_from_db()
        self.assertEqual(self.version.status, MediaTemplateVersion.Status.PUBLISHED)

    def test_admin_panel_can_create_render_preset_from_version_page(self):
        response = self.client.post(reverse('admin_external_media_preset_save'), {
            'next': reverse('admin_external_media_version_edit', args=[self.version.pk]),
            'preset-name': 'YouTube 1080p',
            'preset-width': '1920',
            'preset-height': '1080',
            'preset-video_codec': 'libx264',
            'preset-audio_codec': 'aac',
            'preset-video_crf': '21',
            'preset-extra_ffmpeg_profile': '["-maxrate", "8M"]',
            'preset-is_active': 'on',
        })
        self.assertRedirects(response, reverse('admin_external_media_version_edit', args=[self.version.pk]))
        preset = RenderPreset.objects.get(code='youtube-1080p')
        self.assertEqual(preset.extra_ffmpeg_args, ['-maxrate', '8M'])

    def test_admin_panel_can_create_subtitle_style_from_version_page(self):
        response = self.client.post(reverse('admin_external_media_subtitle_style_save'), {
            'next': reverse('admin_external_media_version_edit', args=[self.version.pk]),
            'style-name': 'Legenda Feed',
            'style-font_name': 'Arial',
            'style-font_weight': '600',
            'style-font_size': '44',
            'style-primary_color': '#FFFFFF',
            'style-background_color': '#000000',
            'style-background_opacity': '70',
            'style-background_padding_x': '14',
            'style-background_padding_y': '8',
            'style-background_height_percent': '80',
            'style-background_radius': '10',
            'style-outline_color': '#111111',
            'style-outline_width': '3',
            'style-shadow': '5',
            'style-shadow_angle': '135',
            'style-shadow_size': '2',
            'style-shadow_blur': '3',
            'style-shadow_opacity': '55',
            'style-margin_bottom': '80',
            'style-alignment': '2',
            'style-max_lines': '2',
            'style-max_characters': '38',
            'style-uppercase': 'on',
            'style-is_active': 'on',
        })
        self.assertRedirects(response, reverse('admin_external_media_version_edit', args=[self.version.pk]))
        style = SubtitleStyle.objects.get(name='Legenda Feed')
        self.assertEqual(style.max_characters, 38)
        self.assertTrue(style.uppercase)
        self.assertEqual(style.font_weight, 600)
        self.assertEqual(style.shadow, 5)
        self.assertEqual(style.shadow_angle, 135)
        self.assertEqual(style.shadow_size, 2)
        self.assertEqual(style.shadow_blur, 3)
        self.assertEqual(style.shadow_opacity, 55)
        self.assertEqual(style.background_height_percent, 80)

    def test_admin_panel_can_delete_unused_subtitle_style(self):
        style = SubtitleStyle.objects.create(name='Estilo Temporário', font_size=40)
        response = self.client.post(
            reverse('admin_external_media_subtitle_style_delete', args=[style.pk]),
            {'next': reverse('admin_external_media_version_edit', args=[self.version.pk])},
        )
        self.assertRedirects(response, reverse('admin_external_media_version_edit', args=[self.version.pk]))
        self.assertFalse(SubtitleStyle.objects.filter(pk=style.pk).exists())

    def test_admin_panel_can_delete_subtitle_style_in_use_by_template(self):
        replacement = SubtitleStyle.objects.create(name='Estilo Reserva', font_size=41)
        style = SubtitleStyle.objects.create(name='Estilo Descartável', font_size=42)
        self.version.subtitle_style = style
        self.version.translated_subtitle_style = style
        self.version.save(update_fields=['subtitle_style', 'translated_subtitle_style', 'update_at'])

        response = self.client.post(
            reverse('admin_external_media_subtitle_style_delete', args=[style.pk]),
            {'next': reverse('admin_external_media_version_edit', args=[self.version.pk])},
        )
        self.assertRedirects(response, reverse('admin_external_media_version_edit', args=[self.version.pk]))
        self.assertFalse(SubtitleStyle.objects.filter(pk=style.pk).exists())
        self.version.refresh_from_db()
        self.assertEqual(self.version.subtitle_style_id, replacement.pk)
        self.assertIsNone(self.version.translated_subtitle_style_id)

    def test_admin_panel_can_create_background_music_from_version_page(self):
        response = self.client.post(reverse('admin_external_media_background_music_save'), {
            'next': reverse('admin_external_media_version_edit', args=[self.version.pk]),
            'bgmusic-name': 'Base Instrumental',
            'bgmusic-category': 'instrumental',
            'bgmusic-tempo': 'media',
            'bgmusic-audio_file': SimpleUploadedFile('base.mp3', b'audio', content_type='audio/mpeg'),
        })
        self.assertRedirects(response, reverse('admin_external_media_version_edit', args=[self.version.pk]))
        track = BackgroundMusicTrack.objects.get(name='Base Instrumental')
        self.assertEqual(track.category, 'instrumental')
        self.assertTrue(bool(track.audio_file))

    def test_admin_panel_can_create_mastering_profile_from_version_page(self):
        response = self.client.post(reverse('admin_external_media_mastering_profile_save'), {
            'next': reverse('admin_external_media_version_edit', args=[self.version.pk]),
            'masterprofile-name': 'Telão Teste',
            'masterprofile-target_lufs': '-14.0',
            'masterprofile-true_peak_db': '-1.5',
            'masterprofile-limiter_enabled': 'on',
        })
        self.assertRedirects(response, reverse('admin_external_media_version_edit', args=[self.version.pk]))
        profile = MasteringProfile.objects.get(name='Telão Teste')
        self.assertEqual(profile.code, 'telao-teste')
        self.assertEqual(float(profile.target_lufs), -14.0)
        self.assertTrue(profile.limiter_enabled)
        self.assertFalse(profile.bus_compression_enabled)

    def test_admin_panel_saves_audio_mixing_and_mastering_toggles(self):
        profile = MasteringProfile.objects.create(name='PA Igreja Teste', code='pa-igreja-teste')
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(
                dialogue_processing_enabled='on',
                dialogue_processing_config_raw='{"compression_ratio": 3, "deesser_enabled": true}',
                audio_mixing_enabled='on',
                audio_ducking_enabled='on',
                audio_spectral_ducking_enabled='on',
                audio_mastering_enabled='on',
                mastering_profile=profile.pk,
                audio_mixing_config_raw='{"base_duck_db": 6}',
            ),
        )
        self.assertRedirects(
            response,
            reverse('admin_external_media_template_detail', args=[self.template.pk]),
        )
        self.version.refresh_from_db()
        self.assertTrue(self.version.dialogue_processing_enabled)
        self.assertEqual(
            self.version.dialogue_processing_config, {'compression_ratio': 3, 'deesser_enabled': True},
        )
        self.assertTrue(self.version.audio_mixing_enabled)
        self.assertTrue(self.version.audio_ducking_enabled)
        self.assertTrue(self.version.audio_spectral_ducking_enabled)
        self.assertTrue(self.version.audio_mastering_enabled)
        self.assertEqual(self.version.mastering_profile_id, profile.pk)
        self.assertEqual(self.version.audio_mixing_config, {'base_duck_db': 6})

    def test_admin_panel_saves_upload_processing_mode(self):
        mode = MediaTemplateVersion.UploadProcessing.ON_GENERATE
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(upload_processing=mode),
        )
        self.assertRedirects(response, reverse('admin_external_media_template_detail', args=[self.template.pk]))
        self.version.refresh_from_db()
        self.assertEqual(self.version.upload_processing, mode)

    def test_admin_panel_saves_bilingual_language_strategy(self):
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(
                language_mode='bilingual_source',
                spoken_languages=['pt', 'en'],
                translated_language='en',
            ),
        )
        self.assertRedirects(
            response,
            reverse('admin_external_media_template_detail', args=[self.template.pk]),
        )
        self.version.refresh_from_db()
        self.assertEqual(self.version.default_settings['language_mode'], 'bilingual_source')
        self.assertEqual(self.version.default_settings['spoken_languages'], ['pt', 'en'])
        self.assertEqual(self.version.output_languages, ['pt', 'en'])

    def test_admin_panel_single_language_strategy_outputs_only_default_language(self):
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(
                language_mode='single',
                spoken_languages=['pt', 'en'],
                translated_language='en',
            ),
        )
        self.assertRedirects(
            response,
            reverse('admin_external_media_template_detail', args=[self.template.pk]),
        )
        self.version.refresh_from_db()
        self.assertEqual(self.version.default_settings['language_mode'], 'single')
        self.assertEqual(self.version.default_settings['spoken_languages'], ['pt'])
        self.assertEqual(self.version.output_languages, ['pt'])

    def test_admin_panel_translated_language_strategy_sets_translation_target(self):
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(
                language_mode='translated',
                spoken_languages=['pt'],
                translated_language='en',
            ),
        )
        self.assertRedirects(
            response,
            reverse('admin_external_media_template_detail', args=[self.template.pk]),
        )
        self.version.refresh_from_db()
        self.assertEqual(self.version.default_settings['language_mode'], 'translated')
        self.assertEqual(self.version.default_settings['translated_language'], 'en')
        self.assertEqual(self.version.output_languages, ['pt', 'en'])

    def test_admin_panel_can_create_multiple_blocks_in_one_version_save(self):
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(
                **{
                    'blocks-TOTAL_FORMS': '2',
                    'blocks-0-name': 'Encerramento',
                    'blocks-0-description': 'Tela final do vídeo.',
                    'blocks-0-order': '2',
                    'blocks-0-is_required': 'on',
                    'blocks-0-min_occurrences': '1',
                    'blocks-0-max_occurrences': '1',
                    'blocks-1-name': 'Mensagem principal',
                    'blocks-1-description': 'Vídeo principal.',
                    'blocks-1-order': '1',
                    'blocks-1-is_required': 'on',
                    'blocks-1-min_occurrences': '1',
                    'blocks-1-max_occurrences': '1',
                },
            ),
        )
        self.assertRedirects(
            response,
            reverse('admin_external_media_template_detail', args=[self.template.pk]),
        )
        blocks = list(self.version.blocks.order_by('order'))
        self.assertEqual([block.name for block in blocks], ['Mensagem principal', 'Encerramento'])
        self.assertEqual([block.key for block in blocks], ['mensagem-principal', 'encerramento'])
        self.assertEqual([block.max_occurrences for block in blocks], [0, 0])

    def test_admin_panel_does_not_create_empty_block_on_save(self):
        block = MediaTemplateBlock.objects.create(
            version=self.version, key='video', name='Vídeo', order=1,
            is_required=True, min_occurrences=1, max_occurrences=1,
        )
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(
                **{
                    'blocks-TOTAL_FORMS': '2',
                    'blocks-INITIAL_FORMS': '1',
                    'blocks-0-id': str(block.pk),
                    'blocks-0-key': block.key,
                    'blocks-0-name': block.name,
                    'blocks-0-order': str(block.order),
                    'blocks-0-is_required': 'on',
                    'blocks-0-min_occurrences': '1',
                    'blocks-0-max_occurrences': '1',
                },
            ),
        )
        self.assertRedirects(
            response,
            reverse('admin_external_media_template_detail', args=[self.template.pk]),
        )
        self.assertEqual(self.version.blocks.count(), 1)

    def test_admin_panel_removes_used_block_only_from_new_version(self):
        block = MediaTemplateBlock.objects.create(
            version=self.version, key='video', name='Vídeo', order=1,
            is_required=True, min_occurrences=1, max_occurrences=1,
        )
        project = ExternalMediaProject.objects.create(
            name='Anúncio de outubro', template_version=self.version, created_by=self.member,
        )
        ProjectBlockMedia.objects.create(
            project=project, block=block, position=1, original_filename='take.mov',
            file=SimpleUploadedFile('take.mov', b'video'),
        )

        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(
                **{
                    'blocks-TOTAL_FORMS': '1',
                    'blocks-INITIAL_FORMS': '1',
                    'blocks-0-id': str(block.pk),
                    'blocks-0-key': block.key,
                    'blocks-0-name': block.name,
                    'blocks-0-order': str(block.order),
                    'blocks-0-is_required': 'on',
                    'blocks-0-min_occurrences': '1',
                    'blocks-0-max_occurrences': '1',
                    'blocks-0-DELETE': 'on',
                },
            ),
        )

        self.assertRedirects(response, reverse('admin_external_media_template_detail', args=[self.template.pk]))
        self.assertTrue(MediaTemplateBlock.objects.filter(pk=block.pk).exists())
        project.refresh_from_db()
        self.assertEqual(project.template_version_id, self.version.pk)
        self.assertTrue(project.block_media.filter(block=block).exists())
        self.assertNotEqual(self.template.current_version.pk, self.version.pk)
        self.assertFalse(self.template.current_version.blocks.exists())

    def test_admin_panel_can_still_delete_a_block_never_used_by_a_project(self):
        block = MediaTemplateBlock.objects.create(
            version=self.version, key='video', name='Vídeo', order=1,
            is_required=True, min_occurrences=1, max_occurrences=1,
        )

        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(
                **{
                    'blocks-TOTAL_FORMS': '1',
                    'blocks-INITIAL_FORMS': '1',
                    'blocks-0-id': str(block.pk),
                    'blocks-0-key': block.key,
                    'blocks-0-name': block.name,
                    'blocks-0-order': str(block.order),
                    'blocks-0-is_required': 'on',
                    'blocks-0-min_occurrences': '1',
                    'blocks-0-max_occurrences': '1',
                    'blocks-0-DELETE': 'on',
                },
            ),
        )

        self.assertRedirects(
            response,
            reverse('admin_external_media_template_detail', args=[self.template.pk]),
        )
        self.assertTrue(MediaTemplateBlock.objects.filter(pk=block.pk).exists())
        self.assertFalse(self.template.current_version.blocks.exists())

    def test_new_version_preserves_remaining_blocks_and_brolls(self):
        from website.models.external_media import TemplateBrollAsset

        removed = MediaTemplateBlock.objects.create(version=self.version, key='remove', name='Remover', order=1)
        kept = MediaTemplateBlock.objects.create(version=self.version, key='keep', name='Manter', order=2)
        asset = TemplateBrollAsset.objects.create(
            block=kept, file='broll/test.jpg', original_filename='test.jpg', description='Imagem', position=0,
        )
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(**{
                'blocks-TOTAL_FORMS': '2', 'blocks-INITIAL_FORMS': '2',
                'blocks-0-id': str(removed.pk), 'blocks-0-name': removed.name,
                'blocks-0-order': '1', 'blocks-0-DELETE': 'on',
                'blocks-1-id': str(kept.pk), 'blocks-1-name': kept.name,
                'blocks-1-order': '2', 'blocks-1-is_required': 'on',
                'blocks-1-min_occurrences': '1', 'blocks-1-max_occurrences': '0',
                'blocks-1-brolls_raw': json.dumps([{'id': asset.pk, 'description': 'Imagem atualizada'}]),
            }),
        )
        self.assertRedirects(response, reverse('admin_external_media_template_detail', args=[self.template.pk]))
        new_block = self.template.current_version.blocks.get()
        self.assertEqual(new_block.name, 'Manter')
        self.assertNotEqual(new_block.pk, kept.pk)
        self.assertEqual(new_block.default_brolls.get().description, 'Imagem atualizada')
        asset.refresh_from_db()
        self.assertEqual(asset.description, 'Imagem')

    def test_admin_panel_uses_checkboxes_for_advanced_plugins(self):
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(
                advanced_plugins=[
                    MediaTemplatePlugin.Code.SILENCE_REMOVAL,
                    MediaTemplatePlugin.Code.FILLER_REMOVAL,
                ],
                speech_edit_profile='conservative',
                trim_take_lead_silence='yes', trim_take_tail_silence='no', trim_internal_silence='no',
                silence_lead_margin_ms='900', silence_tail_margin_ms='600',
                filler_words='eh, hum, tipo',
            ),
        )
        self.assertRedirects(
            response,
            reverse('admin_external_media_template_detail', args=[self.template.pk]),
        )
        enabled_codes = set(
            self.version.plugins.filter(is_enabled=True).values_list('code', flat=True)
        )
        self.assertIn(MediaTemplatePlugin.Code.SILENCE_REMOVAL, enabled_codes)
        self.assertIn(MediaTemplatePlugin.Code.FILLER_REMOVAL, enabled_codes)
        self.assertNotIn(MediaTemplatePlugin.Code.AUTO_TRACKING, enabled_codes)
        silence = self.version.plugins.get(code=MediaTemplatePlugin.Code.SILENCE_REMOVAL)
        fillers = self.version.plugins.get(code=MediaTemplatePlugin.Code.FILLER_REMOVAL)
        self.assertEqual(silence.configuration['profile'], 'conservative')
        self.assertTrue(silence.configuration['trim_take_lead_silence'])
        self.assertFalse(silence.configuration['trim_take_tail_silence'])
        self.assertFalse(silence.configuration['trim_internal_silence'])
        self.assertEqual(silence.configuration['silence_lead_margin_ms'], 900)
        self.assertEqual(silence.configuration['silence_tail_margin_ms'], 600)
        self.assertEqual(fillers.configuration['filler_words'], ['eh', 'hum', 'tipo'])

    def test_admin_panel_keeps_off_context_detection_disabled(self):
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(),
        )
        self.assertRedirects(
            response,
            reverse('admin_external_media_template_detail', args=[self.template.pk]),
        )
        plugin = self.version.plugins.get(code=MediaTemplatePlugin.Code.OFF_CONTEXT_DETECTION)
        self.assertFalse(plugin.is_enabled)

    def test_admin_panel_saves_auto_reframe_priority(self):
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(
                language_mode='single',
                advanced_plugins=[MediaTemplatePlugin.Code.AUTO_TRACKING],
                auto_reframe_priority='body',
            ),
        )
        self.assertRedirects(
            response,
            reverse('admin_external_media_template_detail', args=[self.template.pk]),
        )
        plugin = self.version.plugins.get(code=MediaTemplatePlugin.Code.AUTO_TRACKING)
        self.assertTrue(plugin.is_enabled)
        self.assertEqual(plugin.configuration['priority'], 'body')
        self.assertEqual(plugin.configuration['safe_margin'], 0.15)
        self.assertEqual(plugin.configuration['top_margin'], 0.12)

    def test_admin_panel_saves_stable_full_body_reframe_priority(self):
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(
                language_mode='single',
                advanced_plugins=[MediaTemplatePlugin.Code.AUTO_TRACKING],
                auto_reframe_priority='full_body',
            ),
        )
        self.assertRedirects(response, reverse('admin_external_media_template_detail', args=[self.template.pk]))
        plugin = self.version.plugins.get(code=MediaTemplatePlugin.Code.AUTO_TRACKING)
        self.assertEqual(plugin.configuration['priority'], 'full_body')
        self.assertEqual(plugin.configuration['top_margin'], 0.05)


    def test_template_accepts_existing_voice_activation_decimal(self):
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(duck_voice_activation_db='-48.0'),
        )
        self.assertEqual(response.status_code, 302)
        self.version.refresh_from_db()
        self.assertEqual(self.version.audio_mixing_config['voice_activation_db'], -48.0)

    def test_template_validation_summary_shows_all_forms_and_scene_errors(self):
        response = self.client.post(
            reverse('admin_external_media_version_edit', args=[self.version.pk]),
            self._version_edit_payload(name='', preset='999999', **{
                'blocks-TOTAL_FORMS': '1', 'blocks-INITIAL_FORMS': '1',
                'blocks-0-id': '999999', 'blocks-0-name': 'Cena inválida',
                'blocks-0-key': 'cena', 'blocks-0-order': '1',
            }),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Não foi possível salvar. Revise os itens abaixo:')
        self.assertContains(response, 'Template — Nome')
        self.assertContains(response, 'Configuração — Preset de renderização')
        self.assertContains(response, 'Cena 1')
        self.assertContains(response, 'href="#scene-1"')

    def test_template_validation_summary_reports_missing_formset_management_data(self):
        data = self._version_edit_payload()
        del data['blocks-TOTAL_FORMS']
        response = self.client.post(reverse('admin_external_media_version_edit', args=[self.version.pk]), data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Cenas:')
        self.assertContains(response, 'blocks-TOTAL_FORMS')


class ExternalMediaRetryTests(ExternalMediaFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        self.client.force_login(self.user)

    @patch('website.views.external_media.prepare_external_media.delay')
    def test_legacy_job_can_be_retried_after_error(self, delay):
        delay.return_value.id = 'task-retry-job'
        job = self.make_job(status=ExternalMediaJob.Status.ERROR)
        job.error_message = 'Falhou na tradução'
        job.save(update_fields=['error_message', 'update_at'])
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('external_media_retry', args=[job.public_id]))
        self.assertRedirects(response, reverse('external_media_detail', args=[job.public_id]))
        job.refresh_from_db()
        self.assertEqual(job.status, ExternalMediaJob.Status.PENDING)
        self.assertEqual(job.celery_task_id, 'task-retry-job')


class TranscriptionGroupingTests(SimpleTestCase):
    @patch('website.external_media.services.AudioExtractor.extract')
    def test_timeout_retries_only_failed_chunk_in_smaller_parts_with_offsets(self, extract):
        timeout = AIServiceError('Falha na transcrição')
        timeout.__cause__ = APITimeoutError(request=httpx.Request('POST', 'https://api.example.test'))
        ai_service = Mock()
        ai_service.transcribe_segments.side_effect = [
            [TranscriptionSegment(100, 200, 'antes', 'word')],
            timeout,
            [TranscriptionSegment(1000, 1200, 'primeiro', 'word')],
            [TranscriptionSegment(300, 500, 'segundo', 'word')],
        ]
        extract.return_value = [AudioChunk(Path('/tmp/part1.mp3'), 0), AudioChunk(Path('/tmp/part2.mp3'), 120000)]
        result = TranscriptionService(ai_service=ai_service).transcribe_detailed(
            [AudioChunk(Path('/tmp/first.mp3'), 0), AudioChunk(Path('/tmp/second.mp3'), 300000)], 'pt',
        )
        self.assertEqual([(item.start_ms, item.text) for item in result], [
            (100, 'antes'), (301000, 'primeiro'), (420300, 'segundo'),
        ])
        self.assertEqual(ai_service.transcribe_segments.call_count, 4)
        self.assertEqual(extract.call_args.kwargs['chunk_seconds'], 120)

    @patch('website.external_media.services.AudioExtractor.extract')
    def test_other_transcription_errors_are_not_retried(self, extract):
        ai_service = Mock()
        ai_service.transcribe_segments.side_effect = AIServiceError('Falha na transcrição')
        with self.assertRaises(AIServiceError):
            TranscriptionService(ai_service=ai_service).transcribe_detailed([AudioChunk(Path('/tmp/audio.mp3'), 0)], 'pt')
        extract.assert_not_called()

    def test_detailed_transcription_uses_literal_prompt_for_filler_removal(self):
        ai_service = Mock()
        ai_service.transcribe_segments.return_value = [
            TranscriptionSegment(0, 250, 'eee', 'word'),
        ]
        service = TranscriptionService(ai_service=ai_service)

        service.transcribe_detailed(
            [AudioChunk(Path('/tmp/audio.mp3'), 0)],
            'pt',
            preserve_disfluencies=True,
        )

        prompt = ai_service.transcribe_segments.call_args.kwargs['prompt']
        self.assertIn('Não omita nem corrija hesitações', prompt)
        self.assertIn('eee', prompt)
        self.assertIn('hamm', prompt)

    def test_group_for_subtitles_merges_close_words_without_boundaries(self):
        words = [
            TranscriptionSegment(0, 300, 'Bom', 'word'),
            TranscriptionSegment(320, 600, 'dia', 'word'),
            TranscriptionSegment(650, 900, 'igreja', 'word'),
        ]
        cues = TranscriptionService.group_for_subtitles(words)
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0].text, 'Bom dia igreja')

    def test_group_for_subtitles_splits_cue_at_block_boundary(self):
        # Without a boundary these five words (all within 900ms of each other) would be
        # merged into a single cue, mixing the end of block "a" with the start of block "b".
        words = [
            TranscriptionSegment(0, 300, 'Bom', 'word'),
            TranscriptionSegment(320, 600, 'dia', 'word'),
            TranscriptionSegment(650, 900, 'igreja', 'word'),
            TranscriptionSegment(950, 1200, 'Vamos', 'word'),
            TranscriptionSegment(1220, 1500, 'começar', 'word'),
        ]
        cues = TranscriptionService.group_for_subtitles(words, block_boundaries_ms=[900])

        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].text, 'Bom dia igreja')
        self.assertEqual(cues[0].end_ms, 900)
        self.assertEqual(cues[1].text, 'Vamos começar')
        self.assertEqual(cues[1].start_ms, 950)

    def test_crossing_word_is_shown_once_within_assigned_block(self):
        words = [
            TranscriptionSegment(700, 900, 'primeira', 'word'),
            TranscriptionSegment(950, 1120, 'agora', 'word'),
            TranscriptionSegment(1180, 1300, 'segunda', 'word'),
        ]
        cues = TranscriptionService.group_for_subtitles(words, block_boundaries_ms=[1000])
        self.assertEqual([(cue.start_ms, cue.end_ms, cue.text) for cue in cues], [
            (700, 900, 'primeira'), (1000, 1300, 'agora segunda'),
        ])

    def test_internal_take_boundary_does_not_split_block(self):
        job = SimpleNamespace(project=SimpleNamespace(configuration={'block_ranges': [
            {'start_ms': 0, 'end_ms': 1000, 'block_id': 1, 'block_key': 'a'},
            {'start_ms': 1000, 'end_ms': 2000, 'block_id': 1, 'block_key': 'a'},
            {'start_ms': 2000, 'end_ms': 3000, 'block_id': 2, 'block_key': 'b'},
        ]}))
        self.assertEqual(ExternalMediaPipeline._block_boundaries_ms(job), [2000])

    def test_cached_words_replace_only_complete_matching_segments(self):
        segments = [
            TranscriptionSegment(100, 900, 'Bom dia!', 'segment'),
            TranscriptionSegment(1000, 1800, 'Outra frase', 'segment'),
        ]
        words = [
            TranscriptionSegment(120, 300, 'Bom', 'word'),
            TranscriptionSegment(350, 800, 'dia!', 'word'),
            TranscriptionSegment(1100, 1500, 'Outra', 'word'),
        ]
        result = TranscriptionService.recover_cached_words(segments, words)
        self.assertEqual(result, words[:2] + segments[1:])

    def test_group_for_subtitles_ignores_boundaries_far_from_any_word(self):
        words = [
            TranscriptionSegment(0, 300, 'Bom', 'word'),
            TranscriptionSegment(320, 600, 'dia', 'word'),
        ]
        cues = TranscriptionService.group_for_subtitles(words, block_boundaries_ms=[50000])
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0].text, 'Bom dia')

    def test_group_for_subtitles_keeps_segment_text_inside_assigned_block(self):
        segments = [TranscriptionSegment(0, 900, 'Bom dia igreja', 'segment')]
        cues = TranscriptionService.group_for_subtitles(segments, block_boundaries_ms=[400])
        self.assertEqual(cues, [TranscriptionSegment(400, 900, 'Bom dia igreja', 'segment')])

    def test_subtitles_exclude_items_that_touch_an_intact_block(self):
        items = [
            TranscriptionSegment(100, 700, 'Legenda normal', 'word'),
            TranscriptionSegment(800, 1300, 'Bloco intacto', 'word'),
            TranscriptionSegment(1450, 1800, 'Também normal', 'word'),
        ]

        filtered = TranscriptionService.exclude_protected_ranges(items, [
            {'start_ms': 750, 'end_ms': 1400},
        ])

        self.assertEqual([item.text for item in filtered], ['Legenda normal', 'Também normal'])

    def test_block_boundaries_ms_reads_configured_block_ranges(self):
        job = SimpleNamespace(project=SimpleNamespace(configuration={
            'block_ranges': [
                {'start_ms': 0, 'end_ms': 1000},
                {'start_ms': 1000, 'end_ms': 2500},
                {'start_ms': 2500, 'end_ms': 2500},
            ],
        }))
        boundaries = ExternalMediaPipeline._block_boundaries_ms(job)
        self.assertEqual(boundaries, [1000])

    def test_block_boundaries_ms_returns_empty_without_project(self):
        job = SimpleNamespace(project=None)
        self.assertEqual(ExternalMediaPipeline._block_boundaries_ms(job), [])


class OffContextDetectionTests(SimpleTestCase):
    def test_build_utterances_splits_on_long_pauses(self):
        words = [
            TranscriptionSegment(0, 300, 'Bom', 'word'),
            TranscriptionSegment(320, 600, 'dia', 'word'),
            TranscriptionSegment(2000, 2300, 'Vamos', 'word'),
            TranscriptionSegment(2320, 2600, 'começar', 'word'),
        ]
        utterances = build_utterances(words)
        self.assertEqual([item.text for item in utterances], ['Bom dia', 'Vamos começar'])
        self.assertEqual([item.id for item in utterances], [1, 2])
        self.assertEqual(utterances[1].start_ms, 2000)

    def test_build_utterances_caps_long_runs_without_pauses(self):
        words = [
            TranscriptionSegment(index * 200, index * 200 + 150, f'palavra{index}', 'word')
            for index in range(35)
        ]
        utterances = build_utterances(words)
        self.assertGreater(len(utterances), 1)
        self.assertTrue(all(len(item.text.split()) <= 28 for item in utterances))

    def test_analyze_skips_ai_call_with_too_few_utterances(self):
        ai = Mock()
        words = [TranscriptionSegment(0, 300, 'Amém', 'word')]
        plan = OffContextAnalyzer(ai_service=ai).analyze(words, 5000)
        self.assertEqual(plan.cuts, ())
        ai.generate_text.assert_not_called()

    def test_analyze_maps_ai_response_to_cut_boundaries(self):
        words = [
            TranscriptionSegment(0, 400, 'Deixa', 'word'),
            TranscriptionSegment(420, 800, 'eu', 'word'),
            TranscriptionSegment(820, 1200, 'recomeçar.', 'word'),
            TranscriptionSegment(1900, 2300, 'Hoje', 'word'),
            TranscriptionSegment(2320, 2700, 'vamos', 'word'),
            TranscriptionSegment(2720, 3200, 'falar.', 'word'),
        ]
        ai = Mock()
        ai.generate_text.return_value = json.dumps({
            'cuts': [{'start_id': 1, 'end_id': 1, 'category': 'speech_error', 'reason': 'Pediu para recomeçar'}],
        })
        plan = OffContextAnalyzer(ai_service=ai).analyze(words, 4000)

        self.assertEqual(len(plan.cuts), 1)
        cut = plan.cuts[0]
        self.assertEqual(cut.kind, 'off_context')
        self.assertEqual((cut.start_ms, cut.end_ms), (0, 1200))
        self.assertIn('Pediu para recomeçar', cut.label)

    def test_analyze_ignores_invalid_json_response(self):
        words = [
            TranscriptionSegment(0, 400, 'Um', 'word'),
            TranscriptionSegment(420, 800, 'dois', 'word'),
            TranscriptionSegment(1900, 2300, 'três', 'word'),
        ]
        ai = Mock()
        ai.generate_text.return_value = 'not json at all'
        plan = OffContextAnalyzer(ai_service=ai).analyze(words, 3000)
        self.assertEqual(plan.cuts, ())

    def test_analyze_ignores_cuts_with_unknown_ids(self):
        words = [
            TranscriptionSegment(0, 400, 'Um', 'word'),
            TranscriptionSegment(420, 800, 'dois', 'word'),
            TranscriptionSegment(1900, 2300, 'três', 'word'),
        ]
        ai = Mock()
        ai.generate_text.return_value = json.dumps({'cuts': [{'start_id': 99, 'end_id': 100, 'reason': 'x'}]})
        plan = OffContextAnalyzer(ai_service=ai).analyze(words, 3000)
        self.assertEqual(plan.cuts, ())

    def test_analyze_survives_an_ai_service_error(self):
        words = [
            TranscriptionSegment(0, 400, 'Um', 'word'),
            TranscriptionSegment(420, 800, 'dois', 'word'),
            TranscriptionSegment(1900, 2300, 'três', 'word'),
        ]
        ai = Mock()
        ai.generate_text.side_effect = AIServiceError('indisponível')
        plan = OffContextAnalyzer(ai_service=ai).analyze(words, 3000)
        self.assertEqual(plan.cuts, ())


class ProtectedFileResponseRangeTests(SimpleTestCase):
    @override_settings(USE_S3=True)
    def test_asgi_explicit_download_streams_s3_as_attachment(self):
        file = Mock()
        file.name = 'video.mp4'
        file.storage.location = 'private_media'
        file.storage.bucket_name = 'test-bucket'
        body = Mock()
        body.iter_chunks.return_value = iter([b'first', b'second'])
        file.storage.connection.meta.client.get_object.return_value = {'Body': body, 'ContentLength': 11}
        request = AsyncRequestFactory().get('/asset?download=1')
        response = protected_file_response(request, file, force_stream=True)

        async def consume():
            return [chunk async for chunk in response.streaming_content]

        try:
            self.assertTrue(response.is_async)
            self.assertIn('attachment', response['Content-Disposition'])
            self.assertEqual(async_to_sync(consume)(), [b'first', b'second'])
            file.storage.url.assert_not_called()
            file.open.assert_not_called()
        finally:
            response.close()
        body.close.assert_called()

    @override_settings(USE_S3=True)
    def test_s3_download_redirects_to_signed_attachment(self):
        file = Mock()
        file.name = 'video.mp4'
        file.storage.url.return_value = 'https://storage.example/video'
        response = protected_file_response(RequestFactory().get('/asset?download=1'), file)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, 'https://storage.example/video')
        self.assertIn('attachment', file.storage.url.call_args.kwargs['parameters']['ResponseContentDisposition'])
        file.open.assert_not_called()

    @override_settings(USE_S3=False)
    def test_asgi_file_and_range_are_streamed_asynchronously(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = FileSystemStorage(location=directory)
            payload = b'0123456789' * 2000
            name = storage.save('video.mp4', ContentFile(payload))
            field = SimpleNamespace(name=name, size=len(payload), open=lambda mode: storage.open(name, mode))
            factory = AsyncRequestFactory()

            async def consume(response):
                return [chunk async for chunk in response.streaming_content]

            for request, expected in ((factory.get('/asset'), payload),
                                      (factory.get('/asset', headers={'range': 'bytes=4-8'}), payload[4:9])):
                response = protected_file_response(request, field)
                try:
                    self.assertTrue(response.is_async)
                    chunks = async_to_sync(consume)(response)
                    self.assertEqual(b''.join(chunks), expected)
                    if len(expected) == len(payload):
                        self.assertGreater(len(chunks), 1)
                finally:
                    response.close()

    @override_settings(USE_S3=True)
    def test_waveform_streams_protected_bytes_instead_of_redirecting_to_storage(self):
        file = Mock(name='audio')
        file.name = 'music.wav'
        file.size = 4
        file.storage.location = 'private_media'
        file.storage.bucket_name = 'test-bucket'
        body = Mock()
        body.iter_chunks.return_value = iter([b'wave'])
        file.storage.connection.meta.client.get_object.return_value = {'Body': body, 'ContentLength': 4}
        response = protected_file_response(RequestFactory().get('/music?waveform=1'), file)
        try:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b''.join(response.streaming_content), b'wave')
            file.storage.url.assert_not_called()
            file.open.assert_not_called()
        finally:
            response.close()

    def test_preview_supports_http_range_for_video_seeking(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = FileSystemStorage(location=directory)
            payload = b'0123456789ABCDEFGHIJ'
            name = storage.save('seek-test.bin', ContentFile(payload))

            class FakeFieldFile:
                def __init__(self):
                    self.name = name
                    self.storage = storage
                    self.size = len(payload)

                def open(self, mode='rb'):
                    return storage.open(self.name, mode)

            factory = RequestFactory()
            response = protected_file_response(
                factory.get('/asset?preview=1', HTTP_RANGE='bytes=4-8'),
                FakeFieldFile(),
            )
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response['Accept-Ranges'], 'bytes')
            self.assertEqual(response['Content-Range'], 'bytes 4-8/20')
            self.assertEqual(b''.join(response.streaming_content), b'45678')

            full = protected_file_response(factory.get('/asset?preview=1'), FakeFieldFile())
            self.assertEqual(full.status_code, 200)
            self.assertEqual(full['Accept-Ranges'], 'bytes')


class FFmpegRenderSmokeTests(SimpleTestCase):
    @staticmethod
    def _silent_wav(path, duration_ms=4000):
        with wave.open(str(path), 'wb') as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(16000)
            stream.writeframes(b'\x00\x00' * round(16000 * duration_ms / 1000))

    @staticmethod
    def _wav_with_voice(path, duration_ms, voice_ranges):
        """Build a small PCM fixture with clearly detectable speech-like activity."""
        rate = 16000
        samples = []
        for index in range(round(rate * duration_ms / 1000)):
            time_ms = index * 1000 / rate
            active = any(start <= time_ms < end for start, end in voice_ranges)
            value = round(12000 * math.sin(2 * math.pi * 220 * index / rate)) if active else 0
            samples.append(value)
        with wave.open(str(path), 'wb') as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(rate)
            stream.writeframes(struct.pack(f'<{len(samples)}h', *samples))

    def test_speech_edit_reduces_medium_silence_but_keeps_a_natural_pause(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = Path(directory) / 'analysis.wav'
            self._wav_with_voice(wav_path, 2400, [(100, 500), (1700, 2100)])
            words = [
                TranscriptionSegment(100, 500, 'Olá', 'word'),
                TranscriptionSegment(1700, 2100, 'pessoal', 'word'),
            ]
            plan = SpeechEditAnalyzer().analyze(
                words, wav_path, 2400, remove_fillers=False,
                configuration={'profile': 'balanced'},
            )
        self.assertEqual(plan.silence_count, 1)
        self.assertEqual(plan.cuts[0].duration_ms, 560)
        self.assertEqual(1700 - 500 - plan.cuts[0].duration_ms, 640)

    def test_proxy_trim_uses_accurate_output_seeking(self):
        runner = Mock()
        service = VideoAssemblyService(runner=runner)
        service._video_dimensions = Mock(return_value=(1920, 1080))
        service._duration_ms = Mock(return_value=10000)
        service._audio_timeline_filters = Mock(return_value=[
            'asetpts=PTS-STARTPTS', 'atrim=start=1.250:end=8.250', 'asetpts=PTS-STARTPTS',
        ])

        service.create_proxy(Path('/tmp/take.mov'), Path('/tmp/proxy.mp4'), 1250, 8250)

        command = runner.run.call_args.args[0]
        self.assertIn('trim=start=1.250:end=8.250,setpts=PTS-STARTPTS', command[command.index('-vf') + 1])
        self.assertIn('atrim=start=1.250:end=8.250,asetpts=PTS-STARTPTS', command[command.index('-af') + 1])

    def test_preview_proxy_rejects_delayed_audio_stream(self):
        runner = Mock()
        runner.run.return_value = json.dumps({
            'format': {'duration': '12.0'},
            'streams': [
                {'codec_type': 'video', 'start_time': '0.0', 'duration': '12.0'},
                {'codec_type': 'audio', 'start_time': '4.8', 'duration': '7.2'},
            ],
        })

        report = MediaQualityService(runner).validate_preview_proxy(
            Path('/tmp/delayed-proxy.mp4'), expected_duration_ms=12000,
        )

        self.assertFalse(report.ok)
        self.assertIn('O áudio do proxy não inicia sincronizado com o vídeo.', report.errors)

    def test_preview_proxy_rejects_unexpected_geometry(self):
        runner = Mock()
        runner.run.return_value = json.dumps({
            'format': {'duration': '12.0'},
            'streams': [
                {'codec_type': 'video', 'width': 640, 'height': 360, 'start_time': '0.0', 'duration': '12.0'},
                {'codec_type': 'audio', 'start_time': '0.0', 'duration': '12.0'},
            ],
        })

        report = MediaQualityService(runner).validate_preview_proxy(
            Path('/tmp/wrong-shape-proxy.mp4'), expected_width=360, expected_height=640,
        )

        self.assertFalse(report.ok)
        self.assertIn('A geometria do proxy diverge do preview planejado.', report.errors)

    def test_display_rotation_is_included_in_proxy_dimensions(self):
        runner = Mock()
        runner.run.return_value = json.dumps({
            'streams': [{
                'width': 1920,
                'height': 1080,
                'side_data_list': [{'rotation': 90}],
            }],
        })
        service = VideoAssemblyService(runner=runner)

        self.assertEqual(service._video_dimensions(Path('/tmp/phone.mov')), (1080, 1920))
        self.assertIn('-show_streams', runner.run.call_args.args[0])
        self.assertNotIn('stream_side_data=rotation', runner.run.call_args.args[0])
        service._duration_ms = Mock(return_value=1000)
        service._audio_timeline_filters = Mock(return_value=['asetpts=PTS-STARTPTS'])
        service.create_proxy(Path('/tmp/phone.mov'), Path('/tmp/proxy.mp4'))

        command = runner.run.call_args.args[0]
        self.assertIn(
            'scale=854:1518:flags=fast_bilinear,fps=30,setsar=1',
            command[command.index('-vf') + 1],
        )

    def test_speech_edit_trims_each_lead_before_the_acoustic_onset_margin(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = Path(directory) / 'analysis.wav'
            self._wav_with_voice(wav_path, 4200, [(1230, 1650), (3180, 3600)])
            words = [
                TranscriptionSegment(1300, 1630, 'Olá', 'word'),
                TranscriptionSegment(3250, 3580, 'pessoal', 'word'),
            ]
            plan = SpeechEditAnalyzer().analyze(
                words, wav_path, 4200, remove_fillers=False,
                configuration={'profile': 'balanced', 'trim_take_lead_silence': True},
                block_ranges=[
                    {'start_ms': 0, 'end_ms': 2100},
                    {'start_ms': 2100, 'end_ms': 4200},
                ],
            )

        self.assertEqual(plan.cuts, (SpeechCut(0, 480, 'silence'), SpeechCut(2100, 2430, 'silence')))

    def test_speech_edit_preserves_a_take_start_when_voice_onset_is_uncertain(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = Path(directory) / 'analysis.wav'
            self._silent_wav(wav_path, 1500)
            plan = SpeechEditAnalyzer().analyze(
                [TranscriptionSegment(900, 1200, 'Olá', 'word')],
                wav_path,
                1500,
                remove_fillers=False,
                configuration={'profile': 'balanced'},
                block_ranges=[{'start_ms': 0, 'end_ms': 1500}],
            )

        self.assertFalse(any(cut.start_ms == 0 for cut in plan.cuts))

    def test_speech_edit_never_uses_a_cross_take_gap_to_cut_the_next_take(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = Path(directory) / 'analysis.wav'
            self._silent_wav(wav_path, 2000)
            plan = SpeechEditAnalyzer().analyze(
                [
                    TranscriptionSegment(100, 400, 'Fim', 'word'),
                    TranscriptionSegment(1200, 1500, 'Início', 'word'),
                ],
                wav_path,
                2000,
                remove_fillers=False,
                configuration={'profile': 'balanced'},
                block_ranges=[
                    {'start_ms': 0, 'end_ms': 700},
                    {'start_ms': 700, 'end_ms': 2000},
                ],
            )

        self.assertEqual(plan.silence_count, 0)

    def test_speech_edit_keeps_an_internal_gap_when_it_contains_voice_activity(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = Path(directory) / 'analysis.wav'
            self._wav_with_voice(wav_path, 2600, [(100, 500), (1000, 1200), (2000, 2400)])
            plan = SpeechEditAnalyzer().analyze(
                [
                    TranscriptionSegment(100, 500, 'Primeira', 'word'),
                    TranscriptionSegment(2000, 2400, 'segunda', 'word'),
                ],
                wav_path,
                2600,
                remove_fillers=False,
                configuration={'profile': 'balanced'},
            )

        self.assertEqual(plan.silence_count, 0)

    def test_speech_edit_removes_verified_silence_after_the_last_phrase_of_a_take(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = Path(directory) / 'analysis.wav'
            self._wav_with_voice(wav_path, 2400, [(210, 660)])
            plan = SpeechEditAnalyzer().analyze(
                [TranscriptionSegment(200, 600, 'Encerramos', 'word')],
                wav_path,
                2400,
                remove_fillers=False,
                configuration={'profile': 'balanced'},
                block_ranges=[{'start_ms': 0, 'end_ms': 2400}],
            )

        self.assertIn(SpeechCut(1410, 2400, 'silence'), plan.cuts)

    def test_speech_edit_keeps_a_pause_without_safe_margins(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = Path(directory) / 'analysis.wav'
            self._silent_wav(wav_path)
            words = [
                TranscriptionSegment(100, 400, 'Uma', 'word'),
                TranscriptionSegment(900, 1200, 'frase', 'word'),
            ]
            plan = SpeechEditAnalyzer().analyze(
                words, wav_path, 1600, remove_fillers=False,
                configuration={'profile': 'balanced'},
            )

        self.assertEqual(plan.silence_count, 0)

    def test_speech_edit_only_removes_an_isolated_filler(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = Path(directory) / 'analysis.wav'
            self._silent_wav(wav_path)
            words = [
                TranscriptionSegment(100, 400, 'Olá', 'word'),
                TranscriptionSegment(800, 1000, 'hum', 'word'),
                TranscriptionSegment(1400, 1800, 'pessoal', 'word'),
                TranscriptionSegment(1850, 2000, 'eh', 'word'),
                TranscriptionSegment(2050, 2400, 'vamos', 'word'),
            ]
            plan = SpeechEditAnalyzer().analyze(
                words, wav_path, 3000, remove_silence=False,
                configuration={'profile': 'balanced'},
            )
        self.assertEqual(plan.filler_count, 1)
        self.assertEqual(plan.cuts[0].label, 'hum')
        self.assertNotIn('hum', [item.text for item in plan.remap_words(words)])
        self.assertIn('eh', [item.text for item in plan.remap_words(words)])

    def test_speech_edit_removes_isolated_filler_with_short_verified_pauses(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = Path(directory) / 'analysis.wav'
            self._silent_wav(wav_path)
            words = [
                TranscriptionSegment(100, 450, 'Olá', 'word'),
                TranscriptionSegment(570, 720, 'hum', 'word'),
                TranscriptionSegment(840, 1200, 'pessoal', 'word'),
            ]
            plan = SpeechEditAnalyzer().analyze(
                words, wav_path, 2000, remove_silence=False,
                configuration={'profile': 'balanced'},
            )

        self.assertEqual(plan.filler_count, 1)
        self.assertEqual(plan.cuts[0].label, 'hum')

    def test_speech_edit_recognizes_stretched_filler_spellings(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = Path(directory) / 'analysis.wav'
            self._silent_wav(wav_path)
            words = [
                TranscriptionSegment(100, 400, 'Olá', 'word'),
                TranscriptionSegment(650, 900, 'eee', 'word'),
                TranscriptionSegment(1150, 1450, 'pessoal', 'word'),
                TranscriptionSegment(1700, 1950, 'hamm', 'word'),
                TranscriptionSegment(2200, 2500, 'vamos', 'word'),
            ]
            plan = SpeechEditAnalyzer().analyze(
                words,
                wav_path,
                3000,
                remove_silence=False,
                configuration={'profile': 'balanced', 'filler_words': ['eh', 'hum']},
            )

        self.assertEqual(plan.filler_count, 2)
        self.assertEqual([cut.label for cut in plan.cuts], ['eee', 'hamm'])

    def test_speech_edit_keeps_adjacent_filler_even_when_selected(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = Path(directory) / 'analysis.wav'
            self._silent_wav(wav_path)
            words = [
                TranscriptionSegment(100, 350, 'É', 'word'),
                TranscriptionSegment(420, 780, 'verdade', 'word'),
            ]
            plan = SpeechEditAnalyzer().analyze(
                words, wav_path, 1200, remove_silence=False,
                configuration={'profile': 'balanced', 'filler_words': ['é']},
            )

        self.assertEqual(plan.filler_count, 0)

    def test_background_voice_removal_cuts_only_clearly_quieter_utterances(self):
        service = BackgroundVoiceRemovalService(Mock())
        utterances = [
            QuietUtterance(0, 800, -22),
            QuietUtterance(1200, 1700, -36),
            QuietUtterance(2100, 2900, -21),
        ]
        cuts = service._quiet_cuts(utterances, [(0, 4000)], -21, 4000)

        self.assertEqual(len(cuts), 1)
        self.assertEqual((cuts[0].start_ms, cuts[0].end_ms), (1165, 2020))

    def test_background_voice_removal_splits_when_the_featured_speaker_returns(self):
        service = BackgroundVoiceRemovalService(Mock())
        activity = Mock()
        activity.average_db.side_effect = lambda start_ms, _end_ms: -42 if start_ms < 800 else -24
        words = [
            TranscriptionSegment(0, 300, 'Pergunta', 'word'),
            TranscriptionSegment(400, 700, 'do entrevistador', 'word'),
            TranscriptionSegment(800, 1100, 'Resposta', 'word'),
            TranscriptionSegment(1200, 1500, 'final', 'word'),
        ]

        utterances = service._utterances(words, [(0, 2000)], activity)
        cuts = service._quiet_cuts(utterances, [(0, 2000)], reference_db=-24, duration_ms=2000)

        self.assertEqual([(item.start_ms, item.end_ms) for item in utterances], [(0, 700), (800, 1500)])
        self.assertEqual([(cut.start_ms, cut.end_ms) for cut in cuts], [(0, 720)])

    def test_background_voice_removal_can_remove_a_long_clear_interviewer_turn(self):
        service = BackgroundVoiceRemovalService(Mock())
        utterances = [
            QuietUtterance(0, 4500, -42),
            QuietUtterance(5000, 5800, -24),
        ]

        cuts = service._quiet_cuts(utterances, [(0, 6000)], reference_db=-24, duration_ms=6000)

        self.assertEqual([(cut.start_ms, cut.end_ms) for cut in cuts], [(0, 4920)])

    def test_background_voice_removal_keeps_the_last_utterance_in_a_testimony(self):
        service = BackgroundVoiceRemovalService(Mock())
        utterances = [
            QuietUtterance(0, 700, -42),
            QuietUtterance(800, 1400, -24),
            QuietUtterance(1600, 2200, -42),
        ]

        cuts = service._quiet_cuts(utterances, [(0, 2400)], reference_db=-24, duration_ms=2400)

        self.assertEqual([(cut.start_ms, cut.end_ms) for cut in cuts], [(0, 720)])

    def test_community_diarization_removes_interviewer_between_featured_turns(self):
        service = BackgroundVoiceRemovalService(Mock(), diarizer=Mock())
        activity = Mock()
        activity.average_db.side_effect = lambda start, _end: -22 if start in {0, 2200} else -40
        turns = [
            SpeakerTurn(0, 900, 'speaker-a'),
            SpeakerTurn(1000, 2100, 'speaker-b'),
            SpeakerTurn(2200, 3200, 'speaker-a'),
        ]

        cuts, reference_db = service._speaker_cuts(turns, [(0, 3400)], activity, 3400)

        self.assertEqual(reference_db, -22)
        self.assertEqual([(cut.start_ms, cut.end_ms) for cut in cuts], [(980, 2120)])

    def test_protected_range_only_trims_the_overlapping_part_of_a_silence_cut(self):
        plan = SpeechEditPlan((SpeechCut(800, 1200, 'silence'),), 2000)

        safe = plan.without_ranges([{'start_ms': 1000, 'end_ms': 1500}])

        self.assertEqual(safe.cuts, (SpeechCut(800, 1000, 'silence'),))

    def test_speech_edit_detects_an_untranscribed_voiced_hesitation(self):
        activity = Mock()
        activity.voiced_regions.return_value = [(520, 850)]
        words = [
            TranscriptionSegment(100, 400, 'Eu', 'word'),
            TranscriptionSegment(1000, 1300, 'fui', 'word'),
        ]

        cuts = SpeechEditAnalyzer._untranscribed_filler_cuts(words, activity)

        self.assertEqual(cuts, [SpeechCut(490, 880, 'filler', 'hesitação')])

    def test_speech_edit_remaps_words_after_cut_and_crossfade(self):
        plan = SpeechEditPlan((SpeechCut(500, 1000, 'silence'),), 2000, crossfade_ms=40)
        remapped = plan.remap_words([TranscriptionSegment(1200, 1500, 'Depois', 'word')])
        self.assertEqual(remapped[0].start_ms, 700)
        self.assertEqual(remapped[0].end_ms, 1000)

    def test_speech_edit_maps_post_edit_timestamps_back_to_source(self):
        plan = SpeechEditPlan((SpeechCut(500, 1000, 'background_voice'),), 2000, crossfade_ms=40)
        self.assertEqual(plan.source_time(300), 300)
        self.assertEqual(plan.source_time(700), 1200)
        self.assertEqual(plan.source_time(0), 0)

    def test_remap_time_shifts_only_timestamps_after_the_cut(self):
        plan = SpeechEditPlan((SpeechCut(500, 1000, 'silence'),), 2000, crossfade_ms=40)
        self.assertEqual(plan.remap_time(300), 300)
        self.assertEqual(plan.remap_time(1200), 700)
        self.assertEqual(plan.remap_time(0), 0)

    def test_speech_edit_plan_normalizes_overlapping_cuts_before_remapping(self):
        plan = SpeechEditPlan.normalized([
            SpeechCut(500, 1200, 'silence'),
            SpeechCut(900, 1500, 'background_voice'),
        ], 3000)

        self.assertEqual(plan.cuts, (SpeechCut(500, 1500, 'background_voice'),))
        self.assertEqual(plan.saved_ms, 1000)
        self.assertEqual(plan.remap_time(2000), 1000)

    def test_speech_edit_preserves_a_short_approved_interval_between_nearby_cuts(self):
        plan = SpeechEditPlan.normalized([
            SpeechCut(100, 200, 'manual'),
            SpeechCut(250, 350, 'manual'),
        ], 500)

        self.assertEqual(
            SpeechEditService._keep_intervals(plan),
            [(0, 100), (200, 250), (350, 500)],
        )

    def test_proxy_timeline_validation_rejects_large_duration_drift(self):
        configuration = {
            'analysis_source_duration_ms': 10000,
            'analysis_source_block_ranges': [
                {'block_key': 'testimony', 'block_name': 'Testemunho', 'start_ms': 0, 'end_ms': 10000},
            ],
        }

        with self.assertRaisesMessage(ExternalMediaError, 'perderam sincronismo'):
            ExternalMediaProjectPipeline._validate_analysis_timeline(
                configuration,
                12000,
                [{'block_key': 'testimony', 'start_ms': 0, 'end_ms': 12000}],
            )

    def test_final_render_remaps_review_cuts_after_accumulated_take_drift(self):
        analysis_ranges = [
            {'block_key': 'a', 'start_ms': 0, 'end_ms': 1000},
            {'block_key': 'b', 'start_ms': 1000, 'end_ms': 2000},
            {'block_key': 'c', 'start_ms': 2000, 'end_ms': 3000},
        ]
        final_ranges = [
            {'block_key': 'a', 'start_ms': 0, 'end_ms': 1033},
            {'block_key': 'b', 'start_ms': 1033, 'end_ms': 2066},
            {'block_key': 'c', 'start_ms': 2066, 'end_ms': 3099},
        ]

        cuts = ExternalMediaProjectPipeline._remap_analysis_cuts_to_final(
            [SpeechCut(2100, 2300, 'manual', 'Corte manual')],
            analysis_ranges,
            final_ranges,
            3099,
        )

        self.assertEqual(cuts, [SpeechCut(2166, 2366, 'manual', 'Corte manual')])

    def test_source_local_validation_accepts_2250ms_accumulated_legacy_proxy_drift(self):
        analysis, final, cursor = [], [], 0
        for index in range(47):
            duration = 3000 + (48 if index < 46 else 42)
            analysis.append({'block_key': str(index), 'start_ms': cursor, 'end_ms': cursor + duration})
            final.append({'block_key': str(index), 'start_ms': index * 3000, 'end_ms': (index + 1) * 3000})
            cursor += duration
        configuration = {'analysis_source_duration_ms': cursor, 'analysis_source_block_ranges': analysis}
        intervals = [{'source_index': index, 'start_ms': 100, 'end_ms': 200} for index in range(47)]
        report = ExternalMediaProjectPipeline._validate_analysis_timeline(
            configuration, 141000, final, source_intervals=intervals,
        )
        self.assertTrue(report['ok'])
        self.assertEqual(report['duration_drift_ms'], 2250)
        self.assertEqual(report['largest_block_drift_ms'], 48)
        self.assertEqual(report['coordinate_space'], 'source_local')
        with self.assertRaisesMessage(ExternalMediaError, 'perderam sincronismo'):
            ExternalMediaProjectPipeline._validate_analysis_timeline(configuration, 141000, final)

    def test_source_local_validation_still_rejects_changed_sources(self):
        configuration = {'analysis_source_duration_ms': 3000, 'analysis_source_block_ranges': [
            {'block_key': 'a', 'start_ms': 0, 'end_ms': 3000},
        ]}
        for ranges, message in [
            ([], 'quantidade de blocos'),
            ([{'block_key': 'b', 'start_ms': 0, 'end_ms': 3000}], 'ordem dos blocos'),
            ([{'block_key': 'a', 'start_ms': 0, 'end_ms': 5000}], 'não está sincronizado'),
        ]:
            with self.subTest(message=message), self.assertRaisesMessage(ExternalMediaError, message):
                ExternalMediaProjectPipeline._validate_analysis_timeline(
                    configuration, 5000, ranges,
                    source_intervals=[{'source_index': 0, 'start_ms': 100, 'end_ms': 200}],
                )

    def test_assembly_preflight_failure_happens_before_encoding(self):
        runner = Mock()
        service = VideoAssemblyService(runner=runner)
        preflight = Mock(side_effect=ExternalMediaError('Fonte incompatível'))
        with tempfile.TemporaryDirectory() as directory, patch.object(
            service, '_effective_duration_ms', return_value=1000,
        ), patch.object(service, '_normalize') as normalize:
            with self.assertRaisesMessage(ExternalMediaError, 'Fonte incompatível'):
                service.assemble(
                    [Path('a.mp4'), Path('b.mp4')], Path(directory) / 'out.mp4',
                    SimpleNamespace(width=160, height=90), Path(directory),
                    source_intervals=[{'source_index': 0, 'start_ms': 100, 'end_ms': 200}],
                    preflight=preflight,
                )
        preflight.assert_called_once()
        self.assertEqual(len(preflight.call_args.args[0]), 2)
        normalize.assert_not_called()
        runner.run.assert_not_called()

    def test_final_render_derives_cuts_from_the_exact_approved_preview_clips(self):
        revision = SimpleNamespace(
            source_manifest={'sources': [
                {'id': 'take-a', 'duration_ms': 1000, 'trim': {'start_ms': 0, 'end_ms': 1000}},
                {'id': 'take-b', 'duration_ms': 1000, 'trim': {'start_ms': 0, 'end_ms': 1000}},
            ]},
            timeline={'clips': [
                {'asset_id': 'take-a', 'source_in_ms': 0, 'source_out_ms': 1000},
                {'asset_id': 'take-b', 'source_in_ms': 0, 'source_out_ms': 100},
                {'asset_id': 'take-b', 'source_in_ms': 200, 'source_out_ms': 1000},
            ]},
        )
        final_ranges = [
            {'start_ms': 0, 'end_ms': 1033},
            {'start_ms': 1033, 'end_ms': 2066},
        ]

        cuts = ExternalMediaProjectPipeline._cuts_from_approved_timeline(
            revision, final_ranges, 2066,
        )

        self.assertEqual(cuts, [
            SpeechCut(1133, 1233, 'timeline', 'Corte aprovado no editor'),
        ])

    def test_approved_source_intervals_preserve_order_splits_and_local_times(self):
        sources = [AssemblySource(Path('a.mp4'), label='a', trim_start_ms=100, trim_end_ms=1100),
                   AssemblySource(Path('b.mp4'), label='b')]
        revision = SimpleNamespace(source_manifest={'sources': [
            {'id': 'a', 'trim': {'start_ms': 100, 'end_ms': 1100}}, {'id': 'b'},
        ]}, timeline={'clips': [
            {'asset_id': 'b', 'source_in_ms': 250, 'source_out_ms': 500},
            {'asset_id': 'a', 'source_in_ms': 300, 'source_out_ms': 600},
            {'asset_id': 'a', 'source_in_ms': 600, 'source_out_ms': 630},
        ]})
        intervals = ExternalMediaProjectPipeline._approved_source_intervals(revision, sources)
        self.assertEqual([(i['source_index'], i['start_ms'], i['end_ms']) for i in intervals],
                         [(1, 250, 500), (0, 200, 500), (0, 500, 530)])
        sources[0] = AssemblySource(Path('a.mp4'), label='a', trim_start_ms=200, trim_end_ms=1100)
        with self.assertRaisesMessage(ExternalMediaError, 'limites de um take mudaram'):
            ExternalMediaProjectPipeline._approved_source_intervals(revision, sources)

    def test_approved_source_intervals_use_latest_vertical_transform_seen_in_editor(self):
        source = AssemblySource(Path('take.mp4'), label='take', trim_start_ms=0, trim_end_ms=5000)
        old_transform = {'scale': 1.25, 'x': 0, 'y': -1}
        approved_transform = {'scale': 1.25, 'x': 0, 'y': 1}
        revision = SimpleNamespace(
            source_manifest={'sources': [{
                'id': 'take', 'duration_ms': 5000,
                'trim': {'start_ms': 0, 'end_ms': 5000},
            }]},
            timeline={'clips': [{
                'asset_id': 'take', 'source_in_ms': 0, 'source_out_ms': 5000,
            }]},
            edit_decision_set={'operations': [{
                'id': 'old', 'type': 'reframe', 'source_id': 'take', 'enabled': True,
                'metadata': {
                    'segment_start_ms': 0, 'segment_end_ms': 5000,
                    'manual_transform': old_transform,
                },
            }, {
                'id': 'approved', 'type': 'reframe', 'source_id': 'take', 'enabled': True,
                'metadata': {
                    'segment_start_ms': 0, 'segment_end_ms': 5000,
                    'manual_transform': approved_transform,
                },
            }]},
        )

        intervals = ExternalMediaProjectPipeline._approved_source_intervals(revision, [source])

        self.assertEqual(len(intervals), 1)
        self.assertEqual(intervals[0]['manual_transform'], approved_transform)

    def test_approved_final_master_does_not_apply_global_cuts_again(self):
        revision = SimpleNamespace(pk=4, revision=2, edit_decision_set={'operations': []},
            source_manifest={'sources': [{'id': 'a', 'duration_ms': 1000}]},
            timeline={'clips': [
                {'asset_id': 'a', 'source_in_ms': 0, 'source_out_ms': 400},
                {'asset_id': 'a', 'source_in_ms': 600, 'source_out_ms': 1000},
            ]})
        ranges = [{'start_ms': 0, 'end_ms': 1000, 'block_key': 'a'}]
        project = SimpleNamespace(public_id='test', approved_timeline_revision=revision,
            current_timeline_revision=revision, render_job=SimpleNamespace(pk=1),
            configuration={'analysis_source_duration_ms': 1000, 'analysis_source_block_ranges': ranges},
            template_version=SimpleNamespace(preset=SimpleNamespace(width=160, height=90),
                lut_intensity=0, music_volume=0, audio_mastering_enabled=False,
                dialogue_processing_enabled=False, audio_noise_cleanup_enabled=False), save=Mock())
        pipeline = ExternalMediaProjectPipeline()
        pipeline.templates = Mock()
        pipeline.templates.enabled_plugins.return_value = []
        pipeline.assembly = Mock(last_block_ranges=ranges)
        pipeline.quality = Mock()
        pipeline.quality.validate_media.return_value.as_dict.return_value = {'ok': True}
        with tempfile.TemporaryDirectory() as directory, patch.object(
            pipeline, '_materialize', return_value=([AssemblySource(Path('a.mp4'), label='a')], None, None),
        ), patch.object(pipeline, '_update'), patch(
            'website.external_media.services.replace_file_safely',
        ), patch.object(SpeechEditService, 'apply') as apply_cuts:
            pipeline._prepare_final_master(project, Path(directory))
        apply_cuts.assert_not_called()
        intervals = pipeline.assembly.assemble.call_args.kwargs['source_intervals']
        self.assertEqual([(i['start_ms'], i['end_ms']) for i in intervals], [(0, 400), (600, 1000)])
        self.assertEqual(pipeline.quality.validate_media.call_args.kwargs['expected_duration_ms'], 800)
        self.assertEqual(project.configuration['render_contract']['cut_source'], 'approved_source_intervals')

    def test_quality_control_rejects_subtitles_over_intact_blocks(self):
        cue = SimpleNamespace(start_ms=900, end_ms=1400, cue_index=3)
        track = SimpleNamespace(language='pt', cues=SimpleNamespace(all=lambda: [cue]))

        report = MediaQualityService.validate_subtitles(
            [track], [{'start_ms': 1000, 'end_ms': 2000}],
        )

        self.assertFalse(report.ok)
        self.assertEqual(report.metrics['protected_subtitle_overlaps'], [{'language': 'pt', 'cue': 3}])

    def test_quality_control_validates_real_audio_and_video_streams(self):
        runner = FFmpegRunner()
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'quality.mp4'
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'color=c=blue:s=320x240:d=2',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2', '-shortest',
                '-c:v', 'libx264', '-c:a', 'aac', str(output),
            ])
            report = MediaQualityService(runner).validate_media(
                output, expected_duration_ms=2000, deep_audio=True,
            )

        self.assertTrue(report.ok, report.errors)
        self.assertTrue(report.metrics['has_video'])
        self.assertTrue(report.metrics['has_audio'])

    def test_speech_edit_ffmpeg_applies_lightweight_join(self):
        runner = FFmpegRunner()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source = workdir / 'source.mp4'
            output = workdir / 'edited.mp4'
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'color=c=blue:s=320x240:d=2',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2', '-shortest',
                '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ])
            SpeechEditService(runner).apply(
                source, output, SpeechEditPlan((SpeechCut(700, 1200, 'silence'),), 2000, 40),
            )
            output_exists = output.exists()
            duration = SpeechEditService(runner).duration_ms(output)
        self.assertTrue(output_exists)
        self.assertLess(duration, 1600)
        self.assertGreater(duration, 1450)

    def test_speech_edit_ffmpeg_keeps_a_short_clip_between_two_cuts(self):
        runner = FFmpegRunner()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source = workdir / 'source.mp4'
            output = workdir / 'edited.mp4'
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'testsrc=size=320x240:rate=30:duration=0.5',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=0.5', '-shortest',
                '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ])
            plan = SpeechEditPlan.normalized([
                SpeechCut(100, 200, 'manual'),
                SpeechCut(270, 350, 'manual'),
            ], 500)
            SpeechEditService(runner).apply(source, output, plan)
            duration = SpeechEditService(runner).duration_ms(output)

        # Keeps 0-100, 200-270 and 350-500. The former 80 ms filter silently
        # discarded the middle 70 ms and produced a visibly shorter result.
        self.assertGreaterEqual(duration, 290)
        self.assertLessEqual(duration, 380)

    def test_speech_edit_keeps_audio_and_video_aligned_after_many_cuts(self):
        runner = FFmpegRunner()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source = workdir / 'source.mp4'
            output = workdir / 'edited.mp4'
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'testsrc=size=320x240:rate=24:duration=8',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=8', '-shortest',
                '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ])
            cuts = tuple(SpeechCut(start, start + 120, 'silence') for start in range(800, 7200, 800))
            SpeechEditService(runner).apply(source, output, SpeechEditPlan(cuts, 8000, 40))
            output_exists = output.exists()
            duration = SpeechEditService(runner).duration_ms(output)
            stream_info = json.loads(runner.run([
                'ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type,duration',
                '-of', 'json', str(output),
            ]))
            stream_durations = {
                item['codec_type']: float(item['duration'])
                for item in stream_info['streams']
                if item.get('duration')
            }
        self.assertTrue(output_exists)
        self.assertLess(duration, 7300)
        self.assertLess(abs(stream_durations['video'] - stream_durations['audio']), 0.08)

    def test_cover_filters_fill_the_canvas_without_padding(self):
        preset = SimpleNamespace(width=3840, height=1200)
        filters = RenderService.build_video_filters(
            preset, '/tmp/subtitles.ass', VideoMetadata(),
        )
        self.assertIn(
            'scale=3840:1200:force_original_aspect_ratio=increase:flags=lanczos',
            filters,
        )
        self.assertIn('crop=3840:1200:(iw-ow)/2:(ih-oh)/2', filters)
        self.assertFalse(any(item.startswith('pad=') for item in filters))

    def test_auto_reframe_plan_interpolates_crop_position(self):
        plan = AutoReframePlan(
            crop_width=1080,
            crop_height=1920,
            keyframes=(
                ReframeKeyframe(0.0, 10.0, 20.0),
                ReframeKeyframe(1.0, 30.0, 40.0),
            ),
        )
        filters = plan.ffmpeg_filters(1080, 1920)
        self.assertTrue(filters[0].startswith("crop=1080:1920:x='if(lt(t\\,1.000)"))
        self.assertEqual(filters[1], 'scale=1080:1920:flags=lanczos')

    def test_auto_reframe_plan_can_scale_from_proxy_to_original(self):
        plan = AutoReframePlan(
            crop_width=480,
            crop_height=270,
            keyframes=(ReframeKeyframe(0.0, 20.0, 30.0),),
        )
        scaled = plan.scaled(4.0, 4.0)
        self.assertEqual((scaled.crop_width, scaled.crop_height), (1920, 1080))
        self.assertEqual((scaled.keyframes[0].x, scaled.keyframes[0].y), (80.0, 120.0))

    def test_cover_crop_geometry_supports_ultrawide_and_vertical_outputs(self):
        self.assertEqual(
            AutoReframeService.cover_crop_size(1920, 1080, 3840, 1200),
            (1920, 600),
        )
        self.assertEqual(
            AutoReframeService.cover_crop_size(1920, 1080, 1080, 1920),
            (608, 1080),
        )

    def test_auto_reframe_never_zooms_in_to_center_on_wide_ratio_when_person_is_tall(self):
        # 16:5 banner output from a 16:9 source: cover_crop_size uses the full source width
        # (1920, 600), leaving zero room to pan horizontally. A "centering zoom" that shrinks
        # crop_width to gain pan room was tried before and reverted: since width/height are
        # locked to the target ratio, that shrink also crops the vertical framing by the same
        # factor, which cuts off the head/chin on a close/medium shot like this one (tall
        # relative to the very wide 16:5 ratio). Keeping the person fully framed must win over
        # perfect horizontal centering, so no extra zoom should be applied here at all.
        service = AutoReframeService(priority='face', safe_margin=0.15, top_margin=0.18, smoothing=1.0)
        source_width, source_height = 1920, 1080
        cover_width, cover_height = AutoReframeService.cover_crop_size(source_width, source_height, 3840, 1200)
        target_ratio = 3840 / 1200
        # Face box left-of-center in the source frame.
        observations = [(0.0, (346.0, 273.6, 874.0, 840.0))]
        crop_width, crop_height = service._smart_crop_size(
            observations, cover_width, cover_height, source_width, source_height, target_ratio,
        )
        self.assertEqual((crop_width, crop_height), (cover_width, cover_height))

    def test_auto_reframe_zooms_in_on_small_person_without_centering_pressure(self):
        # A small, roughly centered person (box aspect close to the target ratio) can still be
        # zoomed in on normally — this isn't the "centering zoom" case, just the regular
        # size-driven crop, and it must keep working.
        service = AutoReframeService(priority='body', safe_margin=0.15, top_margin=0.12, smoothing=1.0)
        source_width, source_height = 1920, 1080
        cover_width, cover_height = AutoReframeService.cover_crop_size(source_width, source_height, 1080, 1920)
        target_ratio = 1080 / 1920
        observations = [(0.0, (860.0, 300.0, 1060.0, 780.0))]
        crop_width, crop_height = service._smart_crop_size(
            observations, cover_width, cover_height, source_width, source_height, target_ratio,
        )
        self.assertLess(crop_width, cover_width)
        self.assertLess(crop_height, cover_height)
        box_height_with_margin = (780.0 - 300.0) * 1.3
        self.assertGreaterEqual(crop_height + 1, box_height_with_margin)

    def test_auto_reframe_body_mode_tightens_an_already_vertical_group(self):
        service = AutoReframeService(priority='body', safe_margin=0.15, top_margin=0.12, smoothing=1.0)
        source_width, source_height = 1080, 1920
        cover_width, cover_height = AutoReframeService.cover_crop_size(
            source_width, source_height, 1080, 1920,
        )
        crop_width, crop_height = service._smart_crop_size(
            # Union of two people: preserve both, but do not retain the large
            # empty ceiling from the original camera framing.
            observations=[(0.0, (100.0, 500.0, 980.0, 1700.0))],
            cover_width=cover_width,
            cover_height=cover_height,
            source_width=source_width,
            source_height=source_height,
            target_ratio=1080 / 1920,
        )
        self.assertLess(crop_width, cover_width)
        self.assertLess(crop_height, cover_height)
        target_y = service._target_crop_y(
            top=500.0,
            bottom=1700.0,
            crop_height=crop_height,
            max_y=source_height - crop_height,
        )
        self.assertGreater(target_y, 0)

    def test_auto_reframe_body_mode_recovers_from_an_edge_to_edge_portrait_detection(self):
        service = AutoReframeService(priority='body', safe_margin=0.15, top_margin=0.12, smoothing=1.0)
        crop_width, crop_height = service._smart_crop_size(
            observations=[(0.0, (0.0, 0.0, 854.0, 1518.0))],
            cover_width=854,
            cover_height=1518,
            source_width=854,
            source_height=1518,
            target_ratio=854 / 1518,
        )
        self.assertLess(crop_width, 854)
        self.assertLess(crop_height, 1518)
        target_y = service._target_crop_y(
            top=0,
            bottom=1518,
            crop_height=crop_height,
            max_y=1518 - crop_height,
        )
        self.assertGreater(target_y, 0)

    def test_auto_reframe_portrait_body_mode_uses_one_centered_stable_group_anchor(self):
        service = AutoReframeService(priority='body', smoothing=.8)
        keyframes = service._stable_portrait_body_keyframes(
            observations=[
                (0.0, (120, 430, 970, 1670)),
                # Speaking gestures and detector jitter must not pan the crop.
                (1.0, (90, 410, 1010, 1680)),
                (2.0, (180, 450, 940, 1660)),
            ],
            crop_width=800,
            crop_height=1422,
            source_width=1080,
            source_height=1920,
        )

        self.assertEqual(len(keyframes), 1)
        self.assertEqual(keyframes[0].time_seconds, 0)
        self.assertEqual(keyframes[0].x, 140)
        self.assertEqual(keyframes[0].y % 8, 0)

    def test_auto_reframe_compact_portrait_group_uses_tighter_headroom(self):
        service = AutoReframeService(priority='body', safe_margin=0.15, top_margin=0.12)
        generic = service._target_crop_y(300, 1200, 1214, 304)
        compact = service._target_crop_y(300, 1200, 1214, 304, compact_portrait=True)
        self.assertGreater(compact, generic)
        self.assertEqual(round(compact), round(300 - (1214 * .025)))

    def test_auto_reframe_full_body_mode_centers_a_standing_speaker_stably(self):
        service = AutoReframeService(priority='full_body', safe_margin=.10, top_margin=.05)
        keyframes = service._stable_full_body_keyframes(
            observations=[
                (0.0, (180, 300, 620, 1700)),
                (1.0, (190, 310, 630, 1710)),
            ],
            crop_width=800,
            crop_height=1422,
            source_width=1080,
            source_height=1920,
        )
        self.assertEqual(len(keyframes), 1)
        # The robust upper median resists an opening-frame detection wobble.
        self.assertEqual(keyframes[0].x, 10)
        self.assertEqual(round(keyframes[0].y), round(310 - (1422 * .05)))

    def test_auto_reframe_full_body_face_fallback_reaches_legs(self):
        _left, _top, _width, height = AutoReframeService._full_body_box_from_face(400, 250, 100, 100)
        self.assertEqual(height, 970)

    def test_manual_reframe_offsets_match_the_editor_image_direction(self):
        project = SimpleNamespace(
            approved_timeline_revision=SimpleNamespace(
                source_manifest={'sources': [{'id': 'camera-1'}]},
                edit_decision_set={'operations': [{
                    'type': 'reframe', 'source_id': 'camera-1', 'enabled': True,
                    'plan_reference': {
                        'analysis_width': 1080, 'analysis_height': 1920,
                        'plan': {
                            'crop_width': 1080, 'crop_height': 1920,
                            'keyframes': [{'time_seconds': 0, 'x': 0, 'y': 0}],
                        },
                    },
                    # Negative Y moves the displayed image up in the editor,
                    # therefore the final FFmpeg crop must move down.
                    'metadata': {'manual_transform': {'scale': 1.25, 'x': 1, 'y': -1}},
                }]},
            ),
        )

        result = ExternalMediaProjectPipeline._approved_reframe_plans(project, [])
        plan = result[0]['plan']
        self.assertEqual((plan['crop_width'], plan['crop_height']), (864, 1536))
        self.assertEqual((plan['keyframes'][0]['x'], plan['keyframes'][0]['y']), (0, 384))

    def test_manual_reframe_replaces_auto_zoom_instead_of_multiplying_it(self):
        project = SimpleNamespace(
            approved_timeline_revision=SimpleNamespace(
                source_manifest={'sources': [{'id': 'camera-1'}]},
                edit_decision_set={'operations': [{
                    'type': 'reframe', 'source_id': 'camera-1', 'enabled': True,
                    'plan_reference': {
                        'analysis_width': 1080, 'analysis_height': 1920,
                        # Auto Reframe had already zoomed 2x before review.
                        'plan': {
                            'crop_width': 540, 'crop_height': 960,
                            'keyframes': [{'time_seconds': 0, 'x': 270, 'y': 500}],
                        },
                    },
                    'metadata': {'manual_transform': {'scale': 1, 'x': 0, 'y': 0}},
                }]},
            ),
        )

        result = ExternalMediaProjectPipeline._approved_reframe_plans(project, [])
        plan = result[0]['plan']

        self.assertEqual((plan['crop_width'], plan['crop_height']), (1080, 1920))
        self.assertEqual((plan['keyframes'][0]['x'], plan['keyframes'][0]['y']), (0, 0))

    def test_manual_reframe_can_reach_source_area_outside_centered_cover(self):
        project = SimpleNamespace(
            approved_timeline_revision=SimpleNamespace(
                source_manifest={'sources': [{'id': 'camera-1'}]},
                edit_decision_set={'operations': [{
                    'type': 'reframe', 'source_id': 'camera-1', 'enabled': True,
                    'plan_reference': {
                        'analysis_width': 1920, 'analysis_height': 1080,
                        'plan': {
                            'crop_width': 1920, 'crop_height': 600,
                            'keyframes': [{'time_seconds': 0, 'x': 0, 'y': 240}],
                        },
                    },
                    'metadata': {'manual_transform': {'scale': 1, 'x': 0, 'y': 1}},
                }]},
            ),
        )

        result = ExternalMediaProjectPipeline._approved_reframe_plans(project, [])
        plan = result[0]['plan']

        self.assertEqual((plan['crop_width'], plan['crop_height']), (1920, 600))
        self.assertEqual((plan['keyframes'][0]['x'], plan['keyframes'][0]['y']), (0, 0))

    def test_reframe_can_be_disabled_for_one_source(self):
        project = SimpleNamespace(
            approved_timeline_revision=SimpleNamespace(
                source_manifest={'sources': [{'id': 'camera-1'}]},
                edit_decision_set={'operations': [{
                    'type': 'reframe', 'source_id': 'camera-1', 'enabled': False,
                }]},
            ),
        )
        fallback = [{'analysis_width': 1080, 'analysis_height': 1920, 'plan': {
            'crop_width': 864, 'crop_height': 1536, 'keyframes': [],
        }}]

        self.assertEqual(
            ExternalMediaProjectPipeline._approved_reframe_plans(project, fallback),
            [{'disabled': True}],
        )

    def test_auto_reframe_vertical_crop_preserves_headroom(self):
        service = AutoReframeService(priority='face', safe_margin=0.15, top_margin=0.18, smoothing=1.0)
        centered_y = ((290 + 850) / 2) - (600 / 2)
        target_y = service._target_crop_y(top=290, bottom=850, crop_height=600, max_y=480)
        self.assertGreater(target_y, centered_y)
        self.assertEqual(round(290 - target_y), 15)

    def test_auto_reframe_vertical_crop_keeps_head_when_person_is_taller_than_crop(self):
        service = AutoReframeService(priority='face', safe_margin=0.15, top_margin=0.12, smoothing=1.0)
        target_y = service._target_crop_y(top=290, bottom=950, crop_height=600, max_y=480)
        # Older templates persisted larger values; face framing caps them at 2.5%
        # to avoid excessive empty space above the head.
        self.assertEqual(round(target_y), round(290 - (600 * 0.025)))

    def test_auto_reframe_normalizes_body_box_with_head_padding_and_minimum_height(self):
        service = AutoReframeService(priority='face')
        left, top, right, bottom = service._normalize_detection_box(
            700.0, 400.0, 980.0, 780.0, 1920.0, 1080.0,
        )
        self.assertLess(top, 400.0)
        self.assertGreaterEqual(bottom - top, 1080 * 0.48 - 1)

    def test_auto_reframe_keeps_portrait_group_box_compact(self):
        _left, top, _right, bottom = AutoReframeService._normalize_detection_box(
            100.0, 500.0, 980.0, 1400.0, 1080.0, 1518.0, compact_portrait=True,
        )
        # Preserve a little hair room, but do not manufacture a taller body
        # box that would force a crop with a large empty ceiling.
        self.assertEqual(round(top), 392)
        self.assertEqual(round(bottom), 1400)

    def test_auto_reframe_face_box_keeps_top_close_to_head(self):
        left, top, width, height = AutoReframeService._face_priority_box(800, 260, 120, 120)
        self.assertEqual(round(left), 596)
        self.assertEqual(round(top), 224)
        self.assertEqual(round(width), 528)
        self.assertEqual(round(height), 540)

    def test_auto_reframe_uses_small_tracking_zoom_only_for_persistent_lateral_offset(self):
        centered = [(0.0, (760, 200, 1160, 900)), (1.0, (770, 200, 1170, 900))]
        off_center = [(0.0, (1180, 200, 1580, 900)), (1.0, (1190, 200, 1590, 900))]
        self.assertFalse(AutoReframeService._needs_tracking_pan(centered, 1920))
        self.assertTrue(AutoReframeService._needs_tracking_pan(off_center, 1920))

    def test_auto_reframe_does_not_pan_for_a_transient_hand_detection(self):
        # The last, very wide box mimics a detector including an extended arm.
        # It must not turn a normally centred talking-head take into a moving crop.
        observations = [
            (0.0, (760, 250, 1160, 900)),
            (1.0, (770, 250, 1170, 900)),
            (2.0, (740, 250, 1140, 900)),
            (3.0, (1120, 250, 1760, 900)),
        ]
        self.assertFalse(AutoReframeService._needs_tracking_pan(observations, 1920))

    def test_auto_reframe_face_plan_keeps_one_stable_position_and_zoom(self):
        service = AutoReframeService(priority='face')
        keyframes = service._stable_face_keyframes(
            observations=[
                (0.0, (720, 290, 1220, 850)),
                (1.0, (740, 300, 1240, 860)),
                # Detector outlier caused by a gesture.
                (2.0, (1060, 300, 1720, 860)),
                (3.0, (730, 295, 1230, 855)),
            ],
            crop_width=960,
            crop_height=600,
            source_width=1920,
            source_height=1080,
        )
        self.assertEqual(len(keyframes), 1)
        self.assertEqual(keyframes[0].time_seconds, 0.0)
        self.assertAlmostEqual(keyframes[0].x, 480.0)

    def test_auto_reframe_vertical_crop_reduces_excessive_headroom(self):
        service = AutoReframeService(priority='face', safe_margin=0.15, top_margin=0.18, smoothing=1.0)
        centered_y = ((260 + 560) / 2) - (600 / 2)
        target_y = service._target_crop_y(top=260, bottom=560, crop_height=600, max_y=480)
        self.assertGreater(target_y, centered_y)
        self.assertEqual(round(260 - target_y), 15)

    def test_auto_reframe_face_detection_tries_contrast_fallbacks(self):
        gray = SimpleNamespace(shape=(720, 1280))
        detector = Mock()
        detector.detectMultiScale.side_effect = [[], [(100, 120, 80, 80)]]
        fake_cv2 = SimpleNamespace(
            createCLAHE=lambda clipLimit, tileGridSize: SimpleNamespace(apply=lambda value: value),
            equalizeHist=lambda value: value,
            bilateralFilter=lambda value, _a, _b, _c: value,
        )
        faces = AutoReframeService._detect_faces(gray, [detector], fake_cv2)
        self.assertEqual(len(faces), 1)
        self.assertGreater(detector.detectMultiScale.call_count, 1)

    def test_auto_reframe_keyframes_apply_top_margin_before_smoothing(self):
        service = AutoReframeService(priority='face', safe_margin=0.15, top_margin=0.18, smoothing=1.0)
        keyframes = service._smooth_keyframes(
            observations=[(0.0, (700, 290, 1200, 850))],
            crop_width=1920,
            crop_height=600,
            source_width=1920,
            source_height=1080,
        )
        self.assertEqual(len(keyframes), 1)
        self.assertEqual(round(keyframes[0].y), 275)

    def test_auto_reframe_locks_vertical_position_for_face_tracking(self):
        service = AutoReframeService(priority='face', safe_margin=0.15, top_margin=0.18, smoothing=1.0)
        keyframes = service._smooth_keyframes(
            observations=[
                (0.0, (700, 290, 1200, 850)),
                (1.0, (760, 360, 1260, 920)),
                (2.0, (820, 300, 1320, 860)),
            ],
            crop_width=960,
            crop_height=600,
            source_width=1920,
            source_height=1080,
        )
        self.assertGreater(len(keyframes), 1)
        self.assertEqual(len({round(keyframe.y) for keyframe in keyframes}), 1)

    def test_auto_reframe_horizontal_tracking_is_more_responsive_than_base_smoothing(self):
        responsive = AutoReframeService(
            priority='face',
            safe_margin=0.15,
            top_margin=0.18,
            smoothing=0.18,
            horizontal_smoothing=0.65,
        )
        stable = AutoReframeService(
            priority='face',
            safe_margin=0.15,
            top_margin=0.18,
            smoothing=0.18,
        )
        observations = [
            (0.0, (100, 290, 300, 850)),
            (1.0, (700, 290, 900, 850)),
            (2.0, (760, 290, 960, 850)),
        ]
        responsive_keyframes = responsive._smooth_keyframes(
            observations=observations,
            crop_width=608,
            crop_height=1080,
            source_width=1920,
            source_height=1080,
        )
        stable_keyframes = stable._smooth_keyframes(
            observations=observations,
            crop_width=608,
            crop_height=1080,
            source_width=1920,
            source_height=1080,
        )
        self.assertGreater(
            responsive_keyframes[-1].x,
            stable_keyframes[-1].x,
        )

    def test_auto_reframe_horizontal_anchor_uses_torso_core(self):
        anchor = AutoReframeService._horizontal_anchor_x(100.0, 200.0, 500.0, 900.0)
        self.assertAlmostEqual(anchor, 300.0)
        self.assertGreater(anchor, 100.0 + ((500.0 - 100.0) * 0.24))
        self.assertLess(anchor, 500.0 - ((500.0 - 100.0) * 0.24))

    def test_auto_reframe_stable_body_box_keeps_center_on_face(self):
        left, top, width, height = AutoReframeService._stable_body_box_from_face(800, 260, 120, 120)
        self.assertAlmostEqual(left + (width / 2.0), 860.0)
        self.assertAlmostEqual(width, 336.0)

    def test_auto_reframe_detect_bodies_tries_contrast_fallback(self):
        service = AutoReframeService(priority='face')
        analyzed = Mock()
        body_detector = Mock()
        body_detector.detectMultiScale.side_effect = [([], None), ([(120, 80, 180, 360)], None)]
        fake_cv2 = SimpleNamespace(
            COLOR_BGR2GRAY='gray',
            cvtColor=lambda value, _code: Mock(shape=(720, 1280)),
            COLOR_GRAY2BGR='bgr',
            createCLAHE=lambda clipLimit, tileGridSize: SimpleNamespace(apply=lambda value: value),
        )
        boxes = service._detect_bodies(analyzed, body_detector, fake_cv2)
        self.assertEqual(len(boxes), 1)
        self.assertEqual(body_detector.detectMultiScale.call_count, 2)

    def test_auto_reframe_fast_start_centers_horizontally_within_opening_second(self):
        service = AutoReframeService(
            priority='face',
            safe_margin=0.15,
            top_margin=0.18,
            smoothing=0.18,
        )
        keyframes = service._smooth_keyframes(
            observations=[
                (0.0, (100, 290, 300, 850)),
                (0.33, (700, 290, 900, 850)),
                (0.66, (700, 290, 900, 850)),
                (1.0, (700, 290, 900, 850)),
            ],
            crop_width=608,
            crop_height=1080,
            source_width=1920,
            source_height=1080,
        )
        target_x = min(1920 - 608, max(0.0, 800 - 608 / 2))
        by_time = {round(keyframe.time_seconds, 2): round(keyframe.x) for keyframe in keyframes}
        self.assertIn(0.0, [round(keyframe.time_seconds, 2) for keyframe in keyframes])
        self.assertGreaterEqual(by_time[1.0], round(target_x * 0.60))

    def test_auto_reframe_expression_holds_first_keyframe_before_sample_time(self):
        plan = AutoReframePlan(
            crop_width=1080,
            crop_height=1920,
            keyframes=(
                ReframeKeyframe(0.5, 120.0, 40.0),
                ReframeKeyframe(2.0, 420.0, 40.0),
            ),
        )
        x_expression = plan._expression(plan.keyframes, 'x')
        self.assertIn('if(lt(t\\,0.500)', x_expression)
        self.assertIn('120.000', x_expression)

    def test_limit_keyframes_for_ffmpeg_caps_long_plans(self):
        keyframes = tuple(ReframeKeyframe(index, float(index), 0.0) for index in range(200))
        limited = limit_keyframes_for_ffmpeg(keyframes)
        self.assertLessEqual(len(limited), 48)
        self.assertEqual(limited[0], keyframes[0])
        self.assertEqual(limited[-1], keyframes[-1])

    def test_auto_reframe_ffmpeg_filters_caps_expression_size_for_long_clips(self):
        keyframes = tuple(
            ReframeKeyframe(index / 30.0, 50.0 + (index % 7), 10.0 + (index % 5))
            for index in range(3000)
        )
        plan = AutoReframePlan(crop_width=734, crop_height=228, keyframes=keyframes)
        filters = plan.ffmpeg_filters(854, 266)
        crop_filter = filters[0]
        # Each axis gets at most len(keyframes)-1 nested branches; both x and y live in one string.
        self.assertLessEqual(crop_filter.count('if(lt(t\\,'), 96)
        self.assertIn("crop=734:228", crop_filter)

    def test_video_assembly_normalizes_and_concatenates_two_clips(self):
        runner = FFmpegRunner()
        preset = SimpleNamespace(width=320, height=240)
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            sources = []
            for index, color in enumerate(('red', 'blue')):
                source = workdir / f'source_{index}.mp4'
                runner.run([
                    'ffmpeg', '-y', '-f', 'lavfi', '-i', f'color=c={color}:s=160x120:d=0.3',
                    '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo', '-shortest',
                    '-c:v', 'libx264', '-c:a', 'aac', str(source),
                ])
                sources.append(source)
            output = workdir / 'assembled.mp4'
            service = VideoAssemblyService(runner=runner)
            service.assemble(sources, output, preset, workdir)
            self.assertTrue(output.exists())
            self.assertGreater(output.stat().st_size, 0)
            # Every clip (not just "manter intacto" ones) must have a timeline range recorded,
            # so subtitles generated later can be kept from bleeding across block boundaries.
            self.assertEqual(len(service.last_block_ranges), 2)
            self.assertEqual(service.last_block_ranges[0]['start_ms'], 0)
            self.assertEqual(service.last_block_ranges[0]['end_ms'], service.last_block_ranges[1]['start_ms'])
            self.assertGreater(service.last_block_ranges[1]['end_ms'], service.last_block_ranges[1]['start_ms'])

    def test_video_assembly_batches_a_long_concat_to_bound_ffmpeg_inputs(self):
        runner = Mock()
        service = VideoAssemblyService(runner=runner)
        with tempfile.TemporaryDirectory() as directory, patch.object(
            settings, 'EXTERNAL_MEDIA_CONCAT_BATCH_SIZE', 3,
        ):
            workdir = Path(directory)
            output = workdir / 'assembled.mp4'
            service._concat_normalized(
                [workdir / f'normalized_{index:03d}.mp4' for index in range(17)], output, workdir,
            )

        commands = [call.args[0] for call in runner.run.call_args_list]
        self.assertGreater(len(commands), 1)
        self.assertTrue(all(command.count('-i') <= 3 for command in commands))
        self.assertEqual(commands[-1][-1], str(output))

    def test_source_local_cut_ignores_duration_drift_in_preceding_takes(self):
        import numpy as np

        runner = FFmpegRunner()
        service = VideoAssemblyService(runner=runner)
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source = workdir / 'source.mp4'
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=30:duration=1',
                '-f', 'lavfi', '-i', 'aevalsrc=0.3*sin(2*PI*(220*t+900*t*t)):s=48000:d=1',
                '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ])
            output = workdir / 'kept.mp4'
            with patch.object(service, '_effective_duration_ms', return_value=1150):
                service.assemble([source] * 4, output, SimpleNamespace(width=160, height=90), workdir,
                    source_intervals=[{'source_index': 3, 'start_ms': 400, 'end_ms': 700}])
            raw = subprocess.check_output([
                'ffmpeg', '-v', 'error', '-i', str(output), '-vn', '-ac', '1',
                '-ar', '48000', '-f', 'f32le', '-',
            ])
            actual = np.frombuffer(raw, dtype='<f4')
            # Both edges contain the exact chirp selected in take 4, even when
            # the preceding duration records disagree with the real files.
            for left, right in [(0.005, 0.055), (0.245, 0.295)]:
                start, end = round(left * 48000), round(right * 48000)
                t = np.arange(start, end) / 48000 + 0.4
                expected = np.sin(2 * np.pi * (220 * t + 900 * t * t))
                self.assertGreater(np.corrcoef(actual[start:end], expected)[0, 1], 0.98)

    def test_batched_source_intervals_are_trimmed_once_and_in_order(self):
        runner = Mock()
        runner.input_arg.side_effect = FFmpegRunner.input_arg
        service = VideoAssemblyService(runner=runner)
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, 'EXTERNAL_MEDIA_CONCAT_BATCH_SIZE', 3):
            workdir = Path(directory)
            paths = [workdir / f'take-{index}.mp4' for index in range(10)]
            intervals = [(100 * index, 100 * index + 200) for index in range(10)]
            service._concat_normalized(paths, workdir / 'result.mp4', workdir, intervals=intervals)
        commands = [call.args[0] for call in runner.run.call_args_list]
        graphs = [command[command.index('-filter_complex') + 1] for command in commands]
        self.assertTrue(all(command.count('-i') <= 3 for command in commands))
        source_trims = re.findall(r'atrim=start=([\d.]+):end=([\d.]+)', ';'.join(graphs[:4]))
        self.assertEqual(source_trims, [(f'{start / 1000:.3f}', f'{end / 1000:.3f}') for start, end in intervals])
        batch_trims = re.findall(r'atrim=start=([\d.]+):end=([\d.]+)', graphs[-1])
        self.assertEqual(batch_trims, [('0.000', '1.800'), ('0.000', '0.200')])
        first_pass_inputs = [command[index + 1] for command in commands[:4]
                             for index, value in enumerate(command) if value == '-i']
        self.assertEqual(first_pass_inputs, [str(path) for path in paths])

    @override_settings(USE_S3=False, EXTERNAL_MEDIA_ASSEMBLY_WORKERS=1)
    def test_scoped_vertical_framing_retains_source_until_final_crop(self):
        service = VideoAssemblyService(runner=Mock())
        with tempfile.TemporaryDirectory() as directory, patch.object(
            service, '_effective_duration_ms', return_value=1000,
        ), patch.object(service, '_video_dimensions', return_value=(1920, 1080)), patch.object(
            service, '_normalize', return_value=None,
        ) as normalize, patch.object(service, '_concat_normalized') as concat:
            service.assemble(
                [AssemblySource(Path('take.mp4'), label='take')],
                Path(directory) / 'out.mp4', SimpleNamespace(width=1920, height=600), Path(directory),
                source_intervals=[{
                    'source_index': 0, 'start_ms': 0, 'end_ms': 1000,
                    'manual_transform': {'scale': 1, 'x': 0, 'y': 1},
                }],
            )

        # The old pipeline discarded 240px at the top before applying Y=1.
        self.assertEqual((normalize.call_args.kwargs['width'], normalize.call_args.kwargs['height']),
                         (1920, 1080))
        interval = concat.call_args.kwargs['intervals'][0]
        self.assertEqual((interval['framing_width'], interval['framing_height']), (1920, 600))
        runner = Mock()
        runner.input_arg.side_effect = FFmpegRunner.input_arg
        service.runner = runner
        service._concat_group([Path('normalized.mp4')], Path('out.mp4'), intervals=[interval])
        command = runner.run.call_args.args[0]
        graph = command[command.index('-filter_complex') + 1]
        self.assertIn('crop=trunc(1920/1.00000/2)*2:trunc(600/1.00000/2)*2:', graph)
        self.assertIn('(ih-oh)/2-(1.00000)*(ih-oh)/2', graph)
        self.assertIn('scale=1920:600', graph)

    def test_reuses_one_normalization_for_multiple_ranges_of_the_same_source(self):
        service = VideoAssemblyService(runner=Mock())
        source_a = RemoteMediaSource('https://example.test/a', storage_name='projects/a.mov')
        source_b = RemoteMediaSource('https://example.test/b', storage_name='projects/b.mov')
        sources = [
            AssemblySource(source_a, label='a-1', trim_start_ms=100, trim_end_ms=400),
            AssemblySource(source_a, label='a-2', trim_start_ms=500, trim_end_ms=900),
            AssemblySource(source_b, label='b', trim_start_ms=0, trim_end_ms=300),
        ]
        jobs = [
            {
                'source': item.path, 'analysis_source': item.path, 'destination': Path(f'/tmp/{index}.mp4'),
                'width': 1080, 'height': 1920, 'lut_path': None, 'lut_intensity': 0,
                'auto_reframe_config': {'priority': 'face'}, 'reframe_plan_data': {'plan': {'x': 1}},
                'trim_start_ms': item.trim_start_ms, 'trim_end_ms': item.trim_end_ms,
                'preserve_framing': False,
            }
            for index, item in enumerate(sources)
        ]
        intervals = [
            {'source_index': 0, 'start_ms': 20, 'end_ms': 80},
            {'source_index': 1, 'start_ms': 30, 'end_ms': 90},
            {'source_index': 2, 'start_ms': 40, 'end_ms': 100},
        ]

        unique_jobs, outputs, translated, indexes = service._reuse_source_normalizations(
            jobs, [item['destination'] for item in jobs], sources, intervals,
        )

        self.assertEqual(len(unique_jobs), 2)
        self.assertEqual(len(outputs), 2)
        self.assertEqual(indexes, [0, 0, 1])
        self.assertEqual((unique_jobs[0]['trim_start_ms'], unique_jobs[0]['trim_end_ms']), (100, 590))
        self.assertEqual((unique_jobs[1]['trim_start_ms'], unique_jobs[1]['trim_end_ms']), (0, 100))
        self.assertEqual(
            [(item['source_index'], item['start_ms'], item['end_ms']) for item in translated],
            [(0, 20, 80), (0, 430, 490), (1, 40, 100)],
        )

    def test_bounded_normalization_shifts_saved_reframe_plan_to_the_new_clock(self):
        plan = {
            'analysis_width': 640, 'analysis_height': 360,
            'plan': {
                'crop_width': 300, 'crop_height': 300,
                'keyframes': [
                    {'time_seconds': 1.0, 'x': 10, 'y': 20},
                    {'time_seconds': 2.0, 'x': 30, 'y': 40},
                ],
            },
        }
        shifted = VideoAssemblyService._shift_reframe_plan_time(plan, 1250)
        self.assertEqual(
            [item['time_seconds'] for item in shifted['plan']['keyframes']],
            [-0.25, 0.75],
        )
        self.assertEqual(plan['plan']['keyframes'][0]['time_seconds'], 1.0)

    def test_does_not_reuse_a_source_without_a_persisted_reframe_plan(self):
        service = VideoAssemblyService(runner=Mock())
        source = RemoteMediaSource('https://example.test/a', storage_name='projects/a.mov')
        sources = [AssemblySource(source, trim_end_ms=200), AssemblySource(source, trim_start_ms=200, trim_end_ms=400)]
        jobs = [
            {
                'source': source, 'analysis_source': source, 'destination': Path(f'/tmp/{index}.mp4'),
                'width': 1080, 'height': 1920, 'lut_path': None, 'lut_intensity': 0,
                'auto_reframe_config': {'priority': 'face'}, 'reframe_plan_data': None,
                'trim_start_ms': item.trim_start_ms, 'trim_end_ms': item.trim_end_ms,
                'preserve_framing': False,
            }
            for index, item in enumerate(sources)
        ]
        unique_jobs, _, _, indexes = service._reuse_source_normalizations(
            jobs, [item['destination'] for item in jobs], sources,
            [{'source_index': 0, 'start_ms': 0, 'end_ms': 100}, {'source_index': 1, 'start_ms': 0, 'end_ms': 100}],
        )
        self.assertEqual(len(unique_jobs), 2)
        self.assertEqual(indexes, [0, 1])

    def test_proxy_and_delivery_preserve_audio_content_at_the_same_cut_boundaries(self):
        import numpy as np

        runner = FFmpegRunner()
        service = VideoAssemblyService(runner=runner)
        preset = SimpleNamespace(width=160, height=90)
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source, proxy = workdir / 'source.mp4', workdir / 'proxy.mp4'
            # A chirp gives each audio window a distinct signature. Checking
            # duration alone misses shifted syllables in otherwise valid MP4s.
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i',
                'testsrc2=size=160x90:rate=30:duration=1.017',
                '-f', 'lavfi', '-i',
                'aevalsrc=0.3*sin(2*PI*(220*t+900*t*t)):s=48000:d=1.017',
                '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ])
            service.create_proxy(source, proxy)
            outputs = []
            # Ten takes force multiple concat batches. Analysis has one extra
            # encode (proxy creation), which used to shift its content by AAC
            # priming delay at every take relative to the delivery master.
            for label, input_path in [('preview', proxy), ('delivery', source)]:
                master = workdir / f'{label}.mp4'
                service.assemble([input_path] * 10, master, preset, workdir)
                streams = json.loads(subprocess.check_output([
                    'ffprobe', '-v', 'error', '-show_entries',
                    'stream=codec_type,start_time', '-of', 'json', str(master),
                ]))['streams']
                for stream in streams:
                    self.assertLess(abs(float(stream['start_time'])), 0.001)
                edited = workdir / f'{label}-cut.mp4'
                plan = SpeechEditPlan((
                    SpeechCut(350, 700, 'manual'),
                    SpeechCut(4270, 4610, 'manual'),
                    SpeechCut(9460, 9720, 'manual'),
                ), 10000)
                SpeechEditService(runner).apply(master, edited, plan)
                raw = subprocess.check_output([
                    'ffmpeg', '-v', 'error', '-i', str(edited),
                    '-vn', '-ac', '1', '-ar', '48000', '-f', 'f32le', '-',
                ])
                outputs.append(np.frombuffer(raw, dtype='<f4'))
            preview, delivery = outputs
            self.assertEqual(len(preview), len(delivery))
            # Compare actual sound before and after each cut, including late
            # takes; agreement in total duration alone is not sufficient.
            for seconds in (0.25, 0.35, 3.82, 3.92, 8.67, 8.77):
                start = round(seconds * 48000)
                left, right = preview[start:start + 2400], delivery[start:start + 2400]
                self.assertGreater(np.corrcoef(left, right)[0, 1], 0.98, seconds)

    def test_video_assembly_creates_lightweight_proxy(self):
        runner = FFmpegRunner()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source = workdir / 'source.mp4'
            proxy = workdir / 'proxy.mp4'
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'testsrc=size=1280x720:rate=24:duration=0.3',
                '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo', '-shortest',
                '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ])
            service = VideoAssemblyService(runner=runner)
            service.create_proxy(source, proxy)
            width, height = service._video_dimensions(proxy)
            proxy_exists = proxy.exists()
        self.assertTrue(proxy_exists)
        self.assertLessEqual(width, 854)
        self.assertEqual(width % 2, 0)
        self.assertEqual(height % 2, 0)

    def test_video_assembly_blends_lut_at_configured_intensity(self):
        runner = FFmpegRunner()
        preset = SimpleNamespace(width=160, height=120)
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source = workdir / 'source.mp4'
            lut = workdir / 'identity.cube'
            output = workdir / 'assembled.mp4'
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'color=c=red:s=160x120:d=0.3',
                '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo', '-shortest',
                '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ])
            lut.write_text(
                'LUT_3D_SIZE 2\n'
                '0 0 0\n1 0 0\n0 1 0\n1 1 0\n0 0 1\n1 0 1\n0 1 1\n1 1 1\n',
                encoding='utf-8',
            )
            partial_lut = LUTService.with_intensity(lut, 50, workdir)
            self.assertNotEqual(partial_lut, lut)
            # A 50% identity LUT must remain identity; this also validates the
            # red/green/blue table ordering used when precomputing the cube.
            self.assertIn('1.00000000 0.00000000 0.00000000', partial_lut.read_text())
            VideoAssemblyService(runner=runner).assemble(
                [source], output, preset, workdir, lut_path=lut, lut_intensity=50,
            )
            self.assertTrue(output.exists())
            self.assertGreater(output.stat().st_size, 0)

    def test_video_assembly_reuses_saved_reframe_plan(self):
        runner = Mock()
        runner.run.side_effect = [
            '{"streams":[{}]}',
            '',
            '',
        ]
        source = Path('/tmp/source.mp4')
        output = Path('/tmp/output.mp4')
        workdir = Path('/tmp')
        preset = SimpleNamespace(width=3840, height=1200)
        plan = {
            'analysis_width': 960,
            'analysis_height': 540,
            'plan': AutoReframePlan(
                crop_width=960,
                crop_height=300,
                keyframes=(ReframeKeyframe(0.0, 20.0, 30.0),),
            ).as_dict(),
        }

        with patch.object(VideoAssemblyService, '_duration_ms', return_value=1000), \
                patch.object(VideoAssemblyService, '_has_audio', return_value=True), \
                patch.object(VideoAssemblyService, '_video_dimensions', return_value=(1920, 1080)), \
                patch.object(VideoAssemblyService, '_audio_timeline_filters', return_value=['asetpts=PTS-STARTPTS']), \
                patch.object(AutoReframeService, 'analyze') as analyze:
            service = VideoAssemblyService(runner=runner)
            service.assemble(
                [source], output, preset, workdir,
                auto_reframe_config={'priority': 'face'},
                reframe_plans=[plan],
            )

        analyze.assert_not_called()
        command = runner.run.call_args_list[1].args[0]
        filters = command[command.index('-vf') + 1]
        self.assertIn('crop=1920:600', filters)

    def test_video_assembly_skips_extra_processing_for_protected_source(self):
        runner = Mock()
        runner.run.side_effect = [
            '{"streams":[{}]}',
            '',
            '',
        ]
        source = AssemblySource(
            Path('/tmp/intro.mp4'),
            label='intro',
            block_id=7,
            block_key='intro',
            block_name='Intro',
            skip_extra_processing=True,
        )
        output = Path('/tmp/output.mp4')
        workdir = Path('/tmp')
        preset = SimpleNamespace(width=3840, height=1200)

        with patch.object(VideoAssemblyService, '_duration_ms', return_value=2300), \
                patch.object(VideoAssemblyService, '_has_audio', return_value=True), \
                patch.object(VideoAssemblyService, '_video_dimensions', return_value=(1920, 1080)), \
                patch.object(VideoAssemblyService, '_audio_timeline_filters', return_value=['asetpts=PTS-STARTPTS']), \
                patch.object(AutoReframeService, 'analyze') as analyze:
            service = VideoAssemblyService(runner=runner)
            service.assemble(
                [source], output, preset, workdir,
                lut_path=Path('/tmp/template.cube'), lut_intensity=50,
                auto_reframe_config={'priority': 'face'},
            )

        analyze.assert_not_called()
        self.assertEqual(service.last_reframe_plans, [None])
        self.assertEqual(service.last_protected_ranges[0]['block_key'], 'intro')
        self.assertEqual(service.last_protected_ranges[0]['start_ms'], 0)
        self.assertEqual(service.last_protected_ranges[0]['end_ms'], 2300)
        self.assertEqual(service.last_block_ranges[0]['block_key'], 'intro')
        self.assertEqual(service.last_block_ranges[0]['start_ms'], 0)
        self.assertEqual(service.last_block_ranges[0]['end_ms'], 2300)
        command = runner.run.call_args_list[1].args[0]
        filters = command[command.index('-vf') + 1]
        self.assertIn('force_original_aspect_ratio=decrease', filters)
        self.assertIn('pad=3840:1200', filters)
        self.assertNotIn('crop=3840:1200', filters)
        self.assertNotIn('lut3d=', filters)

    def test_render_command_uses_fast_h264_and_bt709_output(self):
        class CueList(list):
            def all(self):
                return self

        runner = Mock()
        runner.run.side_effect = [
            '{"streams":[{"color_space":"bt709","color_transfer":"bt709","color_primaries":"bt709"}]}',
            '',
        ]
        track = SimpleNamespace(
            language='pt',
            cues=CueList([SimpleNamespace(cue_index=1, start_ms=0, end_ms=1000, text='Legenda')]),
        )
        style = SimpleNamespace(
            font_name='Arial', font_size=22, primary_color='#FFFFFF',
            outline_color='#000000', outline_width=2, shadow=1,
            alignment=2, margin_bottom=20, max_characters=42, max_lines=2,
        )
        preset = SimpleNamespace(
            width=1920, height=1080, video_codec='libx264', audio_codec='copy',
            video_crf=23, extra_ffmpeg_args=[],
        )
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            RenderService(runner=runner).render(
                workdir / 'source.mp4', track, workdir / 'output.mp4', preset, style, workdir,
            )
        command = runner.run.call_args_list[1].args[0]
        self.assertIn('-preset', command)
        self.assertIn('superfast', command)
        self.assertIn('-crf', command)
        self.assertIn('23', command)
        self.assertIn('-pix_fmt', command)
        self.assertIn('yuv420p', command)
        self.assertIn('-colorspace', command)
        self.assertIn('bt709', command)
        self.assertIn('-c:a', command)
        self.assertIn('copy', command)

    def test_hdr_video_filters_include_tonemap_to_bt709(self):
        preset = SimpleNamespace(width=1920, height=1080)
        filters = RenderService.build_video_filters(
            preset,
            '/tmp/subtitles.ass',
            VideoMetadata(
                color_space='bt2020nc',
                color_transfer='smpte2084',
                color_primaries='bt2020',
            ),
        )

        self.assertIn(
            'zscale=matrixin=bt2020nc:transferin=smpte2084:primariesin=bt2020:transfer=linear:npl=1000',
            filters,
        )
        self.assertIn('format=gbrpf32le', filters)
        self.assertIn('tonemap=tonemap=mobius:param=0.30:desat=0', filters)
        self.assertIn('zscale=transfer=bt709:primaries=bt709:matrix=bt709', filters)
        self.assertEqual(filters[-1], 'format=yuv420p')

    def test_audio_copy_falls_back_to_aac_when_ffmpeg_rejects_it(self):
        class CueList(list):
            def all(self):
                return self

        runner = Mock()
        runner.run.side_effect = [
            '{"streams":[{"color_space":"bt709","color_transfer":"bt709","color_primaries":"bt709"}]}',
            ExternalMediaError('copy failed'),
            '',
        ]
        track = SimpleNamespace(
            language='pt',
            cues=CueList([SimpleNamespace(cue_index=1, start_ms=0, end_ms=1000, text='Legenda')]),
        )
        style = SimpleNamespace(
            font_name='Arial', font_size=22, primary_color='#FFFFFF',
            outline_color='#000000', outline_width=2, shadow=1,
            alignment=2, margin_bottom=20, max_characters=42, max_lines=2,
        )
        preset = SimpleNamespace(
            width=1920, height=1080, video_codec='libx264', audio_codec='copy',
            video_crf=23, extra_ffmpeg_args=[],
        )
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            RenderService(runner=runner).render(
                workdir / 'source.mp4', track, workdir / 'output.mp4', preset, style, workdir,
            )

        retry_command = runner.run.call_args_list[2].args[0]
        self.assertEqual(retry_command[retry_command.index('-c:a') + 1], 'aac')

    def test_ffmpeg_burns_ass_subtitles(self):
        class CueList(list):
            def all(self):
                return self

        track = SimpleNamespace(
            language='en',
            cues=CueList([
                SimpleNamespace(cue_index=1, start_ms=100, end_ms=900, text='Natural English subtitle'),
            ]),
        )
        style = SimpleNamespace(
            font_name='Arial', font_size=22, primary_color='#FFFFFF',
            outline_color='#000000', outline_width=2, shadow=1,
            alignment=2, margin_bottom=20, max_characters=42, max_lines=2,
        )
        preset = SimpleNamespace(
            width=320, height=240, video_codec='libx264', audio_codec='aac',
            video_crf=28, extra_ffmpeg_args=[],
        )
        runner = FFmpegRunner()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source = workdir / 'source.mp4'
            output = workdir / 'output.mp4'
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'color=c=black:s=320x240:d=1',
                '-f', 'lavfi', '-i', 'anullsrc=r=44100:cl=stereo', '-shortest',
                '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ])
            RenderService(runner=runner).render(
                source, track, output, preset, style, workdir,
            )
            self.assertTrue(output.exists())
            self.assertGreater(output.stat().st_size, 0)


class AudioMixingUnitTests(SimpleTestCase):
    def test_legacy_ducking_config_receives_new_control_defaults(self):
        settings_ = resolved_ducking_config({'base_duck_db': 9.0})

        self.assertEqual(settings_['base_duck_db'], 9.0)
        self.assertEqual(settings_['voice_gain_db'], 0.0)
        self.assertEqual(settings_['voice_activation_db'], -96.0)
        self.assertEqual(settings_['between_speech_gain'], 1.0)

    def test_legacy_boolean_ducking_is_normalized(self):
        self.assertEqual(ducking_options({'ducking': True}), {'enabled': True})
        self.assertEqual(ducking_options({'ducking': False}), {'enabled': False})
        self.assertEqual(ducking_options({'ducking': {'enabled': True}}), {'enabled': True})

    def test_group_speech_blocks_merges_close_intervals(self):
        blocks = group_speech_blocks([(0, 1000), (1300, 2000), (2100, 2400)], gap_threshold_ms=450)
        self.assertEqual(len(blocks), 1)
        self.assertEqual((blocks[0].start_ms, blocks[0].end_ms), (0, 2400))

    def test_group_speech_blocks_keeps_far_intervals_separate(self):
        blocks = group_speech_blocks([(0, 1000), (2500, 3000)], gap_threshold_ms=450)
        self.assertEqual(len(blocks), 2)
        self.assertEqual((blocks[1].start_ms, blocks[1].end_ms), (2500, 3000))

    def test_group_speech_blocks_ignores_invalid_intervals(self):
        blocks = group_speech_blocks([(500, 500), (None, 200), (100, 900)])
        self.assertEqual(len(blocks), 1)
        self.assertEqual((blocks[0].start_ms, blocks[0].end_ms), (100, 900))

    def test_clip_blocks_against_protected_ranges_trims_overlap(self):
        blocks = [SpeechBlock(0, 5000)]
        clipped = clip_blocks_against_protected_ranges(blocks, [(2000, 3000)])
        self.assertEqual([(item.start_ms, item.end_ms) for item in clipped], [(0, 2000), (3000, 5000)])

    def test_clip_blocks_against_protected_ranges_drops_fully_covered_block(self):
        blocks = [SpeechBlock(1000, 2000)]
        clipped = clip_blocks_against_protected_ranges(blocks, [(0, 3000)])
        self.assertEqual(clipped, [])

    def test_estimate_duck_db_uses_less_ducking_when_voice_is_already_louder(self):
        settings_ = DuckingSettings()
        soft_music = AudioMixingService.estimate_duck_db(-30.0, -14.0, settings_)
        dense_music = AudioMixingService.estimate_duck_db(-16.0, -18.0, settings_)
        self.assertLess(soft_music, dense_music)
        self.assertGreaterEqual(soft_music, settings_.min_duck_db)
        self.assertLessEqual(dense_music, settings_.max_duck_db)

    def test_estimate_duck_db_falls_back_to_base_when_unmeasured(self):
        settings_ = DuckingSettings()
        self.assertEqual(AudioMixingService.estimate_duck_db(None, -14.0, settings_), settings_.base_duck_db)

    def test_default_ducking_keeps_background_music_audible(self):
        settings_ = DuckingSettings()
        self.assertEqual(settings_.base_duck_db, 11.0)
        self.assertEqual(settings_.min_duck_db, 8.0)
        self.assertEqual(settings_.max_duck_db, 15.0)

    def test_dynamic_ducking_uses_voice_and_music_levels_after_template_gain(self):
        settings_ = DuckingSettings(target_voice_to_music_gap_db=14)
        quiet_voice = AudioMixingService.estimate_block_duck_db(-8, -24, 0.5, settings_)
        loud_voice = AudioMixingService.estimate_block_duck_db(-8, -12, 0.5, settings_)
        self.assertGreater(quiet_voice, loud_voice)
        self.assertGreaterEqual(quiet_voice, settings_.min_duck_db)

    def test_dynamic_ducking_envelope_keeps_individual_speech_block_levels(self):
        settings_ = DuckingSettings(attack_ms=100, release_ms=200)
        envelope = build_dynamic_ducking_envelope(
            [SpeechBlock(1000, 1800), SpeechBlock(3000, 3800)], 5000, [0.2, 0.5], settings_,
        )
        self.assertIn((1.1, 0.2), envelope)
        self.assertIn((3.1, 0.5), envelope)

    def test_build_ducking_envelope_holds_through_the_block_and_releases_after(self):
        settings_ = DuckingSettings(attack_ms=200, hold_ms=180, release_ms=400)
        blocks = [SpeechBlock(1000, 3000)]
        envelope = build_ducking_envelope(blocks, duration_ms=5000, duck_gain=0.4, settings_=settings_)
        times = [point[0] for point in envelope]
        self.assertEqual(times, sorted(times))
        before_speech = next(value for time, value in envelope if time == 1.0)
        self.assertEqual(before_speech, 1.0)
        during_hold = next(value for time, value in envelope if time == 3.0)
        self.assertAlmostEqual(during_hold, 0.4)
        after_release = next(value for time, value in envelope if time == 3.4)
        self.assertEqual(after_release, 1.0)

    def test_build_ducking_envelope_prevents_release_from_overlapping_next_block(self):
        # A 2s release would normally end at t=2.5, well past the next block's start (t=0.7);
        # the envelope must keep the music ducked through the short pause instead of
        # inserting a full-volume keyframe at the next block's start.
        settings_ = DuckingSettings(attack_ms=100, hold_ms=100, release_ms=2000)
        blocks = [SpeechBlock(0, 500), SpeechBlock(700, 1200)]
        envelope = build_ducking_envelope(blocks, duration_ms=2000, duck_gain=0.5, settings_=settings_)
        times = [point[0] for point in envelope]
        self.assertEqual(times, sorted(times))
        self.assertNotIn(2.5, times)
        matching = [value for time, value in envelope if abs(time - 0.7) < 0.01]
        self.assertTrue(matching)
        self.assertEqual(matching[0], 0.5)
        self.assertFalse(any(value > 0.5 for time, value in envelope if 0.5 <= time <= 1.2))

    def test_music_loop_plan_trims_native_loop_at_video_end(self):
        filters, label, metrics = AudioMixingService._music_loop_plan(10.0, 3.0)
        self.assertEqual(label, '[music_looped]')
        self.assertEqual(metrics['music_loop_count'], 4)
        self.assertEqual(metrics['music_crossfade_s'], 0.0)
        self.assertEqual(filters, ['[1:a]asetpts=N/SR/TB,atrim=duration=10.000[music_looped]'])

    def test_build_spectral_windows_skips_when_no_cut(self):
        self.assertEqual(build_spectral_windows([SpeechBlock(0, 1000)], cut_db=0), [])

    def test_build_spectral_windows_caps_block_count(self):
        blocks = [SpeechBlock(index * 1000, index * 1000 + 500) for index in range(100)]
        windows = build_spectral_windows(blocks, cut_db=3)
        self.assertLessEqual(len(windows), 40)

    def test_ducking_settings_from_config_overrides_defaults(self):
        settings_ = DuckingSettings.from_config({'base_duck_db': 6, 'attack_ms': 300})
        self.assertEqual(settings_.base_duck_db, 6.0)
        self.assertEqual(settings_.attack_ms, 300)
        self.assertEqual(settings_.hold_ms, DuckingSettings().hold_ms)

    def test_emotional_profile_is_resolved_before_individual_overrides(self):
        settings_ = DuckingSettings.from_config({
            'profile': 'emotional', 'ducking': {'release_ms': 1750},
        })
        self.assertEqual(settings_.base_duck_db, 6.0)
        self.assertEqual(settings_.attack_ms, 260)
        self.assertEqual(settings_.release_ms, 1750)

    def test_volume_keyframes_are_clamped_and_combined_with_ducking(self):
        manual = normalize_volume_keyframes([
            {'time_ms': 0, 'gain_db': -6}, {'time_ms': 1000, 'gain_db': 30},
        ], 2000)
        self.assertEqual(manual[0][1], 10 ** (-6 / 20))
        self.assertAlmostEqual(manual[-1][1], 10 ** (12 / 20))
        combined = combine_gain_envelopes([(0, 1), (2, 1)], manual)
        self.assertAlmostEqual(combined[0][1], manual[0][1])
        self.assertAlmostEqual(combined[-1][1], manual[-1][1])

    def test_between_speech_gain_controls_the_music_bed(self):
        settings_ = DuckingSettings(between_speech_gain=.7)
        envelope = build_ducking_envelope([], duration_ms=1000, duck_gain=.4, settings_=settings_)
        self.assertEqual(envelope, [(0.0, .7), (1.0, .7)])


class AudioPlaylistTimelineTests(SimpleTestCase):
    def test_playlist_honors_absolute_clip_positions_and_crossfade_overlap(self):
        runner = Mock()
        service = AudioMixingService(runner)

        service.build_playlist(
            [Path('/tmp/first.mp3'), Path('/tmp/second.mp3')],
            Path('/tmp/playlist.wav'),
            transitions=['CONSTANT_POWER'], durations_ms=[2000],
            clip_positions_ms=[(0, 4000), (2000, 6000)],
        )

        command = runner.run.call_args.args[0]
        graph = command[command.index('-filter_complex') + 1]
        self.assertIn('adelay=0:all=1[scheduled_music0]', graph)
        self.assertIn('adelay=2000:all=1[scheduled_music1]', graph)
        self.assertIn('afade=t=out:st=2.000:d=2.000:curve=qsin', graph)
        self.assertIn('afade=t=in:st=0.000:d=2.000:curve=qsin', graph)
        self.assertIn('amix=inputs=2:duration=longest:dropout_transition=0:normalize=0', graph)
        self.assertEqual(command.count('-stream_loop'), 2)

    def test_playlist_keeps_a_manual_gap_instead_of_concatenating_tracks(self):
        runner = Mock()
        service = AudioMixingService(runner)

        service.build_playlist(
            [Path('/tmp/first.mp3'), Path('/tmp/second.mp3')],
            Path('/tmp/playlist.wav'),
            transitions=['CONSTANT_POWER'], durations_ms=[2000],
            clip_positions_ms=[(0, 2000), (5000, 7000)],
        )

        command = runner.run.call_args.args[0]
        graph = command[command.index('-filter_complex') + 1]
        self.assertIn('adelay=5000:all=1[scheduled_music1]', graph)
        self.assertNotIn('afade=', graph)
        self.assertNotIn('acrossfade=', graph)

    def test_playlist_honors_a_trimmed_source_start(self):
        runner = Mock()
        service = AudioMixingService(runner)

        service.build_playlist(
            [Path('/tmp/trimmed.mp3'), Path('/tmp/second.mp3')],
            Path('/tmp/playlist.wav'),
            clip_positions_ms=[(1000, 4000), (5000, 7000)],
            clip_source_in_ms=[2500, 0],
        )

        command = runner.run.call_args.args[0]
        graph = command[command.index('-filter_complex') + 1]
        self.assertIn('atrim=start=2.500:duration=3.000', graph)

    def test_single_scheduled_track_is_rendered_as_a_trimmed_clip(self):
        runner = Mock()
        service = AudioMixingService(runner)

        service.build_playlist(
            [Path('/tmp/trimmed.mp3')], Path('/tmp/playlist.wav'),
            clip_positions_ms=[(1000, 4000)], clip_source_in_ms=[2500],
        )

        command = runner.run.call_args.args[0]
        graph = command[command.index('-filter_complex') + 1]
        self.assertIn('atrim=start=2.500:duration=3.000', graph)


class AudioMixingSmokeTests(SimpleTestCase):
    @staticmethod
    def _render_tone(path, frequency, duration_s, volume=1.0):
        runner = FFmpegRunner()
        runner.run([
            'ffmpeg', '-y', '-f', 'lavfi', '-i', f'color=c=blue:s=320x240:d={duration_s}',
            '-f', 'lavfi', '-i', f'sine=frequency={frequency}:duration={duration_s}',
            '-filter_complex', f'[1:a]volume={volume}[a]', '-map', '0:v', '-map', '[a]',
            '-shortest', '-c:v', 'libx264', '-c:a', 'aac', str(path),
        ])

    def test_mix_falls_back_to_flat_when_ducking_has_no_speech_blocks(self):
        service = AudioMixingService()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            video = workdir / 'video.mp4'
            music = workdir / 'music.mp4'
            output = workdir / 'mixed.mp4'
            self._render_tone(video, 220, 3)
            self._render_tone(music, 440, 3)
            result = service.mix(
                video, music, output, music_volume=0.2, duration_ms=3000,
                speech_blocks=[], ducking_enabled=True,
            )
            self.assertTrue(output.exists())
            self.assertEqual(result.metrics['mode'], 'flat')

    def test_editor_envelope_attenuates_the_export_without_a_caption_track(self):
        service = AudioMixingService()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            video, music, output = (workdir / name for name in ('video.mp4', 'music.mp4', 'mixed.mp4'))
            self._render_tone(video, 220, 4)
            self._render_tone(music, 440, 4)
            service.mix(video, music, output, music_volume=.5, duration_ms=4000,
                        editor_envelope=[(0, 1), (900, 1), (1000, .25), (3000, .25), (3100, 1), (4000, 1)],
                        original_gain=0)

            def volume_at(start):
                result = FFmpegRunner().run_capture([
                    'ffmpeg', '-ss', str(start), '-i', str(output), '-t', '0.4', '-vn',
                    '-af', 'volumedetect', '-f', 'null', '-',
                ])
                return float(re.search(r'mean_volume: ([\d.-]+) dB', result.stderr)[1])

            self.assertAlmostEqual(volume_at(.2) - volume_at(1.5), 12, delta=1)

    def test_playlist_renders_tracks_at_their_timeline_positions(self):
        service = AudioMixingService()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            first = workdir / 'first.mp4'
            second = workdir / 'second.mp4'
            playlist = workdir / 'playlist.wav'
            self._render_tone(first, 220, 3)
            self._render_tone(second, 440, 3)

            service.build_playlist(
                [first, second], playlist,
                transitions=['CONSTANT_POWER'], durations_ms=[1000],
                clip_positions_ms=[(0, 3000), (2000, 5000)],
            )

            self.assertTrue(playlist.exists())
            self.assertGreater(playlist.stat().st_size, 0)
            self.assertAlmostEqual(service._probe_duration_s(playlist), 5.0, delta=.15)

    def test_mix_adaptive_applies_ducking_and_reports_metrics(self):
        service = AudioMixingService()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            video = workdir / 'video.mp4'
            music = workdir / 'music.mp4'
            output = workdir / 'mixed.mp4'
            self._render_tone(video, 220, 4, volume=1.0)
            self._render_tone(music, 440, 4, volume=1.0)
            result = service.mix(
                video, music, output, music_volume=0.5, duration_ms=4000,
                speech_blocks=[SpeechBlock(1000, 3000)], ducking_enabled=True,
            )
            self.assertTrue(output.exists())
            self.assertGreater(output.stat().st_size, 0)
            self.assertEqual(result.metrics['mode'], 'adaptive')
            self.assertEqual(result.metrics['speech_block_count'], 1)
            self.assertGreater(result.metrics['duck_db'], 0)

    def test_mix_loops_a_track_shorter_than_the_video(self):
        service = AudioMixingService()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            video = workdir / 'video.mp4'
            music = workdir / 'music.mp4'
            output = workdir / 'mixed.mp4'
            self._render_tone(video, 220, 4)
            self._render_tone(music, 440, 1)
            result = service.mix(
                video, music, output, music_volume=0.5, duration_ms=4000,
                speech_blocks=[SpeechBlock(500, 3500)], ducking_enabled=True,
            )
            self.assertTrue(output.exists())
            self.assertGreater(result.metrics['music_loop_count'], 1)
            self.assertEqual(result.metrics['music_crossfade_s'], 0)

    def test_mix_keeps_music_ducked_through_a_short_speech_pause(self):
        service = AudioMixingService()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            video = workdir / 'video.mp4'
            music = workdir / 'music.mp4'
            output = workdir / 'mixed.mp4'
            self._render_tone(video, 220, 4, volume=1.0)
            self._render_tone(music, 440, 4, volume=1.0)
            result = service.mix(
                video, music, output, music_volume=0.5, duration_ms=4000,
                speech_blocks=[SpeechBlock(200, 1000), SpeechBlock(2000, 3600)],
                ducking_enabled=True,
            )
        self.assertEqual(result.metrics['mode'], 'adaptive')
        self.assertEqual(result.metrics['speech_block_count'], 1)
        self.assertEqual(result.metrics['speech_gap_hold_ms'], 1800)

    def test_mix_spectral_ducking_produces_equalizer_filter(self):
        service = AudioMixingService()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            video = workdir / 'video.mp4'
            music = workdir / 'music.mp4'
            output = workdir / 'mixed.mp4'
            self._render_tone(video, 220, 3, volume=1.0)
            self._render_tone(music, 1000, 3, volume=1.0)
            result = service.mix(
                video, music, output, music_volume=0.5, duration_ms=3000,
                speech_blocks=[SpeechBlock(500, 2000)], ducking_enabled=True, spectral_enabled=True,
            )
            self.assertTrue(output.exists())
            self.assertTrue(result.metrics['spectral_applied'])

    def test_protected_range_does_not_disable_music_ducking(self):
        blocks = clip_blocks_against_protected_ranges([SpeechBlock(0, 3000)], [(0, 3000)])
        self.assertEqual(blocks, [])
        service = AudioMixingService()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            video = workdir / 'video.mp4'
            music = workdir / 'music.mp4'
            output = workdir / 'mixed.mp4'
            self._render_tone(video, 220, 3)
            self._render_tone(music, 440, 3)
            result = service.mix(
                video, music, output, music_volume=0.3, duration_ms=3000,
                speech_blocks=[SpeechBlock(0, 3000)], protected_ranges=[(0, 3000)], ducking_enabled=True,
            )
        self.assertEqual(result.metrics['mode'], 'adaptive')
        self.assertEqual(result.metrics['speech_block_count'], 1)


class AudioMasteringUnitTests(SimpleTestCase):
    def test_parse_loudnorm_json_extracts_measurements(self):
        stderr_text = (
            '[Parsed_loudnorm_0 @ 0x0]\n'
            '{\n'
            '\t"input_i" : "-23.00",\n'
            '\t"input_tp" : "-5.00",\n'
            '\t"input_lra" : "4.00",\n'
            '\t"input_thresh" : "-33.20",\n'
            '\t"output_i" : "-16.00",\n'
            '\t"output_tp" : "-1.00",\n'
            '\t"output_lra" : "4.00",\n'
            '\t"output_thresh" : "-26.10",\n'
            '\t"normalization_type" : "dynamic",\n'
            '\t"target_offset" : "0.00"\n'
            '}\n'
        )
        measured = AudioMasteringService._parse_loudnorm_json(stderr_text)
        self.assertEqual(measured['input_i'], '-23.00')
        self.assertEqual(measured['target_offset'], '0.00')

    def test_parse_loudnorm_json_returns_empty_dict_when_missing(self):
        self.assertEqual(AudioMasteringService._parse_loudnorm_json('no json here'), {})

    def test_result_metrics_computes_gain_applied(self):
        target = MasteringTarget(target_lufs=-16.0, true_peak_db=-1.0, profile_code='church_pa')
        metrics = AudioMasteringService._result_metrics({'input_i': '-23.00'}, target)
        self.assertEqual(metrics['gain_applied_db'], 7.0)
        self.assertEqual(metrics['profile'], 'church_pa')
        self.assertTrue(metrics['applied'])

    def test_mastering_target_from_profile_reads_model_fields(self):
        profile = SimpleNamespace(
            target_lufs=-14.5, true_peak_db=-1.2, bus_compression_enabled=True,
            limiter_enabled=False, code='instagram', name='Instagram',
        )
        target = MasteringTarget.from_profile(profile)
        self.assertEqual(target.target_lufs, -14.5)
        self.assertTrue(target.bus_compression_enabled)
        self.assertFalse(target.limiter_enabled)

    def test_mastering_target_from_profile_handles_none(self):
        target = MasteringTarget.from_profile(None)
        self.assertEqual(target, MasteringTarget())


class AudioMasteringSmokeTests(SimpleTestCase):
    def test_master_normalizes_loudness_and_reports_metrics(self):
        runner = FFmpegRunner()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source = workdir / 'source.mp4'
            output = workdir / 'mastered.mp4'
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'color=c=blue:s=320x240:d=3',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=3',
                '-filter_complex', '[1:a]volume=0.05[a]', '-map', '0:v', '-map', '[a]',
                '-shortest', '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ])
            target = MasteringTarget(target_lufs=-16.0, true_peak_db=-1.0, profile_code='church_pa')
            result = AudioMasteringService(runner).master(source, output, target)
            self.assertTrue(output.exists())
            self.assertTrue(result.metrics.get('applied'))
            self.assertEqual(result.metrics['target_lufs'], -16.0)
            self.assertIsNotNone(result.metrics.get('loudness_before_lufs'))

    def test_master_with_bus_compression_and_limiter_enabled(self):
        runner = FFmpegRunner()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source = workdir / 'source.mp4'
            output = workdir / 'mastered.mp4'
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'color=c=blue:s=320x240:d=2',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2', '-shortest',
                '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ])
            target = MasteringTarget(
                target_lufs=-16.0, true_peak_db=-1.0, bus_compression_enabled=True,
                limiter_enabled=True, profile_code='church_pa',
            )
            result = AudioMasteringService(runner).master(source, output, target)
            self.assertTrue(output.exists())
            self.assertTrue(result.metrics.get('applied'))


class DialogueProcessingUnitTests(SimpleTestCase):
    def test_build_leveling_envelope_holds_block_gain_and_settles_to_neutral(self):
        blocks = [(SpeechBlock(1000, 3000), 0.7)]
        envelope = build_leveling_envelope(blocks, duration_ms=5000, transition_ms=100)
        times = [point[0] for point in envelope]
        self.assertEqual(times, sorted(times))
        before_speech = next(value for time, value in envelope if time == 1.0)
        self.assertEqual(before_speech, 1.0)
        during_block = next(value for time, value in envelope if time == 3.0)
        self.assertAlmostEqual(during_block, 0.7)
        after_transition = next(value for time, value in envelope if time == 3.1)
        self.assertEqual(after_transition, 1.0)

    def test_build_leveling_envelope_clamps_transition_against_next_block(self):
        # A 1s release from the first block would normally end at t=1.5, well past
        # the second block's start (t=0.6); it must be clamped so gain is already back
        # to neutral (1.0) by the time the next block starts its own correction,
        # instead of overshooting into it.
        blocks = [(SpeechBlock(0, 500), 0.5), (SpeechBlock(600, 1200), 1.3)]
        envelope = build_leveling_envelope(blocks, duration_ms=2000, transition_ms=1000)
        times = [point[0] for point in envelope]
        self.assertEqual(times, sorted(times))
        self.assertNotIn(1.5, times)
        matching = [value for time, value in envelope if abs(time - 0.6) < 0.01]
        self.assertTrue(matching)
        self.assertEqual(matching[0], 1.0)

    def test_dialogue_settings_from_config_overrides_defaults(self):
        settings_ = DialogueSettings.from_config({'compression_ratio': 3.5, 'deesser_enabled': True})
        self.assertEqual(settings_.compression_ratio, 3.5)
        self.assertTrue(settings_.deesser_enabled)
        self.assertEqual(settings_.highpass_hz, DialogueSettings().highpass_hz)

    def test_static_chain_respects_individually_disabled_stages(self):
        settings_ = DialogueSettings(
            highpass_enabled=False, eq_enabled=False, compression_enabled=True, deesser_enabled=False,
        )
        chain = DialogueProcessor._static_chain(settings_)
        self.assertEqual(len(chain), 1)
        self.assertIn('acompressor', chain[0])

    def test_static_chain_includes_deesser_only_when_enabled(self):
        enabled = DialogueProcessor._static_chain(DialogueSettings(deesser_enabled=True))
        disabled = DialogueProcessor._static_chain(DialogueSettings(deesser_enabled=False))
        self.assertIn('deesser', enabled)
        self.assertNotIn('deesser', disabled)

    def test_compute_block_gains_skips_leveling_with_fewer_than_two_blocks(self):
        processor = DialogueProcessor(runner=Mock())
        block_gains, reference_db = processor._compute_block_gains(
            Path('/tmp/does-not-matter.mp4'), [SpeechBlock(0, 1000)], [], DialogueSettings(),
        )
        self.assertEqual(block_gains, [])
        self.assertIsNone(reference_db)

    def test_compute_block_gains_normalizes_towards_the_median_level(self):
        processor = DialogueProcessor(runner=Mock())
        levels = {(0, 1000): -30.0, (2000, 3000): -20.0, (4000, 5000): -18.0}
        processor.measure_block_mean_db = lambda path, block: levels[(block.start_ms, block.end_ms)]
        blocks = [SpeechBlock(start, end) for start, end in levels]
        block_gains, reference_db = processor._compute_block_gains(
            Path('/tmp/does-not-matter.mp4'), blocks, [], DialogueSettings(leveling_max_gain_db=6.0),
        )
        self.assertAlmostEqual(reference_db, -20.0)
        gains_by_block = {(block.start_ms, block.end_ms): gain_db for block, gain_db in block_gains}
        # The quietest block would need +10dB to reach the median, but that's clamped
        # to the configured safety cap so a single bad take can't be over-corrected.
        self.assertAlmostEqual(gains_by_block[(0, 1000)], 6.0)
        # The loudest block gets a (smaller, unclamped) negative correction towards the median.
        self.assertAlmostEqual(gains_by_block[(4000, 5000)], -2.0)
        # The block that's already at the reference level needs no correction at all.
        self.assertNotIn((2000, 3000), gains_by_block)

    def test_leveling_uses_small_filters_instead_of_one_nested_expression(self):
        runner = Mock()
        processor = DialogueProcessor(runner=runner)
        blocks = [SpeechBlock(index * 1000, index * 1000 + 700) for index in range(20)]
        processor._compute_block_gains = lambda *args: (
            [(block, 1.0 if index % 2 else -1.0) for index, block in enumerate(blocks)], -20.0,
        )

        processor.process(
            Path('/tmp/input.mp4'), Path('/tmp/output.mp4'), duration_ms=20_000,
            speech_blocks=blocks, settings_=DialogueSettings(),
        )

        command = runner.run.call_args.args[0]
        graph = command[command.index('-filter_complex') + 1]
        self.assertNotIn('if(lt(t', graph)
        self.assertIn("enable='between(t\\,", graph)
        self.assertGreater(graph.count('volume=eval=frame'), len(blocks))


class FFmpegRunnerTests(SimpleTestCase):
    def test_disk_full_message_reports_the_actual_error_before_codec_statistics(self):
        failure = subprocess.CalledProcessError(1, ['ffmpeg'], stderr=(
            'av_interleaved_write_frame(): No space left on device\n'
            + '\n'.join(f'[libx264] statistics {index}' for index in range(20))
            + '\nConversion failed!\n'
        ))
        with patch('website.external_media.ffmpeg_runner.subprocess.run', side_effect=failure):
            with self.assertRaisesMessage(ExternalMediaError, 'armazenamento temporário') as raised:
                FFmpegRunner().run(['ffmpeg', '-i', 'input.mp4', 'output.mp4'])
        self.assertIn('Aumente o espaço disponível', str(raised.exception))

    def test_failed_command_includes_a_compact_redacted_diagnostic(self):
        runner = FFmpegRunner()
        failure = subprocess.CalledProcessError(
            1, ['ffmpeg'], stderr=(
                'Error initializing complex filters.\n'
                'No such filter: deesser\n'
                'https://bucket.example/video.mp4?X-Amz-Signature=secret\n'
                'Invalid argument\n'
            ),
        )
        with patch('website.external_media.ffmpeg_runner.subprocess.run', side_effect=failure):
            with self.assertRaisesMessage(ExternalMediaError, 'No such filter: deesser') as raised:
                runner.run(['ffmpeg', '-i', 'input.mp4', 'output.mp4'])

        self.assertNotIn('secret', str(raised.exception))
        self.assertIn('[REDACTED]', str(raised.exception))


class DialogueProcessingSmokeTests(SimpleTestCase):
    @staticmethod
    def _render_two_speaker_tone(path, duration_s=4):
        """A single audio file with a quiet segment (0-2s) and a loud one (2-4s),
        simulating two speakers recorded at very different levels.
        """
        runner = FFmpegRunner()
        runner.run([
            'ffmpeg', '-y', '-f', 'lavfi', '-i', f'color=c=blue:s=320x240:d={duration_s}',
            '-f', 'lavfi', '-i', f'sine=frequency=220:duration={duration_s / 2}',
            '-f', 'lavfi', '-i', f'sine=frequency=220:duration={duration_s / 2}',
            '-filter_complex',
            '[1:a]volume=0.05[quiet];[2:a]volume=0.8[loud];[quiet][loud]concat=n=2:v=0:a=1[a]',
            '-map', '0:v', '-map', '[a]', '-shortest', '-c:v', 'libx264', '-c:a', 'aac', str(path),
        ])

    def test_process_applies_static_chain_and_leveling(self):
        service = DialogueProcessor()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            video = workdir / 'video.mp4'
            output = workdir / 'dialogue.mp4'
            self._render_two_speaker_tone(video, duration_s=4)
            speech_blocks = [SpeechBlock(0, 2000), SpeechBlock(2000, 4000)]
            result = service.process(
                video, output, duration_ms=4000, speech_blocks=speech_blocks,
                settings_=DialogueSettings(),
            )
            self.assertTrue(output.exists())
            self.assertGreater(output.stat().st_size, 0)
            self.assertTrue(result.metrics['leveling_applied'])
            self.assertEqual(result.metrics['leveling_block_count'], 2)

    def test_process_skips_protected_ranges_when_leveling(self):
        service = DialogueProcessor()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            video = workdir / 'video.mp4'
            output = workdir / 'dialogue.mp4'
            self._render_two_speaker_tone(video, duration_s=4)
            speech_blocks = [SpeechBlock(0, 2000), SpeechBlock(2000, 4000)]
            result = service.process(
                video, output, duration_ms=4000, speech_blocks=speech_blocks,
                protected_ranges=[(0, 4000)], settings_=DialogueSettings(),
            )
            self.assertTrue(output.exists())
            self.assertFalse(result.metrics['leveling_applied'])
            self.assertEqual(result.metrics['leveling_block_count'], 0)

    def test_process_is_a_no_op_copy_when_everything_is_disabled(self):
        service = DialogueProcessor()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            video = workdir / 'video.mp4'
            output = workdir / 'dialogue.mp4'
            self._render_two_speaker_tone(video, duration_s=2)
            disabled = DialogueSettings(
                highpass_enabled=False, eq_enabled=False, compression_enabled=False,
                deesser_enabled=False, leveling_enabled=False,
            )
            result = service.process(video, output, duration_ms=2000, speech_blocks=[], settings_=disabled)
            self.assertTrue(output.exists())
            self.assertFalse(result.metrics['leveling_applied'])


class EditableTimelineExportTests(SimpleTestCase):
    def test_dialogue_stem_preserves_silent_clips_and_short_audio_streams(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / 'package'
            (package / 'Audio').mkdir(parents=True)
            take = package / 'take.wav'
            with wave.open(str(take), 'wb') as audio:
                audio.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
                audio.writeframes(b''.join(
                    struct.pack('<h', round(10000 * math.sin(2 * math.pi * 440 * n / 48000)))
                    for n in range(14400)  # Audio ends at 300 ms; video lasts longer.
                ))
            sources = [
                (SimpleNamespace(asset_id=name, relative_path=path), {})
                for name, path in [('silent', 'silent.mp4'), ('take', 'take.wav')]
            ]
            clips = [
                {
                    'asset_id': asset_id, 'timeline_in_ms': start, 'timeline_out_ms': end,
                    'source_in_ms': 0, 'source_out_ms': end - start,
                }
                for asset_id, start, end in [
                    ('silent', 0, 200), ('take', 200, 600), ('silent', 600, 800),
                    ('take', 800, 1200), ('silent', 1200, 1400),
                ]
            ]
            project = SimpleNamespace(template_version=SimpleNamespace(
                audio_noise_cleanup_enabled=False, dialogue_processing_enabled=False,
            ))
            builder = InternalTimelineBuilder()
            builder._has_audio = lambda path: Path(path) == take
            builder._noise_decisions = lambda project: []
            builder._probe = Mock(return_value={'duration_ms': 1400})

            assets, stem_clips = builder._dialogue_assets(project, sources, clips, package)

            with wave.open(str(package / 'Audio' / 'voz.wav'), 'rb') as audio:
                self.assertEqual(audio.getnchannels(), 2)
                self.assertEqual(audio.getsampwidth(), 3)
                self.assertEqual(audio.getframerate(), 48000)
                self.assertEqual(audio.getnframes(), 67200)
                for start_ms, end_ms, audible in [
                    (0, 200, False), (200, 500, True), (500, 800, False),
                    (800, 1100, True), (1100, 1400, False),
                ]:
                    audio.setpos(start_ms * 48)
                    samples = audio.readframes((end_ms - start_ms) * 48)
                    self.assertEqual(any(samples), audible, (start_ms, end_ms))

        self.assertEqual(assets[0]['role'], 'dialogue')
        self.assertEqual(stem_clips[0]['timeline_in_ms'], 0)
        self.assertEqual(stem_clips[0]['timeline_out_ms'], 1400)
        self.assertEqual(stem_clips[0]['source_out_ms'], 1400)

    @override_settings(
        EXTERNAL_MEDIA_S3_PROBE_RETRY_ATTEMPTS=3,
        EXTERNAL_MEDIA_S3_PROBE_RETRY_DELAY_SECONDS=0,
    )
    def test_remote_probe_retries_with_a_fresh_presigned_url_after_connection_reset(self):
        initial_url = RemoteMediaSource('https://s3.example/first', storage_name='media/take.mov')
        refreshed_url = RemoteMediaSource('https://s3.example/second', storage_name='media/take.mov')
        media_input = Mock()
        media_input.get_ffmpeg_input.return_value = refreshed_url
        builder = InternalTimelineBuilder()
        builder._probe = Mock(side_effect=[
            ExternalMediaError(
                'O FFmpeg não conseguiu processar este vídeo. Detalhe do FFmpeg: Connection reset by peer'
            ),
            {'duration_ms': 1000, 'width': 1920, 'height': 1080, 'fps': 30.0},
        ])

        metadata = builder._probe_remote(media_input, initial_url)

        self.assertEqual(metadata['duration_ms'], 1000)
        self.assertEqual(builder._probe.call_args_list[0].args[0], initial_url)
        self.assertEqual(builder._probe.call_args_list[1].args[0], refreshed_url)
        media_input.get_ffmpeg_input.assert_called_once_with()

    def test_remote_probe_does_not_retry_invalid_media_errors(self):
        remote_url = RemoteMediaSource('https://s3.example/file', storage_name='media/take.mov')
        media_input = Mock()
        builder = InternalTimelineBuilder()
        builder._probe = Mock(side_effect=ExternalMediaError('Invalid data found when processing input'))

        with self.assertRaisesRegex(ExternalMediaError, 'Invalid data'):
            builder._probe_remote(media_input, remote_url)

        media_input.get_ffmpeg_input.assert_not_called()

    def test_premiere_package_streams_virtual_s3_source_directly_to_zip(self):
        source_file = Mock()
        source_file.open.return_value = io.BytesIO(b'video-from-s3')

        class StreamingTimelineBuilder:
            package_source_files = {'Media/001_take.mp4': source_file}

            def build(self, _project, package_root):
                for folder in ('Media', 'Metadata', 'Project'):
                    (package_root / folder).mkdir(parents=True, exist_ok=True)
                return {
                    'project': {'name': 'Projeto'},
                    'sequence': {
                        'name': 'Projeto', 'duration_ms': 1000, 'width': 1920, 'height': 1080,
                        'fps': 30.0, 'timebase': 30, 'ntsc': False,
                        'audio_sample_rate': 48000, 'audio_channels': 2,
                    },
                    'assets': [{
                        'id': 'video_1', 'name': 'take.mp4', 'path': './Media/001_take.mp4',
                        'type': 'video', 'duration_ms': 1000, 'width': 1920, 'height': 1080, 'fps': 30.0,
                    }],
                    'video_tracks': [{'clips': [{
                        'id': 'clip_1', 'asset_id': 'video_1', 'name': 'Take',
                        'timeline_in_ms': 0, 'timeline_out_ms': 1000,
                        'source_in_ms': 0, 'source_out_ms': 1000,
                    }]}],
                    'audio_tracks': [], 'clips': [{'id': 'clip_1'}], 'captions': [], 'markers': [],
                    'compatibility': {'warnings': []},
                }

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / 'package.zip'
            _, report, _, archive_path = PremierePackageService().build(
                SimpleNamespace(), root / 'package', archive, StreamingTimelineBuilder(),
            )
            with zipfile.ZipFile(archive_path) as package:
                self.assertEqual(package.read('Media/001_take.mp4'), b'video-from-s3')

        self.assertTrue(report['valid'])
        source_file.open.assert_called_once_with('rb')

    def test_s3_multipart_writer_creates_valid_zip_without_local_archive(self):
        uploaded_parts = []
        client = Mock()
        client.create_multipart_upload.return_value = {'UploadId': 'upload-1'}

        def upload_part(**kwargs):
            uploaded_parts.append(kwargs['Body'])
            return {'ETag': f'etag-{kwargs["PartNumber"]}'}

        client.upload_part.side_effect = upload_part
        storage = SimpleNamespace(
            location='private_media', bucket_name='bucket',
            connection=SimpleNamespace(meta=SimpleNamespace(client=client)),
        )
        from website.external_media.premiere_export import S3MultipartUploadWriter

        writer = S3MultipartUploadWriter(storage, 'exports/project.zip')
        with zipfile.ZipFile(writer, 'w', compression=zipfile.ZIP_STORED) as archive:
            archive.writestr('Media/take.mp4', b'video-from-s3')
        writer.complete()

        with zipfile.ZipFile(io.BytesIO(b''.join(uploaded_parts))) as archive:
            self.assertEqual(archive.read('Media/take.mp4'), b'video-from-s3')
        client.complete_multipart_upload.assert_called_once()
        self.assertEqual(client.create_multipart_upload.call_args.kwargs['Key'], 'private_media/exports/project.zip')

    def test_premiere_archive_filename_uses_a_safe_project_name(self):
        project = SimpleNamespace(name='Anúncio: Setembro / 2026', public_id='a4e7396e-a96b-49ea-866a-19bbb4d52ef3')

        self.assertEqual(_premiere_archive_filename(project), 'anuncio-setembro-2026-premiere.zip')

    def test_selected_background_music_is_exported_without_a_legacy_plugin(self):
        builder = InternalTimelineBuilder(runner=Mock())
        builder._copy_field = Mock()
        builder._probe = Mock(return_value={'duration_ms': 1000})
        music_file = SimpleNamespace(name='background/podcast-theme.mp3')
        project = SimpleNamespace(
            template_version=SimpleNamespace(
                background_music=SimpleNamespace(name='Podcast Theme', audio_file=music_file),
                music_file=None,
                audio_mixing_config={},
                audio_mixing_enabled=False,
                audio_ducking_enabled=False,
                music_volume=0.2,
            ),
            render_job_id=None,
            configuration={},
            approved_timeline_revision=None,
            current_timeline_revision=None,
        )
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'Audio').mkdir()
            asset, track = builder._music(project, Path(directory), 2500)

        self.assertEqual(asset['id'], 'audio_music')
        self.assertEqual(asset['path'], './Audio/musica.wav')
        self.assertEqual(asset['bit_depth'], 24)
        self.assertEqual(len(track['clips']), 1)
        self.assertEqual(track['clips'][0]['timeline_out_ms'], 2500)
        self.assertEqual(track['volume_automation'], [])
        self.assertEqual(track['role'], 'music')

    def test_premiere_export_uses_music_selected_in_timeline_revision(self):
        builder = InternalTimelineBuilder(runner=Mock())
        builder._copy_field = Mock()
        builder._probe = Mock(return_value={'duration_ms': 1000})
        template_file = SimpleNamespace(name='background/template.mp3')
        selected_file = SimpleNamespace(name='background/selected.mp3')
        selected_track = SimpleNamespace(name='Trilha escolhida', audio_file=selected_file)
        revision = SimpleNamespace(timeline={'music_override_track_id': 42})
        project = SimpleNamespace(
            template_version=SimpleNamespace(
                background_music=SimpleNamespace(name='Trilha do template', audio_file=template_file),
                music_file=None, audio_mixing_config={}, audio_mixing_enabled=False,
                audio_ducking_enabled=False, music_volume=0.2,
            ),
            approved_timeline_revision=revision,
            current_timeline_revision=revision,
            render_job_id=None,
            configuration={},
        )

        with patch('website.external_media.timeline.BackgroundMusicTrack.objects.filter') as tracks:
            tracks.return_value.exclude.return_value.first.return_value = selected_track
            with tempfile.TemporaryDirectory() as directory:
                Path(directory, 'Audio').mkdir()
                _asset, track = builder._music(project, Path(directory), 2500)

        builder._copy_field.assert_called_once()
        self.assertIs(builder._copy_field.call_args.args[0], selected_file)
        self.assertEqual(track['clips'][0]['name'], 'Trilha_escolhida')

    def test_premiere_json_payload_converts_decimals_to_numbers(self):
        payload = json_compatible({
            'mastering': {'target_lufs': Decimal('-16.0')},
            'mix': [Decimal('0.75')],
        })

        self.assertEqual(payload['mastering']['target_lufs'], -16.0)
        self.assertEqual(payload['mix'], [0.75])
        self.assertEqual(json.loads(json.dumps(payload)), payload)

    def test_static_reframe_uses_a_centered_subtle_zoom(self):
        plan = AutoReframeService(priority='static')._static_center_plan(
            1920, 1080, 1920, 1080,
        )

        self.assertLess(plan.crop_width, 1920)
        self.assertLess(plan.crop_height, 1080)
        self.assertEqual(len(plan.keyframes), 1)
        self.assertGreater(plan.keyframes[0].x, 0)
        self.assertGreater(plan.keyframes[0].y, 0)

    def test_static_reframe_centers_on_anchor_when_subject_is_off_center(self):
        # A subject sitting well to the left should pull the fixed crop toward
        # them instead of leaving it centered on the raw frame's geometry.
        plan = AutoReframeService(priority='static')._static_center_plan(
            1920, 1080, 1920, 1080, anchor=(400, 540),
        )

        centered_x = (1920 - plan.crop_width) / 2.0
        self.assertLess(plan.keyframes[0].x, centered_x)

    def test_static_reframe_anchor_stays_within_crop_bounds(self):
        # An anchor near the very edge must not push the crop out of the frame.
        plan = AutoReframeService(priority='static')._static_center_plan(
            1920, 1080, 1920, 1080, anchor=(10, 10),
        )

        self.assertGreaterEqual(plan.keyframes[0].x, 0)
        self.assertGreaterEqual(plan.keyframes[0].y, 0)

    def test_auto_reframe_static_anchor_uses_opening_seconds_median(self):
        service = AutoReframeService(priority='static', interval_frames=1)
        capture = Mock()
        capture.read.side_effect = [
            (True, object()), (True, object()), (True, object()),
            (True, object()), (True, object()), (False, None),
        ]
        detections = [
            ((100, 100, 300, 300), 1),
            ((110, 105, 310, 305), 1),
            ((900, 100, 1100, 300), 1),  # transient outlier, e.g. a hand entering frame
            ((105, 100, 305, 300), 1),
            ((108, 102, 308, 302), 1),
        ]
        with patch.object(AutoReframeService, '_detect_people', side_effect=detections):
            anchor = service._detect_initial_anchor(capture, [], Mock(), Mock(), fps=30.0)

        self.assertIsNotNone(anchor)
        # The median should reflect the cluster around (100-110, 100-105), not the outlier.
        self.assertLess(anchor[0], 300)

    def test_auto_reframe_static_anchor_is_none_without_detections(self):
        service = AutoReframeService(priority='static', interval_frames=1)
        capture = Mock()
        capture.read.side_effect = [(True, object()), (True, object()), (False, None)]
        with patch.object(AutoReframeService, '_detect_people', return_value=None):
            anchor = service._detect_initial_anchor(capture, [], Mock(), Mock(), fps=30.0)

        self.assertIsNone(anchor)

    def test_normalize_edit_ranges_merges_overlaps_and_respects_protection(self):
        ranges = [
            {'start_ms': 100, 'end_ms': 400, 'kind': 'silence'},
            {'start_ms': 350, 'end_ms': 700, 'kind': 'filler'},
            {'start_ms': 800, 'end_ms': 900, 'kind': 'background_voice'},
        ]
        self.assertEqual(
            normalize_edit_ranges(ranges, [{'start_ms': 500, 'end_ms': 600}]),
            [
                {'start_ms': 100, 'end_ms': 500, 'kind': 'filler'},
                {'start_ms': 600, 'end_ms': 700, 'kind': 'filler'},
                {'start_ms': 800, 'end_ms': 900, 'kind': 'background_voice'},
            ],
        )

    def test_dialogue_is_exported_as_an_independent_wav_track(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'Media').mkdir()
            (root / 'Audio').mkdir()
            source_path = root / 'Media' / 'take.mp4'
            FFmpegRunner().run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'color=c=black:s=320x240:d=1',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1', '-shortest',
                '-c:v', 'libx264', '-c:a', 'aac', str(source_path),
            ])
            source = TimelineSource('video_1', None, 'Media/take.mp4', 'take.mp4', 'main')
            clips = [{
                'id': 'clip_1', 'asset_id': 'video_1', 'name': 'Take',
                'timeline_in_ms': 0, 'timeline_out_ms': 1000,
                'source_in_ms': 0, 'source_out_ms': 1000,
            }]
            project = SimpleNamespace(
                template_version=SimpleNamespace(
                    audio_noise_cleanup_enabled=False,
                    audio_noise_cleanup_config={},
                    dialogue_processing_enabled=False,
                    dialogue_processing_config={},
                    audio_mixing_config={},
                ),
                approved_timeline_revision=None,
                current_timeline_revision=None,
                configuration={},
                render_job_id=None,
            )
            assets, dialogue_clips = InternalTimelineBuilder()._dialogue_assets(
                project, [(source, {})], clips, root,
            )
            self.assertEqual(len(assets), 1)
            self.assertTrue((root / 'Audio' / 'voz.wav').exists())
            self.assertEqual(assets[0]['bit_depth'], 24)
            self.assertEqual(dialogue_clips[0]['asset_id'], 'audio_dialogue')

    def test_keyframe_simplifier_keeps_trajectory_endpoints(self):
        points = [
            {'time_ms': index * 100, 'x': float(index), 'y': float(index), 'scale': 110.0}
            for index in range(100)
        ]
        simplified = KeyframeSimplifier.simplify(points, tolerance=0.1, max_points=12)
        self.assertEqual(simplified[0], points[0])
        self.assertEqual(simplified[-1], points[-1])
        self.assertLessEqual(len(simplified), 12)

    def test_keyframe_simplifier_preserves_normalized_tracking_curve(self):
        points = [
            {'time_ms': 0, 'center_x': 0.5, 'center_y': 0.5, 'zoom': 1.0},
            {'time_ms': 500, 'center_x': 0.62, 'center_y': 0.46, 'zoom': 1.08},
            {'time_ms': 1000, 'center_x': 0.5, 'center_y': 0.5, 'zoom': 1.0},
        ]

        self.assertEqual(KeyframeSimplifier.simplify(points), points)

    def test_reframe_interval_gets_interpolated_boundary_keyframes(self):
        keyframes = [
            {'source_time_ms': 0, 'x': 0, 'y': 10},
            {'source_time_ms': 1000, 'x': 100, 'y': 30},
        ]
        selected = InternalTimelineBuilder._keyframes_for_interval(keyframes, 250, 750)
        self.assertEqual([item['source_time_ms'] for item in selected], [250, 750])
        self.assertAlmostEqual(selected[0]['x'], 25)
        self.assertAlmostEqual(selected[-1]['y'], 25)

    def test_subtract_cuts_preserves_recoverable_source_ranges(self):
        cuts = [SpeechCut(1000, 1500, 'silence'), SpeechCut(2300, 2600, 'filler')]
        self.assertEqual(
            InternalTimelineBuilder._subtract_cuts(0, 3000, cuts),
            [(0, 1000), (1500, 2300), (2600, 3000)],
        )

    def test_premiere_xml_has_portable_paths_and_reuses_file_definition(self):
        timeline = {
            'project': {'name': 'Anúncio'},
            'sequence': {
                'name': 'Anúncio', 'duration_ms': 2000, 'width': 1920, 'height': 1080,
                'fps': 30.0, 'timebase': 30, 'ntsc': False,
                'audio_sample_rate': 48000, 'audio_channels': 2,
            },
            'assets': [{
                'id': 'video_1', 'name': 'take.mp4', 'path': './Media/take.mp4',
                'type': 'video', 'duration_ms': 3000, 'width': 1920, 'height': 1080, 'fps': 30.0,
            }, {
                'id': 'caption_overlay_pt', 'name': 'captions_pt_styled.mov',
                'path': './Graphics/captions_pt_styled.mov', 'type': 'video', 'has_audio': False,
                'alpha_mode': 'straight',
                'duration_ms': 2000, 'width': 1920, 'height': 1080, 'fps': 30.0,
            }],
            'video_tracks': [{'clips': [
                {
                    'id': 'clip_1', 'asset_id': 'video_1', 'name': 'Take',
                    'timeline_in_ms': 0, 'timeline_out_ms': 1000,
                    'source_in_ms': 0, 'source_out_ms': 1000, 'effects': [],
                },
                {
                    'id': 'clip_2', 'asset_id': 'video_1', 'name': 'Take',
                    'timeline_in_ms': 1000, 'timeline_out_ms': 2000,
                    'source_in_ms': 1500, 'source_out_ms': 2500, 'effects': [],
                },
            ]}, {
                'name': 'Legendas estilizadas (visual final)', 'locked': True, 'clips': [{
                    'id': 'caption_overlay_pt_clip', 'asset_id': 'caption_overlay_pt',
                    'name': 'Legendas estilizadas', 'timeline_in_ms': 0, 'timeline_out_ms': 2000,
                    'source_in_ms': 0, 'source_out_ms': 2000, 'audio_enabled': False,
                }],
            }],
            'audio_tracks': [{'clips': [
                {
                    'id': 'clip_1', 'asset_id': 'video_1', 'name': 'Take',
                    'timeline_in_ms': 0, 'timeline_out_ms': 1000,
                    'source_in_ms': 0, 'source_out_ms': 1000,
                },
            ]}],
            'clips': [{'id': 'clip_1'}, {'id': 'clip_2'}],
            'captions': [{
                'language': 'pt', 'is_source': True,
                'style': {'font': 'Arial', 'font_size': 48},
                'cues': [{'start_ms': 100, 'end_ms': 900, 'text': 'Bem-vindos à Filadélfia'}],
            }],
            'markers': [], 'compatibility': {'warnings': []},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'Media').mkdir()
            (root / 'Graphics').mkdir()
            (root / 'Project').mkdir()
            (root / 'Media' / 'take.mp4').write_bytes(b'original')
            (root / 'Graphics' / 'captions_pt_styled.mov').write_bytes(b'alpha captions')
            xml_path = root / 'Project' / 'timeline.xml'
            PremiereExporter().export(timeline, xml_path)
            report = ExportValidationService().validate(root, timeline, xml_path)
            xml = xml_path.read_text(encoding='utf-8')
        self.assertTrue(report['valid'])
        self.assertIn('../Media/take.mp4', xml)
        self.assertNotIn('/Users/', xml)
        # Há um asset para o take e outro para a camada ProRes transparente das legendas.
        self.assertEqual(xml.count('<pathurl>'), 2)
        self.assertIn('<mediatype>video</mediatype>', xml)
        self.assertIn('<mediatype>audio</mediatype>', xml)
        self.assertNotIn('generatoritem', xml)
        self.assertNotIn('Bem-vindos à Filadélfia', xml)
        self.assertIn('Legendas estilizadas (visual final)', xml)
        self.assertIn('../Graphics/captions_pt_styled.mov', xml)
        self.assertIn('<alphatype>straight</alphatype>', xml)

    def test_premiere_xml_applies_normalized_reframe_motion(self):
        timeline = {
            'project': {'name': 'Projeto'},
            'sequence': {
                'name': 'Projeto', 'duration_ms': 1000, 'width': 1920, 'height': 1080,
                'fps': 30.0, 'timebase': 30, 'ntsc': False,
                'audio_sample_rate': 48000, 'audio_channels': 2,
            },
            'assets': [{
                'id': 'video_1', 'name': 'take.mp4', 'path': './Media/take.mp4',
                'type': 'video', 'duration_ms': 1000, 'width': 1920, 'height': 1080, 'fps': 30.0,
            }],
            'video_tracks': [{'clips': [{
                'id': 'clip_1', 'asset_id': 'video_1', 'timeline_in_ms': 0, 'timeline_out_ms': 1000,
                'source_in_ms': 0, 'source_out_ms': 1000,
                'effects': [{
                    'type': 'transform', 'coordinate_space': 'normalized_source', 'fit': 'cover',
                    'source_width': 1920, 'source_height': 1080,
                    'keyframes': [{'time_ms': 0, 'center_x': 0.5, 'center_y': 0.5, 'zoom': 1}],
                }],
            }]}],
            'audio_tracks': [], 'clips': [{'id': 'clip_1'}], 'captions': [], 'markers': [],
        }
        with tempfile.TemporaryDirectory() as directory:
            xml_path = Path(directory) / 'timeline.xml'
            PremiereExporter().export(timeline, xml_path)
            xml = xml_path.read_text(encoding='utf-8')

        self.assertIn('<effectid>basic</effectid>', xml)
        self.assertIn('<horiz>0.0</horiz>', xml)
        self.assertIn('<vert>0.0</vert>', xml)
        self.assertNotIn('<horiz>1920</horiz>', xml)

    def test_consolidated_postproduction_layout_has_no_duplicate_motion_or_reference_audio(self):
        timeline = {
            'project': {'name': 'Reels aprovado'},
            'sequence': {
                'name': 'Reels aprovado', 'duration_ms': 2000, 'width': 1080, 'height': 1920,
                'fps': 30.0, 'timebase': 30, 'ntsc': False, 'audio_sample_rate': 48000,
                'audio_channels': 2, 'audio_bit_depth': 24,
            },
            'assets': [{
                'id': 'video_consolidated', 'name': 'Vídeo consolidado',
                'path': './Media/video_consolidado.mp4', 'type': 'video', 'role': 'main',
                'has_audio': False, 'duration_ms': 2000, 'width': 1080, 'height': 1920,
                'fps': 30.0,
            }, {
                'id': 'audio_dialogue', 'name': 'Voz tratada', 'path': './Audio/voz.wav',
                'type': 'audio', 'role': 'dialogue', 'duration_ms': 2000, 'bit_depth': 24,
                'sample_rate': 48000, 'channels': 2,
            }, {
                'id': 'audio_music', 'name': 'Música', 'path': './Audio/musica.wav',
                'type': 'audio', 'role': 'music', 'duration_ms': 2000, 'bit_depth': 24,
                'sample_rate': 48000, 'channels': 2,
            }, {
                'id': 'audio_reference_mix', 'name': 'Mix de referência',
                'path': './Audio/mix_referencia.wav', 'type': 'audio', 'role': 'reference_mix',
                'duration_ms': 2000, 'bit_depth': 24, 'active_in_sequence': False,
            }, {
                'id': 'caption_overlay_pt', 'name': 'Legendas estilizadas',
                'path': './Graphics/captions_pt_styled.mov', 'type': 'video',
                'role': 'caption_overlay', 'has_audio': False, 'alpha_mode': 'straight',
                'duration_ms': 2000, 'width': 1080, 'height': 1920, 'fps': 30.0,
            }],
            'video_tracks': [{
                'id': 'V1', 'role': 'main', 'locked': True, 'clips': [{
                    'id': 'video_consolidated_clip', 'asset_id': 'video_consolidated',
                    'timeline_in_ms': 0, 'timeline_out_ms': 2000,
                    'source_in_ms': 0, 'source_out_ms': 2000, 'audio_enabled': False,
                    'effects': [],
                }],
            }, {
                'id': 'V2', 'role': 'caption_overlay', 'locked': True, 'clips': [{
                    'id': 'caption_overlay_pt_clip', 'asset_id': 'caption_overlay_pt',
                    'timeline_in_ms': 0, 'timeline_out_ms': 2000,
                    'source_in_ms': 0, 'source_out_ms': 2000, 'audio_enabled': False,
                }],
            }],
            'audio_tracks': [{
                'id': 'A1', 'role': 'dialogue', 'clips': [{
                    'id': 'dialogue_stem', 'asset_id': 'audio_dialogue',
                    'timeline_in_ms': 0, 'timeline_out_ms': 2000,
                    'source_in_ms': 0, 'source_out_ms': 2000,
                }],
            }, {
                'id': 'A2', 'role': 'music', 'clips': [{
                    'id': 'music_stem', 'asset_id': 'audio_music',
                    'timeline_in_ms': 0, 'timeline_out_ms': 2000,
                    'source_in_ms': 0, 'source_out_ms': 2000,
                }],
            }, {
                'id': 'A5', 'role': 'reference_mix', 'enabled': False, 'clips': [{
                    'id': 'reference_mix_clip', 'asset_id': 'audio_reference_mix',
                    'timeline_in_ms': 0, 'timeline_out_ms': 2000,
                    'source_in_ms': 0, 'source_out_ms': 2000,
                }],
            }],
            'clips': [{'id': 'source_decision_clip'}], 'captions': [], 'markers': [],
            'compatibility': {'warnings': []},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in [
                'Media/video_consolidado.mp4', 'Audio/voz.wav', 'Audio/musica.wav',
                'Audio/mix_referencia.wav', 'Graphics/captions_pt_styled.mov',
            ]:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'asset')
            (root / 'Project').mkdir()
            xml_path = root / 'Project' / 'timeline.xml'
            PremiereExporter().export(timeline, xml_path)
            report = ExportValidationService().validate(root, timeline, xml_path)
            xml = xml_path.read_text(encoding='utf-8')

        self.assertTrue(report['valid'])
        self.assertEqual(report['postproduction']['layout'], 'consolidated_postproduction')
        self.assertTrue(report['postproduction']['reference_mix_in_sequence'])
        self.assertTrue(report['postproduction']['reference_mix_disabled_track'])
        self.assertNotIn('<effectid>basic</effectid>', xml)
        self.assertIn('../Audio/mix_referencia.wav', xml)
        self.assertIn('<enabled>FALSE</enabled>', xml)

    def test_consolidated_video_is_copied_without_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'approved.mp4'
            package = root / 'package'
            (package / 'Media').mkdir(parents=True)
            subprocess.run([
                settings.FFMPEG_BINARY, '-y', '-f', 'lavfi', '-i',
                'color=c=blue:s=320x180:r=30:d=1', '-f', 'lavfi', '-i',
                'sine=frequency=440:sample_rate=48000:duration=1', '-shortest',
                '-c:v', 'mpeg4', '-c:a', 'aac', str(source),
            ], check=True, capture_output=True)
            media_input = SimpleNamespace(get_ffmpeg_input=lambda: source)
            project = SimpleNamespace(
                render_job=SimpleNamespace(original_video=SimpleNamespace(name='approved.mp4')),
            )
            with patch('website.external_media.timeline.media_input_factory', return_value=media_input):
                asset, track = InternalTimelineBuilder()._consolidated_video(
                    project, package,
                    {'width': 320, 'height': 180, 'fps': 30.0}, 1000,
                )
            audio_stream = subprocess.run([
                settings.FFPROBE_BINARY, '-v', 'error', '-select_streams', 'a:0',
                '-show_entries', 'stream=index', '-of', 'csv=p=0',
                str(package / 'Media' / 'video_consolidado.mp4'),
            ], check=True, capture_output=True, text=True).stdout.strip()

        self.assertEqual(audio_stream, '')
        self.assertFalse(asset['has_audio'])
        self.assertEqual(track['clips'][0]['effects'], [])

    def test_consolidated_video_rate_becomes_sequence_rate(self):
        sequence = {'fps': 30.0, 'timebase': 30, 'ntsc': False}

        InternalTimelineBuilder._align_sequence_rate(sequence, {'fps': 29.97002997002997})

        self.assertAlmostEqual(sequence['fps'], 29.97002997002997)
        self.assertEqual(sequence['timebase'], 30)
        self.assertTrue(sequence['ntsc'])

    def test_consolidated_layout_accepts_project_without_music_or_captions(self):
        timeline = {
            'sequence': {'duration_ms': 1000, 'width': 1920, 'height': 1080, 'fps': 30},
            'assets': [{
                'id': 'video_consolidated', 'role': 'main', 'has_audio': False,
                'duration_ms': 1000, 'width': 1920, 'height': 1080, 'fps': 30,
            }],
            'video_tracks': [{'id': 'V1', 'role': 'main', 'clips': [{
                'asset_id': 'video_consolidated', 'effects': [],
            }]}],
            'audio_tracks': [], 'captions': [],
        }
        errors, warnings = [], []

        report = ExportValidationService._validate_postproduction_layout(
            timeline, errors, warnings,
        )

        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        self.assertFalse(report['music_stem'])
        self.assertFalse(report['caption_overlay'])

    def test_reframe_keeps_proxy_plan_as_normalized_geometry(self):
        effect = InternalTimelineBuilder()._transform_effect(
            {
                'plan': {
                    'crop_width': 854,
                    'crop_height': 266,
                    'keyframes': [{'time_seconds': 0, 'x': 0, 'y': 31}],
                },
                'analysis_width': 854,
                'analysis_height': 480,
            },
            0,
            1000,
            0,
            {'width': 3840, 'height': 1200},
            {'width': 1920, 'height': 1080},
        )

        point = effect['keyframes'][0]
        self.assertEqual(effect['coordinate_space'], 'normalized_source')
        self.assertEqual(point['center_x'], 0.5)
        self.assertAlmostEqual(point['center_y'], 0.34143519)
        self.assertAlmostEqual(point['zoom'], 1.00334448)

    def test_premiere_transform_adapter_handles_common_source_and_sequence_sizes(self):
        cases = (
            ((1920, 1080), (1080, 1920), 177.777778),
            ((3840, 2160), (1080, 1920), 88.888889),
            ((1920, 1080), (1920, 1080), 100.0),
            ((3840, 2160), (1920, 1080), 50.0),
        )
        for source_size, sequence_size, expected_scale in cases:
            with self.subTest(source=source_size, sequence=sequence_size):
                effect = {
                    'coordinate_space': 'normalized_source',
                    'source_width': source_size[0], 'source_height': source_size[1],
                    'keyframes': [{'time_ms': 0, 'center_x': 0.5, 'center_y': 0.5, 'zoom': 1}],
                }
                points = PremiereTransformAdapter.adapt(
                    effect,
                    {'width': source_size[0], 'height': source_size[1]},
                    {'width': sequence_size[0], 'height': sequence_size[1]},
                )
                self.assertEqual(points[0].center_x, 0.0)
                self.assertEqual(points[0].center_y, 0.0)
                self.assertAlmostEqual(points[0].scale, expected_scale, places=5)

    def test_premiere_transform_adapter_bounds_edges_and_applies_zoom(self):
        effect = {
            'coordinate_space': 'normalized_source',
            'source_width': 1920, 'source_height': 1080,
            'keyframes': [
                {'time_ms': 1000, 'center_x': 0.0, 'center_y': 0.0, 'zoom': 1.2},
                {'time_ms': 2000, 'center_x': 1.0, 'center_y': 1.0, 'zoom': 1.2},
            ],
        }
        points = PremiereTransformAdapter.adapt(
            effect, {'width': 1920, 'height': 1080}, {'width': 1080, 'height': 1920},
            clip_start_ms=1000,
        )

        self.assertEqual([point.time_ms for point in points], [0.0, 1000.0])
        self.assertTrue(all(-100 <= point.center_x <= 100 for point in points))
        self.assertTrue(all(-100 <= point.center_y <= 100 for point in points))
        self.assertAlmostEqual(points[0].scale, 213.333333, places=5)
        self.assertNotEqual(points[0].center_x, points[1].center_x)
        self.assertNotEqual(points[0].center_y, points[1].center_y)

    def test_caption_overlay_explicitly_processes_alpha_channel(self):
        runner = Mock()
        builder = InternalTimelineBuilder(runner=runner)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            builder._render_alpha_caption_movie(
                root / 'captions.ass', root / 'captions.mov',
                {'width': 1920, 'height': 1080, 'fps': 30}, 1000,
            )

        command = runner.run.call_args.args[0]
        self.assertIn(':alpha=1', command[command.index('-vf') + 1])
        self.assertIn('yuva444p10le', command)

    @override_settings(EXTERNAL_MEDIA_CAPTION_OVERLAY_ESTIMATED_BYTES_PER_PIXEL=0.25)
    def test_caption_overlay_estimate_scales_with_frames_and_resolution(self):
        estimated = InternalTimelineBuilder._caption_overlay_estimated_bytes(
            {'width': 1920, 'height': 1080, 'fps': 30}, 2,
        )

        self.assertEqual(estimated, 1920 * 1080 * 30 * 2 * 0.25)

    def test_caption_overlay_movie_has_transparent_background_and_visible_text(self):
        ass = """[Script Info]
ScriptType: v4.00+
PlayResX: 320
PlayResY: 180

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&HFF000000,-1,0,0,0,100,100,0,0,1,2,0,5,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,TESTE
"""
        runner = FFmpegRunner()
        builder = InternalTimelineBuilder(runner=runner)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ass_path = root / 'captions.ass'
            movie_path = root / 'captions.mov'
            ass_path.write_text(ass, encoding='utf-8')
            builder._render_alpha_caption_movie(
                ass_path, movie_path, {'width': 320, 'height': 180, 'fps': 1}, 1000,
            )
            result = runner.run_capture([
                'ffmpeg', '-hide_banner', '-i', str(movie_path),
                '-vf', 'alphaextract,blackframe=amount=0:threshold=1',
                '-frames:v', '1', '-f', 'null', '-',
            ])

        percentages = [float(value) for value in re.findall(r'pblack:([0-9.]+)', result.stderr)]
        self.assertTrue(percentages)
        self.assertGreater(percentages[0], 50)
        self.assertLess(percentages[0], 100)


class AudioNoiseCleanupUnitTests(SimpleTestCase):
    def test_noise_reduction_keeps_the_audio_sample_aligned_with_the_picture(self):
        import array
        import shutil
        from website.external_media.audio_noise import FFmpegAfftdnProvider

        if not shutil.which(settings.FFMPEG_BINARY):
            self.skipTest('FFmpeg is required to measure filter latency')
        result = subprocess.check_output([
            settings.FFMPEG_BINARY, '-v', 'error', '-f', 'lavfi',
            '-i', r'aevalsrc=if(eq(n\,4800)\,0.8\,0):s=48000:d=0.5',
            '-af', FFmpegAfftdnProvider.timing_preserving_filter(8),
            '-f', 'f32le', '-',
        ], timeout=15)
        samples = array.array('f')
        samples.frombytes(result)
        self.assertEqual(len(samples), 24000)
        self.assertEqual(max(range(len(samples)), key=lambda i: abs(samples[i])), 4800)

    def test_cleanup_keeps_remote_input_when_all_local_suggestions_fail(self):
        service = AudioCleanupService()
        decision = NoiseReductionDecision(
            1000, 1800, ReductionMode.LOCAL, ReductionStrength.LIGHT,
            'test', NoiseType.TRANSIENT_NOISE, True, RecommendedAction.REVIEW,
            False, 0.9, 'Ruído de teste', None,
        )
        remote = RemoteMediaSource('https://example.test/source.mp4', storage_name='temporary/source.mp4')
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'output.mp4'
            with patch.object(service, '_extract_audio'), patch.object(service, '_apply_local', side_effect=ExternalMediaError('falha')):
                result = service.apply(remote, output, [decision])

        self.assertIs(result.path, remote)
        self.assertEqual(result.metrics['applied'], 0)

    def test_cleanup_skips_a_failed_local_suggestion_and_preserves_the_render(self):
        service = AudioCleanupService()
        decision = NoiseReductionDecision(
            1000, 1800, ReductionMode.LOCAL, ReductionStrength.LIGHT,
            'test', NoiseType.TRANSIENT_NOISE, True, RecommendedAction.REVIEW,
            False, 0.9, 'Ruído de teste', None,
        )
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'output.mp4'
            source = Path(directory) / 'source.mp4'
            with patch.object(service, '_extract_audio'), patch.object(service, '_apply_local', side_effect=ExternalMediaError('falha')):
                result = service.apply(source, output, [decision])

        self.assertEqual(result.metrics['applied'], 0)
        self.assertEqual(result.metrics['skipped'][0]['reason'], 'ffmpeg_local_filter_failed')
        self.assertEqual(result.path, source)

    def test_decision_builder_marks_transient_events_for_review_by_default(self):
        plan = NoiseAnalysisPlan(
            (
                NoiseEvent(
                    NoiseType.TRANSIENT_NOISE,
                    742300,
                    746800,
                    0.94,
                    True,
                    RecommendedAction.REVIEW,
                    'Possível veículo passando',
                ),
            ),
            900000,
        )
        settings_ = NoiseCleanupSettings(
            enabled=True,
            global_mode=ReductionStrength.OFF,
            detect_transient_noise=True,
            transient_action=RecommendedAction.REVIEW,
        )
        decisions = NoiseReductionDecisionBuilder.build(plan, settings_)
        self.assertEqual(len(decisions), 1)
        self.assertFalse(decisions[0].enabled)
        self.assertEqual(decisions[0].recommended_action, RecommendedAction.REVIEW)

    def test_decision_builder_adds_global_cleanup_for_continuous_noise(self):
        plan = NoiseAnalysisPlan((), 600000, has_continuous_noise=True)
        settings_ = NoiseCleanupSettings(
            enabled=True,
            global_mode=ReductionStrength.LIGHT,
            auto_apply_continuous=True,
        )
        decisions = NoiseReductionDecisionBuilder.build(plan, settings_)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].mode, ReductionMode.GLOBAL)
        self.assertTrue(decisions[0].enabled)

    def test_edit_decision_snapshot_includes_noise_reduction_operations(self):
        project = SimpleNamespace(
            public_id='00000000-0000-0000-0000-000000000001',
            template_version=SimpleNamespace(
                pk=1,
                background_music_id=None,
                music_file='',
                music_volume=0.15,
                audio_ducking_enabled=True,
                color_lut_id=None,
                lut_file='',
                plugins=SimpleNamespace(filter=lambda **kwargs: SimpleNamespace(exists=lambda: False)),
            ),
            configuration={
                'noise_reduction_decisions': [{
                    'start_ms': 742300,
                    'end_ms': 746800,
                    'mode': ReductionMode.LOCAL,
                    'strength': ReductionStrength.LIGHT,
                    'source': 'AUTO_NOISE_ANALYSIS',
                    'noise_type': NoiseType.ENVIRONMENTAL_NOISE,
                    'enabled': False,
                    'recommended_action': RecommendedAction.REVIEW,
                    'speech_overlap': True,
                    'confidence': 0.94,
                    'label': 'Possível veículo passando',
                }],
            },
        )
        snapshot = EditDecisionSetBuilder.build(project, {'sources': []})
        noise_ops = [item for item in snapshot['operations'] if item['type'] == 'audio_noise_reduction']
        self.assertEqual(len(noise_ops), 1)
        self.assertEqual(noise_ops[0]['metadata']['mode'], ReductionMode.LOCAL)
        self.assertFalse(noise_ops[0]['enabled'])

    def test_merge_events_combines_adjacent_same_type(self):
        events = [
            NoiseEvent(NoiseType.TRANSIENT_NOISE, 1000, 1800, 0.8, False, RecommendedAction.REVIEW),
            NoiseEvent(NoiseType.TRANSIENT_NOISE, 1900, 2600, 0.85, False, RecommendedAction.REVIEW),
        ]
        merged = AudioNoiseAnalysisService._merge_events(events, 5000)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].end_ms, 2600)


class BrollUnitTests(SimpleTestCase):
    def test_automatic_time_is_remapped_after_earlier_cuts(self):
        cuts = [(2000, 3000), (7000, 7500)]
        self.assertEqual(PreviewCompositionService._source_to_timeline(1500, cuts), 1500)
        self.assertEqual(PreviewCompositionService._source_to_timeline(5000, cuts), 4000)
        self.assertEqual(PreviewCompositionService._source_to_timeline(8000, cuts), 6500)

    def test_semantic_candidate_can_keep_qr_as_overlay(self):
        asset = SimpleNamespace(
            public_id='00000000-0000-0000-0000-000000000010',
            media_type='IMAGE', description='QR inscrição conferência', duration_ms=4000,
            defaults={}, custom_block_id=None, block_id=1, trim_start_ms=0, trim_end_ms=None,
            block=SimpleNamespace(key='cta'),
        )
        decisions = BrollTimelineService._select_candidates(
            [asset], [{'id': 1, 'start_ms': 21000, 'end_ms': 23000, 'text': 'Faça sua inscrição na conferência'}],
            {'placements': [{'asset_id': asset.public_id, 'found': True, 'candidates': [
                {'cue_id': 1, 'display_mode': 'OVERLAY', 'confidence': .9},
            ]}]},
            30000, BrollTimelineService.DEFAULTS, [],
        )
        self.assertEqual([(item['display_mode'], item['start_ms'], item['end_ms']) for item in decisions],
                         [('OVERLAY', 21000, 25000)])

    def test_renderer_builds_approved_image_overlay_command(self):
        asset = SimpleNamespace(
            public_id='00000000-0000-0000-0000-000000000010',
            media_type='IMAGE', file=SimpleNamespace(path='/tmp/qr.png'),
        )

        class Assets:
            @staticmethod
            def filter(**kwargs):
                return [asset]

        runner = Mock()
        project = SimpleNamespace(broll_assets=Assets())
        decision = {
            'asset_id': str(asset.public_id), 'enabled': True,
            'media_type': 'IMAGE', 'start_ms': 1000, 'end_ms': 5000,
            'source_in_ms': 0, 'display_mode': 'OVERLAY',
            'transform': {'x': .8, 'y': .75, 'scale': .25},
            'motion': {'type': 'NONE'},
            'entry': {'type': 'SLIDE', 'duration_ms': 300},
            'exit': {'type': 'FADE', 'duration_ms': 250},
        }
        output = Path('/tmp/broll-output.mp4')
        result = BrollRenderService(runner=runner).apply(
            project, Path('/tmp/master.mp4'), output, [decision], 1080, 1920,
        )
        self.assertEqual(result, output)
        command = runner.run.call_args.args[0]
        self.assertIn('-filter_complex', command)
        filters = command[command.index('-filter_complex') + 1]
        self.assertIn('overlay=', filters)
        # The active window starts at 1s, so transition timings are local to
        # that segment instead of requiring every overlay to process 0-5s.
        self.assertIn('if(lt(t,0.3)', filters)
        self.assertIn('fade=t=out', filters)
        self.assertIn('0:a?', command)

    def test_renderer_splits_timeline_and_only_activates_visible_brolls(self):
        assets = [
            SimpleNamespace(
                public_id='00000000-0000-0000-0000-000000000011',
                media_type='VIDEO', file=SimpleNamespace(path='/tmp/first.mp4'),
            ),
            SimpleNamespace(
                public_id='00000000-0000-0000-0000-000000000012',
                media_type='VIDEO', file=SimpleNamespace(path='/tmp/second.mp4'),
            ),
        ]

        class Assets:
            @staticmethod
            def filter(**kwargs):
                return assets

        decisions = [
            {
                'asset_id': str(assets[0].public_id), 'enabled': True,
                'start_ms': 1000, 'end_ms': 4000, 'display_mode': 'FULLSCREEN',
                'transform': {}, 'entry': {}, 'exit': {},
            },
            {
                'asset_id': str(assets[1].public_id), 'enabled': True,
                'start_ms': 2500, 'end_ms': 5000, 'display_mode': 'FULLSCREEN',
                'transform': {}, 'entry': {}, 'exit': {},
            },
        ]
        runner = Mock()
        BrollRenderService(runner=runner).apply(
            SimpleNamespace(broll_assets=Assets()), Path('/tmp/master.mp4'),
            Path('/tmp/output.mp4'), decisions, 1920, 1080, duration_ms=6000,
        )
        command = runner.run.call_args.args[0]
        filters = command[command.index('-filter_complex') + 1]

        self.assertIn('color=c=black@0.0:s=1920x1080:d=1.0', filters)
        self.assertIn('concat=n=5:v=1:a=0,format=rgba[broll_track]', filters)
        self.assertEqual(filters.count('overlay=eof_action=pass'), 1)
        self.assertIn('[1:v]split=2', filters)
        self.assertIn('[2:v]split=2', filters)
        self.assertNotIn('enable=between', filters)
        self.assertNotIn('-shortest', command)

    def test_renderer_keeps_master_duration_when_decision_exceeds_it(self):
        asset = SimpleNamespace(
            public_id='00000000-0000-0000-0000-000000000010',
            media_type='VIDEO', file=SimpleNamespace(path='/tmp/broll.mp4'),
        )

        class Assets:
            @staticmethod
            def filter(**kwargs):
                return [asset]

        runner = Mock()
        BrollRenderService(runner=runner).apply(
            SimpleNamespace(broll_assets=Assets()), Path('/tmp/master.mp4'),
            Path('/tmp/output.mp4'), [{
                'asset_id': str(asset.public_id), 'enabled': True,
                'start_ms': 1000, 'end_ms': 9000, 'display_mode': 'FULLSCREEN',
                'transform': {}, 'entry': {}, 'exit': {},
            }], 1920, 1080, duration_ms=4000,
        )
        command = runner.run.call_args.args[0]
        filters = command[command.index('-filter_complex') + 1]
        self.assertIn('trim=start=0.0:duration=3.0', filters)
        self.assertIn('color=c=black@0.0:s=1920x1080:d=3.0', filters)
        self.assertNotIn('duration=8.0', filters)

    def test_renderer_reads_a_reused_broll_asset_once(self):
        asset = SimpleNamespace(
            public_id='00000000-0000-0000-0000-000000000010',
            media_type='VIDEO', file=SimpleNamespace(path='/tmp/broll.mp4'),
        )

        class Assets:
            @staticmethod
            def filter(**kwargs):
                return [asset]

        runner = Mock()
        BrollRenderService(runner=runner).apply(
            SimpleNamespace(broll_assets=Assets()), Path('/tmp/master.mp4'),
            Path('/tmp/output.mp4'), [
                {
                    'asset_id': str(asset.public_id), 'enabled': True,
                    'start_ms': 1000, 'end_ms': 2000, 'display_mode': 'FULLSCREEN',
                    'transform': {}, 'entry': {}, 'exit': {},
                },
                {
                    'asset_id': str(asset.public_id), 'enabled': True,
                    'start_ms': 3000, 'end_ms': 4000, 'display_mode': 'FULLSCREEN',
                    'transform': {}, 'entry': {}, 'exit': {},
                },
            ], 1920, 1080, duration_ms=5000,
        )
        command = runner.run.call_args.args[0]
        filters = command[command.index('-filter_complex') + 1]

        self.assertEqual(command.count('-stream_loop'), 1)
        self.assertIn('[1:v]split=2', filters)
        self.assertNotIn('[2:v]', filters)

    def test_renderer_chunks_many_broll_sources_and_stages_each_part(self):
        assets = [
            SimpleNamespace(
                public_id=f'00000000-0000-0000-0000-{index:012d}',
                media_type='VIDEO', file=SimpleNamespace(path=f'/tmp/broll-{index}.mp4'),
            )
            for index in range(1, 6)
        ]

        class Assets:
            @staticmethod
            def filter(**kwargs):
                return assets

        class Storage:
            def __init__(self):
                self.deleted = []

            @staticmethod
            def ffmpeg_input(field):
                return field.path

            @staticmethod
            def stage_temporary(source, namespace):
                return f'https://example.test/{Path(source).name}', f'tmp/{Path(source).name}'

            def delete_temporary(self, name):
                self.deleted.append(name)

        decisions = [
            {
                'asset_id': str(asset.public_id), 'enabled': True,
                'start_ms': index * 1000, 'end_ms': (index + 1) * 1000,
                'display_mode': 'FULLSCREEN', 'transform': {}, 'entry': {}, 'exit': {},
            }
            for index, asset in enumerate(assets)
        ]
        runner, storage = Mock(), Storage()
        with patch.object(settings, 'EXTERNAL_MEDIA_BROLL_MAX_MONOLITHIC_SOURCES', 4):
            BrollRenderService(runner=runner, storage=storage).apply(
                SimpleNamespace(public_id='chunked-project', broll_assets=Assets()),
                Path('/tmp/master.mp4'), Path('/tmp/output.mp4'), decisions,
                1920, 1080, duration_ms=6000,
            )

        calls = [call.args[0] for call in runner.run.call_args_list]
        chunk_calls = [command for command in calls if '-filter_complex' in command]
        self.assertGreater(len(chunk_calls), 1)
        self.assertTrue(all(command.count('-i') <= 2 for command in chunk_calls))
        self.assertIn('concat', calls[-1])
        self.assertIn('-map', calls[-1])
        self.assertIn('1:a?', calls[-1])
        self.assertEqual(len(storage.deleted), len(chunk_calls))

    def test_chunked_renderer_materializes_a_safe_remote_master_once(self):
        assets = [
            SimpleNamespace(
                public_id=f'00000000-0000-0000-0000-{index:012d}',
                media_type='VIDEO', file=SimpleNamespace(path=f'/tmp/broll-{index}.mp4'),
            )
            for index in range(1, 6)
        ]

        class Assets:
            @staticmethod
            def filter(**kwargs):
                return assets

        class Storage:
            @staticmethod
            def ffmpeg_input(field):
                return field.path

            @staticmethod
            def stage_temporary(source, namespace):
                return f'https://example.test/{Path(source).name}', f'tmp/{Path(source).name}'

            @staticmethod
            def delete_temporary(name):
                return None

        decisions = [
            {
                'asset_id': str(asset.public_id), 'enabled': True,
                'start_ms': index * 1000, 'end_ms': (index + 1) * 1000,
                'display_mode': 'FULLSCREEN', 'transform': {}, 'entry': {}, 'exit': {},
            }
            for index, asset in enumerate(assets)
        ]
        remote_master = RemoteMediaSource(
            'https://example.test/master.mp4', storage_name='tmp/master.mp4', size_bytes=10 * 1024 ** 2,
        )
        runner = Mock()
        with (
            patch.object(settings, 'EXTERNAL_MEDIA_BROLL_LOCAL_MASTER_MAX_MB', 32),
            patch.object(settings, 'EXTERNAL_MEDIA_BROLL_MAX_MONOLITHIC_SOURCES', 4),
        ):
            BrollRenderService(runner=runner, storage=Storage()).apply(
                SimpleNamespace(public_id='chunked-project', broll_assets=Assets()),
                remote_master, Path('/tmp/output.mp4'), decisions, 1920, 1080, duration_ms=6000,
            )

        commands = [call.args[0] for call in runner.run.call_args_list]
        remux = commands[0]
        self.assertIn('-c', remux)
        self.assertIn('copy', remux)
        self.assertEqual(remux[remux.index('-i') + 1], str(remote_master))
        chunk_commands = [command for command in commands if '-filter_complex' in command]
        self.assertTrue(chunk_commands)
        self.assertTrue(all('master-local.mp4' in command[command.index('-i') + 1] for command in chunk_commands))

    def test_chunked_renderer_keeps_the_master_audio_duration(self):
        runner = FFmpegRunner()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source = workdir / 'source.mp4'
            output = workdir / 'output.mp4'
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'color=c=blue:s=320x180:d=6:r=30',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=6', '-shortest',
                '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ])
            assets = [
                SimpleNamespace(
                    public_id=f'00000000-0000-0000-0000-{index:012d}',
                    media_type='VIDEO', file=SimpleNamespace(path=str(source)),
                )
                for index in range(1, 6)
            ]

            class Assets:
                @staticmethod
                def filter(**kwargs):
                    return assets

            with patch.object(settings, 'EXTERNAL_MEDIA_BROLL_MAX_MONOLITHIC_SOURCES', 4):
                BrollRenderService(runner=runner).apply(
                    SimpleNamespace(broll_assets=Assets()), source, output, [
                        {
                            'asset_id': str(asset.public_id), 'enabled': True,
                            'start_ms': index * 1000, 'end_ms': (index + 1) * 1000,
                            'display_mode': 'FULLSCREEN', 'transform': {}, 'entry': {}, 'exit': {},
                        }
                        for index, asset in enumerate(assets)
                    ], 320, 180, duration_ms=6000,
                )
            report = MediaQualityService(runner).validate_media(
                output, expected_duration_ms=6000,
            )
        self.assertTrue(report.ok, report.errors)
        self.assertLessEqual(report.metrics['duration_drift_ms'], 100)

    def test_renderer_composites_image_on_real_ffmpeg_canvas(self):
        runner = FFmpegRunner()
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source = workdir / 'source.mp4'
            image = workdir / 'broll.ppm'
            output = workdir / 'output.mp4'
            runner.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'color=c=blue:s=320x180:d=1',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1', '-shortest',
                '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ])
            image.write_bytes(b'P6\n2 2\n255\n' + bytes([255, 0, 0] * 4))
            asset = SimpleNamespace(
                public_id='00000000-0000-0000-0000-000000000010',
                media_type='IMAGE', file=SimpleNamespace(path=str(image)),
            )

            class Assets:
                @staticmethod
                def filter(**kwargs):
                    return [asset]

            result = BrollRenderService(runner=runner).apply(
                SimpleNamespace(broll_assets=Assets()), source, output, [{
                    'asset_id': str(asset.public_id), 'enabled': True,
                    'start_ms': 100, 'end_ms': 900, 'source_in_ms': 0,
                    'display_mode': 'FULLSCREEN',
                    'transform': {'x': .2, 'y': .8, 'scale': 1},
                    'motion': {'type': 'NONE'},
                    'entry': {'type': 'SCALE', 'duration_ms': 100},
                    'exit': {'type': 'SCALE', 'duration_ms': 100},
                }], 320, 180, duration_ms=1000,
            )
            metadata = RenderService(runner).probe_video(result)
            before = subprocess.run([
                'ffmpeg', '-v', 'error', '-ss', '0.05', '-i', str(result),
                '-frames:v', '1', '-vf', 'scale=1:1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-',
            ], check=True, capture_output=True).stdout
            during = subprocess.run([
                'ffmpeg', '-v', 'error', '-ss', '0.5', '-i', str(result),
                '-frames:v', '1', '-vf', 'scale=1:1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-',
            ], check=True, capture_output=True).stdout
        self.assertEqual((metadata.width, metadata.height), (320, 180))
        self.assertGreater(before[2], before[0] + 100)
        self.assertGreater(during[0], during[2] + 100)

    def test_fullscreen_cover_targets_horizontal_vertical_and_ultrawide_presets(self):
        asset = SimpleNamespace(
            public_id='00000000-0000-0000-0000-000000000010',
            media_type='VIDEO', file=SimpleNamespace(path='/tmp/broll.mp4'),
        )

        class Assets:
            @staticmethod
            def filter(**kwargs):
                return [asset]

        for width, height in ((1920, 1080), (1080, 1920), (3840, 1200)):
            with self.subTest(width=width, height=height):
                runner = Mock()
                BrollRenderService(runner=runner).apply(
                    SimpleNamespace(broll_assets=Assets()), Path('/tmp/master.mp4'),
                    Path('/tmp/output.mp4'), [{
                        'asset_id': str(asset.public_id), 'enabled': True,
                        'start_ms': 0, 'end_ms': 1000, 'display_mode': 'FULLSCREEN',
                        'transform': {'x': .25, 'y': .75}, 'entry': {}, 'exit': {},
                    }], width, height,
                )
                command = runner.run.call_args.args[0]
                filters = command[command.index('-filter_complex') + 1]
                self.assertIn(f'scale={width}:{height}:force_original_aspect_ratio=increase', filters)
                self.assertIn(f'crop={width}:{height}', filters)
                self.assertIn("x='(iw-ow)*0.25':y='(ih-oh)*0.75'", filters)
                self.assertIn('setsar=1', filters)
                self.assertNotIn('pad=', filters)

    def test_fullscreen_broll_scale_is_a_cover_zoom_not_a_stretch(self):
        asset = SimpleNamespace(
            public_id='00000000-0000-0000-0000-000000000010',
            media_type='VIDEO', file=SimpleNamespace(path='/tmp/portrait-broll.mp4'),
        )

        class Assets:
            @staticmethod
            def filter(**kwargs):
                return [asset]

        runner = Mock()
        BrollRenderService(runner=runner).apply(
            SimpleNamespace(broll_assets=Assets()), Path('/tmp/master.mp4'),
            Path('/tmp/output.mp4'), [{
                'asset_id': str(asset.public_id), 'enabled': True,
                'start_ms': 0, 'end_ms': 1000, 'display_mode': 'FULLSCREEN',
                'transform': {'x': .1, 'y': .9, 'scale': 1.5}, 'entry': {}, 'exit': {},
            }], 1920, 1080,
        )

        command = runner.run.call_args.args[0]
        filters = command[command.index('-filter_complex') + 1]
        self.assertIn('scale=2880:1620:force_original_aspect_ratio=increase', filters)
        self.assertIn("crop=1920:1080:x='(iw-ow)*0.1':y='(ih-oh)*0.9'", filters)
        self.assertNotIn('scale=1920:1080:force_original_aspect_ratio=disable', filters)

    def test_fullscreen_moving_image_applies_editor_crop_before_zoom(self):
        asset = SimpleNamespace(
            public_id='00000000-0000-0000-0000-000000000010',
            media_type='IMAGE', file=SimpleNamespace(path='/tmp/broll.png'),
        )

        class Assets:
            @staticmethod
            def filter(**kwargs):
                return [asset]

        runner = Mock()
        BrollRenderService(runner=runner).apply(
            SimpleNamespace(broll_assets=Assets()), Path('/tmp/master.mp4'),
            Path('/tmp/output.mp4'), [{
                'asset_id': str(asset.public_id), 'enabled': True,
                'start_ms': 0, 'end_ms': 1000, 'display_mode': 'FULLSCREEN',
                'transform': {'x': .2, 'y': .8, 'scale': 1},
                'motion': {'type': 'ZOOM_IN'}, 'entry': {}, 'exit': {},
            }], 1920, 1080,
        )
        command = runner.run.call_args.args[0]
        filters = command[command.index('-filter_complex') + 1]
        self.assertIn(
            "crop=3840:2160:x='(iw-ow)*0.2':y='(ih-oh)*0.8',"
            "zoompan=z='1*(1+0.06*(on+0)/30)':"
            "x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2'",
            filters,
        )

    def test_fullscreen_moving_image_preserves_manual_scale(self):
        asset = SimpleNamespace(
            public_id='00000000-0000-0000-0000-000000000010',
            media_type='IMAGE', file=SimpleNamespace(path='/tmp/broll.png'),
        )

        class Assets:
            @staticmethod
            def filter(**kwargs):
                return [asset]

        runner = Mock()
        BrollRenderService(runner=runner).apply(
            SimpleNamespace(broll_assets=Assets()), Path('/tmp/master.mp4'),
            Path('/tmp/output.mp4'), [{
                'asset_id': str(asset.public_id), 'enabled': True,
                'start_ms': 0, 'end_ms': 1000, 'display_mode': 'FULLSCREEN',
                'transform': {'x': .5, 'y': .5, 'scale': 1.5},
                'motion': {'type': 'ZOOM_OUT'}, 'entry': {}, 'exit': {},
            }], 1920, 1080,
        )
        command = runner.run.call_args.args[0]
        filters = command[command.index('-filter_complex') + 1]
        self.assertIn("zoompan=z='1.5*(1.06-0.06*(on+0)/30)'", filters)

    def test_apply_uses_dedicated_timeout_not_full_pipeline_timeout(self):
        """B-roll compositing uses ``-stream_loop -1`` for video assets, which
        loops the source indefinitely and relies on the ``trim`` filter to
        signal EOF. A malformed source can stall that input forever, so this
        step must never inherit the full 6-hour pipeline timeout."""
        asset = SimpleNamespace(
            public_id='00000000-0000-0000-0000-000000000010',
            media_type='VIDEO', file=SimpleNamespace(path='/tmp/broll.mp4'),
        )

        class Assets:
            @staticmethod
            def filter(**kwargs):
                return [asset]

        runner = Mock()
        BrollRenderService(runner=runner).apply(
            SimpleNamespace(broll_assets=Assets()), Path('/tmp/master.mp4'),
            Path('/tmp/output.mp4'), [{
                'asset_id': str(asset.public_id), 'enabled': True,
                'start_ms': 0, 'end_ms': 1000, 'display_mode': 'FULLSCREEN',
                'transform': {'x': .5, 'y': .5}, 'entry': {}, 'exit': {},
            }], 1920, 1080,
        )
        self.assertEqual(
            runner.run.call_args.kwargs.get('timeout'),
            settings.EXTERNAL_MEDIA_BROLL_RENDER_TIMEOUT,
        )
        self.assertLess(settings.EXTERNAL_MEDIA_BROLL_RENDER_TIMEOUT, settings.EXTERNAL_MEDIA_FFMPEG_TIMEOUT)

    def test_apply_logs_prepare_start_and_done_around_ffmpeg(self):
        asset = SimpleNamespace(
            public_id='00000000-0000-0000-0000-000000000010',
            media_type='IMAGE', file=SimpleNamespace(path='/tmp/broll.png'),
        )

        class Assets:
            @staticmethod
            def filter(**kwargs):
                return [asset]

        runner = Mock()
        project = SimpleNamespace(public_id='proj-log-test', broll_assets=Assets())
        with self.assertLogs('website.external_media.broll', level='INFO') as logs:
            BrollRenderService(runner=runner).apply(
                project, Path('/tmp/master.mp4'), Path('/tmp/output.mp4'), [{
                    'asset_id': str(asset.public_id), 'enabled': True,
                    'start_ms': 1000, 'end_ms': 5000, 'display_mode': 'FULLSCREEN',
                    'transform': {'x': .5, 'y': .5}, 'entry': {}, 'exit': {},
                }], 1920, 1080,
            )
        joined = '\n'.join(logs.output)
        self.assertIn('broll_render_prepare', joined)
        self.assertIn('broll_render_input', joined)
        self.assertIn('broll_render_ffmpeg_start', joined)
        self.assertIn('broll_render_ffmpeg_done', joined)

    def test_apply_skips_and_logs_decision_with_missing_asset(self):
        """An asset removed after its decision was baked into a frozen
        timeline revision must be skipped rather than crash or hang."""
        class Assets:
            @staticmethod
            def filter(**kwargs):
                return []  # Simulates a soft-deleted / missing asset.

        runner = Mock()
        project = SimpleNamespace(public_id='proj-1', broll_assets=Assets())
        with self.assertLogs('website.external_media.broll', level='WARNING') as logs:
            result = BrollRenderService(runner=runner).apply(
                project, Path('/tmp/master.mp4'), Path('/tmp/output.mp4'),
                [{'asset_id': 'ghost-asset', 'enabled': True, 'start_ms': 0, 'end_ms': 1000}],
                1920, 1080,
            )
        self.assertEqual(result, Path('/tmp/master.mp4'))
        runner.run.assert_not_called()
        self.assertTrue(any('ghost-asset' in message for message in logs.output))

    def test_purge_asset_references_removes_stale_decision_from_configuration(self):
        """Removing a B-roll asset directly (not through the interactive
        review's own remove-broll action) must not leave a stale reference
        in ``project.configuration['broll_decisions']``."""
        asset = SimpleNamespace(public_id='00000000-0000-0000-0000-0000000000aa')
        saved_fields = {}

        class Project:
            configuration = {
                'broll_decisions': [
                    {'asset_id': str(asset.public_id), 'start_ms': 0, 'end_ms': 1000},
                    {'asset_id': 'still-here', 'start_ms': 2000, 'end_ms': 3000},
                ],
            }
            current_timeline_revision = None

            def save(self, update_fields=()):
                saved_fields['update_fields'] = update_fields

        project = Project()
        BrollTimelineService.purge_asset_references(project, asset)

        remaining_ids = [item['asset_id'] for item in project.configuration['broll_decisions']]
        self.assertEqual(remaining_ids, ['still-here'])
        self.assertIn('configuration', saved_fields['update_fields'])

    def test_purge_asset_references_is_noop_when_asset_not_referenced(self):
        asset = SimpleNamespace(public_id='not-referenced')

        class Project:
            configuration = {'broll_decisions': [{'asset_id': 'still-here'}]}
            current_timeline_revision = None

            def save(self, update_fields=()):
                raise AssertionError('save() should not be called when nothing changed')

        # Should not raise despite save() asserting it is never called.
        BrollTimelineService.purge_asset_references(Project(), asset)
