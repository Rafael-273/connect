"""Persist narration versions and reserve quota before contacting the provider."""
import hashlib
import json
import logging
import math
import re
import shutil
import uuid
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from zoneinfo import ZoneInfo

from botocore.config import Config
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.db import transaction
from django.db.models import F, Q, Sum, Value
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from ..models.external_media import ExternalMediaProject, NarrationPolicy, ProjectNarration
from .audio_effects import clip_speed
from .elevenlabs import ElevenLabs, ElevenLabsError
from .ffmpeg_runner import FFmpegRunner
from .preview_artifacts import wav_peaks
from .s3_upload import S3DirectUpload

logger = logging.getLogger(__name__)
IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{1,100}')
EXPIRED = 'A geração foi interrompida. O consumo da ElevenLabs pode ter ocorrido.'
LEASE = timedelta(minutes=3)
EDITABLE = {ExternalMediaProject.Status.AWAITING_REVIEW, ExternalMediaProject.Status.FINISHED}
AUDIO_FIELDS = ('start_ms', 'end_ms', 'source_in_ms', 'volume', 'muted', 'fade_in_ms', 'fade_out_ms')


def narration_policy():
    policy, _ = NarrationPolicy.objects.get_or_create(pk=1)
    return policy


def status_payload(narration):
    status, error = narration.status, narration.error
    if status == ProjectNarration.Status.PROCESSING and narration.created_at < timezone.now() - LEASE:
        status, error = ProjectNarration.Status.FAILED, EXPIRED
    return {
        'id': str(narration.public_id), 'group_id': str(narration.group_id), 'version': narration.version,
        'status': status, 'error': error, 'script': narration.script,
        'voice_id': narration.voice_id, 'voice_name': narration.voice_name,
        'model_id': narration.model_id, 'settings': narration.voice_settings,
        'characters': narration.characters, 'estimated_credits': narration.estimated_credits,
        'actual_credits': narration.actual_credits, 'duration_ms': narration.duration_ms,
        'waveform': narration.waveform, 'created_at': narration.created_at.isoformat(),
    }


def validate_identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError('Identificador de voz ou modelo inválido.')
    return value


def parse_uuid(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError) as exc:
        raise ValueError('Identificador de narração inválido.') from exc


def ordered_models(models):
    return sorted(models, key=lambda model: (
        'pt' not in model['languages'], 'flash' not in model['id'], model['name'].casefold(),
    ))


def _settings(raw, model):
    if not isinstance(raw, dict) or set(raw) - model['fields'].keys():
        raise ValueError('Utilize apenas as configurações disponíveis no modelo selecionado.')
    for name, value in raw.items():
        low, high, _ = model['fields'][name]
        if type(value) not in (float, int) or not low <= value <= high:
            raise ValueError('Configuração de voz fora do intervalo permitido.')
        if model['expressive'] and name == 'stability' and value not in (0, .5, 1):
            raise ValueError('Expressividade inválida.')
    return raw


def _request(project, member, payload, provider, policy):
    script = payload.get('script')
    if not isinstance(script, str) or not script.strip() or len(script.strip()) > policy.max_characters:
        raise ValueError(f'Informe um roteiro de até {policy.max_characters} caracteres.')
    script = script.strip()
    voice_id = validate_identifier(payload.get('voice_id'))
    model_id = validate_identifier(payload.get('model_id'))
    models = {item['id']: item for item in provider.models()}
    model = models.get(model_id)
    if not model:
        raise ValueError('O modelo selecionado não está disponível.')
    maximum = model['max_characters']
    if maximum and len(script) > maximum:
        raise ValueError(f'O modelo selecionado permite até {maximum} caracteres.')
    settings_ = _settings(payload.get('settings', {}), model)
    voice = provider.voice(voice_id)
    factor = model['credit_factor']
    estimate = math.ceil(len(script) * factor) if factor else None
    return {
        'project': project, 'created_by': member, 'script': script, 'voice_id': voice_id,
        'voice_name': voice['name'], 'model_id': model_id, 'voice_settings': settings_,
        'characters': len(script), 'estimated_credits': estimate, 'reserved_credits': estimate or len(script),
    }


