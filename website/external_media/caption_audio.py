"""Prepare the audible range of a timeline clip for transcription."""

import logging
import wave

from django.conf import settings

from .exceptions import ExternalMediaError
from .ffmpeg_runner import FFmpegRunner
from .media_input import RemoteMediaSource
from .services import AudioExtractor, StorageService

logger = logging.getLogger(__name__)


class CaptionAudioExtractor:
    def __init__(self, workspace):
        self.runner = FFmpegRunner()
        self.storage = StorageService()
        self.extractor = AudioExtractor(runner=self.runner)
        self.local_source = workspace / 'fallback-source'
        self.cached_source = None

    def _crop(self, source, output, source_in_ms, duration_ms):
        try:
            self.runner.run([
                settings.FFMPEG_BINARY, '-hide_banner', '-nostdin', '-loglevel', 'error', '-y',
                '-ss', f'{source_in_ms / 1000:.3f}', '-i', FFmpegRunner.input_arg(source),
                '-t', f'{duration_ms / 1000:.6f}', '-map', '0:a:0', '-vn',
                '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le', str(output),
            ])
        except ExternalMediaError as exc:
            if 'matches no streams' in str(exc).lower():
                return False
            raise
        with wave.open(str(output), 'rb') as audio:
            return audio.getnframes() > 0

    def extract(self, field, workdir, source_in_ms, duration_ms):
        key = (field.storage, field.name)
        source = self.local_source if key == self.cached_source else self.storage.ffmpeg_input(field)
        output = workdir / 'clip.wav'
        try:
            has_audio = self._crop(source, output, source_in_ms, duration_ms)
        except ExternalMediaError:
            if not isinstance(source, RemoteMediaSource):
                raise
            # The same object may be referenced by several edits in a layer.
            # Keep one bounded local copy if remote FFmpeg seeking fails.
            logger.warning('caption_audio_retry_local source_in_ms=%s duration_ms=%s', source_in_ms, duration_ms)
            self.cached_source = None
            self.local_source.unlink(missing_ok=True)
            self.storage.copy_to_local(field, self.local_source, purpose='caption-audio-seek-fallback')
            self.cached_source = key
            has_audio = self._crop(self.local_source, output, source_in_ms, duration_ms)
        return self.extractor.extract(output, workdir) if has_audio else []
