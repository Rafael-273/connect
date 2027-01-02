import json
from dataclasses import asdict
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase, override_settings

from website.ai import AIServiceError, TranscriptionSegment
from website.external_media.services import ExternalMediaPipeline
from website.external_media.subtitle_language_review import SubtitleLanguageReview
from website.test_external_media import ExternalMediaFixtureMixin


def timed_words(text):
    return [
        TranscriptionSegment(index * 300, index * 300 + 250, word, 'word')
        for index, word in enumerate(text.split())
    ]


@override_settings(EXTERNAL_MEDIA_SUBTITLE_REVIEW_ENABLED=True)
class SubtitleLanguageReviewTests(SimpleTestCase):
    def setUp(self):
        self.ai = Mock()
        self.reviewer = SubtitleLanguageReview(self.ai)

    def test_corrects_portuguese_and_keeps_original_word_timestamps(self):
        original = 'irmaos deus tem um proposito para sua vida voce precisa confiar nele'
        corrected = 'Irmãos, Deus tem um propósito para sua vida. Você precisa confiar nele.'
        items = timed_words(original)
        self.ai.generate_text.return_value = json.dumps({'text': corrected})

        self.assertEqual(self.reviewer.review(items), timed_words(corrected))
        self.assertEqual(items, timed_words(original))
        kwargs = self.ai.generate_text.call_args.kwargs
        self.assertEqual(kwargs['response_schema']['required'], ['text'])
        self.assertGreater(kwargs['timeout'], 0)

    def test_biblical_references_spelling_and_speech_disfluencies(self):
        items = timed_words('hum hum na biblia joao 3 cita jeuss cristo voce lembra amem')
        corrected = 'Hum, hum, na Bíblia, João 3 cita Jesus Cristo. Você lembra? Amém!'
        self.ai.generate_text.return_value = json.dumps({'text': corrected})

        self.assertEqual(self.reviewer.review(items), timed_words(corrected))

    def test_segment_granularity_keeps_all_text_in_its_original_time_span(self):
        items = [
            TranscriptionSegment(100, 1190, 'irmaos deus tem um proposito'),
            TranscriptionSegment(1200, 2200, 'voce confia nele'),
        ]
        self.ai.generate_text.return_value = json.dumps({'text': 'Irmãos, Deus tem um propósito. Você confia nele?'})

        self.assertEqual(self.reviewer.review(items), [
            TranscriptionSegment(100, 1190, 'Irmãos, Deus tem um propósito.'),
            TranscriptionSegment(1200, 2200, 'Você confia nele?'),
        ])

    def test_long_transcript_overlaps_context_without_duplicating_words(self):
        items = timed_words(' '.join(f'trecho{index} amem' for index in range(650)))
        requests = []

        def revise(prompt, **kwargs):
            payload = json.loads(prompt)
            requests.append(payload)
            return json.dumps({'text': payload['trecho'].replace('amem', 'amém')})

        self.ai.generate_text.side_effect = revise
        reviewed = self.reviewer.review(items)

        self.assertGreater(len(requests), 2)
        self.assertEqual(requests[0]['contexto_anterior'], '')
        self.assertEqual(requests[-1]['contexto_posterior'], '')
        for before, after in zip(requests, requests[1:]):
            self.assertTrue(before['contexto_posterior'])
            self.assertTrue(after['contexto_anterior'])
            self.assertTrue(after['trecho'].startswith(before['contexto_posterior']))
            self.assertTrue(before['trecho'].endswith(after['contexto_anterior']))
        self.assertTrue(all(len(request['trecho']) <= self.reviewer.WINDOW_CHARS for request in requests))
        expected = timed_words(' '.join(word.text.replace('amem', 'amém') for word in items))
        self.assertEqual(reviewed, expected)

    def test_discards_incomplete_review_when_later_request_fails(self):
        items = timed_words('amem ' * 1000)
        success = json.dumps({'text': ' '.join(['Amém'] * 360)})
        self.ai.generate_text.side_effect = [success, AIServiceError('timeout')]

        with self.assertLogs(self.reviewer.__class__.__module__, level='WARNING'):
            self.assertIs(self.reviewer.review(items), items)
        self.assertEqual(self.ai.generate_text.call_count, 2)

    def test_rejects_invalid_output_insertions_omissions_and_semantic_changes(self):
        items = timed_words('hum hum jesus nao disse joao 3')
        responses = [
            'invalid JSON', '{}', '{"text": []}',
            json.dumps({'text': 'Hum, Jesus não disse João 3.'}),
            json.dumps({'text': 'Hum, hum, Jesus não disse João capítulo 3.'}),
            json.dumps({'text': 'Hum, hum, Cristo não disse João 3.'}),
            json.dumps({'text': 'Hum, hum, Jesus não disse João 4.'}),
            json.dumps({'text': 'Hum, hum, Jesus não disse 3 João.'}),
        ]
        for response in responses:
            with self.subTest(response=response):
                self.ai.generate_text.return_value = response
                with self.assertLogs(self.reviewer.__class__.__module__, level='WARNING'):
                    self.assertIs(self.reviewer.review(items), items)

    def test_only_explicit_portuguese_source_is_supported(self):
        self.assertTrue(self.reviewer.supports('pt'))
        self.assertTrue(self.reviewer.supports('pt-BR'))
        self.assertFalse(self.reviewer.supports('en'))
        self.assertFalse(self.reviewer.supports(None))
        with self.settings(EXTERNAL_MEDIA_SUBTITLE_REVIEW_ENABLED=False):
            self.assertFalse(self.reviewer.supports('pt'))


@override_settings(EXTERNAL_MEDIA_SUBTITLE_REVIEW_ENABLED=True)
class SubtitleLanguagePipelineTests(ExternalMediaFixtureMixin, TestCase):
    def test_pipeline_saves_raw_transcript_and_groups_the_reviewed_words(self):
        items = timed_words('irmaos deus tem um proposito')
        self._run_pipeline(items, 'Irmãos, Deus tem um propósito.')

    def test_pipeline_groups_original_words_if_provider_fails(self):
        items = timed_words('irmaos deus tem um proposito')
        self._run_pipeline(items, 'irmaos deus tem um proposito', provider_fails=True)

    def _run_pipeline(self, items, expected_text, *, provider_fails=False):
        job = self.make_job()
        pipeline = ExternalMediaPipeline()
        pipeline.audio = Mock()
        pipeline.translation = Mock()
        ai = Mock()
        if provider_fails:
            ai.generate_text.side_effect = AIServiceError('IA indisponível')
        else:
            ai.generate_text.return_value = json.dumps({'text': expected_text})
        pipeline.subtitle_language_review = SubtitleLanguageReview(ai)

        with patch.object(pipeline.transcription, 'transcribe_detailed', return_value=items):
            pipeline.prepare_subtitle_tracks(job.pk)

        job.refresh_from_db()
        ai.generate_text.assert_called_once()
        self.assertEqual(job.original_transcript.segments, [asdict(item) for item in items])
        self.assertEqual(job.current_step, 'Legendas prontas')
        track = job.subtitle_tracks.get(is_source=True)
        self.assertEqual(list(track.cues.values_list('start_ms', 'end_ms', 'text')), [
            (items[0].start_ms, items[-1].end_ms, expected_text),
        ])
        pipeline.translation.translate_track.assert_called_once_with(track, 'en', job.translation_model)
