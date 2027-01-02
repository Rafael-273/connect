from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase, override_settings

from website.ai import TranscriptionSegment
from website.external_media.caption_segmentation import CaptionSegmentationError
from website.external_media.services import ExternalMediaPipeline, TranscriptionService
from website.test_external_media import ExternalMediaFixtureMixin


def timed_words(text, *, step=320, word_length=280):
    return [
        TranscriptionSegment(index * step, index * step + word_length, word, 'word')
        for index, word in enumerate(text.split())
    ]


class CaptionSegmentationTests(SimpleTestCase):
    def segment(self, words, limit, *, uppercase=False, boundaries=None):
        style = SimpleNamespace(max_characters=limit, uppercase=uppercase)
        cues = TranscriptionService.group_for_subtitles(words, boundaries, style=style)
        self.assertTrue(all(len(cue.text.upper() if uppercase else cue.text) <= limit for cue in cues))
        self.assertTrue(all(cue.start_ms < cue.end_ms for cue in cues))
        self.assertTrue(all(left.end_ms <= right.start_ms for left, right in zip(cues, cues[1:])))
        self.assertEqual(' '.join(cue.text for cue in cues).split(), ' '.join(word.text for word in words).split())
        return cues

    def test_new_sentence_starts_a_new_cue_even_when_a_word_would_fit(self):
        words = timed_words('Deus tem um propósito para você. Ele quer transformar sua história.')
        cues = self.segment(words, 40)

        self.assertEqual([(cue.text, cue.start_ms, cue.end_ms) for cue in cues], [
            ('Deus tem um propósito para você.', words[0].start_ms, words[5].end_ms),
            ('Ele quer transformar sua história.', words[6].start_ms, words[-1].end_ms),
        ])

    def test_clause_boundary_precedes_a_conjunction_in_a_long_sentence(self):
        words = timed_words('Recebemos a palavra com alegria, mas precisamos praticá-la todos os dias.')

        self.assertEqual([cue.text for cue in self.segment(words, 42)], [
            'Recebemos a palavra com alegria,', 'mas precisamos praticá-la todos os dias.',
        ])

    def test_without_punctuation_uses_grammar_and_avoids_a_final_fragment(self):
        words = timed_words('deus revelou seu plano para a igreja nesta manhã')

        self.assertEqual([cue.text for cue in self.segment(words, 28)], [
            'deus revelou seu plano', 'para a igreja nesta manhã',
        ])

    def test_short_phrase_stays_together_and_closely_spaced_repetitions_remain(self):
        words = timed_words('vem vem comigo', step=180, word_length=140)

        self.assertEqual([cue.text for cue in self.segment(words, 20)], ['vem vem comigo'])

    def test_pause_changes_the_break_where_text_alone_is_ambiguous(self):
        words = timed_words('hoje ouvimos amanhã partimos')
        self.assertEqual(len(self.segment(words, 40)), 1)

        paused_words = words[:2] + [
            TranscriptionSegment(word.start_ms + 1050, word.end_ms + 1050, word.text, 'word')
            for word in words[2:]
        ]
        cues = self.segment(paused_words, 40)
        self.assertEqual([cue.text for cue in cues], ['hoje ouvimos', 'amanhã partimos'])
        self.assertEqual(cues[0].end_ms, paused_words[1].end_ms)
        self.assertEqual(cues[1].start_ms, paused_words[2].start_ms)

    def test_template_limit_varies_and_a_wider_style_can_exceed_the_old_fixed_value(self):
        words = timed_words('O encontro de toda a comunidade começa bem cedo amanhã', step=270)
        self.assertGreater(len(self.segment(words, 22)), len(self.segment(words, 38)))
        wide = self.segment(words, 60)
        self.assertEqual(len(wide), 1)
        self.assertGreater(len(wide[0].text), 42)

    def test_uppercase_expansion_counts_toward_the_display_limit(self):
        words = timed_words('A Straße')
        self.assertEqual([cue.text for cue in self.segment(words, 8, uppercase=True)], ['A', 'Straße'])

    def test_slow_speech_avoids_a_single_long_cue_even_with_a_wide_style(self):
        words = timed_words('deus tem um propósito para nossa vida hoje', step=900, word_length=400)
        cues = self.segment(words, 80)

        self.assertEqual(len(cues), 2)
        self.assertTrue(all(cue.end_ms - cue.start_ms <= 6000 for cue in cues))
        self.assertFalse(any(cue.text.endswith(('um', 'para', 'nossa')) for cue in cues))

    def test_overlapping_word_timestamps_do_not_create_overlapping_cues(self):
        words = [TranscriptionSegment(0, 650, 'Amém!', 'word'), TranscriptionSegment(500, 1200, 'Vamos.', 'word')]

        self.assertEqual(self.segment(words, 8), [
            TranscriptionSegment(0, 500, 'Amém!'), TranscriptionSegment(500, 1200, 'Vamos.'),
        ])

    def test_provider_segment_is_split_inside_its_editorial_block_with_estimated_timing(self):
        words = [
            TranscriptionSegment(0, 1450, 'Vamos ler a palavra.'),
            TranscriptionSegment(1440, 1760, 'agora', 'word'),
        ]

        cues = self.segment(words, 12, boundaries=[1500])

        self.assertEqual([cue.text for cue in cues], ['Vamos ler', 'a palavra.', 'agora'])
        self.assertEqual((cues[0].start_ms, cues[1].end_ms, cues[2].start_ms), (0, 1450, 1500))
        self.assertEqual(cues[0].end_ms, cues[1].start_ms)

    def test_a_word_that_cannot_fit_is_reported_instead_of_truncated(self):
        with self.assertRaisesMessage(CaptionSegmentationError, 'Aumente o limite de 4 caracteres'):
            self.segment(timed_words('propósito'), 4)


@override_settings(EXTERNAL_MEDIA_SUBTITLE_REVIEW_ENABLED=True)
class CaptionSegmentationPipelineTests(ExternalMediaFixtureMixin, TestCase):
    def test_uses_the_job_style_on_the_reviewed_transcript(self):
        self.style.max_characters = 40
        self.style.save(update_fields=['max_characters'])
        job = self.make_job()
        pipeline = ExternalMediaPipeline()
        pipeline.audio = Mock()
        pipeline.translation = Mock()
        source = 'deus tem um proposito para voce ele quer transformar sua historia e toda a sua comunidade'
        reviewed = 'Deus tem um propósito para você. Ele quer transformar sua história e toda a sua comunidade.'
        words = timed_words(source)
        review = Mock(return_value=timed_words(reviewed))
        with patch.object(pipeline.transcription, 'transcribe_detailed', return_value=words), \
             patch.object(pipeline.subtitle_language_review, 'review', review):
            pipeline.prepare_subtitle_tracks(job.pk)

        cues = list(job.subtitle_tracks.get(is_source=True).cues.all())
        review.assert_called_once_with(words)
        self.assertEqual(cues[0].text, 'Deus tem um propósito para você.')
        self.assertEqual(cues[0].end_ms, words[5].end_ms)
        self.assertEqual(cues[1].start_ms, words[6].start_ms)
        self.assertEqual(' '.join(cue.text for cue in cues), reviewed)
        self.assertTrue(all(len(cue.text) <= self.style.max_characters for cue in cues))
