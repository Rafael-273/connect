"""CPU-only bounded decoding, inference and fenced publication."""
from contextlib import ExitStack
from datetime import timedelta
from fractions import Fraction
import hashlib
import json
import logging
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Timer
from time import monotonic
from uuid import uuid4

from django.conf import settings
from django.core.files import File
from django.db import transaction
from django.utils import timezone

from website.models.media_segmentation import MediaSegmentationReservation as Reservation
from website.processing_costs.instrumentation import measure
from .media_input import media_input_factory
from .segmentation import ACTIVE, RECIPE, WORKER_TIMEOUT
from .source_proxies import SharedSourceProxyService

logger = logging.getLogger(__name__)


def seconds(ms):
    return f'{ms / 1000:.3f}'


def source_geometry(stream):
    width, height = int(stream['width']), int(stream['height'])
    if not 0 < width <= 8192 or not 0 < height <= 8192 or width * height > 36_000_000:
        raise ValueError('Resolução da fonte fora do limite de recorte.')
    sar = stream.get('sample_aspect_ratio')
    ratio = Fraction(sar.replace(':', '/')) if sar and sar not in {'N/A', '0:1'} else Fraction(1)
    if not Fraction(1, 4) <= ratio <= 4:
        raise ValueError('Proporção dos pixels da fonte incompatível.')
    rotation = round(next((item['rotation'] for item in stream.get('side_data_list', [])
                           if 'rotation' in item), 0)) % 360
    if rotation % 90:
        raise ValueError('A rotação da mídia é incompatível.')
    display = (round(width * ratio), height)
    if rotation in (90, 270):
        display = display[::-1]
    scale = min(1, RECIPE['max_side'] / max(display))
    mask = tuple(max(2, round(side * scale / 2) * 2) for side in display)
    return mask, {'width': width, 'height': height, 'sar': str(ratio), 'rotation': rotation,
                  'display_width': display[0], 'display_height': display[1]}


def probe(path, options=()):
    return json.loads(subprocess.check_output(
        [settings.FFPROBE_BINARY, '-v', 'error', *options, '-select_streams', 'v:0',
         '-show_streams', '-show_format', '-of', 'json', str(path)],
        stderr=subprocess.DEVNULL, timeout=30,
    ))


def storage_input(field, identity):
    if not settings.USE_S3:
        return media_input_factory(field).get_ffmpeg_input(), ()
    version = identity.get('version')
    source = media_input_factory(field).get_ffmpeg_input(version_id=version if version != 'null' else None)
    options = ('-rw_timeout', '15000000', '-headers', f'If-Match: {identity["etag"]}\r\n')
    return source, options


def compatible_proxy(reservation, original, original_geometry, minimum_size):
    """Use a previously published proxy only when it preserves the source grid."""
    from website.models.external_media import ProjectSourceProxy, SharedSourceProxy

    if not reservation.project_id or original.get('avg_frame_rate') != original.get('r_frame_rate'):
        return None
    if original.get('avg_frame_rate') != '30/1' or abs(float(original.get('start_time') or 0)) > .001:
        return None
    keys = reservation.project.source_proxies.filter(
        source_storage_name=reservation.media.file.name, status=ProjectSourceProxy.Status.READY,
    ).values_list('metadata__shared_key', flat=True)
    candidates = SharedSourceProxy.objects.filter(key__in=[key for key in keys if key], status='READY',
        source_identity=reservation.source_identity, recipe__square_pixels=True, recipe__fps=30).exclude(file='')
    for proxy in candidates:
        if (not proxy.source_duration_ms or not proxy.duration_ms
                or abs(proxy.source_duration_ms - proxy.duration_ms) >= 34
                or proxy.duration_ms < reservation.request_end_ms):
            continue
        try:
            source, options = storage_input(proxy.file, SharedSourceProxyService.identity(proxy.file))
            stream = probe(source, options)['streams'][0]
            _, geometry = source_geometry(stream)
        except Exception:
            continue
        width, height = geometry['display_width'], geometry['display_height']
        original_ratio = original_geometry['display_width']/original_geometry['display_height']
        if (geometry['sar'] == '1' and geometry['rotation'] == 0 and width >= minimum_size[0]
                and height >= minimum_size[1] and abs(width/height/original_ratio - 1) < .01
                and stream.get('avg_frame_rate') == '30/1' and abs(float(stream.get('start_time') or 0)) < .001):
            return source, options
    return None


