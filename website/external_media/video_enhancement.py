"""Optional CPU restoration for the editorial video before graphics."""
from contextlib import closing, contextmanager
from fractions import Fraction
import json
import logging
from pathlib import Path
import resource
import subprocess
import sys
from threading import BoundedSemaphore
import time

from django.conf import settings
from django.db import connection

from website.processing_costs.instrumentation import record

from .exceptions import ExternalMediaError
from .video_stream_output import encode_mp4, media_process

logger = logging.getLogger(__name__)
OPTION = 'video_enhancement_intensity'
MODEL = 'FSRCNN x2 (Saafke)'
_local_slot = BoundedSemaphore(1)


def requested_intensity(payload):
    """An omitted option is off. JSON booleans and out-of-range values are invalid."""
    value = payload.get(OPTION, 0)
    if type(value) is not int or not 0 <= value <= 100:
        raise ValueError('Informe uma intensidade inteira entre 0 e 100%.')
    if value and not settings.EXTERNAL_MEDIA_VIDEO_ENHANCEMENT_ENABLED:
        raise ValueError('O aprimoramento com IA está indisponível.')
    return value


@contextmanager
def enhancement_slot():
    """Bound CPU work both inside a worker and across Render executions."""
    if not _local_slot.acquire(timeout=30):
        raise ExternalMediaError('O aprimoramento está ocupado. Tente novamente ou renderize sem IA.')
    slot = None
    namespace = settings.EXTERNAL_MEDIA_TASK_LOCK_NAMESPACE
    try:
        if connection.vendor == 'postgresql':
            deadline = time.monotonic() + 30
            while slot is None:
                for candidate in range(1, settings.EXTERNAL_MEDIA_VIDEO_ENHANCEMENT_SLOTS + 1):
                    # Project execution locks use positive project IDs.
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT pg_try_advisory_lock(%s, %s)', [namespace, -candidate])
                        if cursor.fetchone()[0]:
                            slot = candidate
                            break
                if slot is None:
                    if time.monotonic() >= deadline:
                        raise ExternalMediaError('O aprimoramento está ocupado. Tente novamente ou renderize sem IA.')
                    time.sleep(1)
        yield
    finally:
        try:
            if slot is not None:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_advisory_unlock(%s, %s)', [namespace, -slot])
        finally:
            _local_slot.release()


class LumaEnhancer:
    """Use the pretrained network to estimate a bounded correction in native luma."""

    def __init__(self, model_path, width, height, intensity, *, full_range):
        import cv2
        import numpy as np

        self.cv2 = cv2
        self.np = np
        # dnn_superres registers the graph's DepthToSpace layer.
        self.superres = cv2.dnn_superres.DnnSuperResImpl_create()
        self.net = cv2.dnn.readNetFromTensorflow(str(model_path))
        self.width, self.height = width, height
        factor = min(0.5, 480 / max(width, height))
        self.model_size = (max(2, round(width * factor)), max(2, round(height * factor)))
        self.intensity = intensity / 100
        self.black, self.span = (0, 255) if full_range else (16, 219)

    def apply(self, frame):
        cv2, np = self.cv2, self.np
        luma = np.frombuffer(frame, dtype=np.uint8, count=self.width * self.height).reshape(self.height, self.width)
        low = cv2.resize(luma, self.model_size, interpolation=cv2.INTER_AREA).astype(np.float32)
        low = (low - self.black) / self.span
        clean = cv2.bilateralFilter(low, 5, 0.025, 1.4)
        # Reflect borders to avoid the model treating frame edges as black.
        pad = 8
        padded = cv2.copyMakeBorder(clean, pad, pad, pad, pad, cv2.BORDER_REFLECT_101)
        self.net.setInput(padded[None, None])
        output = self.net.forward()[0, 0, 2 * pad:-2 * pad, 2 * pad:-2 * pad]
        baseline = cv2.resize(low, (output.shape[1], output.shape[0]), interpolation=cv2.INTER_CUBIC)
        correction = cv2.GaussianBlur(output - baseline, (3, 3), 0.65)
        # Remove local brightness shifts. The cap and fixed blend limit frame-to-frame
        # changes without sharing pixels across cuts or creating motion trails.
        correction -= cv2.GaussianBlur(correction, (0, 0), 3)
        correction = cv2.resize(correction, (self.width, self.height), interpolation=cv2.INTER_LINEAR)
        correction = np.clip(correction * self.span, -12, 12)
        luma[:] = np.clip(np.rint(luma + self.intensity * correction), 0, 255).astype(np.uint8)
        return frame


