"""Acoustic evidence for automatic silence cuts, on the PCM analysis clock."""

import wave

import numpy as np

from .exceptions import ExternalMediaError


class SpeechActivity:
    frame_ms = 30
    sample_rates = {8000, 16000, 32000, 48000}

    def __init__(self, path):
        # Imported here so a worker missing the dependency can keep the original edit.
        from webrtcvad import Vad

        energy, peaks, voice = [], [], []
        with wave.open(str(path), 'rb') as stream:
            rate = stream.getframerate()
            channels = stream.getnchannels()
            if stream.getsampwidth() != 2 or rate not in self.sample_rates:
                raise ExternalMediaError('Formato de áudio incompatível com a análise de fala.')
            expected_samples = stream.getnframes()
            self.duration_ms = expected_samples * 1000 // rate
            if not self.duration_ms:
                raise ExternalMediaError('O áudio de análise está vazio.')

            frame_size = rate * self.frame_ms // 1000
            detectors = [Vad(0) for _ in range(channels)]
            read_samples = 0
            while raw := stream.readframes(frame_size * 512):
                pcm = np.frombuffer(raw, dtype='<i2').reshape(-1, channels)
                read_samples += len(pcm)
                if len(pcm) % frame_size:
                    pcm = np.pad(pcm, ((0, -len(pcm) % frame_size), (0, 0)))
                samples = pcm.T.copy().reshape(channels, -1, frame_size)
                levels = samples.astype(np.float32)
                rms = np.sqrt(np.mean(np.square(levels), axis=2) + 1)
                energy.append(20 * np.log10(rms.max(axis=0) / 32768))
                peaks.append(20 * np.log10(np.maximum(1, np.abs(levels).max(axis=(0, 2))) / 32768))
                flags = np.zeros(samples.shape[1], dtype=bool)
                for detector, channel in zip(detectors, samples):
                    flags |= np.fromiter(
                        (detector.is_speech(frame.tobytes(), rate) for frame in channel),
                        dtype=bool, count=len(channel),
                    )
                voice.append(flags)
            if read_samples != expected_samples:
                raise ExternalMediaError('O áudio de análise está incompleto.')

        rms_db = np.concatenate(energy)
        peak_db = np.concatenate(peaks)
        # A loud or changing background must never raise the quiet threshold enough
        # to absorb soft speech. The peak check also catches brief consonants.
        noise_floor = np.percentile(rms_db, 20)
        quiet_db = np.clip(noise_floor + 6, -72, -56)
        # VAD hangover on digital silence or a very low, steady noise floor
        # should not get mistaken for additional speech after the last phoneme.
        voice_floor_db = np.clip(noise_floor + 3, -85, -72)
        detected_voice = np.concatenate(voice) & (rms_db > voice_floor_db)
        self.active = detected_voice | (rms_db > quiet_db) | (peak_db > quiet_db + 15)
        self._count = np.concatenate(([0], np.cumsum(self.active)))

    def _bounds(self, start, end):
        return max(0, start // self.frame_ms), min(len(self.active), -(-end // self.frame_ms))

    def supports_word(self, word):
        # Transcription estimates can drift by several frames near soft sounds.
        left, right = self._bounds(word.start_ms - 180, word.end_ms + 180)
        return left < right and self._count[right] - self._count[left] >= 2

    def activity_limits(self, start, end):
        left, right = self._bounds(start, end)
        active = np.flatnonzero(self.active[left:right])
        if active.size:
            return (max(start, (left + int(active[0])) * self.frame_ms),
                    min(end, (left + int(active[-1]) + 1) * self.frame_ms))
        return None

    def is_quiet(self, start, end):
        if not 0 <= start < end <= self.duration_ms:
            return False
        left, right = self._bounds(start, end)
        return left < right and self._count[right] == self._count[left]