class PersonMatte:
    def __init__(self, model_path):
        import cv2
        import numpy as np
        from ai_edge_litert.interpreter import Interpreter

        if hashlib.sha256(Path(model_path).read_bytes()).hexdigest() != RECIPE['sha256']:
            raise ValueError('A versão instalada do modelo de recorte é incompatível.')
        cv2.setNumThreads(1)
        self.cv2, self.np = cv2, np
        self.model = Interpreter(model_path=str(model_path), num_threads=2)
        self.model.allocate_tensors()
        self.model_input = self.model.get_input_details()[0]['index']
        self.model_output = self.model.get_output_details()[0]['index']

    def reset(self):
        self.previous = self.previous_luma = None

    def frame(self, raw, width, height):
        cv2, np = self.cv2, self.np
        rgb = np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3)
        def predict(image):
            sample = cv2.resize(image, (256, 256), interpolation=cv2.INTER_AREA)
            self.model.set_tensor(self.model_input, sample[np.newaxis, ...].astype(np.float32) / 255)
            self.model.invoke()
            confidence = self.model.get_tensor(self.model_output).reshape(256, 256)
            return cv2.resize(confidence, (image.shape[1], image.shape[0]), interpolation=cv2.INTER_LINEAR)

        alpha = predict(rgb)
        if width >= height * 1.45:
            # Each overlapping region gives the model more pixels per person.
            # Feather the join and retain the whole-frame result at the edges.
            region_width = round(width * .6)
            accumulated = np.zeros((height, width), dtype=np.float32)
            weights = np.zeros(width, dtype=np.float32)
            ramp = np.linspace(0, 1, region_width, dtype=np.float32)
            feather = np.minimum(1, np.minimum(ramp * 5, (1 - ramp) * 5))
            for start in (0, width - region_width):
                end = start + region_width
                accumulated[:, start:end] += predict(rgb[:, start:end]) * feather
                weights[start:end] += feather
            region_alpha = accumulated / np.maximum(weights, .001)
            region_weight = np.clip(weights / .15, 0, 1) * .65
            alpha = alpha * (1 - region_weight) + region_alpha * region_weight
        # Align the soft model confidence with source luminance edges while
        # retaining partial coverage for fine hair and semi-transparent pixels.
        luma = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        guide = luma.astype(np.float32) / 255.0
        radius = max(2, round(min(width, height) * .015))
        kernel = (radius * 2 + 1, radius * 2 + 1)
        def mean(image):
            return cv2.boxFilter(image, -1, kernel, normalize=True)
        guide_mean, alpha_mean = mean(guide), mean(alpha)
        covariance = mean(guide * alpha) - guide_mean * alpha_mean
        variance = mean(guide * guide) - guide_mean * guide_mean
        coefficient = covariance / (variance + .001)
        alpha = mean(coefficient) * guide + mean(alpha_mean - coefficient * guide_mean)
        alpha = np.clip((alpha - .10) / .82, 0, 1)
        if self.previous is not None:
            motion = cv2.absdiff(luma, self.previous_luma)
            if float(motion.mean()) < 25:
                steady = (motion < 10) & (np.abs(alpha - self.previous) < .18)
                alpha[steady] = alpha[steady] * .75 + self.previous[steady] * .25
        self.previous, self.previous_luma = alpha, luma
        return np.rint(np.clip(alpha, 0, 1) * 255).astype(np.uint8)