def enhance_video(runner, source, destination, intensity, duration_ms, progress, *,
                  storage=None, name=None, preset=None, protected_ranges=()):
    """Decode one CFR editorial frame at a time and stream audio by stream copy."""
    started = time.monotonic()
    count = 0
    decoded = 0
    inference_seconds = 0.0
    cpu_started = time.process_time()
    status = 'error'
    try:
        progress('Preparando aprimoramento', 0)
        with enhancement_slot():
            progress('Carregando modelo', 0)
            model_path = Path(settings.EXTERNAL_MEDIA_VIDEO_ENHANCEMENT_MODEL)
            if not model_path.is_file():
                raise ExternalMediaError('Modelo de aprimoramento indisponível. Você pode tentar sem IA.')
            metadata = json.loads(runner.run([
                settings.FFPROBE_BINARY, '-v', 'error', '-select_streams', 'v:0',
                '-show_entries', 'stream=width,height,r_frame_rate,start_time,pix_fmt,sample_aspect_ratio,'
                'color_space,color_primaries,color_transfer,color_range', '-of', 'json', source,
            ]))['streams'][0]
            width, height = int(metadata['width']), int(metadata['height'])
            rate = Fraction(metadata['r_frame_rate'])
            if not rate or width % 2 or height % 2 or metadata.get('pix_fmt') not in {'yuv420p', 'yuvj420p'}:
                raise ExternalMediaError('O formato do vídeo montado não é compatível com o aprimoramento com IA.')
            import cv2

            old_threads = cv2.getNumThreads()
            cv2.setNumThreads(2)
            try:
                enhancer = LumaEnhancer(model_path, width, height, intensity, full_range=(
                    metadata.get('color_range') == 'pc' or metadata['pix_fmt'] == 'yuvj420p'
                ))
                total = max(1, round(duration_ms * rate / 1000))
                frame_size = width * height * 3 // 2
                pix_fmt = metadata['pix_fmt']
                decoder = [
                    settings.FFMPEG_BINARY, '-nostdin', '-loglevel', 'error', '-xerror', '-threads', '2',
                    '-i', source, '-map', '0:v:0', '-an', '-fps_mode', 'passthrough',
                    '-pix_fmt', pix_fmt, '-threads', '1', '-f', 'rawvideo', 'pipe:1',
                ]

                def frames():
                    nonlocal count, decoded, inference_seconds
                    last_update = started
                    protected = iter(sorted((left, right) for left, right in protected_ranges if left < right))
                    span = next(protected, None)
                    with media_process(decoder, stdout=subprocess.PIPE) as process:
                        while frame := process.stdout.read(frame_size):
                            if len(frame) != frame_size:
                                raise ExternalMediaError('O FFmpeg retornou um quadro incompleto.')
                            frame_ms = decoded * 1000 * rate.denominator // rate.numerator
                            while span and frame_ms >= span[1]:
                                span = next(protected, None)
                            if span is None or frame_ms < span[0]:
                                begin = time.monotonic()
                                try:
                                    frame = enhancer.apply(bytearray(frame))
                                except Exception as exc:
                                    logger.exception('video_enhancement_inference_failed model=%s frame=%s', MODEL, decoded + 1)
                                    raise ExternalMediaError(
                                        'Falha ao aprimorar um quadro do vídeo. Você pode tentar sem IA.'
                                    ) from exc
                                finally:
                                    inference_seconds += time.monotonic() - begin
                                count += 1
                            decoded += 1
                            if time.monotonic() - last_update >= 2:
                                progress('Aprimorando qualidade do vídeo', min(0.99, decoded / total))
                                last_update = time.monotonic()
                            yield frame
                    if not count:
                        raise ExternalMediaError('Nenhum quadro disponível para aprimoramento. Você pode tentar sem IA.')

                codec = preset.video_codec if preset else 'libx264'
                crf = preset.video_crf if preset else settings.EXTERNAL_MEDIA_INTERMEDIATE_CRF
                encoder = [
                    settings.FFMPEG_BINARY, '-y', '-copyts', '-f', 'rawvideo', '-pixel_format', pix_fmt,
                    '-video_size', f'{width}x{height}', '-framerate', str(rate),
                    '-itsoffset', metadata.get('start_time', '0'), '-i', 'pipe:0',
                    '-threads', '2', '-i', source, '-map', '0:v:0', '-map', '1:a?',
                    '-c:v', codec, '-threads:v', '2', '-crf', str(crf), '-c:a', 'copy',
                    '-pix_fmt', pix_fmt, '-avoid_negative_ts', 'disabled', '-movflags', '+faststart',
                ]
                if codec == 'libx264':
                    encoder.extend(['-preset', (settings.EXTERNAL_MEDIA_RENDER_PRESET if preset
                                                 else settings.EXTERNAL_MEDIA_INTERMEDIATE_PRESET) or 'medium'])
                sar = metadata.get('sample_aspect_ratio')
                if sar not in (None, 'N/A', '0:1', '1:1'):
                    encoder.extend(['-vf', f"setsar={sar.replace(':', '/')}"])
                for key, arg in {'color_space': '-colorspace', 'color_transfer': '-color_trc',
                                 'color_primaries': '-color_primaries', 'color_range': '-color_range'}.items():
                    if metadata.get(key) not in (None, 'unknown', 'unspecified'):
                        encoder.extend([arg, metadata[key]])
                if preset:
                    encoder.extend(map(str, preset.extra_ffmpeg_args))
                encoder.append(str(destination))
                progress('Aprimorando qualidade do vídeo', 0)
                with closing(frames()) as frame_stream:
                    size = encode_mp4(
                        encoder, storage=storage, name=name, frames=frame_stream,
                        finish_encoding=lambda: progress('Codificando vídeo final', 1),
                        finish_upload=lambda: progress('Enviando vídeo ao armazenamento', 1),
                    )
                status = 'ok'
                return size
            finally:
                cv2.setNumThreads(old_threads)
    except ExternalMediaError:
        raise
    except Exception as exc:
        logger.exception('video_enhancement_failed model=%s intensity=%s frames=%s', MODEL, intensity, count)
        raise ExternalMediaError('Falha no aprimoramento com IA. Você pode tentar sem IA.') from exc
    finally:
        stage_seconds = time.monotonic() - started
        metrics = {
            'model': MODEL, 'intensity': intensity, 'frames': count, 'decoded_frames': decoded,
            'stage_wall_ms': round(stage_seconds * 1000),
            'fps': round(count / inference_seconds, 2) if inference_seconds else 0,
        }
        duration_ms = round(inference_seconds * 1000)
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == 'darwin' else 1024)
        logger.info('video_enhancement %s status=%s duration_ms=%s stage_wall_seconds=%.3f peak_memory_bytes=%s',
                    metrics, status, duration_ms, stage_seconds, peak)
        record('video_enhancement', duration_ms=duration_ms, status=status, scope='python_process_lifetime_peak',
               cpu_seconds=time.process_time() - cpu_started, peak_memory_bytes=peak, details=metrics)
