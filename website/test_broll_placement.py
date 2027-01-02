import json
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from website.ai import AIServiceError, TranscriptionSegment
from website.external_media.broll import BrollTimelineService, TEMPLATE_BROLL_SOURCE
from website.external_media.take_suggestions import cached_project_transcript


def asset(identifier, description='Pessoas adorando'):
    return SimpleNamespace(public_id=identifier, original_filename='broll.mp4', description=description, media_type='VIDEO',
                           duration_ms=6000, trim_start_ms=0, trim_end_ms=None,
                           defaults={}, block_id=1, custom_block_id=None,
                           block=SimpleNamespace(key='convite', name='Convite'))


def candidate(cue_id, confidence=.9, display_mode='FULLSCREEN'):
    return {'cue_id': cue_id, 'confidence': confidence, 'display_mode': display_mode}


def match(asset_id, *options):
    return {'asset_id': asset_id, 'found': bool(options), 'candidates': list(options)}


class BrollPlacementTests(SimpleTestCase):
    def setUp(self):
        self.assets = [asset('a'), asset('b')]
        self.ranges = {'convite': (0, 20000)}
        self.cues = [{'id': 1, 'start_ms': 2000, 'end_ms': 6000, 'text': 'Buscaremos juntos a presença de Deus'},
                     {'id': 2, 'start_ms': 10000, 'end_ms': 15000, 'text': 'Venha participar'}]

    def select(self, placements, occupied=None):
        return BrollTimelineService._select_candidates(
            self.assets, self.cues, {'placements': placements}, 20000,
            BrollTimelineService.DEFAULTS, occupied or [],
        )

    def test_compares_candidates_and_avoids_conflicts(self):
        results = self.select([
            match('a', candidate(1, .8), candidate(2, .9)),
            match('b', candidate(2, .95), candidate(1, .7)),
        ])
        self.assertEqual([(item['asset_id'], item['start_ms']) for item in results], [('b', 10000), ('a', 2000)])

    def test_rejects_invalid_unrelated_and_out_of_bounds(self):
        results = self.select([
            match('a', None, candidate(99), {**candidate(1), 'start_ms': -1}),
            match('b', candidate(1, .3)),
            match('unknown', candidate(1)),
            {'asset_id': 'b', 'found': False, 'candidates': [candidate(1)]},
        ])
        self.assertEqual(results, [])

    def test_existing_placements_are_respected(self):
        results = self.select([match('a', candidate(1))],
                              [{'start_ms': 1000, 'end_ms': 4000}])
        self.assertEqual(results, [])

    def test_defaults_fill_each_block_with_or_without_semantic_suggestions(self):
        first, second = self.assets
        second.description = ''
        second.duration_ms = 700
        third = asset('c', '')
        third.block = SimpleNamespace(key='testemunho', name='Testemunho')
        unassembled = asset('d')
        unassembled.block = SimpleNamespace(key='ausente', name='Ausente')
        project = SimpleNamespace(configuration={'block_ranges': [
            {'block_key': 'convite', 'start_ms': 0, 'end_ms': 6000},
            {'block_key': 'testemunho', 'start_ms': 6000, 'end_ms': 12000},
        ]})
        chosen = BrollTimelineService._decision(first, 2500, 5000, 'FULLSCREEN', .9, BrollTimelineService.DEFAULTS)
        result = BrollTimelineService._fill_block_defaults(
            project, [first, second, third, unassembled], BrollTimelineService.DEFAULTS, [chosen], [],
        )
        self.assertEqual([(item['asset_id'], item['start_ms'], item['end_ms']) for item in result], [
            ('a', 2500, 5000), ('b', 0, 700), ('c', 6000, 9000),
        ])

    def test_defaults_never_replace_a_semantic_placement_to_fit_more_assets(self):
        project = SimpleNamespace(configuration={'block_ranges': [
            {'block_key': 'convite', 'start_ms': 0, 'end_ms': 4000},
        ]})
        chosen = BrollTimelineService._decision(self.assets[0], 0, 4000, 'FULLSCREEN', .9, BrollTimelineService.DEFAULTS)
        self.assets[1].description = ''
        result = BrollTimelineService._fill_block_defaults(
            project, self.assets, BrollTimelineService.DEFAULTS, [chosen], [],
        )
        self.assertEqual(result, [chosen])

    def test_template_siblings_share_space_when_the_semantic_match_fills_the_block(self):
        project = SimpleNamespace(configuration={'block_ranges': [
            {'block_key': 'convite', 'start_ms': 0, 'end_ms': 6000},
        ]})
        for row in self.assets:
            row.defaults[TEMPLATE_BROLL_SOURCE] = f'template/{row.public_id}'
        occupied = [{'asset_id': 'manual', 'start_ms': 0, 'end_ms': 1000, 'source': 'USER'}]
        chosen = BrollTimelineService._decision(self.assets[0], 1000, 6000, 'FULLSCREEN', .9, BrollTimelineService.DEFAULTS)
        result = BrollTimelineService._fill_block_defaults(
            project, self.assets, BrollTimelineService.DEFAULTS, [chosen], occupied,
        )
        self.assertEqual([(item['asset_id'], item['start_ms'], item['end_ms']) for item in result], [
            ('a', 1000, 3500), ('b', 3500, 6000),
        ])

    def test_layered_matches_preserve_configured_trim_and_respect_block_end(self):
        first, second = self.assets
        first.trim_start_ms, first.trim_end_ms = 500, 4500
        second.media_type, second.duration_ms, second.defaults = 'IMAGE', 5000, {'layer': 2}
        cues = [{'id': 1, 'start_ms': 8000, 'end_ms': 9000, 'text': 'Trecho'}]
        results = BrollTimelineService._select_candidates(
            self.assets, cues, {'placements': [match('a', candidate(1)), match('b', candidate(1))]},
            11000, BrollTimelineService.DEFAULTS, [],
        )
        self.assertEqual([(item['layer'], item['start_ms'], item['end_ms']) for item in results], [
            (0, 8000, 11000), (2, 8000, 11000),
        ])
        self.assertEqual((results[0]['source_in_ms'], results[0]['source_out_ms']), (500, 3500))

    def test_edited_broll_timestamps_are_not_shifted_by_speech_cuts_again(self):
        first, second = asset(uuid4()), asset(uuid4())
        assets = Mock()
        assets.filter.return_value.select_related.return_value = [first, second]
        project = SimpleNamespace(public_id=uuid4(), broll_assets=assets, configuration={'broll_decisions': [
            {'asset_id': str(first.public_id), 'start_ms': 6000, 'end_ms': 7000, 'time_basis': 'edited'},
            {'asset_id': str(second.public_id), 'start_ms': 8500, 'end_ms': 9500},
        ]})
        clips = [{'block': {'key': 'convite'}, 'timeline_in_ms': 5000, 'timeline_out_ms': 10000}]
        with patch.object(BrollTimelineService, 'configuration', return_value=BrollTimelineService.DEFAULTS):
            placements, _ = BrollTimelineService.compose(project, clips, 10000, time_mapper=lambda value: value - 1000)
        self.assertEqual([(item['start_ms'], item['end_ms']) for item in placements], [(6000, 7000), (7500, 8500)])

    def test_prompt_includes_description_and_timestamps(self):
        project = SimpleNamespace(configuration={'block_ranges': [{'block_key': 'convite', 'start_ms': 0, 'end_ms': 20000}]},
                                  render_job_id=1, render_job=object(), public_id='project')
        query = Mock()
        query.values.return_value.order_by.return_value = self.cues
        ai = Mock()
        ai.generate_text.return_value = '{"placements": []}'
        with patch('website.external_media.broll.SubtitleCue.objects.filter', return_value=query):
            self.assertEqual(BrollTimelineService._generate(project, self.assets, BrollTimelineService.DEFAULTS, ai), [])
        prompt = ai.generate_text.call_args.args[0]
        self.assertIn('Pessoas adorando', prompt)
        self.assertIn('Buscaremos juntos', prompt)
        self.assertIn('2000', prompt)
        self.assertTrue(ai.generate_text.call_args.kwargs['response_schema'])

    def test_one_call_per_block_uses_all_its_context_and_continues_after_a_failure(self):
        first, second = self.assets
        second.description = 'Exibir ao mencionar a expansão da igreja ou o novo espaço de celebrações.'
        second.media_type, second.duration_ms = 'IMAGE', 4000
        third = asset('c', 'Exibir quando o orador mencionar a área infantil.')
        fourth = asset('d', 'Exibir quando o orador agradecer aos voluntários.')
        for item in (second, third):
            item.block = SimpleNamespace(key='templo', name='Novo templo')
        fourth.block = SimpleNamespace(key='final', name='Final')
        project = SimpleNamespace(configuration={'block_ranges': [
            {'block_key': 'convite', 'start_ms': 0, 'end_ms': 5000},
            {'block_key': 'templo', 'start_ms': 5000, 'end_ms': 20000},
            {'block_key': 'final', 'start_ms': 20000, 'end_ms': 25000},
        ]}, render_job_id=1, render_job=object(), public_id='project')
        sections = [
            {'start_ms': 1000, 'end_ms': 3000, 'text': 'Vamos adorar juntos.'},
            {'start_ms': 5000, 'end_ms': 9500, 'text': 'Estamos vivendo um tempo especial.'},
            {'start_ms': 10000, 'end_ms': 14700, 'text': 'As obras da nossa futura casa de culto avançaram.'},
            {'start_ms': 15000, 'end_ms': 19950, 'text': 'Ali haverá espaço para muitas famílias.'},
            {'start_ms': 21000, 'end_ms': 23000, 'text': 'Obrigado a todos os voluntários.'},
        ]
        query = Mock()
        query.values.return_value.order_by.return_value = sections
        ai = Mock()
        ai.generate_text.side_effect = [
            AIServiceError('Indisponível'),
            json.dumps({'placements': [match('b', candidate(3)), match('c', candidate(5))]}),
            json.dumps({'placements': [match('d', candidate(5))]}),
        ]
        with patch('website.external_media.broll.SubtitleCue.objects.filter', return_value=query), \
             patch.object(BrollTimelineService, '_placement_cues') as fallback, \
             self.assertLogs('website.external_media.broll', level='WARNING'):
            result = BrollTimelineService._generate(project, [first, second, third, fourth], BrollTimelineService.DEFAULTS, ai)
        fallback.assert_not_called()
        self.assertEqual(ai.generate_text.call_count, 3)
        payload = json.loads(ai.generate_text.call_args_list[1].args[0])
        self.assertEqual([row['asset_id'] for row in payload['assets']], ['b', 'c'])
        self.assertEqual([cue['text'] for cue in payload['transcript']], [cue['text'] for cue in sections[1:4]])
        self.assertEqual([(item['asset_id'], item['start_ms'], item['end_ms']) for item in result], [
            ('b', 10000, 14000), ('d', 21000, 24000),
        ])

    def test_no_match_for_described_media_does_not_fall_back_to_a_default_time(self):
        first, second = self.assets
        second.description = ''
        project = SimpleNamespace(configuration={'block_ranges': [
            {'block_key': 'convite', 'start_ms': 1000, 'end_ms': 9000},
        ]})
        result = BrollTimelineService._fill_block_defaults(project, [first, second], BrollTimelineService.DEFAULTS, [], [])
        self.assertEqual([(item['asset_id'], item['start_ms']) for item in result], [('b', 1000)])

    def test_manual_move_duplicates_and_removals_survive_reprocessing_without_duplicates(self):
        first, second = asset(uuid4()), asset(uuid4())
        seeds = [BrollTimelineService._decision(item, 2000, 5000, 'OVERLAY', .9, BrollTimelineService.DEFAULTS)
                 for item in (first, second)]
        moved = {**seeds[0], 'auto': seeds[0], 'start_ms': 7500, 'end_ms': 10500, 'layer': 3}
        copy = {**moved, 'id': 'broll-a-copy', 'source': 'USER', 'start_ms': 0, 'end_ms': 3000}
        assets = Mock()
        assets.filter.return_value.select_related.return_value = [first, second]
        project = SimpleNamespace(
            public_id=uuid4(), broll_assets=assets, configuration={'broll_decisions': seeds},
            current_timeline_revision=SimpleNamespace(timeline={'brolls': [moved, copy]}),
            current_timeline_revision_id=10, approved_timeline_revision=None,
        )
        saved = BrollTimelineService.editorial_decisions_for_reprocess(project)
        project.configuration['broll_decisions'] = saved
        project.current_timeline_revision_id = None
        clips = [{'block': {'key': 'convite'}, 'timeline_in_ms': 0, 'timeline_out_ms': 6000}]
        with patch.object(BrollTimelineService, 'configuration', return_value=BrollTimelineService.DEFAULTS), \
             patch.object(BrollTimelineService, '_generate') as generate:
            BrollTimelineService.ensure_auto_decisions(project)
            placements, _ = BrollTimelineService.compose(project, clips, 12000)
        generate.assert_not_called()
        self.assertEqual([(item['id'], item['start_ms'], item['layer']) for item in placements], [
            (seeds[0]['id'], 7500, 3), ('broll-a-copy', 0, 3),
        ])

    def test_broll_uses_uploaded_speech_when_no_subtitle_track_exists(self):
        files = Mock()
        files.select_related.return_value = [
            SimpleNamespace(pk=2, file=SimpleNamespace(name='take.mp4'), take_analysis=SimpleNamespace(
                transcript_ready=True, language='pt', version=1, duration_ms=9000,
                transcript=[{'start_ms': 3000, 'end_ms': 4600, 'text': 'Buscaremos juntos', 'granularity': 'segment'}],
            )),
        ]
        job = SimpleNamespace(original_language='pt')
        project = SimpleNamespace(
            render_job_id=1, render_job=job, public_id='project', block_media=files, template_version=None,
            current_timeline_revision_id=None, approved_timeline_revision_id=None,
            configuration={
                'block_ranges': [{'block_key': 'convite', 'start_ms': 5000, 'end_ms': 10000}],
                'analysis_source_block_ranges': [
                    {'label': 'fixed', 'start_ms': 0, 'end_ms': 5000},
                    {'label': 'take', 'start_ms': 5000, 'end_ms': 10000},
                ],
            },
        )
        manifest = {'sources': [
            {'id': 'fixed', 'source_reference': 'fixed'},
            {'id': 'take', 'source_reference': '2', 'storage_name': 'take.mp4',
             'trim': {'start_ms': 2000, 'end_ms': 7000}},
        ]}
        query = Mock()
        query.values.return_value.order_by.return_value = []
        ai = Mock()
        ai.generate_text.return_value = json.dumps({'placements': [match('a', candidate(1))]})
        with (
            patch('website.external_media.canonical.ProjectProcessingState.get_source_manifest', return_value=manifest),
            patch('website.external_media.broll.SubtitleCue.objects.filter', return_value=query),
        ):
            self.assertIsNone(cached_project_transcript(project, 'pt', 10000))
            placements = BrollTimelineService._generate(project, self.assets, BrollTimelineService.DEFAULTS, ai)
        self.assertEqual([(item['start_ms'], item['end_ms']) for item in placements], [(6000, 9000)])
        self.assertIn('Buscaremos juntos', ai.generate_text.call_args.args[0])

    def test_described_images_use_assembled_audio_when_cached_speech_is_from_another_block(self):
        images = [
            asset('a', 'Construção do novo lugar, área para as crianças'),
            asset('b', 'Construção do novo lugar, 1000 lugares'),
        ]
        for image in images:
            image.media_type = 'IMAGE'
            image.duration_ms = 2400
        project = SimpleNamespace(
            public_id=uuid4(), render_job_id=1, render_job=SimpleNamespace(original_language='pt', original_video=Mock()),
            configuration={'block_ranges': [
                {'block_key': 'intro', 'start_ms': 0, 'end_ms': 2000},
                {'block_key': 'convite', 'start_ms': 2000, 'end_ms': 12000},
            ]},
        )
        query = Mock()
        query.values.return_value.order_by.return_value = []
        ai = Mock()
        ai.generate_text.return_value = json.dumps({'placements': [match('a', candidate(2)), match('b', candidate(3))]})
        cached = [TranscriptionSegment(start_ms=500, end_ms=1700, text='Sejam bem-vindos')]
        assembled = cached + [
            TranscriptionSegment(start_ms=3000, end_ms=5300, text='O novo sítio terá um espaço para as crianças'),
            TranscriptionSegment(start_ms=7100, end_ms=9500, text='O auditório vai comportar mil pessoas'),
        ]
        with (
            patch('website.external_media.broll.SubtitleCue.objects.filter', return_value=query),
            patch('website.external_media.take_suggestions.cached_project_transcript', return_value=None),
            patch('website.external_media.broll.media_input_factory'),
            patch('website.external_media.broll.JobWorkspace'),
            patch('website.external_media.services.AudioExtractor') as extractor,
            patch('website.external_media.services.TranscriptionService.transcribe_detailed', return_value=assembled) as transcribe,
        ):
            placements = BrollTimelineService._generate(project, images, BrollTimelineService.DEFAULTS, ai)
        transcribe.assert_called_once_with(extractor.return_value.extract.return_value, 'pt', allow_empty=True)
        prompt = json.loads(ai.generate_text.call_args.args[0])
        self.assertEqual([item['description'] for item in prompt['assets']], [image.description for image in images])
        self.assertEqual([item['text'] for item in prompt['transcript']], [item.text for item in assembled[1:]])
        self.assertEqual([(item['asset_id'], item['source'], item['start_ms']) for item in placements], [
            ('a', 'AI', 3000), ('b', 'AI', 7100),
        ])