def write_mask(matte, source, options, start_ms, end_ms, output, dimensions, deadline, progress=lambda count: None):
    width, height = dimensions
    fps = RECIPE['fps']
    frames = math.ceil((end_ms - start_ms) * fps / 1000)
    decode = [settings.FFMPEG_BINARY, '-nostdin', '-v', 'error', '-threads', '2', '-filter_threads', '1',
              *options, '-ss', seconds(start_ms), '-i', str(source), '-map', '0:v:0', '-an', '-sn',
              '-vf', f'tpad=stop_mode=clone:stop_duration=0.04,fps={fps}:start_time=0,scale={width}:{height}:flags=area,setsar=1',
              '-frames:v', str(frames), '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1']
    encode = [settings.FFMPEG_BINARY, '-nostdin', '-v', 'error', '-y', '-filter_threads', '1',
              '-f', 'rawvideo', '-pixel_format', 'gray', '-video_size', f'{width}x{height}',
              '-framerate', str(fps), '-i', 'pipe:0',
              '-vf', 'scale=in_range=full:out_range=limited,format=yuv420p',
              '-an', '-c:v', 'libx264', '-threads', '2', '-preset', 'veryfast', '-crf', '13',
              '-g', str(fps), '-color_range', 'tv', '-colorspace', 'bt709', '-color_primaries', 'bt709',
              '-color_trc', 'bt709', '-video_track_timescale', '90000', '-movflags', '+faststart', str(output)]
    matte.reset()
    maximum_alpha = 0
    visible_area = 0.0
    count = 0
    last_mask = None
    with ExitStack() as stack:
        reader = stack.enter_context(subprocess.Popen(decode, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
        stack.callback(lambda: reader.kill() if reader.poll() is None else None)
        writer = stack.enter_context(subprocess.Popen(encode, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL))
        stack.callback(lambda: writer.kill() if writer.poll() is None else None)

        def stop():
            for process in (reader, writer):
                if process.poll() is None:
                    process.kill()

        timer = Timer(max(0, deadline - monotonic()), stop)
        timer.daemon = True
        timer.start()
        stack.callback(timer.cancel)
        for index in range(frames):
            raw = reader.stdout.read(width * height * 3)
            if not raw:
                break
            if len(raw) != width * height * 3 or monotonic() >= deadline:
                logger.error('person_segmentation_frame_incomplete frame=%s expected_bytes=%s actual_bytes=%s deadline_expired=%s',
                             index, width * height * 3, len(raw), monotonic() >= deadline)
                raise ValueError('A leitura dos quadros foi interrompida.')
            mask = matte.frame(raw, width, height)
            last_mask = mask
            maximum_alpha = max(maximum_alpha, int(mask.max()))
            visible_area += float((mask >= 128).mean())
            writer.stdin.write(mask.tobytes())
            count = index + 1
            if count % fps == 0:
                progress(count)
        reader_status = reader.wait()
        # The requested end can fall between source frames. If decoding ended
        # cleanly exactly one frame early, extend the last mask by one frame,
        # matching the existing last-picture padding used by the decoder.
        if reader_status == 0 and count == frames - 1 and last_mask is not None and monotonic() < deadline:
            writer.stdin.write(last_mask.tobytes())
            visible_area += float((last_mask >= 128).mean())
            count += 1
            logger.info('person_segmentation_extended_last_mask decoded=%s expected=%s', count - 1, frames)
        writer.stdin.close()
        writer_status = writer.wait()
        if reader_status or writer_status or count != frames:
            logger.error('person_segmentation_frame_count decoded=%s expected=%s decoder_exit=%s encoder_exit=%s',
                         count, frames, reader_status, writer_status)
            raise ValueError('A duração da máscara gerada não corresponde à seleção.')
    video = probe(output)['streams'][0]
    if ((video['width'], video['height']) != dimensions or int(video['nb_frames']) != frames
            or video['codec_name'] != 'h264' or video['time_base'] != RECIPE['timebase']):
        raise ValueError('A máscara gerada não passou pela validação de formato.')
    foreground_fraction = visible_area / frames
    return {'width': width, 'height': height, 'frames': frames, 'max_alpha': maximum_alpha,
            'foreground_fraction': round(foreground_fraction, 5),
            'quality': 'uncertain' if not .005 <= foreground_fraction <= .95 else 'available'}


def run_segmentation(reservation_id, intent_id):
    token = uuid4()
    with transaction.atomic():
        reservation = Reservation.objects.select_for_update().filter(pk=reservation_id, status='queued',
            run__intent_id=intent_id, run__dispatch_status__in=['confirmed', 'uncertain']).first()
        if not reservation:
            return {'skipped': True}
        reservation.status = 'processing'
        reservation.executor = token
        reservation.deadline = timezone.now() + timedelta(seconds=WORKER_TIMEOUT)
        reservation.save(update_fields=['status', 'executor', 'deadline'])
        reservation.masks.update(status='processing', updated_at=timezone.now())

    owned = Reservation.objects.filter(pk=reservation_id, executor=token, status='processing')
    deadline = monotonic() + WORKER_TIMEOUT - 30
    stage = 'source_identity'
    try:
        media = reservation.media
        if not media or SharedSourceProxyService.identity(media.file) != reservation.source_identity:
            raise ValueError('O vídeo mudou antes do processamento.')
        stage = 'source_input'
        source, options = storage_input(media.file, reservation.source_identity)
        input_kind = 'original'
        stage = 'probe'
        with measure('segmentation_probe'):
            original = probe(source, options)['streams'][0]
            dimensions, geometry = source_geometry(original)
            candidate = compatible_proxy(reservation, original, geometry, dimensions)
            if candidate:
                source, options = candidate
                input_kind = 'shared_proxy'
        stage = 'model_init'
        with measure('segmentation_model_init'):
            matte = PersonMatte(settings.PERSON_SEGMENTATION_MODEL_PATH)
        with TemporaryDirectory(prefix='person-mask-') as directory:
            for asset in reservation.masks.order_by('start_ms'):
                output = Path(directory) / f'{asset.pk}.mp4'

                def progress(count):
                    if not owned.filter(deadline__gt=timezone.now()).exists():
                        raise ValueError('A reserva de processamento expirou.')
                    reservation.masks.filter(pk=asset.pk, status='processing').update(
                        metadata={'frames': count})

                stage = 'decode_infer_encode'
                with measure('segmentation_decode_infer_encode'):
                    metadata = write_mask(matte, source, options, asset.start_ms, asset.end_ms,
                                          output, dimensions, deadline, progress)
                if not owned.filter(deadline__gt=timezone.now()).exists():
                    raise ValueError('A reserva de processamento expirou.')
                name = f'external_media/person-masks/{asset.source_key}/{asset.pk}-{token}.mp4'
                stage = 'upload'
                with measure('segmentation_upload'):
                    with output.open('rb') as handle:
                        name = asset.file.storage.save(name, File(handle))
                stage = 'publish_mask'
                with transaction.atomic():
                    if not owned.select_for_update().filter(deadline__gt=timezone.now()).first():
                        raise ValueError('A reserva expirou antes da publicação.')
                    reservation.masks.filter(pk=asset.pk, status='processing').update(
                        file=name, bytes=output.stat().st_size, status='ready', updated_at=timezone.now(),
                        metadata={**metadata, 'source_geometry': geometry, 'input_kind': input_kind},
                    )
                output.unlink()
        stage = 'publish_reservation'
        stats = list(reservation.masks.filter(status='ready').values('start_ms', 'end_ms', 'metadata', 'bytes'))
        with transaction.atomic():
            if not owned.select_for_update().filter(deadline__gt=timezone.now()).first():
                raise ValueError('A reserva de processamento expirou.')
            run = reservation.run
            run.comparison_context = {
                **run.comparison_context,
                'processed_ms': sum(item['end_ms']-item['start_ms'] for item in stats),
                'frames': sum(item['metadata']['frames'] for item in stats),
                'mask_bytes': sum(item['bytes'] for item in stats),
                'resolution': list(dimensions), 'input_kind': input_kind,
            }
            run.save(update_fields=['comparison_context', 'updated_at'])
            owned.update(status='ready')
        return {'reservation': reservation.pk, 'status': 'ready'}
    except Exception as exc:
        # Exception messages and tracebacks can contain signed media URLs or
        # HTTP headers. Log only a fixed stage and exception class for diagnosis.
        logger.error('person_segmentation_failed reservation=%s stage=%s error_type=%s',
                     reservation_id, stage, type(exc).__name__)
        with transaction.atomic():
            if owned.select_for_update().first():
                error = 'Não foi possível gerar a máscara para este intervalo.'
                owned.update(status='failed', error=error)
                reservation.masks.filter(status__in=ACTIVE).update(status='failed', updated_at=timezone.now())
        # Subprocess errors can contain signed URLs. Keep provider logs credential-free.
        raise RuntimeError('Falha no processamento do recorte.') from None
