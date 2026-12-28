"""Versioned source proxies with short database leases and fenced publication."""
import hashlib
import json
import logging
import time
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from threading import Event, Thread, Timer, Lock

from django.conf import settings
from django.core.files import File
from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone

from ..models.external_media import SharedSourceProxy
from .exceptions import ExternalMediaError
from .media_input import media_input_factory
from .quality_control import MediaQualityService
from .services import VideoAssemblyService
from .workspace import DiskCapacityGuard, InsufficientWorkspaceCapacity, JobWorkspace

logger = logging.getLogger(__name__)


class SharedSourceProxyService:
    VERSION = 2
    PREFIX = 'external_media/shared-proxies/'
    LEASE_SECONDS = 120
    HEARTBEAT_SECONDS = 20
    WAIT_SECONDS = 7200

    @classmethod
    def identity(cls, field):
        storage, name = field.storage, field.name
        if settings.USE_S3:
            location = str(getattr(storage, 'location', '') or '').strip('/')
            key = str(name).lstrip('/')
            if location and not key.startswith(location + '/'):
                key = location + '/' + key
            head = storage.connection.meta.client.head_object(Bucket=storage.bucket_name, Key=key)
            if not head.get('ETag'):
                raise ExternalMediaError('Não foi possível identificar a versão do vídeo no armazenamento.')
            version = head.get('VersionId') or None
            result = {'bucket': storage.bucket_name, 'key': key, 'etag': head['ETag'],
                      'version': version, 'size': head['ContentLength']}
            if not version or version == 'null':
                # Mutable objects need stronger change detection. This also
                # intentionally invalidates older non-versioned cache keys.
                modified = head.get('LastModified')
                result.update(last_modified=modified.isoformat() if modified else None,
                              checksum_sha256=head.get('ChecksumSHA256'))
            return result
        digest = hashlib.sha256()
        with field.open('rb') as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b''):
                digest.update(chunk)
        return {'name': name, 'sha256': digest.hexdigest()}

    @classmethod
    def recipe(cls, profile):
        return {'version': cls.VERSION, 'max_width': int(profile.max_width or settings.EXTERNAL_MEDIA_PROXY_WIDTH),
                'fps': int(profile.fps or 30), 'crf': int(profile.video_crf or settings.EXTERNAL_MEDIA_PROXY_CRF),
                'audio_bitrate_kbps': int(profile.audio_bitrate_kbps or 96),
                'preset': settings.EXTERNAL_MEDIA_PROXY_PRESET, 'codec': 'libx264-aac',
                'square_pixels': True, 'gop_seconds': 2}

    @classmethod
    @contextmanager
    def _heartbeat(cls, pk, token):
        stop, lost = Event(), Event()
        timer_lock = Lock()
        watchdog = [None]
        def expire_watchdog():
            with timer_lock:
                if not stop.is_set():
                    logger.warning('shared_proxy_lease_lost reason=database_unverifiable')
                    lost.set()
        def reset_watchdog():
            with timer_lock:
                if watchdog[0]:
                    watchdog[0].cancel()
                if not stop.is_set() and not lost.is_set():
                    watchdog[0] = Timer(max(0.01, cls.LEASE_SECONDS - 10), expire_watchdog)
                    watchdog[0].daemon = True
                    watchdog[0].start()
        reset_watchdog()
        def renew():
            close_old_connections()
            last_confirmed = time.monotonic()
            retry_seconds = min(5, cls.HEARTBEAT_SECONDS)
            wait_seconds = cls.HEARTBEAT_SECONDS
            try:
                while not stop.wait(wait_seconds):
                    try:
                        now = timezone.now()
                        updated = SharedSourceProxy.objects.filter(pk=pk, status='PROCESSING', lease_token=token,
                            lease_expires_at__gt=now).update(lease_expires_at=now+timedelta(seconds=cls.LEASE_SECONDS))
                        if not updated:
                            logger.warning('shared_proxy_lease_lost reason=ownership_rejected')
                            lost.set()
                            return
                        if lost.is_set():
                            return
                        last_confirmed = time.monotonic()
                        reset_watchdog()
                        wait_seconds = cls.HEARTBEAT_SECONDS
                    except Exception:
                        elapsed = time.monotonic() - last_confirmed
                        # The lease may have expired while the DB was unavailable.
                        # Stop before expiry, leaving room for clock/network delay.
                        safety_limit = max(0, cls.LEASE_SECONDS - 10)
                        if elapsed >= safety_limit:
                            logger.warning('shared_proxy_lease_lost reason=database_unverifiable')
                            lost.set()
                            return
                        logger.warning('shared_proxy_heartbeat_transient_failure')
                        wait_seconds = min(retry_seconds, safety_limit - elapsed)
            finally:
                close_old_connections()
        thread = Thread(target=renew, daemon=True, name='shared-proxy-heartbeat')
        thread.start()
        try:
            yield lost
        finally:
            stop.set()
            with timer_lock:
                if watchdog[0]:
                    watchdog[0].cancel()
            thread.join(timeout=5)

    @classmethod
    def _input(cls, field, media, identity, workspace):
        if not settings.USE_S3:
            return media.get_ffmpeg_input()
        version = identity.get('version')
        if version and version != 'null':
            return media.get_ffmpeg_input(version_id=version)
        # Prefer a local snapshot when it fits. Otherwise bind every HTTP
        # range request to the same ETag for both FFprobe and FFmpeg.
        size = int(identity['size'])
        limit_mb = int(getattr(settings, 'EXTERNAL_MEDIA_SHARED_PROXY_SNAPSHOT_MAX_MB',
                               settings.EXTERNAL_MEDIA_MAX_UPLOAD_MB))
        limit = limit_mb * 1024 ** 2
        if size > limit:
            return media.get_ffmpeg_input(if_match=identity['etag'])
        try:
            DiskCapacityGuard.require_capacity(size, workspace.path)
        except InsufficientWorkspaceCapacity:
            logger.info('shared_proxy_conditional_stream reason=insufficient_snapshot_disk bytes=%s', size)
            return media.get_ffmpeg_input(if_match=identity['etag'])
        from website.processing_costs.instrumentation import measure, record
        with measure('download_request'):
            response = field.storage.connection.meta.client.get_object(
                Bucket=identity['bucket'], Key=identity['key'], IfMatch=identity['etag'])
        body = response['Body']
        target = workspace.file('source', 'snapshot')
        try:
            transferred = 0
            with measure('download_body'):
                with target.open('wb') as out:
                    for chunk in iter(lambda: body.read(1024 * 1024), b''):
                        transferred += len(chunk)
                        out.write(chunk)
            record('download_bytes', scope='network_body', transferred_bytes=transferred)
        finally:
            body.close()
        if target.stat().st_size != size:
            raise ExternalMediaError('A cópia local do vídeo está incompleta.')
        return target

    @classmethod
    def resolve(cls, field, profile, workspace_id, *, project_id=None, operation=''):
        identity, recipe = cls.identity(field), cls.recipe(profile)
        key = hashlib.sha256(json.dumps([identity, recipe], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        legacy_recipe = {**recipe, 'version': 1}
        legacy_key = hashlib.sha256(json.dumps(
            [identity, legacy_recipe], sort_keys=True, separators=(',', ':'),
        ).encode()).hexdigest()
        legacy = SharedSourceProxy.objects.filter(key=legacy_key, status='READY').first()
        version = identity.get('version')
        can_probe_legacy = not settings.USE_S3 or (version and version != 'null')
        if legacy and can_probe_legacy and legacy.file and legacy.file.storage.exists(legacy.file.name):
            tolerance_ms = 1000 / max(1, int(recipe['fps']))
            if (legacy.duration_ms and legacy.source_duration_ms
                    and abs(legacy.duration_ms - legacy.source_duration_ms) <= tolerance_ms):
                media = media_input_factory(field)
                source = (
                    media.get_ffmpeg_input(version_id=version)
                    if settings.USE_S3 and version and version != 'null'
                    else media.get_ffmpeg_input()
                )
                filters = VideoAssemblyService()._audio_timeline_filters(source)
                if filters[0] == 'asetpts=PTS-STARTPTS+(0.000000)/TB':
                    key, recipe = legacy_key, legacy_recipe
        deadline = time.monotonic() + cls.WAIT_SECONDS
        while True:
            shared, created = SharedSourceProxy.objects.get_or_create(key=key, defaults={'source_identity': identity, 'recipe': recipe})
            # Network storage calls are deliberately outside database transactions.
            if shared.status == 'READY' and shared.file and shared.file.storage.exists(shared.file.name):
                from website.processing_costs.proxy_events import record_proxy_event
                from website.processing_costs.instrumentation import update_comparison_context
                update_comparison_context(cache=True, source_duration_ms=shared.source_duration_ms, file_count=1, cut_count=0, timeline_complexity='source_only')
                record_proxy_event(shared, project_id, 'hit', operation, field.name)
                record_proxy_event(shared, project_id, 'reused', operation, field.name)
                return shared
            now, token = timezone.now(), uuid.uuid4().hex
            claimed = SharedSourceProxy.objects.filter(pk=shared.pk, status=shared.status, updated_at=shared.updated_at).filter(
                ~Q(status='PROCESSING') | Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lte=now)
            ).update(status='PROCESSING', lease_token=token,
                     lease_expires_at=now+timedelta(seconds=cls.LEASE_SECONDS), error_message='', updated_at=now)
            if claimed:
                from website.processing_costs.proxy_events import record_proxy_event
                reason = 'missing_object' if shared.status == 'READY' else ('previous_failure' if shared.status == 'FAILED' else 'not_cached')
                regenerate = bool(shared.file) or shared.status in ('READY', 'FAILED')
                record_proxy_event(shared, project_id, 'miss', operation, field.name, generation=token, reason=reason)
                break
            if time.monotonic() >= deadline:
                raise ExternalMediaError('O proxy ainda está sendo preparado por outro processo.')
            time.sleep(.5)

        saved_name = None
        try:
            with cls._heartbeat(shared.pk, token) as lost:
                media = media_input_factory(field)
                assembly = VideoAssemblyService()
                assembly.runner.cancel_event = lost
                with JobWorkspace(workspace_id, 'shared-source-proxy',
                                  estimated_bytes=media.workspace_estimate(needs_proxy=True)) as workspace:
                    source = cls._input(field, media, identity, workspace)
                    if lost.is_set():
                        raise ExternalMediaError('Processamento interrompido: reserva do proxy indisponível.')
                    output = workspace.file('proxy', 'source.mp4')
                    from website.processing_costs.instrumentation import measure
                    with measure('proxy_generation', project_id=project_id, operation=operation):
                        assembly.create_proxy(source, output, profile=profile)
                    source_duration = assembly._duration_ms(source)
                    MediaQualityService(assembly.runner).validate_preview_proxy(
                        output, expected_duration_ms=source_duration,
                        require_audio=assembly._has_audio(source)).require_ok()
                    duration = assembly._duration_ms(output)
                    from website.processing_costs.instrumentation import update_comparison_context
                    update_comparison_context(cache=False, source_duration_ms=source_duration, file_count=1, cut_count=0, timeline_complexity='source_only')
                    if lost.is_set() or cls.identity(field) != identity:
                        raise ExternalMediaError('A reserva expirou ou o arquivo original foi alterado durante a geração.')
                    target_name = f'{cls.PREFIX}{key}/{token}.mp4'
                    with measure('proxy_upload', project_id=project_id, operation=operation):
                        with Path(output).open('rb') as handle:
                            saved_name = shared.file.storage.save(target_name, File(handle))
                    now = timezone.now()
                    published = SharedSourceProxy.objects.filter(pk=shared.pk, status='PROCESSING', lease_token=token,
                        lease_expires_at__gt=now).update(file=saved_name, source_duration_ms=source_duration,
                        duration_ms=duration, status='READY', lease_token='', lease_expires_at=None, updated_at=now)
                    if not published or lost.is_set():
                        # If the CAS succeeded, the result is authoritative
                        # even when heartbeat observed the READY transition.
                        if not published:
                            # Only delete when the database definitively rejected
                            # publication. A connection error can hide a commit.
                            try:
                                shared.file.storage.delete(saved_name)
                                saved_name = None
                            except Exception:
                                logger.warning('shared_proxy_orphan_cleanup_failed', exc_info=True)
                            raise ExternalMediaError('A reserva do proxy foi substituída durante a geração.')
                    saved_name = None
                    shared.refresh_from_db()
                    record_proxy_event(shared, project_id, 'regenerated' if regenerate else 'generated', operation, field.name, generation=token, reason=reason)
                    return shared
        except Exception as exc:
            # A lost DB response can hide a successful publish. Leave any
            # uploaded object in place until a reference-aware collector runs.
            try:
                SharedSourceProxy.objects.filter(pk=shared.pk, status='PROCESSING', lease_token=token).update(
                    status='FAILED', lease_token='', lease_expires_at=None, error_message=str(exc)[:255], updated_at=timezone.now())
            except Exception:
                logger.warning('shared_proxy_failure_record_failed', exc_info=True)
            raise