@transaction.atomic
def _reserve(project, member, key, digest, payload, request):
    # All callers reserve under a single row lock, then release it before I/O.
    policy = NarrationPolicy.objects.select_for_update().get(pk=1)
    prior = ProjectNarration.objects.filter(project=project, request_key=key).first()
    if prior:
        if prior.created_by_id != member.pk or prior.request_hash != digest:
            raise ElevenLabsError('Identificador já utilizado para outra solicitação.', 409)
        return prior, False
    project = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
    if project.status not in EDITABLE:
        raise ElevenLabsError('O projeto não está disponível para edição.', 409)
    if not policy.enabled or not (settings.USE_S3 or settings.DEBUG):
        raise ElevenLabsError('A geração de narração está indisponível.', 503)
    if request['characters'] > policy.max_characters:
        raise ValueError(f'O limite atual é de {policy.max_characters} caracteres.')
    now = timezone.now()
    ProjectNarration.objects.filter(
        status=ProjectNarration.Status.PROCESSING, created_at__lt=now - LEASE,
    ).update(status=ProjectNarration.Status.FAILED, error=EXPIRED)
    active = ProjectNarration.objects.filter(status=ProjectNarration.Status.PROCESSING)
    if active.filter(Q(created_by=member) | Q(project=project)).exists() or active.count() >= policy.max_concurrent:
        raise ElevenLabsError('Já há uma geração em andamento. Aguarde a conclusão.', 429)
    if project.narrations.filter(request_hash=digest, created_at__gte=now - timedelta(minutes=5)).exists():
        raise ElevenLabsError('Uma solicitação igual já foi registrada. Consulte Minhas narrações.', 409)
    day = timezone.localtime(now, ZoneInfo(settings.MEDIA_WORK_TIME_ZONE)).replace(
        hour=0, minute=0, second=0, microsecond=0,
    )
    daily = ProjectNarration.objects.filter(created_at__gte=day)
    charge = Greatest(F('reserved_credits'), Coalesce(F('actual_credits'), Value(0)))
    usage = daily.aggregate(
        project=Sum(charge, filter=Q(project=project)), member=Sum(charge, filter=Q(created_by=member)),
        platform=Sum(charge),
    )
    for name, limit in (
        ('project', policy.daily_project_credits), ('member', policy.daily_user_credits),
        ('platform', policy.daily_platform_credits),
    ):
        if (usage[name] or 0) + request['reserved_credits'] > limit:
            raise ElevenLabsError('O limite diário de geração de narrações foi atingido.', 429)
    if payload.get('group_id'):
        group_id = parse_uuid(payload['group_id'])
        last = project.narrations.filter(group_id=group_id).order_by('-version').first()
        if not last or not project.narrations.filter(
            group_id=group_id, public_id=parse_uuid(payload.get('base_version')),
        ).exists():
            raise ValueError('A versão de origem não pertence a este projeto.')
        request.update(group_id=group_id, version=last.version + 1)
    elif payload.get('base_version'):
        raise ValueError('A versão de origem exige um grupo de versões.')
    return ProjectNarration.objects.create(**request, request_key=key, request_hash=digest), True


def _analyze(audio):
    if not audio:
        raise ValueError('Áudio vazio.')
    # Decode only for validation, waveform and real duration. S3 receives the original MP3.
    with TemporaryDirectory(prefix='connect-narration-') as directory:
        source, pcm = (Path(directory) / name for name in ('speech.mp3', 'waveform.wav'))
        source.write_bytes(audio)
        FFmpegRunner().run([
            settings.FFMPEG_BINARY, '-v', 'error', '-xerror', '-f', 'mp3', '-i', str(source),
            '-vn', '-ac', '1', '-ar', '8000', '-c:a', 'pcm_s16le', str(pcm),
        ], timeout=10)
        waveform = wav_peaks(pcm, buckets=180)
        duration = round(waveform['durationMs'])
        if duration <= 0:
            raise ValueError('O áudio não contém amostras.')
        return duration, waveform['peaks']


def _store(narration, audio):
    from ..models.external_media import narration_upload_path

    name = narration_upload_path(narration, 'speech.mp3')
    if not settings.USE_S3:
        return storages['external_media'].save(name, ContentFile(audio))
    # Reuse the private-media location and credentials with a bounded S3 client
    # for this small, single-part write. A lost response never re-synthesizes.
    storage = storages.create_storage(settings.STORAGES['external_media'])
    storage.config = storage.config.merge(Config(
        connect_timeout=3, read_timeout=10, retries={'total_max_attempts': 1},
    ))
    s3 = S3DirectUpload(storage)
    s3.client.put_object(**s3.target(name), Body=audio, ContentType='audio/mpeg',
                         CacheControl='private, max-age=3600')
    return name


