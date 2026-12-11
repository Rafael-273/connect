"""Prepare the audible range of a timeline clip for transcription."""

import logging
import wave

from django.conf import settings

from .exceptions import ExternalMediaError
from .ffmpeg_runner import FFmpegRunner
from .media_input import RemoteMediaSource
from .services import AudioChunk, StorageService

logger = logging.getLogger(__name__)


class CaptionAudioExtractor:
    def __init__(self, workspace):
        self.runner = FFmpegRunner()
        self.storage = StorageService()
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
        return True

    def _materialize(self, field, key):
        # Keep a single bounded local copy, including across edits of one file.
        self.cached_source = None
        self.local_source.unlink(missing_ok=True)
        self.storage.copy_to_local(field, self.local_source, purpose='caption-audio-source')
        self.cached_source = key

    @staticmethod
    def _wav_chunks(output, workdir):
        """The crop already produced upload-ready PCM. Keep its sample clock."""
        chunks = []
        with wave.open(str(output), 'rb') as audio:
            rate = audio.getframerate()
            # 16 kHz mono PCM stays under the provider upload limit at 10 min.
            frame_limit = rate * max(1, min(600, settings.EXTERNAL_MEDIA_AUDIO_CHUNK_SECONDS))
            frames = audio.getnframes()
            for offset in range(0, frames, frame_limit):
                data = audio.readframes(frame_limit)
                if not data.strip(b'\0'):
                    continue
                path = output
                if frames > frame_limit:
                    path = workdir / f'caption-{offset}.wav'
                    with wave.open(str(path), 'wb') as chunk:
                        chunk.setparams(audio.getparams())
                        chunk.writeframes(data)
                chunks.append(AudioChunk(path=path, offset_ms=round(offset * 1000 / rate)))
        return chunks

    def extract(self, field, workdir, source_in_ms, duration_ms, *, prefer_local=False):
        key = (field.storage, field.name)
        if key != self.cached_source:
            if prefer_local and settings.USE_S3:
                self._materialize(field, key)
                source = self.local_source
            else:
                source = self.storage.ffmpeg_input(field)
        else:
            source = self.local_source
        output = workdir / 'clip.wav'
        try:
            has_audio = self._crop(source, output, source_in_ms, duration_ms)
        except ExternalMediaError:
            if not isinstance(source, RemoteMediaSource):
                raise
            logger.warning('caption_audio_retry_local source_in_ms=%s duration_ms=%s', source_in_ms, duration_ms)
            self._materialize(field, key)
            has_audio = self._crop(self.local_source, output, source_in_ms, duration_ms)
        return self._wav_chunks(output, workdir) if has_audio else []