def generate(project, member, payload):
    started = monotonic()
    key = parse_uuid(payload.get('request_key'))
    script = payload.get('script')
    if not isinstance(script, str):
        raise ValueError('Informe um roteiro válido.')
    payload = {**payload, 'script': script.strip()}
    digest = hashlib.sha256(json.dumps(
        {field: payload.get(field) for field in ('group_id', 'base_version', 'script', 'voice_id', 'model_id', 'settings')},
        ensure_ascii=True, sort_keys=True,
    ).encode()).hexdigest()
    prior = project.narrations.filter(request_key=key).first()
    if prior:
        if prior.created_by_id != member.pk or prior.request_hash != digest:
            raise ElevenLabsError('Identificador já utilizado para outra solicitação.', 409)
        return prior
    if project.status not in EDITABLE:
        raise ElevenLabsError('O projeto não está disponível para edição.', 409)
    policy = narration_policy()
    if not policy.enabled or not (settings.USE_S3 or settings.DEBUG):
        raise ElevenLabsError('Configure o armazenamento privado no S3 e habilite a geração.', 503)
    if not shutil.which(settings.FFMPEG_BINARY):
        logger.error('narration_ffmpeg_unavailable')
        raise ElevenLabsError('O processamento de áudio está indisponível. Tente novamente após a atualização do serviço.', 503)
    provider = ElevenLabs()
    request = _request(project, member, payload, provider, policy)
    narration, created = _reserve(project, member, key, digest, payload, request)
    if not created:
        return narration
    try:
        body = {'text': narration.script, 'model_id': narration.model_id}
        if narration.voice_settings:
            body['voice_settings'] = narration.voice_settings
        speech = provider.synthesize(narration.voice_id, body)
        narration.provider_request_id = speech.request_id
        narration.actual_credits = speech.credits
        narration.alignment = speech.alignment
        narration.duration_ms, narration.waveform = _analyze(speech.audio)
        narration.audio_file = _store(narration, speech.audio)
        narration.status = ProjectNarration.Status.READY
    except ElevenLabsError as exc:
        narration.status = ProjectNarration.Status.FAILED
        narration.error = str(exc)
        if not exc.may_have_charged:
            narration.reserved_credits = 0
    except Exception:
        logger.exception('narration_audio_processing_failed id=%s', narration.public_id)
        narration.status = ProjectNarration.Status.FAILED
        narration.error = 'Não foi possível validar ou salvar o áudio. Pode ter havido consumo na ElevenLabs.'
    narration.save(update_fields=[
        'status', 'error', 'reserved_credits', 'provider_request_id', 'actual_credits',
        'duration_ms', 'waveform', 'audio_file', 'alignment',
    ])
    logger.info('narration_generation_finished id=%s status=%s elapsed_ms=%s',
                narration.public_id, narration.status, round((monotonic() - started) * 1000))
    return narration


def timeline_clips(timeline):
    duration = int((timeline.get('sequence') or {}).get('duration_ms') or 0)
    clips = []
    for clip in timeline.get('narration_clips', []):
        end = min(clip['end_ms'], duration)
        length = end - clip['start_ms']
        if length > 0:
            clips.append({
                **clip, 'end_ms': end,
                **({'audio_edit_end_ms': clip['end_ms']} if end != clip['end_ms'] and clip.get('audio_effects') else {}),
                'fade_in_ms': min(clip['fade_in_ms'], length),
                'fade_out_ms': min(clip['fade_out_ms'], length),
            })
    return clips


def _clip_time(value):
    if type(value) is not int or value < 0:
        raise ValueError('Informe um tempo válido na timeline.')
    return value


def _clip_values(clip, source_duration, sequence_duration):
    start = _clip_time(clip['start_ms'])
    source = _clip_time(clip['source_in_ms'])
    end = min(_clip_time(clip['end_ms']), start + round((source_duration - source) / clip_speed(clip)))
    if sequence_duration is not None and not clip.get('audio_effects'):
        end = min(end, sequence_duration)
    if end <= start or (sequence_duration is not None and start >= sequence_duration):
        raise ValueError('Posicione a narração dentro da duração disponível.')
    volume = clip['volume']
    if type(volume) not in (int, float) or not 0 <= volume <= 1 or type(clip['muted']) is not bool:
        raise ValueError('Configuração de volume inválida.')
    return {
        **clip, 'end_ms': end,
        'fade_in_ms': min(_clip_time(clip['fade_in_ms']), end - start),
        'fade_out_ms': min(_clip_time(clip['fade_out_ms']), end - start),
    }


@transaction.atomic
def edit_timeline(project, member, payload, *, operation_id=None):
    from .preview import TimelineRevisionService

    locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
    if locked.status not in EDITABLE:
        raise ValueError('O projeto não está disponível para edição.')
    current = locked.current_timeline_revision or TimelineRevisionService.ensure_initial(locked, member)
    timeline = current.timeline
    # Without a main video, narration can establish or extend the audio timeline.
    duration = int(timeline['sequence']['duration_ms']) if timeline.get('clips') else None
    before = list(timeline.get('narration_clips', []))
    clips = list(before)
    action, clip_id = payload.get('action'), payload.get('clip_id')
    index = next((i for i, item in enumerate(clips) if item['id'] == clip_id), None)
    if action != 'add' and index is None:
        raise ValueError('Clipe de narração não encontrado.')
    clip = clips[index] if index is not None else None
    selected = clip_id
    if action == 'delete':
        clips.pop(index)
        selected = None
    elif action in {'add', 'replace', 'duplicate', 'split', 'update'}:
        source_id = payload.get('narration_id') if action in {'add', 'replace'} else clip['narration_id']
        narration = locked.narrations.filter(public_id=parse_uuid(source_id), status=ProjectNarration.Status.READY).first()
        if not narration or not narration.audio_file:
            raise ValueError('A narração selecionada não está disponível neste projeto.')
        identity = {
            'narration_id': str(narration.public_id), 'name': f'Narração IA — {narration.voice_name}',
            'duration_ms': narration.duration_ms,
        }
        if action == 'add':
            start = _clip_time(payload.get('start_ms'))
            selected = str(operation_id or uuid.uuid4())
            clips.append(_clip_values({
                **identity, 'id': selected, 'start_ms': start, 'end_ms': start + narration.duration_ms,
                'source_in_ms': 0, 'volume': 1, 'muted': False, 'fade_in_ms': 0, 'fade_out_ms': 0,
            }, narration.duration_ms, duration))
        elif action == 'replace':
            clip = {**clip, **identity}
            if clip['source_in_ms'] >= narration.duration_ms:
                clip['source_in_ms'] = 0
            clips[index] = _clip_values(clip, narration.duration_ms, duration)
        elif action == 'duplicate':
            selected = str(operation_id or uuid.uuid4())
            clips.append(_clip_values({**clip, 'id': selected}, narration.duration_ms, duration))
        elif action == 'split':
            cut = _clip_time(payload.get('at_ms'))
            audible_end = clip['end_ms'] if duration is None else min(clip['end_ms'], duration)
            if not clip['start_ms'] < cut < audible_end:
                raise ValueError('Posicione o corte dentro do clipe.')
            selected = str(operation_id or uuid.uuid4())
            clips[index] = _clip_values({**clip, 'end_ms': cut, 'fade_out_ms': 0}, narration.duration_ms, duration)
            clips.append(_clip_values({
                **clip, 'id': selected, 'start_ms': cut,
                'source_in_ms': clip['source_in_ms'] + round((cut - clip['start_ms']) * clip_speed(clip)), 'fade_in_ms': 0,
            }, narration.duration_ms, duration))
        else:
            clips[index] = _clip_values(
                {**clip, **{key: payload[key] for key in AUDIO_FIELDS if key in payload}},
                narration.duration_ms, duration,
            )
    else:
        raise ValueError('Edição de narração inválida.')
    if clips == before:
        return current, selected
    revision = TimelineRevisionService._create(
        locked, current.source_manifest, current.edit_decision_set, 'Narração alterada', member,
        current, narration_clips=clips, reuse_review_video=True,
    )
    session = TimelineRevisionService.session(locked, member, revision)
    TimelineRevisionService._record(
        session, current, revision, 'UPDATE_NARRATION', {'clips': clips}, {'clips': before}, member,
    )
    return revision, selected
