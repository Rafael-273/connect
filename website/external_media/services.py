from __future__ import annotations

import bisect
import inspect
import json
from io import BytesIO
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import logging
import math
import re
import shutil
import subprocess
import textwrap
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from struct import error as StructError, unpack
from tempfile import TemporaryDirectory

from website.processing_costs.instrumentation import profiled, record_workflow_revision

from django.conf import settings
from django.core.files import File
from django.core.files.storage import storages
from django.db import transaction
from django.utils import timezone
from safedelete.models import HARD_DELETE
from PIL import ImageFont
from openai import APITimeoutError

from website.ai import AIServiceError, TranscriptionSegment, get_ai_service
from website.models.external_media import (
    BackgroundMusicTrack,
    ExternalMediaJob,
    ExternalMediaProject,
    GlossaryTerm,
    MediaAsset,
    MediaTemplatePlugin,
    ProjectPipelineStep,
    SubtitleCue,
    SubtitleStyle,
    SubtitleTrack,
    project_editor_settings,
)

from .audio_effects import is_processed
from .audio_mastering import AudioMasteringService, MasteringTarget
from .audio_mixing import AudioMixingService, DuckingSettings, ducking_options, group_speech_blocks
from .audio_noise import (
    AudioCleanupService,
    AudioNoiseAnalysisService,
    NoiseCleanupSettings,
    NoiseReductionDecision,
    NoiseReductionDecisionBuilder,
    ReductionMode,
)
from .audio_validation import AudioValidationService
from .auto_reframe import AUTO_REFRAME_PLAN_VERSION, AutoReframePlan, AutoReframeService, ReframeKeyframe
from .background_voice import BackgroundVoiceRemovalService
from .broll import BrollRenderService, BrollTimelineService, import_missing_template_brolls
from . import source_audio
from .canonical import (
    EditDecisionSetBuilder,
    EffectiveCapabilities,
    ProjectProcessingState,
    SourceManifestBuilder,
)
from .content_review import OffContextAnalyzer
from .dialogue_processing import DialogueProcessor, DialogueSettings
from .exceptions import ExternalMediaError
from .ffmpeg_runner import FFmpegRunner
from .media_input import MediaInput, RemoteMediaSource, StoredMediaFile, media_input_factory
from .quality_control import MediaQualityService
from .speech_edit import SpeechCut, SpeechEditAnalyzer, SpeechEditPlan, SpeechEditService
from .workspace import JobWorkspace

logger = logging.getLogger(__name__)

# Persist the timing implementation independently of framing/geometry. Existing
# review assets keep their original clock until explicitly rebuilt; a new final
# render must not be mistaken for proof that those old assets were regenerated.
ASSEMBLY_TIMING_VERSION = 5


@dataclass(frozen=True)
class AssemblySource:
    path: str | Path
    label: str = ''
    block_id: int | None = None
    block_key: str = ''
    block_name: str = ''
    skip_extra_processing: bool = False
    remove_background_voice: bool = False
    trim_start_ms: int = 0
    trim_end_ms: int | None = None
    temporary_storage_name: str = ''
    timeline_duration_ms: int | None = None


class timed_step:
    def __init__(self, label, **context):
        self.label = label
        self.context = context
        self.started = None

    def __enter__(self):
        self.started = time.perf_counter()
        logger.info('Iniciando %s%s', self.label, self._context_suffix())
        return self

    def __exit__(self, exc_type, exc, traceback):
        elapsed = time.perf_counter() - self.started
        if exc_type:
            logger.exception('Falha em %s depois de %.2fs%s', self.label, elapsed, self._context_suffix())
        else:
            logger.info('Finalizado %s em %.2fs%s', self.label, elapsed, self._context_suffix())
        return False

    def _context_suffix(self):
        if not self.context:
            return ''
        details = ', '.join(f'{key}={value}' for key, value in self.context.items())
        return f' ({details})'


def hard_delete_track_cues(track):
    for cue in SubtitleCue.all_objects.filter(track=track):
        cue.delete(force_policy=HARD_DELETE)


def copy_s3_video(source_name, storage, destination_name):
    from .s3_upload import S3DirectUpload
    from boto3.s3.transfer import TransferConfig

    source = S3DirectUpload(storages['external_media'])
    target = S3DirectUpload(storage)
    target.client.copy(
        source.target(source_name), **target.target(destination_name),
        Config=TransferConfig(max_concurrency=2), ExtraArgs={'ContentType': 'video/mp4'},
    )


def replace_file_safely(instance, field_name, source_path, filename, update_fields=(), *, server_side=False):
    """Persist a versioned replacement before deleting the previous storage object."""
    field = getattr(instance, field_name)
    old_name = field.name
    storage = field.storage
    generated = Path(field.field.generate_filename(instance, filename))
    versioned = generated.with_name(f'{generated.stem}-{uuid.uuid4().hex[:12]}{generated.suffix}')
    if server_side and isinstance(source_path, RemoteMediaSource):
        new_name = str(versioned)
        copy_s3_video(source_path.storage_name, storage, new_name)
    else:
        # A no-op audio stage may deliberately return the S3-backed source instead
        # of writing a redundant local FFmpeg copy.  Stream that object directly
        # into the destination storage rather than treating its signed URL as a
        # filesystem path.
        if isinstance(source_path, RemoteMediaSource):
            source_context = storages['external_media'].open(source_path.storage_name, 'rb')
        else:
            source_context = Path(source_path).open('rb')
        with source_context as source:
            new_name = storage.save(str(versioned), File(source))
    setattr(instance, field_name, new_name)
    fields = list(dict.fromkeys([field_name, *update_fields]))
    try:
        instance.save(update_fields=fields if instance.pk else None)
    except Exception:
        storage.delete(new_name)
        setattr(instance, field_name, old_name)
        raise
    if old_name and old_name != new_name:
        from website.services.content_deliveries import is_retained_file
        def delete_replaced_file():
            if not is_retained_file(old_name):
                storage.delete(old_name)

        if server_side:
            transaction.on_commit(delete_replaced_file, robust=True)
        else:
            delete_replaced_file()
    return new_name


@dataclass(frozen=True)
class AudioChunk:
    path: Path
    offset_ms: int


@dataclass(frozen=True)
class VideoMetadata:
    color_space: str = ''
    color_transfer: str = ''
    color_primaries: str = ''
    width: int = 0
    height: int = 0

    @classmethod
    def from_stream(cls, stream):
        return cls(
            color_space=stream.get('color_space') or '',
            color_transfer=stream.get('color_transfer') or '',
            color_primaries=stream.get('color_primaries') or '',
            width=int(stream.get('width') or 0),
            height=int(stream.get('height') or 0),
        )

    @property
    def is_hdr(self):
        values = {self.color_space, self.color_transfer, self.color_primaries}
        return bool({'bt2020nc', 'bt2020', 'smpte2084', 'arib-std-b67'} & values)


class AudioExtractor:
    def __init__(self, runner=None):
        self.runner = runner or FFmpegRunner()

    def extract(self, video_path: Path, workdir: Path, *, chunk_seconds: int | None = None) -> list[AudioChunk]:
        output = self.runner.run([
            settings.FFPROBE_BINARY, '-v', 'error', '-show_entries',
            'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', FFmpegRunner.input_arg(video_path),
        ])
        try:
            duration = max(0.1, float(output.strip()))
        except ValueError as exc:
            raise ExternalMediaError('Não foi possível identificar a duração do vídeo.') from exc

        chunk_seconds = chunk_seconds or settings.EXTERNAL_MEDIA_AUDIO_CHUNK_SECONDS
        chunks = []
        for index in range(max(1, math.ceil(duration / chunk_seconds))):
            offset = index * chunk_seconds
            path = workdir / f'audio_{index:04d}.mp3'
            self.runner.run([
                settings.FFMPEG_BINARY, '-y', '-ss', str(offset), '-i', FFmpegRunner.input_arg(video_path),
                '-t', str(chunk_seconds), '-vn', '-ac', '1', '-ar', '16000',
                '-b:a', '64k', str(path),
            ])
            chunks.append(AudioChunk(path=path, offset_ms=offset * 1000))
        return chunks


class TranscriptionService:
    TIMEOUT_RETRY_CHUNK_SECONDS = 120
    PROMPT = (
        'Sermão cristão evangélico. Preserve nomes próprios, '
        'referências bíblicas e termos teológicos com pontuação natural.'
    )
    DISFLUENCY_PROMPT = (
        'Transcrição literal para edição de fala em português brasileiro. '
        'Não omita nem corrija hesitações e sons de preenchimento. '
        'Registre como palavras separadas exatamente quando forem ouvidos: '
        'eh, eee, hum, hmm, hamm, ahn, hã e ah.'
    )

    def __init__(self, ai_service=None):
        self.ai_service = ai_service or get_ai_service()

    def transcribe(self, chunks: list[AudioChunk], language: str | None) -> list[TranscriptionSegment]:
        detailed = self.transcribe_detailed(chunks, language)
        return self.group_for_subtitles(detailed)

    def transcribe_detailed(
        self, chunks: list[AudioChunk], language: str | None, *, preserve_disfluencies=False, allow_empty=False,
    ) -> list[TranscriptionSegment]:
        result = []
        prompt = self.DISFLUENCY_PROMPT if preserve_disfluencies else self.PROMPT
        for chunk in chunks:
            def transcribe_part(part):
                return self.ai_service.transcribe_segments(
                    part.path,
                    filename=part.path.name,
                    language=language,
                    prompt=prompt,
                    **({'allow_empty': True} if allow_empty else {}),
                )

            def append_segments(part, segments):
                result.extend(
                    TranscriptionSegment(
                        start_ms=item.start_ms + part.offset_ms,
                        end_ms=item.end_ms + part.offset_ms,
                        text=item.text,
                        granularity=item.granularity,
                    )
                    for item in segments
                )

            try:
                append_segments(chunk, transcribe_part(chunk))
            except AIServiceError as exc:
                if not isinstance(exc.__cause__, APITimeoutError):
                    raise
                logger.warning('Timeout na transcrição do bloco em %d ms; dividindo para nova tentativa.', chunk.offset_ms)
                with TemporaryDirectory(prefix='transcription-retry-') as directory:
                    parts = AudioExtractor().extract(
                        chunk.path, Path(directory), chunk_seconds=self.TIMEOUT_RETRY_CHUNK_SECONDS,
                    )
                    if len(parts) <= 1:
                        raise
                    for part in parts:
                        adjusted = AudioChunk(path=part.path, offset_ms=chunk.offset_ms + part.offset_ms)
                        append_segments(adjusted, transcribe_part(adjusted))
        clean = self._remove_chunk_overlap(result)
        return clean

    @classmethod
    def group_for_subtitles(cls, detailed, block_boundaries_ms=None):
        if not detailed:
            return detailed
        boundaries = sorted({int(value) for value in (block_boundaries_ms or []) if value and value > 0})
        if not all(item.granularity == 'word' for item in detailed):
            bounded = []
            for item in detailed:
                index = bisect.bisect_right(boundaries, (item.start_ms + item.end_ms) / 2)
                start = max(item.start_ms, boundaries[index - 1] if index else 0)
                end = min(item.end_ms, boundaries[index] if index < len(boundaries) else item.end_ms)
                bounded.append(TranscriptionSegment(start, end, item.text, item.granularity))
            return bounded
        bounded = []
        for bucket in cls._bucket_by_boundaries(detailed, boundaries):
            index = bisect.bisect_right(boundaries, (bucket[0].start_ms + bucket[0].end_ms) / 2)
            for cue in cls._group_words(bucket):
                start = max(cue.start_ms, boundaries[index - 1] if index else 0)
                end = min(cue.end_ms, boundaries[index] if index < len(boundaries) else cue.end_ms)
                bounded.append(TranscriptionSegment(start, end, cue.text, cue.granularity))
        return bounded

    @staticmethod
    def recover_cached_words(detailed, cached_words):
        """Replace a segment only when cached words reproduce it completely."""
        def normalized(text):
            return re.findall(r'\w+|[^\w\s]', text.casefold(), re.UNICODE)

        result = []
        for item in detailed:
            if item.granularity == 'word':
                result.append(item)
                continue
            words = [
                word for word in cached_words
                if word.granularity == 'word'
                and item.start_ms <= word.start_ms < word.end_ms <= item.end_ms
            ]
            expected = normalized(item.text)
            if expected and normalized(' '.join(word.text for word in words)) == expected:
                result.extend(words)
            else:
                result.append(item)
        return result

    @staticmethod
    def exclude_protected_ranges(items, protected_ranges):
        """Drops transcript items that overlap a block intentionally kept intact.

        Those blocks are included in the final video as supplied, so burning a caption
        over them would violate the promise to leave them untouched. Dropping an item
        that straddles the boundary is safer than clipping its timing and letting text
        flash over even a few frames of the protected video.
        """
        ranges = [
            (int(item.get('start_ms') or 0), int(item.get('end_ms') or 0))
            for item in (protected_ranges or [])
            if int(item.get('end_ms') or 0) > int(item.get('start_ms') or 0)
        ]
        if not ranges:
            return list(items)
        return [
            item for item in items
            if not any(item.start_ms < end_ms and item.end_ms > start_ms for start_ms, end_ms in ranges)
        ]

    @staticmethod
    def _bucket_by_boundaries(items, block_boundaries_ms):
        boundaries = sorted({int(value) for value in (block_boundaries_ms or []) if value and value > 0})
        if not boundaries:
            return [list(items)]
        buckets = [[] for _ in range(len(boundaries) + 1)]
        for item in items:
            anchor = (item.start_ms + item.end_ms) / 2
            index = bisect.bisect_right(boundaries, anchor)
            buckets[index].append(item)
        return [bucket for bucket in buckets if bucket]

    @staticmethod
    def _remove_chunk_overlap(segments):
        clean = []
        for segment in segments:
            if clean and segment.start_ms < clean[-1].end_ms:
                segment = TranscriptionSegment(
                    start_ms=clean[-1].end_ms,
                    end_ms=max(clean[-1].end_ms + 1, segment.end_ms),
                    text=segment.text,
                    granularity=segment.granularity,
                )
            clean.append(segment)
        return clean

    @staticmethod
    def _group_words(words):
        cues = []
        current = []

        def joined(items):
            value = ''
            for item in items:
                token = item.text
                if not value or token[:1] in '.,!?;:)]}' or token.startswith("'"):
                    value += token
                else:
                    value += ' ' + token
            return value.strip()

        def flush():
            if not current:
                return
            cues.append(TranscriptionSegment(
                start_ms=current[0].start_ms,
                end_ms=current[-1].end_ms,
                text=joined(current),
                granularity='segment',
            ))
            current.clear()

        for word in words:
            if current and word.start_ms - current[-1].end_ms > 900:
                flush()
            current.append(word)
            text = joined(current)
            duration = current[-1].end_ms - current[0].start_ms
            if len(text) >= 42 or duration >= 4500 or (duration >= 1200 and text.endswith(('.', '!', '?'))):
                flush()
        flush()
        return cues


class TranslationService:
    LANGUAGE_NAMES = {
        'pt': 'português brasileiro',
        'en': 'inglês americano',
        'es': 'espanhol',
        'fr': 'francês',
        'it': 'italiano',
    }
    PROTECTED_BRAND_TERMS = (
        'Igreja Filadélfia',
        'Filadélfia',
    )

    def __init__(self, ai_service=None):
        self.ai_service = ai_service or get_ai_service()

    def translate_track(self, source_track: SubtitleTrack, target_language: str, model: str):
        reviewed_track = SubtitleTrack.objects.filter(
            job=source_track.job,
            language=target_language,
            human_reviewed=True,
        ).first()
        if reviewed_track:
            reviewed_track.translation_status = SubtitleTrack.TranslationStatus.SOURCE_CHANGED
            reviewed_track.save(update_fields=['translation_status', 'update_at'])
            return reviewed_track
        source_cues = list(source_track.cues.all())
        translated = []
        batch_size = settings.EXTERNAL_MEDIA_TRANSLATION_BATCH_SIZE
        for start in range(0, len(source_cues), batch_size):
            translated.extend(self._translate_batch(
                source_cues[start:start + batch_size],
                source_track.language,
                target_language,
                model,
            ))

        with transaction.atomic():
            track, _ = SubtitleTrack.objects.get_or_create(
                job=source_track.job,
                language=target_language,
                defaults={'is_source': False},
            )
            if track.human_reviewed:
                track.translation_status = SubtitleTrack.TranslationStatus.SOURCE_CHANGED
                track.save(update_fields=['translation_status', 'update_at'])
                return track
            hard_delete_track_cues(track)
            SubtitleCue.objects.bulk_create([
                SubtitleCue(
                    track=track,
                    cue_index=source.cue_index,
                    start_ms=source.start_ms,
                    end_ms=source.end_ms,
                    text=text,
                )
                for source, text in zip(source_cues, translated)
            ])
        return track

    def _translate_batch(self, cues, source_language, target_language, model):
        glossary = list(GlossaryTerm.objects.filter(
            source_language=source_language,
            target_language=target_language,
            is_active=True,
        ).values('source_text', 'translated_text'))
        payload = [{'cue_id': cue.cue_index, 'text': cue.text} for cue in cues]
        payload, protected_terms = self._inject_protected_terms(payload, glossary)
        prompt = json.dumps(
            {'glossary': glossary, 'protected_terms': protected_terms, 'cues': payload},
            ensure_ascii=False,
        )
        instructions = f"""Você é um tradutor e editor nativo especializado em sermões, anúncios de igreja,
ministérios evangélicos e conteúdo cristão de contexto carismático/pentecostal.

Traduza de {self.LANGUAGE_NAMES[source_language]} para {self.LANGUAGE_NAMES[target_language]}
contemporâneo, natural e idiomático.

OBJETIVO PRINCIPAL

O resultado deve soar como se tivesse sido originalmente escrito e falado por uma
igreja evangélica/carismática americana, e não como um texto traduzido do português.

Preserve integralmente o significado, a intenção, o tom pastoral e a mensagem do
original, mas não preserve estruturas do português quando elas soarem artificiais
em inglês.

Traduza a intenção e o sentido da fala, e não palavras ou estruturas individualmente.

NATURALIDADE E CONTEXTO CRISTÃO

Use vocabulário, construções e expressões naturalmente utilizadas por falantes
nativos de inglês americano em igrejas evangélicas/carismáticas.

Quando houver várias traduções semanticamente corretas, prefira aquela que um
falante nativo americano provavelmente usaria naquele contexto.

Exemplos de princípio de tradução:

- "vem estar com a gente" pode naturalmente se tornar "come join us";
- "expandir o Reino de Deus" pode se tornar "advance God's Kingdom";
- "orar pelos aniversariantes" pode se tornar "pray over those celebrating birthdays";
- expressões de convite devem soar calorosas e naturais, e não como traduções literais.

Estes exemplos demonstram o estilo desejado e não devem ser tratados como
substituições obrigatórias.

Evite:

- traduções palavra por palavra;
- estruturas que revelem sintaxe portuguesa;
- expressões gramaticalmente corretas, mas pouco naturais para um americano;
- linguagem excessivamente formal quando a fala original for casual;
- linguagem excessivamente acadêmica ou arcaica;
- adaptar desnecessariamente termos teológicos que já possuem uso estabelecido
  no contexto cristão americano.

CONTEXTO ENTRE BLOCOS

Os cues pertencem a uma fala contínua. Leia e interprete todos os cues recebidos
no lote como partes do mesmo discurso. Uma frase, ideia ou construção gramatical
pode começar em um cue e continuar no seguinte. Use os cues anteriores e posteriores
como contexto para compreender corretamente cada trecho. Não trate cada cue como
uma frase independente.

Apesar disso, preserve rigorosamente a correspondência entre os blocos: cada cue_id
de entrada deve gerar exatamente um cue_id de saída.

Não junte, divida, remova, reordene ou acrescente blocos. Não mova informação de um
cue para outro apenas para melhorar a escrita. A tradução deve continuar
semanticamente alinhada ao trecho correspondente.

CRITICAL FIDELITY RULE

Never invent, infer, complete, or add information that is not explicitly present
in the source text, even when doing so would make the translation sound smoother
or make a cue read better on its own.

Some cues may contain only the end or beginning of a sentence because subtitle
segmentation follows timestamps. This is expected.

If a cue contains only a sentence fragment, translate only that fragment.
Do not add new content to make the cue feel complete.

GLOSSÁRIO E TERMINOLOGIA

Priorize o glossário fornecido. Use traduções oficiais quando definidas pelo glossário
e respeite a terminologia estabelecida pela Igreja Filadélfia.

Quando o glossário fornecer uma orientação terminológica que permita flexibilidade
gramatical ou contextual, incorpore o termo da maneira mais natural possível na
frase em inglês. Não deixe uma substituição terminológica tornar a frase artificial
se a regra permitir adaptação contextual.

TERMOS PROTEGIDOS

Preserve nomes próprios, marcas e termos explicitamente protegidos. Qualquer item
listado em protected_terms ou qualquer token no formato __TERM_X__ deve ser mantido
EXATAMENTE igual. Nunca traduza, adapte, pluralize, flexione, reformule ou substitua
esses tokens.

REFERÊNCIAS BÍBLICAS E TEOLOGIA

Preserve o significado teológico do original. Use terminologia cristã naturalmente
reconhecida no inglês americano. Preserve referências bíblicas e não altere
deliberadamente seu significado. Não acrescente interpretações teológicas,
explicações ou informações que não estejam presentes no original.

FIDELIDADE

Naturalidade não significa liberdade para reescrever a mensagem. Não acrescente
informações, remova informações relevantes, intensifique ou enfraqueça afirmações,
altere doutrina ou intenção, invente explicações ou transforme a tradução em uma
paráfrase livre.

A tradução pode reorganizar a construção linguística dentro do mesmo cue quando
necessário para soar natural em inglês, desde que preserve o significado original.

PONTUAÇÃO DE LEGENDAS

Não adicione reticências ("..." ou "…"), travessões, hífens isolados ou hífens
duplicados ("--") para indicar continuidade, pausa ou conteúdo omitido. Se o cue
for apenas um fragmento, traduza somente o fragmento, sem usar essa pontuação para
fazê-lo parecer uma frase completa.

FORMATO DE SAÍDA

Para cada cue_id de entrada, devolva exatamente um item correspondente. Não devolva
timestamps. Responda SOMENTE JSON válido no formato:

{{"cues":[{{"cue_id":1,"text":"translated cue"}}]}}

Não inclua comentários, explicações, Markdown ou qualquer texto fora do JSON."""
        expected_ids = [cue.cue_index for cue in cues]
        for attempt in range(2):
            raw = self.ai_service.generate_text(
                prompt,
                instructions=instructions,
                model=model,
                max_output_tokens=max(1200, len(cues) * 100),
            )
            try:
                translated = self._parse_translated_cues(raw, expected_ids)
                restored = self._restore_protected_terms(translated, protected_terms)
                return [self._clean_translated_subtitle_text(text) for text in restored]
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                logger.warning('Resposta de tradução inválida; tentativa %s: %s', attempt + 1, exc)
        if len(cues) > 1:
            logger.warning(
                'Batch de tradução falhou para %s blocos; quebrando em lotes menores.',
                len(cues),
            )
            midpoint = len(cues) // 2
            if midpoint > 0:
                return (
                    self._translate_batch(cues[:midpoint], source_language, target_language, model)
                    + self._translate_batch(cues[midpoint:], source_language, target_language, model)
                )
        raise ExternalMediaError('A tradução não preservou todos os blocos de legenda.')

    @staticmethod
    def _strip_code_fence(value):
        value = value.strip()
        match = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', value, flags=re.DOTALL)
        return match.group(1) if match else value

    def _parse_translated_cues(self, raw, expected_ids):
        cleaned_raw = self._strip_code_fence(raw)
        if len(expected_ids) == 1:
            plain_text = self._plain_text_translation(cleaned_raw)
            if plain_text:
                return [plain_text]
        data = json.loads(self._extract_json_object(cleaned_raw))
        items = data['cues']
        if not isinstance(items, list):
            raise ValueError('Lista de cues inválida')
        translated_by_id = {}
        for item in items:
            cue_id = int(item['cue_id'])
            text = self._extract_translated_text(item)
            if not text:
                raise ValueError('Texto traduzido vazio')
            translated_by_id[cue_id] = text
        returned_ids = sorted(translated_by_id.keys())
        if returned_ids != sorted(expected_ids):
            raise ValueError('IDs não correspondem aos blocos esperados')
        return [translated_by_id[cue_id] for cue_id in expected_ids]

    @staticmethod
    def _plain_text_translation(value):
        value = value.strip()
        if not value or value.startswith('{') or value.startswith('['):
            return ''
        if re.search(r'\b(cue_id|translated_text|translation|content)\b', value):
            return ''
        return value

    @staticmethod
    def _extract_json_object(value):
        decoder = json.JSONDecoder()
        try:
            _, end = decoder.raw_decode(value)
            return value[:end]
        except json.JSONDecodeError:
            match = re.search(r'\{.*\}', value, flags=re.DOTALL)
            if match:
                return match.group(0)
            raise

    @staticmethod
    def _extract_translated_text(item):
        for key in ('text', 'translated_text', 'translation', 'content'):
            value = item.get(key)
            if value is None:
                continue
            if isinstance(value, str):
                cleaned = value.strip()
                if cleaned:
                    return cleaned
            if isinstance(value, list):
                parts = []
                for entry in value:
                    if isinstance(entry, str):
                        if entry.strip():
                            parts.append(entry.strip())
                    elif isinstance(entry, dict):
                        text = str(entry.get('text', '')).strip()
                        if text:
                            parts.append(text)
                cleaned = ' '.join(parts).strip()
                if cleaned:
                    return cleaned
        raise ValueError('Campo de texto traduzido ausente')

    @staticmethod
    def _clean_translated_subtitle_text(value):
        """Remove marcadores de continuação que não devem aparecer na legenda final."""
        text = re.sub(r'\s+', ' ', str(value or '')).strip()
        text = re.sub(r'\s*(?:\.{3,}|…)\s*', ' ', text)
        text = re.sub(r'\s*(?:--+|—|–)\s*', ' ', text)
        return re.sub(r'\s{2,}', ' ', text).strip()

    @classmethod
    def _inject_protected_terms(cls, payload, glossary):
        protected_sources = {
            item['source_text'].strip()
            for item in glossary
            if str(item.get('source_text', '')).strip()
            and str(item.get('translated_text', '')).strip()
            and str(item.get('source_text', '')).strip() == str(item.get('translated_text', '')).strip()
        }
        protected_sources.update(term for term in cls.PROTECTED_BRAND_TERMS if term)
        protected_sources = sorted(protected_sources, key=len, reverse=True)
        protected_terms = []
        token_map = {}
        for index, source_text in enumerate(protected_sources, start=1):
            token = f'__TERM_{index}__'
            protected_terms.append({'token': token, 'text': source_text})
            token_map[source_text] = token

        if not token_map:
            return payload, protected_terms

        protected_payload = []
        for item in payload:
            text = item['text']
            for source_text, token in token_map.items():
                text = text.replace(source_text, token)
            protected_payload.append({**item, 'text': text})
        return protected_payload, protected_terms

    @staticmethod
    def _restore_protected_terms(translated, protected_terms):
        if not protected_terms:
            return translated
        restored = []
        for text in translated:
            for item in protected_terms:
                text = text.replace(item['token'], item['text'])
            restored.append(text)
        return restored


class SubtitleService:
    @staticmethod
    def milliseconds_to_srt(value):
        hours, rest = divmod(value, 3_600_000)
        minutes, rest = divmod(rest, 60_000)
        seconds, milliseconds = divmod(rest, 1000)
        return f'{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}'

    @staticmethod
    def milliseconds_to_vtt(value):
        return SubtitleService.milliseconds_to_srt(value).replace(',', '.')

    @staticmethod
    def wrap_text(value, max_characters, max_lines):
        lines = [
            line
            for paragraph in value.splitlines() or ['']
            for line in (textwrap.wrap(paragraph, width=max_characters, break_long_words=False,
                                      break_on_hyphens=False) or [''])
        ]
        if len(lines) <= max_lines:
            return '\n'.join(lines)
        head = lines[:max_lines - 1]
        head.append(' '.join(lines[max_lines - 1:]))
        return '\n'.join(head)

    @staticmethod
    def _styled_text(text, style):
        return text.upper() if getattr(style, 'uppercase', False) else text

    def write_srt(self, track, path, style):
        blocks = []
        for index, cue in enumerate(sorted(track.cues.all(), key=lambda cue: (cue.start_ms, cue.end_ms, cue.cue_index)), start=1):
            text = self.wrap_text(self._styled_text(cue.text, style), style.max_characters, style.max_lines)
            blocks.append(
                f'{index}\n{self.milliseconds_to_srt(cue.start_ms)} --> '
                f'{self.milliseconds_to_srt(cue.end_ms)}\n{text}'
            )
        path.write_text('\n\n'.join(blocks) + '\n', encoding='utf-8')

    def write_vtt(self, track, path, style):
        blocks = ['WEBVTT']
        for cue in sorted(track.cues.all(), key=lambda cue: (cue.start_ms, cue.end_ms, cue.cue_index)):
            text = self.wrap_text(self._styled_text(cue.text, style), style.max_characters, style.max_lines)
            blocks.append(
                f'{self.milliseconds_to_vtt(cue.start_ms)} --> '
                f'{self.milliseconds_to_vtt(cue.end_ms)}\n{text}'
            )
        path.write_text('\n\n'.join(blocks) + '\n', encoding='utf-8')

    def write_ass(self, track, path, style, width=1920, height=1080):
        styles = self._ass_styles_for_role('Default', style, style.margin_bottom)
        header = self._ass_header(width, height, styles)
        rows = []
        for cue in track.cues.all():
            plain_text = self.wrap_text(self._styled_text(cue.text, style), style.max_characters, style.max_lines)
            text = self._ass_escape(plain_text).replace('\n', r'\N')
            rows.extend(self._ass_dialogue_rows(
                start_ms=cue.start_ms,
                end_ms=cue.end_ms,
                role='Default',
                style=style,
                text=text,
                prefix='',
                width=width,
                height=height,
                margin_bottom=style.margin_bottom,
                plain_text=plain_text,
            ))
        path.write_text(header + '\n'.join(rows) + '\n', encoding='utf-8-sig')

    def write_dual_ass(
        self,
        tracks,
        path,
        original_style,
        width=1920,
        height=1080,
        source_language='pt',
        translated_style=None,
    ):
        ordered_tracks = self._ordered_dual_tracks(tracks, source_language)
        translated_style = translated_style or original_style
        if len(ordered_tracks) < 2:
            self.write_ass(ordered_tracks[0], path, original_style, width, height)
            return
        original_margin, translated_margin = self._dual_style_margins(original_style, translated_style)
        styles = [
            *self._ass_styles_for_role('Original', original_style, original_margin),
            *self._ass_styles_for_role('Translated', translated_style, translated_margin),
        ]
        header = self._ass_header(width, height, styles)
        rows = []
        # Uma legenda bilíngue é sempre um par. O cue original é a referência de
        # tempo para os dois idiomas, evitando que cada idioma seja repartido em
        # intervalos diferentes quando um deles tem mais caracteres.
        original_cues = {
            cue.cue_index: cue for cue in ordered_tracks[0].cues.all()
        }
        translated_cues = {
            cue.cue_index: cue for cue in ordered_tracks[1].cues.all()
        }
        for cue_index in dict.fromkeys([*original_cues, *translated_cues]):
            original_cue = original_cues.get(cue_index)
            translated_cue = translated_cues.get(cue_index)
            reference_cue = original_cue or translated_cue
            paired_rows = (
                (original_cue, 'Original', original_style, original_margin),
                (translated_cue, 'Translated', translated_style, translated_margin),
            )
            for cue, role, style, role_margin in paired_rows:
                if cue is None:
                    continue
                plain_text = self._single_line_text(self._styled_text(cue.text, style))
                text = self._ass_escape(plain_text)
                rows.extend(self._ass_dialogue_rows(
                    start_ms=reference_cue.start_ms,
                    end_ms=reference_cue.end_ms,
                    role=role,
                    style=style,
                    text=text,
                    prefix=r'{\q2}',
                    width=width,
                    height=height,
                    margin_bottom=role_margin,
                    plain_text=plain_text,
                ))
        path.write_text(header + '\n'.join(rows) + '\n', encoding='utf-8-sig')

    def _ass_header(self, width, height, styles):
        style_lines = '\n'.join(styles)
        return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{style_lines}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    @classmethod
    def _ass_styles_for_role(cls, role, style, margin_bottom):
        styles = [cls._ass_style_line(role, style, margin_bottom, kind='main')]
        if cls._needs_shadow_layer(style):
            styles.append(cls._ass_style_line(f'{role}Shadow', style, margin_bottom, kind='shadow'))
        if cls._needs_dedicated_background_layer(style):
            styles.append(cls._ass_style_line(f'{role}BG', style, margin_bottom, kind='background'))
        if getattr(style, 'caption_glow', None):
            styles.append(cls._ass_style_line(f'{role}Glow', style, margin_bottom, kind='shadow'))
        return styles

    @staticmethod
    def _role_layer_base(role):
        # libass faz anti-colisão só dentro do mesmo layer. Legendas duplas usam margens
        # independentes e podem ficar visualmente próximas; separar os layers evita que
        # o render empurre a tradução para cima com espaçamento "padrão".
        if role == 'Translated':
            return 10
        return 0

    @classmethod
    def _ass_dialogue_rows(
        cls,
        start_ms,
        end_ms,
        role,
        style,
        text,
        prefix='',
        width=0,
        height=0,
        margin_bottom=None,
        plain_text=None,
    ):
        start = cls._ass_time(start_ms)
        end = cls._ass_time(end_ms)
        position_prefix = ''
        if width > 0 and height > 0 and margin_bottom is not None:
            position_prefix = cls._ass_position_override(style, margin_bottom, width, height)
        scale = cls._fit_horizontal_scale(plain_text, style, width) if plain_text is not None else 100
        fit_prefix = f'{{\\fscx{scale:.2f}}}' if scale < 100 else ''
        full_prefix = f'{prefix}{position_prefix}{fit_prefix}'
        rows = []
        layer = cls._role_layer_base(role)
        dedicated_background = cls._needs_dedicated_background_layer(style)
        if dedicated_background:
            bg_override = cls._ass_background_layer_override(style)
            rows.append(
                f'Dialogue: {layer},{start},{end},{role}BG,,0,0,0,,{full_prefix}{bg_override}{text}'
            )
            layer += 1
        if glow := getattr(style, 'caption_glow', None):
            for left, right, override in cls._caption_glow_events(start_ms, end_ms, style, glow):
                rows.append(
                    f'Dialogue: {layer},{cls._ass_time(left)},{cls._ass_time(right)},'
                    f'{role}Glow,,0,0,0,,{full_prefix}{override}{text}'
                )
            layer += 1
        if cls._needs_shadow_layer(style):
            # A sombra tem que ficar SEMPRE entre o fundo (se houver) e o texto principal —
            # senão a caixa de fundo é desenhada por cima e "engole" a sombra por completo.
            for shadow_override in cls._shadow_layer_overrides(style):
                rows.append(
                    f'Dialogue: {layer},{start},{end},{role}Shadow,,0,0,0,,{full_prefix}{shadow_override}{text}'
                )
            layer += 1
        if dedicated_background:
            rows.append(
                f'Dialogue: {layer},{start},{end},{role},,0,0,0,,{full_prefix}{text}'
            )
            return rows
        background_override = cls._ass_background_override(style)
        rows.append(
            f'Dialogue: {layer},{start},{end},{role},,0,0,0,,{full_prefix}{background_override}{text}'
        )
        return rows

    @classmethod
    def _caption_glow_events(cls, start_ms, end_ms, style, glow):
        color = glow['glow_color'].lstrip('#')
        bgr = f'&H{color[4:6]}{color[2:4]}{color[:2]}&'
        opacity = glow['glow_opacity'] * getattr(style, 'primary_opacity', 100) / 100
        radius = glow['glow_radius']
        period = glow['glow_period_ms']
        half = period // 2

        def alpha_tags(value):
            alpha = cls._ass_alpha_from_opacity(value)
            return f'\\1a&H{alpha}&\\3a&H{alpha}&'

        def opacity_at(time_ms):
            phase = time_ms % period
            pulse = phase / half if phase < half else (period - phase) / (period - half)
            return opacity * (.35 + .65 * pulse)

        left = start_ms
        while left < end_ms:
            phase = left % period
            until_boundary = half - phase if phase < half else period - phase
            right = min(end_ms, left + until_boundary)
            base = (f'\\1c{bgr}\\3c{bgr}\\bord{radius / 8:g}'
                    f'\\blur{radius / 2:g}\\shad0{alpha_tags(opacity_at(left))}')
            transition = f'\\t(0,{right - left},{alpha_tags(opacity_at(right))})'
            yield left, right, f'{{{base}{transition}}}'
            left = right

    @staticmethod
    @lru_cache(maxsize=128)
    def _measurement_font(font_name, font_weight, font_size, face_id=None):
        """Use the same bundled fonts as libass; fall back to fontconfig's match."""
        if face_id:
            from .text_library import font_bytes
            return ImageFont.truetype(BytesIO(font_bytes(face_id)), font_size)
        font_dir = Path(settings.BASE_DIR) / 'static' / 'fonts' / 'subtitles'
        name = str(font_name or 'Arial')
        if name.lower() == 'montserrat':
            suffix = 'Bold' if font_weight >= 600 else 'Regular'
            candidates = [font_dir / f'Montserrat-{suffix}.ttf']
        else:
            candidates = []
        try:
            result = subprocess.run(
                ['fc-match', '-f', '%{file}', f'{name}:style={"Bold" if font_weight >= 600 else "Regular"}'],
                capture_output=True, text=True, timeout=2, check=False,
            )
            if result.returncode == 0 and result.stdout.strip():
                candidates.append(Path(result.stdout.strip()))
        except (OSError, subprocess.SubprocessError):
            pass
        candidates.append(font_dir / ('Montserrat-Bold.ttf' if font_weight >= 600 else 'Montserrat-Regular.ttf'))
        for path in candidates:
            try:
                return ImageFont.truetype(str(path), max(1, font_size))
            except OSError:
                continue
        return None

    @staticmethod
    @lru_cache(maxsize=64)
    def preview_font_em_scale(font_name, font_weight, face_id=None):
        """Map ASS real-dimension font sizes to the browser's em box."""
        nominal_size = 1024
        font = SubtitleService._measurement_font(font_name, font_weight, nominal_size, face_id)
        if font is None:
            return 1
        try:
            with (BytesIO(font.font_bytes) if face_id else open(font.path, 'rb')) as face:
                # OpenType collections store the offset table for each face.
                if face.read(4) == b'ttcf':
                    face.seek(12 + 4 * font.index)
                    offset, = unpack('>I', face.read(4))
                    face.seek(offset + 4)
                count, = unpack('>H', face.read(2))
                face.read(6)
                tables = {}
                for _ in range(count):
                    tag, _, offset, _ = unpack('>4sIII', face.read(16))
                    tables[tag] = offset
                face.seek(tables[b'head'] + 18)
                units, = unpack('>H', face.read(2))
                face.seek(tables[b'OS/2'] + 74)
                ascent, descent = unpack('>hh', face.read(4))
                if units and ascent + descent > 0:
                    # libass uses the Windows ascent and descent for this face.
                    return units / (ascent + descent)
        except (OSError, KeyError, StructError):
            pass
        ascent, descent = font.getmetrics()
        return nominal_size / (ascent + descent) if ascent + descent > 0 else 1

    @classmethod
    def _fit_horizontal_scale(cls, text, style, width):
        if not text or width <= 80:
            return 100
        font = cls._measurement_font(
            str(getattr(style, 'font_name', 'Arial') or 'Arial'),
            int(getattr(style, 'font_weight', 700) or 700),
            max(1, int(getattr(style, 'font_size', 48) or 48)),
            (getattr(style, 'font_face', None) or {}).get('id'),
        )
        if font is None:
            return 100
        longest = max((font.getlength(line) for line in text.splitlines()), default=0)
        padding = 2 * max(0, int(getattr(style, 'background_padding_x', 0) or 0)) if getattr(style, 'background_enabled', False) else 0
        outline = max(0, int(getattr(style, 'outline_width', 0) or 0))
        shadow = max(0, int(getattr(style, 'shadow', 0) or 0)) + max(0, int(getattr(style, 'shadow_size', 0) or 0)) + max(0, int(getattr(style, 'shadow_blur', 0) or 0))
        available = max(1, width - 80 - 2 * (outline + shadow) - padding)
        return min(100, max(.01, 100 * available / longest)) if longest else 100

    @staticmethod
    def _needs_shadow_layer(style):
        # Sombra avançada (ângulo/distância/tamanho/desfoque) sempre em camada própria:
        # BorderStyle=4 substitui a sombra pela caixa, e o Style.Shadow do ASS só aceita
        # um deslocamento diagonal simples — sem ângulo, tamanho ou blur.
        opacity = max(0, min(100, int(getattr(style, 'shadow_opacity', 70) or 0)))
        if opacity <= 0:
            return False
        distance = max(0, int(getattr(style, 'shadow', 0) or 0))
        size = max(0, int(getattr(style, 'shadow_size', 0) or 0))
        blur = max(0, int(getattr(style, 'shadow_blur', 0) or 0))
        return distance > 0 or size > 0 or blur > 0

    @classmethod
    def _needs_dedicated_background_layer(cls, style):
        if not getattr(style, 'background_enabled', False):
            return False
        # Precisa de camada própria se a altura for reduzida (via \fscy) OU se houver
        # sombra — assim a sombra entra ENTRE a caixa e o texto, em vez de ficar embutida
        # no mesmo evento do texto (onde a caixa acabaria desenhada por cima dela).
        return (cls._needs_background_layer(style) or cls._needs_shadow_layer(style)
                or bool(getattr(style, 'caption_glow', None)))

    @staticmethod
    def _needs_background_layer(style):
        if not getattr(style, 'background_enabled', False):
            return False
        height_percent = max(40, min(100, int(getattr(style, 'background_height_percent', 100) or 100)))
        return height_percent < 100

    @staticmethod
    def _shadow_offset_xy(style):
        distance = max(0, float(getattr(style, 'shadow', 0) or 0))
        try:
            raw_angle = getattr(style, 'shadow_angle', 45)
            angle = 45 if raw_angle is None else int(raw_angle) % 360
        except (TypeError, ValueError):
            angle = 45
        # 0° = direita, 90° = baixo (eixo Y do ASS cresce para baixo).
        radians = math.radians(angle)
        dx = round(distance * math.cos(radians), 2)
        dy = round(distance * math.sin(radians), 2)
        return dx, dy

    @staticmethod
    def _format_ass_number(value):
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        text = f'{value:.2f}'.rstrip('0').rstrip('.')
        return text or '0'

    @staticmethod
    def _ass_style_line(name, style, margin_bottom, kind='main'):
        color = style.primary_color.lstrip('#').zfill(6)
        background = getattr(style, 'background_color', '#000000').lstrip('#').zfill(6)
        outline = style.outline_color.lstrip('#').zfill(6)
        primary_opacity = max(0, min(100, int(getattr(style, 'primary_opacity', 100) or 100)))
        primary_alpha_hex = SubtitleService._ass_alpha_from_opacity(primary_opacity)
        primary_color = f'&H{primary_alpha_hex}{color[4:6]}{color[2:4]}{color[0:2]}'
        outline_color = f'&H00{outline[4:6]}{outline[2:4]}{outline[0:2]}'
        shadow_opacity = max(0, min(100, int(getattr(style, 'shadow_opacity', 70) or 0)))
        shadow_alpha_hex = SubtitleService._ass_alpha_from_opacity(shadow_opacity)
        background_opacity = max(0, min(100, int(getattr(style, 'background_opacity', 70) or 0)))
        background_alpha_hex = SubtitleService._ass_alpha_from_opacity(background_opacity)
        background_enabled = bool(getattr(style, 'background_enabled', False))
        face = getattr(style, 'font_face', None)
        font_name = style.font_name
        font_weight = int(getattr(style, 'font_weight', 700) or 700)
        italic_flag = 0
        if face:
            from .caption_design import caption_font_family
            font_name = caption_font_family(face['id'])
            font_weight = face['weight']
            italic_flag = -1 if face['italic'] else 0
        bold_flag = -1 if font_weight >= 600 else 0
        ass_margin_v = SubtitleService._ass_margin_v(style, margin_bottom)

        if kind == 'shadow':
            # Camada fantasma: offsets/tamanho/blur vêm do override no Dialogue.
            back_colour = f'&H{shadow_alpha_hex}000000'
            return (
                f'Style: {name},{font_name},{style.font_size},&HFF000000,&H000000FF,'
                f'&HFF000000,{back_colour},{bold_flag},{italic_flag},0,0,100,100,0,0,1,'
                f'0,0,{SubtitleService._ass_alignment(style)},40,40,{ass_margin_v},1'
            )

        if kind == 'background':
            # Camada só da caixa (BS=4); texto invisível; altura controlada via \fscy no override.
            back_colour = f'&H{background_alpha_hex}{background[4:6]}{background[2:4]}{background[0:2]}'
            return (
                f'Style: {name},{font_name},{style.font_size},&HFF000000,&H000000FF,'
                f'&HFF000000,{back_colour},{bold_flag},{italic_flag},0,0,100,100,0,0,4,'
                f'0,0,{SubtitleService._ass_alignment(style)},40,40,{ass_margin_v},1'
            )

        # kind == main — sombra fica na camada Shadow quando ativa.
        style_shadow = 0
        if background_enabled and SubtitleService._needs_dedicated_background_layer(style):
            border_style = 1
            back_colour = f'&HFF000000'
            effective_outline = style.outline_width
        elif background_enabled:
            # BorderStyle=4: uma caixa por evento (evita soma de alpha do BS=3 em multilinha).
            border_style = 4
            back_colour = f'&H{background_alpha_hex}{background[4:6]}{background[2:4]}{background[0:2]}'
            effective_outline = style.outline_width
        else:
            border_style = 1
            back_colour = f'&HFF000000'
            effective_outline = style.outline_width

        return (
            f'Style: {name},{font_name},{style.font_size},{primary_color},&H000000FF,'
            f'{outline_color},{back_colour},{bold_flag},{italic_flag},0,0,100,100,0,0,{border_style},'
            f'{effective_outline},{style_shadow},{SubtitleService._ass_alignment(style)},40,40,{ass_margin_v},1'
        )

    @staticmethod
    def _ass_margin_v(style, margin_bottom):
        # BorderStyle=4 desenha a caixa de fundo com padding via \yshad (ver
        # _ass_background_override), mas esse padding NÃO desloca o texto nem entra no
        # cálculo de alinhamento/margem do libass. Inflamos o MarginV para a borda da
        # caixa terminar no margin_bottom configurado, batendo com o preview.
        if not getattr(style, 'background_enabled', False):
            return margin_bottom
        alignment = SubtitleService._ass_alignment(style)
        if 4 <= alignment <= 6:
            return margin_bottom
        pad_y = max(0, int(getattr(style, 'background_padding_y', 0) or 0))
        return margin_bottom + pad_y

    @staticmethod
    def _ass_position_override(style, margin_bottom, width, height):
        # \pos fixa o ponto de ancoragem em pixels do preset — espelha o preview CSS
        # (bottom = margin_bottom + padding_y para o texto; caixa desce via padding).
        alignment = SubtitleService._ass_alignment(style)
        margin_v = SubtitleService._ass_margin_v(style, margin_bottom)
        side_margin = 40
        column = alignment % 3 or 3
        row = (alignment - 1) // 3
        if column == 1:
            x = side_margin
        elif column == 2:
            x = width // 2
        else:
            x = max(side_margin, width - side_margin)
        if row == 0:
            y = max(0, height - margin_v)
        elif row == 1:
            y = height // 2
        else:
            y = margin_v
        return f'{{\\an{alignment}\\pos({x},{y})}}'

    @staticmethod
    def _ass_background_override(style):
        if not getattr(style, 'background_enabled', False):
            return ''
        if SubtitleService._needs_dedicated_background_layer(style):
            return ''
        background = getattr(style, 'background_color', '#000000').lstrip('#').zfill(6)
        background_opacity = max(0, min(100, int(getattr(style, 'background_opacity', 70) or 0)))
        alpha_hex = SubtitleService._ass_alpha_from_opacity(background_opacity)
        box_color = f'{background[4:6]}{background[2:4]}{background[0:2]}'
        pad_x = max(0, int(getattr(style, 'background_padding_x', 14) or 0))
        pad_y = max(0, int(getattr(style, 'background_padding_y', 8) or 0))
        return f'{{\\4c&H{box_color}&\\4a&H{alpha_hex}&\\xshad{pad_x}\\yshad{pad_y}}}'

    @staticmethod
    def _ass_background_layer_override(style):
        background = getattr(style, 'background_color', '#000000').lstrip('#').zfill(6)
        background_opacity = max(0, min(100, int(getattr(style, 'background_opacity', 70) or 0)))
        alpha_hex = SubtitleService._ass_alpha_from_opacity(background_opacity)
        box_color = f'{background[4:6]}{background[2:4]}{background[0:2]}'
        pad_x = max(0, int(getattr(style, 'background_padding_x', 14) or 0))
        pad_y = max(0, int(getattr(style, 'background_padding_y', 8) or 0))
        height_percent = max(40, min(100, int(getattr(style, 'background_height_percent', 100) or 100)))
        # Texto invisível + escala vertical da caixa (libass não encolhe BS=4 abaixo da fonte
        # só com yshad negativo; \fscy na camada BG permite faixa mais baixa que o texto).
        return (
            f'{{\\1a&HFF&\\3a&HFF&\\4c&H{box_color}&\\4a&H{alpha_hex}&'
            f'\\fscy{height_percent}\\xshad{pad_x}\\yshad{pad_y}}}'
        )

    @staticmethod
    def _shadow_layer_overrides(style):
        # libass desenha a sombra como glifo na cor primária (\1c/\1a), NÃO via BackColour
        # (\4c/\4a com \1a&HFF& no texto principal — essa combinação fica invisível).
        # Empilhamos cópias nítidas do glifo preto, cada uma um pouco mais longe no mesmo
        # ângulo, espelhando os múltiplos `text-shadow` do preview (version_form.html).
        opacity = max(0, min(100, int(getattr(style, 'shadow_opacity', 70) or 0)))
        alpha_hex = SubtitleService._ass_alpha_from_opacity(opacity)
        dx, dy = SubtitleService._shadow_offset_xy(style)
        blur = max(0, int(getattr(style, 'shadow_blur', 0) or 0))
        blur_tag = f'\\blur{blur}' if blur > 0 else ''
        size = max(0, int(getattr(style, 'shadow_size', 0) or 0))
        steps = min(4, max(1, round(size / 3))) if size > 0 else 0
        overrides = []
        for index in range(steps + 1):
            growth = 1 + ((index / steps) * (size * 0.04)) if steps else 1
            step_dx = SubtitleService._format_ass_number(round(dx * growth, 2))
            step_dy = SubtitleService._format_ass_number(round(dy * growth, 2))
            overrides.append(
                f'{{\\1c&H000000&\\1a&H{alpha_hex}&\\3a&HFF&\\bord0{blur_tag}'
                f'\\xshad{step_dx}\\yshad{step_dy}}}'
            )
        return overrides

    @staticmethod
    def _ass_alpha_from_opacity(opacity):
        return format(round((100 - opacity) * 255 / 100), '02X')

    @staticmethod
    def _ass_alignment(style):
        try:
            alignment = int(getattr(style, 'alignment', 2) or 2)
        except (TypeError, ValueError):
            return 2
        return alignment if 1 <= alignment <= 9 else 2

    @classmethod
    def _dual_style_margins(cls, original_style, translated_style):
        # A margem mais baixa continua sendo a âncora escolhida pelo usuário. A outra
        # legenda é limitada a um empilhamento compacto acima dela: sem isso, duas
        # margens válidas porém distantes (por exemplo 30px e 121px) viram um vão
        # visual muito maior no libass do que no preview.
        original_margin = max(0, int(getattr(original_style, 'margin_bottom', 60) or 0))
        translated_margin = max(0, int(getattr(translated_style, 'margin_bottom', 60) or 0))
        original_alignment = cls._ass_alignment(original_style)
        translated_alignment = cls._ass_alignment(translated_style)
        if original_alignment <= 3 and translated_alignment <= 3:
            if original_margin <= translated_margin:
                compact_translated_margin = original_margin + cls._subtitle_stack_gap(
                    translated_style, original_style,
                )
                translated_margin = min(translated_margin, compact_translated_margin)
            else:
                compact_original_margin = translated_margin + cls._subtitle_stack_gap(
                    original_style, translated_style,
                )
                original_margin = min(original_margin, compact_original_margin)
        return original_margin, translated_margin

    @staticmethod
    def _subtitle_stack_gap(original_style, translated_style):
        font_size = max(
            int(getattr(original_style, 'font_size', 48) or 48),
            int(getattr(translated_style, 'font_size', 48) or 48),
        )
        outline = max(
            int(getattr(original_style, 'outline_width', 0) or 0),
            int(getattr(translated_style, 'outline_width', 0) or 0),
        )
        shadow = max(
            int(getattr(original_style, 'shadow', 0) or 0)
            + int(getattr(original_style, 'shadow_size', 0) or 0)
            + int(getattr(original_style, 'shadow_blur', 0) or 0),
            int(getattr(translated_style, 'shadow', 0) or 0)
            + int(getattr(translated_style, 'shadow_size', 0) or 0)
            + int(getattr(translated_style, 'shadow_blur', 0) or 0),
        )
        # A caixa (BorderStyle=4) da legenda traduzida (a de baixo, âncora fixa) se estende
        # `padding_y` para CIMA e para BAIXO do próprio texto sem mover seu MarginV (ver
        # _ass_margin_v). Altura do fundo < 100% reduz a caixa via \fscy na camada BG.
        height_percent = max(
            40,
            min(100, int(getattr(translated_style, 'background_height_percent', 100) or 100)),
        ) if getattr(translated_style, 'background_enabled', False) else 100
        translated_padding = (
            int(getattr(translated_style, 'background_padding_y', 0) or 0) * 2
            if getattr(translated_style, 'background_enabled', False) else 0
        )
        box_height = math.ceil(font_size * 1.0 * (height_percent / 100))
        return box_height + outline + shadow + translated_padding + 8

    @staticmethod
    def _ass_escape(text):
        return text.replace('\\', r'\\').replace('{', r'\{').replace('}', r'\}')

    @staticmethod
    def _single_line_text(text):
        return re.sub(r'\s+', ' ', str(text or '').replace('\n', ' ')).strip()

    @classmethod
    def _split_dual_text_chunks(cls, text, max_characters):
        # Legendas duplas ficam em uma linha empilhada; quando passam do limite do estilo,
        # quebramos em vários trechos (palavra inteira) que viram legendas sequenciais com
        # tempo repartido — nunca omitimos texto com reticências.
        single_line = cls._single_line_text(text)
        limit = max(1, int(max_characters or 42))
        if len(single_line) <= limit:
            return [single_line]
        chunks = textwrap.wrap(single_line, width=limit, break_long_words=False)
        return chunks or [single_line]

    @staticmethod
    def _split_cue_segments(start_ms, end_ms, chunks):
        if not chunks:
            return []
        if len(chunks) == 1:
            return [(start_ms, end_ms, chunks[0])]
        duration = max(1, end_ms - start_ms)
        total_chars = sum(len(chunk) for chunk in chunks)
        segments = []
        cursor = start_ms
        for index, chunk in enumerate(chunks):
            if index == len(chunks) - 1:
                segments.append((cursor, end_ms, chunk))
                continue
            chunk_duration = max(1, round(duration * len(chunk) / total_chars))
            segment_end = min(end_ms - 1, cursor + chunk_duration)
            if segment_end <= cursor:
                segment_end = cursor + 1
            segments.append((cursor, segment_end, chunk))
            cursor = segment_end
        return segments

    @staticmethod
    def _ordered_dual_tracks(tracks, source_language):
        return sorted(
            list(tracks),
            key=lambda track: (0 if track.language == source_language else 1, track.language),
        )

    @staticmethod
    def _ass_time(value):
        hours, rest = divmod(value, 3_600_000)
        minutes, rest = divmod(rest, 60_000)
        seconds, milliseconds = divmod(rest, 1000)
        return f'{hours}:{minutes:02d}:{seconds:02d}.{milliseconds // 10:02d}'


class RenderService:
    def __init__(self, runner=None, subtitle_service=None):
        self.runner = runner or FFmpegRunner()
        self.subtitle_service = subtitle_service or SubtitleService()

    def render(self, video_path, track, output_path, preset, style, workdir):
        return self.render_tracks(video_path, [track], output_path, preset, style, workdir)

    @staticmethod
    def ass_play_res(preset, metadata):
        # PlayRes must match the frame size when ffmpeg burns subtitles, not necessarily
        # the probed source dimensions (scale/crop may run first in the filter chain).
        if preset.width and preset.height:
            return preset.width, preset.height
        return metadata.width or 1920, metadata.height or 1080

    def render_tracks(
        self,
        video_path,
        tracks,
        output_path,
        preset,
        style,
        workdir,
        source_language='pt',
        translated_style=None,
        *, stream_target=None,
    ):
        metadata = self.probe_video(video_path)
        width, height = self.ass_play_res(preset, metadata)
        tracks = list(tracks)
        suffix = '_'.join(track.language for track in tracks)
        ass_path = workdir / f'{suffix}.ass'
        if len(tracks) > 1:
            self.subtitle_service.write_dual_ass(
                tracks,
                ass_path,
                style,
                width,
                height,
                source_language,
                translated_style,
            )
        else:
            self.subtitle_service.write_ass(tracks[0], ass_path, style, width, height)
        escaped_ass_path = str(ass_path).replace('\\', r'\\').replace(':', r'\:').replace("'", r"\'")
        from .caption_design import caption_fonts_dir
        fonts_dir = caption_fonts_dir(self.subtitle_fonts_dir(), workdir, style, translated_style if len(tracks) > 1 else None)
        filters = self.build_video_filters(preset, escaped_ass_path, metadata, fonts_dir=fonts_dir)
        command = [
            settings.FFMPEG_BINARY, '-y', '-i', FFmpegRunner.input_arg(video_path), '-vf', ','.join(filters),
            '-c:v', preset.video_codec,
        ]
        if preset.video_codec == 'libx264' and settings.EXTERNAL_MEDIA_RENDER_PRESET:
            command.extend(['-preset', settings.EXTERNAL_MEDIA_RENDER_PRESET])
        command.extend([
            '-crf', str(preset.video_crf),
            '-pix_fmt', 'yuv420p',
            '-colorspace', 'bt709',
            '-color_primaries', 'bt709',
            '-color_trc', 'bt709',
            '-c:a', preset.audio_codec,
            '-movflags', '+faststart',
        ])
        command.extend(str(arg) for arg in preset.extra_ffmpeg_args)
        command.append(str(output_path))

        if stream_target:
            from .video_stream_output import encode_mp4
            storage, name = stream_target
            return encode_mp4(command, storage=storage, name=name)
        try:
            self.runner.run(command)
        except ExternalMediaError:
            if preset.audio_codec != 'copy':
                raise
            logger.warning('Falha ao copiar audio; tentando renderizar novamente com AAC.')
            fallback_command = list(command)
            audio_codec_index = fallback_command.index('-c:a') + 1
            fallback_command[audio_codec_index] = 'aac'
            self.runner.run(fallback_command)

    def probe_video(self, video_path):
        try:
            output = self.runner.run([
                settings.FFPROBE_BINARY, '-v', 'error', '-select_streams', 'v:0',
                '-show_entries', 'stream=width,height,color_space,color_transfer,color_primaries',
                '-of', 'json', FFmpegRunner.input_arg(video_path),
            ])
            data = json.loads(output or '{}')
            stream = (data.get('streams') or [{}])[0]
            return VideoMetadata.from_stream(stream)
        except (ExternalMediaError, json.JSONDecodeError, IndexError, TypeError):
            logger.warning('Nao foi possivel identificar o perfil de cor do video; usando SDR padrao.')
            return VideoMetadata()

    @staticmethod
    def subtitle_fonts_dir():
        return Path(settings.BASE_DIR) / 'static' / 'fonts' / 'subtitles'

    @staticmethod
    def hdr_to_sdr_filters(metadata):
        """Convert phone HLG/PQ footage to SDR without crushing midtones."""
        matrix = metadata.color_space or 'bt2020nc'
        transfer = metadata.color_transfer or 'arib-std-b67'
        primaries = metadata.color_primaries or 'bt2020'
        return [
            f'zscale=matrixin={matrix}:transferin={transfer}:primariesin={primaries}:transfer=linear:npl=1000',
            'format=gbrpf32le',
            # Mobius leaves the ordinary tonal range intact and compresses
            # highlights only after its knee. Hable made indoor HLG footage
            # visibly darker than the browser/source preview.
            'tonemap=tonemap=mobius:param=0.30:desat=0',
            'zscale=transfer=bt709:primaries=bt709:matrix=bt709',
            'format=yuv420p',
        ]

    @staticmethod
    def build_video_filters(preset, escaped_ass_path, metadata, *, fonts_dir=None):
        filters = []
        if metadata.is_hdr:
            filters.extend(RenderService.hdr_to_sdr_filters(metadata))
        if preset.width and preset.height:
            filters.extend([
                f'scale={preset.width}:{preset.height}:force_original_aspect_ratio=increase:flags=lanczos',
                f'crop={preset.width}:{preset.height}:(iw-ow)/2:(ih-oh)/2',
            ])
        fonts_dir = fonts_dir or RenderService.subtitle_fonts_dir()
        if fonts_dir.is_dir() and any(fonts_dir.glob('*.[ot]tf')):
            escaped_fonts_dir = str(fonts_dir).replace('\\', r'\\').replace(':', r'\:').replace("'", r"\'")
            ass_filter = f"ass='{escaped_ass_path}':fontsdir='{escaped_fonts_dir}'"
        else:
            ass_filter = f"ass='{escaped_ass_path}'"
        filters.extend([
            ass_filter,
            'format=yuv420p',
        ])
        return filters


class StorageService:
    @staticmethod
    def input(field_file):
        return media_input_factory(field_file)

    def ffmpeg_input(self, field_file):
        return self.input(field_file).get_ffmpeg_input()

    def copy_to_local(self, field_file, destination, *, purpose='explicit-fallback'):
        return self.input(field_file).materialize(destination, purpose=purpose)

    def stage_temporary(self, source_path, namespace):
        """Upload a scratch output and return a signed FFmpeg input plus its key."""
        source_path = Path(source_path)
        if not settings.USE_S3:
            return source_path, None
        storage = storages['external_media']
        suffix = source_path.suffix.lower() or '.mp4'
        name = f'external_media/tmp/{namespace}/{uuid.uuid4().hex}{suffix}'
        size = source_path.stat().st_size
        with source_path.open('rb') as source:
            stored_name = storage.save(name, File(source))
        reference = StoredMediaFile(storage=storage, name=stored_name, size=size)
        try:
            staged_input = self.input(reference).get_ffmpeg_input()
        except Exception:
            storage.delete(stored_name)
            raise
        source_path.unlink()
        logger.info(
            'media_temporary_staged storage_name=%s output_bytes=%s',
            stored_name,
            size,
        )
        return staged_input, stored_name

    @staticmethod
    def delete_temporary(name):
        if not name:
            return
        try:
            storages['external_media'].delete(name)
        except Exception:
            logger.exception('media_temporary_delete_failed storage_name=%s', name)

    @contextmanager
    def staged_processing_input(self, source_path, namespace, *, retain_temporary=False):
        """Bound local peak usage to the next output when S3 streaming is active."""
        if isinstance(source_path, RemoteMediaSource) or not settings.USE_S3:
            yield source_path
            return
        staged, temporary_name = self.stage_temporary(source_path, namespace)
        try:
            yield staged
        finally:
            if not retain_temporary:
                self.delete_temporary(temporary_name)

    @contextmanager
    def streamed_video(self, namespace, render):
        """Register the completed private upload for cleanup even when validation fails."""
        storage = storages['external_media']
        name = f'external_media/tmp/{namespace}/{uuid.uuid4().hex}.mp4'
        size = render(storage, name)
        try:
            reference = StoredMediaFile(storage=storage, name=name, size=size)
            yield self.input(reference).get_ffmpeg_input()
        finally:
            self.delete_temporary(name)

    @transaction.atomic
    def save_asset(self, job, kind, language, source_path, filename):
        asset = MediaAsset.objects.select_for_update().filter(job=job, kind=kind, language=language).first()
        if not asset:
            asset = MediaAsset(job=job, kind=kind, language=language)
        asset.content_file = None
        if isinstance(source_path, RemoteMediaSource):
            asset.file_size = source_path.size_bytes or asset.file.storage.size(source_path.storage_name)
            replace_file_safely(
                asset, 'file', source_path, filename, ('file_size', 'content_file', 'update_at'), server_side=True,
            )
        elif asset.pk:
            asset.file_size = source_path.stat().st_size
            replace_file_safely(asset, 'file', source_path, filename, ('file_size', 'update_at'))
        else:
            asset.file_size = source_path.stat().st_size
            with source_path.open('rb') as source:
                asset.file.save(filename, File(source), save=False)
            asset.save()
        if kind == MediaAsset.Kind.VIDEO:
            from website.services.content_deliveries import index_render_file
            try:
                index_render_file(asset, source_path)
            except Exception:
                if isinstance(source_path, RemoteMediaSource):
                    asset.file.storage.delete(asset.file.name)
                raise
        return asset

    @transaction.atomic
    def save_asset_from_field(self, job, kind, language, source_field, filename):
        """Stream a storage object into an asset without a worker-disk copy."""
        asset = MediaAsset.objects.select_for_update().filter(job=job, kind=kind, language=language).first()
        if not asset:
            asset = MediaAsset(job=job, kind=kind, language=language)
        old_name = asset.file.name if asset.pk and asset.file else ''
        asset.content_file = None
        asset.file_size = int(getattr(source_field, 'size', 0) or 0)
        with source_field.open('rb') as source:
            asset.file.save(filename, File(source), save=False)
        asset.save()
        if old_name and old_name != asset.file.name:
            from website.services.content_deliveries import is_retained_file
            if not is_retained_file(old_name):
                asset.file.storage.delete(old_name)
        if kind == MediaAsset.Kind.VIDEO:
            from website.services.content_deliveries import index_render_file
            index_render_file(asset)
        return asset


class TemplateService:
    """Reads the immutable template snapshot attached to a project."""

    @staticmethod
    def enabled_plugins(project):
        # This AI suggestion is no longer part of the editing workflow. Ignore
        # capability snapshots made before it was removed from templates.
        return [
            plugin for plugin in EffectiveCapabilities.resolve(project)
            if plugin.code != MediaTemplatePlugin.Code.OFF_CONTEXT_DETECTION
        ]


class ProjectService:
    STEP_SEQUENCE = (
        'upload',
        'assembly',
        MediaTemplatePlugin.Code.AUTO_TRACKING,
        MediaTemplatePlugin.Code.OFF_CONTEXT_DETECTION,
        MediaTemplatePlugin.Code.SILENCE_REMOVAL,
        MediaTemplatePlugin.Code.FILLER_REMOVAL,
        'dialogue_processing',
        'audio_noise_cleanup',
        MediaTemplatePlugin.Code.SUBTITLE_PT,
        MediaTemplatePlugin.Code.TRANSLATION_EN,
        MediaTemplatePlugin.Code.LUT,
        MediaTemplatePlugin.Code.MUSIC,
        MediaTemplatePlugin.Code.BROLL,
        'audio_mixing',
        'audio_mastering',
        'render',
        'storage',
    )
    STEP_LABELS = {
        'upload': 'Uploads validados',
        'assembly': 'Montando blocos',
        'silence_removal': 'Cortando silêncio',
        'filler_removal': 'Removendo vícios de fala',
        'auto_tracking': 'Aplicando Auto Reframe',
        'off_context_detection': 'Detectando trechos fora de contexto',
        'lut': 'Aplicando LUT',
        'subtitle_pt': 'Gerando legenda PT',
        'translation_en': 'Traduzindo para inglês',
        'intro': 'Aplicando intro',
        'outro': 'Aplicando tela final',
        'music': 'Aplicando música',
        'broll': 'Posicionando B-rolls',
        'dialogue_processing': 'Tratando diálogo',
        'audio_noise_cleanup': 'Analisando ruído',
        'audio_mixing': 'Mixando áudio',
        'audio_mastering': 'Masterizando áudio',
        'render': 'Renderizando',
        'storage': 'Salvando arquivos',
    }

    @staticmethod
    def validate_uploads(project, *, file_exists=None, overlays=None):
        from .overlays import OverlayTimelineService

        file_exists = file_exists or ProjectService.file_exists
        counts = {}
        direct_count = 0
        pending_cameras = {}
        errors = []
        for item in project.block_media.all():
            if item.editor_only:
                continue
            owner = item.block or item.custom_block
            if not file_exists(item.file):
                errors.append(
                    f'{owner.name if owner else "Vídeo principal"}: o vídeo enviado não está mais disponível. Envie-o novamente.'
                )
                continue
            if item.camera_role == item.CameraRole.SECONDARY:
                if item.position == 0 and owner:
                    pending_cameras[(item.block_id, item.custom_block_id)] = owner.name
                continue
            counts[item.block_id] = counts.get(item.block_id, 0) + 1
            if not item.block_id and not item.custom_block_id:
                direct_count += 1
        for owner_name in pending_cameras.values():
            errors.append(f'{owner_name}: envie o vídeo principal para vincular a câmera extra.')
        if not project_editor_settings(project).blocks.exists():
            if not direct_count:
                errors.append('Envie o vídeo principal do projeto.')
        for block in project_editor_settings(project).blocks.all():
            count = counts.get(block.pk, 0)
            has_default = file_exists(block.default_video)
            if block.default_video and not has_default and not count:
                errors.append(
                    f'{block.name}: o vídeo padrão do template não está disponível. '
                    'Envie um vídeo para este bloco ou restaure o arquivo no template.'
                )
            effective_count = count or (1 if has_default else 0)
            minimum = block.min_occurrences if block.is_required else 0
            if effective_count < minimum and (block.pk, None) not in pending_cameras:
                if minimum == 1:
                    errors.append(f'{block.name}: envie o vídeo principal. Você pode enviar câmeras extras antes dele.')
                else:
                    errors.append(f'{block.name}: envie pelo menos {minimum} vídeos principais.')
            if block.max_occurrences > 0 and count > block.max_occurrences:
                errors.append(f'{block.name}: máximo de {block.max_occurrences} vídeo(s).')
        for overlay in overlays if overlays is not None else OverlayTimelineService.ensure_project_overlays(project):
            if not overlay.is_required and not OverlayTimelineService.has_renderable_content(
                overlay.overlay_type, overlay.content, overlay.image_file,
            ):
                continue
            try:
                OverlayTimelineService.validate_content(
                    overlay.overlay_type, overlay.content_schema, overlay.content, overlay.image_file,
                )
            except ValueError as exc:
                errors.append(f'{overlay.block.name if overlay.block else "Overlay"}: {exc}')
        for asset in project.broll_assets.all():
            if not asset.is_enabled:
                continue
            if not file_exists(asset.file):
                owner = asset.block or asset.custom_block
                errors.append(f'{owner.name if owner else "B-roll"}: o asset {asset.original_filename} não está disponível.')
        version = project_editor_settings(project)
        track = getattr(version, 'background_music', None)
        if track and track.audio_file and not file_exists(track.audio_file):
            errors.append(
                'A música de fundo do template não está disponível. '
                'Restaure ou substitua a música no cadastro do template.'
            )
        elif track and track.audio_file and ProjectService.file_size(track.audio_file) < 1024:
            errors.append(
                'A música de fundo do template está vazia ou inválida. '
                'Envie novamente um arquivo de áudio válido no template.'
            )
        elif version.music_file and not file_exists(version.music_file):
            errors.append(
                'O arquivo de música de fundo do template não está disponível. '
                'Restaure ou substitua a música no cadastro do template.'
            )
        elif version.music_file and ProjectService.file_size(version.music_file) < 1024:
            errors.append(
                'O arquivo de música de fundo do template está vazio ou inválido. '
                'Envie novamente um arquivo de áudio válido no template.'
            )
        selected_lut = version.color_lut.lut_file if version.color_lut_id else version.lut_file
        if selected_lut and not file_exists(selected_lut):
            errors.append(
                'O arquivo LUT do template não está disponível. Restaure ou substitua o arquivo no template.'
            )
        return errors

    @staticmethod
    def file_exists(field_file):
        if not field_file or not getattr(field_file, 'name', ''):
            return False
        try:
            return field_file.storage.exists(field_file.name)
        except OSError:
            return False

    @staticmethod
    def file_size(field_file):
        if not field_file or not getattr(field_file, 'name', ''):
            return 0
        try:
            return field_file.storage.size(field_file.name)
        except OSError:
            return 0

    def initialize_steps(self, project, plugins):
        codes = ['upload', 'assembly'] + [plugin.code for plugin in plugins] + ['render', 'storage']
        sequence = {code: index for index, code in enumerate(self.STEP_SEQUENCE)}
        codes.sort(key=lambda code: (sequence.get(code, len(sequence)), code))
        seen = set()
        active_codes = []
        for order, code in enumerate(codes, start=1):
            if code in seen:
                continue
            seen.add(code)
            active_codes.append(code)
            ProjectPipelineStep.objects.update_or_create(
                project=project,
                code=code,
                defaults={
                    'label': self.STEP_LABELS.get(code, code.replace('_', ' ').title()),
                    'order': order,
                    'status': ProjectPipelineStep.Status.PENDING,
                    'progress': 0,
                    'started_at': None,
                    'finished_at': None,
                    'message': '',
                },
            )
        project.pipeline_steps.exclude(code__in=active_codes).update(
            status=ProjectPipelineStep.Status.SKIPPED,
            progress=100,
            message='Etapa desativada na configuração atual.',
        )


class LUTService:
    @staticmethod
    def selected_file(version, enabled_codes):
        if MediaTemplatePlugin.Code.LUT not in enabled_codes:
            return None
        selected_lut = getattr(version, 'color_lut', None)
        if selected_lut and selected_lut.lut_file:
            return selected_lut.lut_file
        return version.lut_file if version.lut_file else None

    @staticmethod
    def with_intensity(lut_path, intensity, workdir):
        """Materialize a partial .cube LUT so FFmpeg needs only one image pass.

        Blending source and graded frames works visually, but at 4K it doubles
        the per-frame image work. Interpolating the cube table once preserves the
        requested intensity and lets FFmpeg use a single `lut3d` filter.
        """
        if not lut_path:
            return None
        try:
            percentage = min(100, max(0, int(intensity)))
        except (TypeError, ValueError):
            percentage = 50
        source = Path(lut_path)
        if percentage <= 0:
            return None
        if percentage >= 100 or source.suffix.lower() != '.cube':
            return source
        if not source.is_file():
            return source
        try:
            lines = source.read_text(encoding='utf-8-sig').splitlines()
            size = next(
                int(line.split()[1]) for line in lines
                if line.strip().upper().startswith('LUT_3D_SIZE ')
            )
            rows = []
            for index, line in enumerate(lines):
                values = line.strip().split()
                if len(values) != 3:
                    continue
                try:
                    rows.append((index, tuple(float(value) for value in values)))
                except ValueError:
                    continue
            if size < 2 or len(rows) != size ** 3:
                raise ValueError('Tabela LUT_3D inválida.')
            ratio = percentage / 100
            output = list(lines)
            for cube_index, (line_index, graded) in enumerate(rows):
                base = (
                    # .cube tables used by FFmpeg enumerate red first, then
                    # green, then blue (the same ordering used by our admin LUTs).
                    cube_index % size / (size - 1),
                    (cube_index // size) % size / (size - 1),
                    cube_index // (size * size) / (size - 1),
                )
                output[line_index] = ' '.join(
                    f'{original + (target - original) * ratio:.8f}'
                    for original, target in zip(base, graded)
                )
            generated = Path(workdir) / f'lut_intensity_{percentage}.cube'
            generated.write_text('\n'.join(output) + '\n', encoding='utf-8')
            return generated
        except (OSError, StopIteration, ValueError, IndexError, ZeroDivisionError):
            # Keep the established frame-blend path for exotic/invalid LUT files.
            logger.warning('Não foi possível preparar o LUT com intensidade; usando mistura compatível.', exc_info=True)
            return source


class IntroOutroService:
    @staticmethod
    def enabled_fields(version, enabled_codes):
        # Intro/outro are fixed template assets. Keep the optional argument for
        # callers of the legacy API, but do not require a plugin toggle.
        intro = version.intro_video if version.intro_enabled and version.intro_video else None
        outro = version.outro_video if version.outro_enabled and version.outro_video else None
        return intro, outro


class MusicService:
    @staticmethod
    def selected_tracks(version, timeline=None, configuration=None):
        """Resolve the revision playlist, preserving its editorial order.

        The returned dictionaries deliberately contain the file object instead
        of a storage path so callers can use their existing materialization
        strategy for local and remote storage alike.
        """
        timeline = timeline or {}
        requested = timeline.get('music_tracks')
        if isinstance(requested, list):
            ids = []
            requested_clips = []
            for index, item in enumerate(requested):
                track_id = (item or {}).get('track_id')
                if track_id != 'template':
                    try:
                        track_id = int(track_id)
                    except (TypeError, ValueError):
                        continue
                if track_id == 'template' or track_id > 0:
                    if track_id != 'template' and track_id not in ids:
                        ids.append(track_id)
                    try:
                        transition_duration_ms = int((item or {}).get('transition_duration_ms', 2000))
                    except (TypeError, ValueError):
                        transition_duration_ms = 2000
                    requested_clips.append({
                        'clip_id': str((item or {}).get('clip_id') or f'legacy-{index}'),
                        'track_id': track_id,
                        'transition': str((item or {}).get('transition') or 'CONSTANT_POWER').upper(),
                        'transition_duration_ms': max(0, min(10_000, transition_duration_ms)),
                        'start_ms': (item or {}).get('start_ms'),
                        'end_ms': (item or {}).get('end_ms'),
                        'source_in_ms': (item or {}).get('source_in_ms'),
                        'audio_transition': (item or {}).get('audio_transition'),
                        **({'layer': item['layer']} if item.get('layer') is not None else {}),
                        'volume': (item or {}).get('volume', 1),
                        **({'audio_effects': item['audio_effects']} if item.get('audio_effects') else {}),
                    })
            available = {
                item.pk: item for item in BackgroundMusicTrack.objects.filter(pk__in=ids).exclude(audio_file='')
            }
            resolved = []
            for clip in requested_clips:
                track = available.get(clip['track_id'])
                if clip['track_id'] == 'template':
                    field = MusicService.selected_file(version)
                    if field:
                        resolved.append({'id': None, 'name': '', 'file': field, **clip})
                elif track:
                    resolved.append({
                        'id': track.pk, 'name': track.name, 'file': track.audio_file,
                        **clip,
                    })
            if resolved and all(item.get('start_ms') is not None for item in resolved):
                if all('layer' in item for item in resolved):
                    resolved.sort(key=lambda item: (item['layer'], int(item['start_ms'])))
                else:
                    resolved.sort(key=lambda item: int(item['start_ms']))
            return resolved
        override_id = timeline.get('music_override_track_id') or (configuration or {}).get('music_override_track_id')
        override = BackgroundMusicTrack.objects.filter(pk=override_id).exclude(audio_file='').first() if override_id else None
        if override:
            return [{'id': override.pk, 'name': override.name, 'file': override.audio_file,
                     'transition': 'CONSTANT_POWER', 'transition_duration_ms': 2000}]
        field = MusicService.selected_file(version)
        return ([{'id': None, 'name': '', 'file': field, 'transition': 'CONSTANT_POWER', 'transition_duration_ms': 2000}]
                if field else [])

    @staticmethod
    def selected_file(version, enabled_codes=None):
        """Return the template track.

        Music is configured directly on a template version, unlike optional
        editorial plugins.  ``enabled_codes`` remains accepted for compatibility
        with existing callers, but must not suppress a selected track.
        """
        selected_music = getattr(version, 'background_music', None)
        if selected_music and selected_music.audio_file:
            return selected_music.audio_file
        return version.music_file if version.music_file else None


class VideoAssemblyService:
    """Normalizes every clip once, then concatenates without a second video encode."""

    def __init__(self, runner=None, storage=None):
        self.runner = runner or FFmpegRunner()
        self.storage = storage or StorageService()
        self.last_reframe_plans = []
        self.last_protected_ranges = []
        self.last_block_ranges = []

    def assemble(
        self, sources, output_path, preset, workdir, lut_path=None, lut_intensity=50, music_path=None,
        music_volume=0.15, auto_reframe_config=None, analysis_sources=None,
        reframe_plans=None, progress_callback=None, source_intervals=None, preflight=None,
        source_color_adjustments=None, format_framing=None,
    ):
        self.last_reframe_plans = []
        self.last_protected_ranges = []
        self.last_block_ranges = []
        source_items = [self._coerce_source(source) for source in sources]
        source_paths = [source.path for source in source_items]
        if (
            len(source_items) == 1
            and source_intervals is None
            and not lut_path
            and not music_path
            and not auto_reframe_config
            and not source_color_adjustments
            and not (preset.width and preset.height)
        ):
            if isinstance(source_paths[0], Path):
                shutil.copyfile(source_paths[0], output_path)
            else:
                self.runner.run([
                    settings.FFMPEG_BINARY, '-y', '-i', source_paths[0], '-c', 'copy',
                    '-movflags', '+faststart', str(output_path),
                ])
            return False
        width = preset.width or 1920
        height = preset.height or 1080
        normalized = []
        temporary_normalized = []
        used_auto_reframe = False
        prepared_lut_path = LUTService.with_intensity(lut_path, lut_intensity, workdir)
        lut_is_prepared = bool(prepared_lut_path and prepared_lut_path != Path(lut_path))
        analysis_source_items = [
            self._coerce_source(source) for source in (analysis_sources or source_items)
        ]
        analysis_sources = [source.path for source in analysis_source_items]
        reframe_plans = reframe_plans or []
        source_color_adjustments = source_color_adjustments or {}
        manual_source_indexes = {
            int(interval['source_index']) for interval in (source_intervals or [])
            if interval.get('manual_transform') or interval.get('restore_original')
            or (format_framing and interval.get('auto_reframe_plan'))
        }
        if manual_source_indexes:
            source_intervals = [
                {**interval, 'framing_width': width, 'framing_height': height,
                 'fit_contain': format_framing == 'contain'}
                if int(interval['source_index']) in manual_source_indexes else dict(interval)
                for interval in source_intervals
            ]
        if (
            not reframe_plans
            and auto_reframe_config
            and auto_reframe_config.get('priority') in {'body', 'full_body'}
            and height > width
        ):
            # Phone recordings split into editorial takes still share the same
            # camera framing. Build their plans together so a detector blip in
            # one take cannot make the group jump in zoom or vertical position.
            reframe_plans = self._consistent_portrait_body_plans(
                analysis_sources, width, height, auto_reframe_config,
            )
        timeline_cursor = 0
        normalize_jobs = []
        for index, source_item in enumerate(source_items):
            source = source_item.path
            destination = workdir / f'normalized_{index:03d}.mp4'
            source_duration = self._effective_duration_ms(source_item)
            range_entry = {
                'start_ms': timeline_cursor,
                'end_ms': timeline_cursor + source_duration,
                'block_id': source_item.block_id,
                'block_key': source_item.block_key,
                'block_name': source_item.block_name,
                'label': source_item.label,
                # "Manter intacto" always wins over every optional edit,
                # including quiet-background-voice removal.
                'skip_extra_processing': source_item.skip_extra_processing,
                'remove_background_voice': source_item.remove_background_voice,
            }
            # Tracks the timeline span of every clip (not just "manter intacto" blocks) so
            # subtitles can later be prevented from bleeding across a block boundary.
            self.last_block_ranges.append(dict(range_entry))
            if source_item.skip_extra_processing:
                self.last_protected_ranges.append(range_entry)
            timeline_cursor += source_duration
            effective_auto_reframe_config = None if source_item.skip_extra_processing else auto_reframe_config
            effective_lut_path = None if source_item.skip_extra_processing else prepared_lut_path
            effective_lut_intensity = 0 if source_item.skip_extra_processing else (
                100 if lut_is_prepared else lut_intensity
            )
            normalize_jobs.append({
                # Kept separately from the normalized-output position because
                # identical recipes may be collapsed before encoding.
                'source_index': index,
                'source': source,
                'destination': destination,
                'width': width,
                'height': height,
                'lut_path': effective_lut_path,
                'lut_intensity': effective_lut_intensity,
                'auto_reframe_config': effective_auto_reframe_config,
                'analysis_source': analysis_sources[index],
                'reframe_plan_data': reframe_plans[index] if index < len(reframe_plans) else None,
                'trim_start_ms': source_item.trim_start_ms,
                'trim_end_ms': source_item.trim_end_ms,
                'preserve_framing': format_framing == 'contain' or source_item.skip_extra_processing,
                'color_adjustment': source_color_adjustments.get(source_item.label),
                'preserve_source_frame_grid': source_intervals is not None,
            })
            if index in manual_source_indexes:
                # The browser positions the entire source before clipping it to
                # the delivery canvas. Keep that same source area until concat;
                # a centered cover crop here permanently discards headroom that
                # the approved vertical slider may need later.
                source_width, source_height = self._video_dimensions(source)
                canvas_width, canvas_height = self._manual_framing_canvas(
                    source_width, source_height, width, height,
                )
                normalize_jobs[-1].update(
                    width=canvas_width, height=canvas_height, preserve_framing=True,
                    auto_reframe_config=None, reframe_plan_data={'disabled': True},
                )
                # The original pixels serve both manual and automatic cuts.
                # Carry the saved automatic crop to concat for untouched cuts;
                # disabling normalization's crop must not reset the whole take.
                for interval in source_intervals:
                    if int(interval['source_index']) != index or not interval.get('auto_reframe_plan'):
                        continue
                    plan_data = interval['auto_reframe_plan']
                    plan = AutoReframePlan.from_dict(plan_data['plan']).scaled(
                        canvas_width / max(1, int(plan_data.get('analysis_width') or source_width)),
                        canvas_height / max(1, int(plan_data.get('analysis_height') or source_height)),
                    )
                    interval['concat_auto_reframe'] = self._shift_reframe_plan_time(
                        {'plan': plan.as_dict()}, int(interval['start_ms']) + int(source_item.trim_start_ms or 0),
                    )['plan']
            normalized.append(destination)

        original_reframe_plans = [job['reframe_plan_data'] for job in normalize_jobs]
        # A single upload can legitimately appear many times in an approved
        # timeline.  Normalizing it once per selected range was by far the
        # most expensive part of final rendering: each invocation reopened,
        # decoded and reframed the same S3 object.  When the visual recipe is
        # identical, normalize one minimal envelope containing its approved
        # ranges, stage that output in S3, and trim individual ranges only
        # while concatenating. This never changes a cut boundary: the
        # source-local timestamps saved by the editor remain authoritative.
        normalize_jobs, normalized, source_intervals, source_job_indexes = self._reuse_source_normalizations(
            normalize_jobs, normalized, source_items, source_intervals,
        )

        # Probe and validate the complete source list before encoding any take.
        # A stale review must fail here, not after a long delivery assembly.
        if preflight is not None:
            preflight(self.last_block_ranges)

        # In the final pass the proxy phase has already produced all crop plans.
        # The 4K takes are then independent, so a bounded pool can encode two at
        # once. We keep the analysis pass serial to avoid competing face detectors.
        workers = min(max(1, settings.EXTERNAL_MEDIA_ASSEMBLY_WORKERS), len(normalize_jobs))
        if settings.USE_S3:
            # Upload each completed segment before starting the next one. This
            # deliberately trades some parallelism for a bounded scratch peak.
            workers = 1
        serialized_reframe_plans = {}
        if workers > 1 and reframe_plans:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='media-assemble') as executor:
                futures = [executor.submit(self._normalize, **job) for job in normalize_jobs]
                reframe_results = []
                for index, future in enumerate(futures, start=1):
                    reframe_results.append(future.result())
                    if progress_callback:
                        progress_callback(index, len(futures))
        else:
            reframe_results = []
            try:
                for index, job in enumerate(normalize_jobs, start=1):
                    if settings.USE_S3:
                        reframe_plan = self._normalize(stream_checkpoint=True, **job)
                    else:
                        reframe_plan = self._normalize(**job)
                    reframe_results.append(reframe_plan)
                    effective_auto_reframe_config = job['auto_reframe_config']
                    if effective_auto_reframe_config:
                        # This can point at a temporary S3 proxy. Record its
                        # dimensions before deleting that proxy below.
                        serialized_reframe_plans[index - 1] = self._serialize_reframe_plan(
                            reframe_plan,
                            analysis_sources[job['source_index']],
                        )
                    source_temporary_name = source_items[job['source_index']].temporary_storage_name
                    if source_temporary_name:
                        self.storage.delete_temporary(source_temporary_name)
                    analysis_temporary_name = analysis_source_items[job['source_index']].temporary_storage_name
                    if analysis_temporary_name and analysis_temporary_name != source_temporary_name:
                        self.storage.delete_temporary(analysis_temporary_name)
                    if settings.USE_S3:
                        cache = self._render_checkpoints()
                        destination = normalized[index - 1]
                        staged = cache.streamed_inputs.pop(str(destination), None)
                        if staged is None:
                            staged, temporary_name = self.storage.stage_temporary(
                                destination,
                                f'assembly-{uuid.uuid4().hex[:12]}-{job["source_index"]:03d}',
                            )
                            temporary_normalized.append(temporary_name)
                            if isinstance(staged, RemoteMediaSource):
                                staged.render_cache_key = cache.keys.get(str(destination))
                        normalized[index - 1] = staged
                    if progress_callback:
                        progress_callback(index, len(normalize_jobs))
            except Exception:
                source_temporary_names = {
                    item.temporary_storage_name
                    for item in [*source_items, *analysis_source_items]
                    if item.temporary_storage_name
                }
                for temporary_name in source_temporary_names:
                    self.storage.delete_temporary(temporary_name)
                for temporary_name in temporary_normalized:
                    self.storage.delete_temporary(temporary_name)
                raise
        try:
            reframe_results_by_job = dict(enumerate(reframe_results))
            for source_index, job_index in enumerate(source_job_indexes):
                reframe_plan = reframe_results_by_job[job_index]
                effective_auto_reframe_config = normalize_jobs[job_index]['auto_reframe_config']
                used_auto_reframe = bool(reframe_plan) or used_auto_reframe
                # The encoder may receive a time-shifted copy of the plan when
                # only an approved source envelope is normalized. Persist and
                # expose the immutable plan approved by the editor instead.
                supplied_plan = original_reframe_plans[source_index]
                self.last_reframe_plans.append(
                    (
                        supplied_plan
                        if supplied_plan is not None
                        else (
                            serialized_reframe_plans[job_index]
                            if job_index in serialized_reframe_plans
                            else self._serialize_reframe_plan(reframe_plan, analysis_sources[source_index])
                        )
                    ) if effective_auto_reframe_config else None
                )
            assembled = output_path if not music_path else workdir / 'assembled_without_music.mp4'
            # The concat demuxer trusts each input container's duration and
            # packet timestamps. A phone take with delayed AAC can therefore
            # add silence at its boundary even after its image has started.
            # Rebase every normalized stream in a concat filter instead: its
            # resulting clock is the same one subtitles and the editor use.
            if source_intervals is None:
                intervals = [
                    {'start_ms': 0, 'end_ms': entry['end_ms'] - entry['start_ms']}
                    for entry in self.last_block_ranges
                ]
                self._concat_normalized(normalized, assembled, workdir, intervals=intervals)
            else:
                # Cut in each take's own clock, before concatenation. Container
                # durations and AAC padding from previous takes must never
                # participate in choosing the samples of the next take.
                selected = [normalized[item['source_index']] for item in source_intervals]
                intervals = source_intervals
                self._concat_normalized(selected, assembled, workdir, intervals=intervals)
        finally:
            for temporary_name in temporary_normalized:
                self.storage.delete_temporary(temporary_name)
            for path in normalized:
                if not isinstance(path, Path):
                    continue
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.warning('Não foi possível remover intermediário normalizado %s.', path)
        if music_path:
            AudioMixingService(self.runner).mix(
                assembled, music_path, output_path,
                music_volume=music_volume,
                duration_ms=self._duration_ms(assembled),
                ducking_enabled=False,
            )
        return used_auto_reframe

    @classmethod
    def _reuse_source_normalizations(cls, jobs, normalized, source_items, source_intervals):
        """Collapse identical source recipes and translate clip ranges to them.

        Reuse is intentionally limited to approved source-local rendering. A
        legacy global master may have cuts in a different coordinate space, and
        an unsaved Auto Reframe analysis must still run independently per take.
        """
        if not source_intervals:
            return jobs, normalized, source_intervals, list(range(len(source_items)))

        unique_jobs = []
        unique_outputs = []
        original_to_unique = {}
        job_indexes = []
        for source_index, job in enumerate(jobs):
            if job['auto_reframe_config'] and job['reframe_plan_data'] is None:
                # The detector is part of the recipe. Until its result is
                # persisted, treating two ranges as equivalent could alter the
                # framing a member approved.
                key = ('unplanned-reframe', source_index)
            else:
                key = cls._normalization_recipe_key(job)
            job_index = original_to_unique.get(key)
            if job_index is None:
                job_index = len(unique_jobs)
                original_to_unique[key] = job_index
                unique_job = dict(job)
                unique_job['source_index'] = source_index
                # Start from the source clock. Once all approved intervals are
                # known below, the job is narrowed to their smallest envelope.
                unique_job['trim_start_ms'] = 0
                unique_job['trim_end_ms'] = None
                unique_job['destination'] = normalized[source_index]
                unique_jobs.append(unique_job)
                unique_outputs.append(normalized[source_index])
            job_indexes.append(job_index)

        translated_intervals = []
        for interval in source_intervals:
            original_index = int(interval['source_index'])
            source = source_items[original_index]
            translated_intervals.append({
                **interval,
                'source_index': job_indexes[original_index],
                'start_ms': int(interval['start_ms']) + int(source.trim_start_ms or 0),
                'end_ms': int(interval['end_ms']) + int(source.trim_start_ms or 0),
            })

        # Encoding an entire upload and discarding most of it during concat was
        # the dominant final-render cost. Normalize only the smallest source
        # envelope containing the approved ranges for each visual recipe. The
        # concat intervals are rebased to that envelope, so cut boundaries do
        # not move. A persisted tracking plan is shifted by the same amount to
        # keep its crop curve on the original source clock.
        interval_bounds = {}
        for interval in translated_intervals:
            job_index = int(interval['source_index'])
            current = interval_bounds.setdefault(
                job_index, [int(interval['start_ms']), int(interval['end_ms'])],
            )
            current[0] = min(current[0], int(interval['start_ms']))
            current[1] = max(current[1], int(interval['end_ms']))
        bounded_jobs = set()
        for job_index, (start_ms, end_ms) in interval_bounds.items():
            job = unique_jobs[job_index]
            # A newly generated detector plan has no persisted source-clock
            # contract yet. Keep that rare path unchanged; approved renders
            # normally arrive here with a saved plan.
            if job['auto_reframe_config'] and job['reframe_plan_data'] is None:
                continue
            # A 100 ms boundary is exact in both integer milliseconds and
            # the 30 fps grid. Keep that phase when encoding only an envelope.
            start_ms = start_ms // 100 * 100
            interval_bounds[job_index][0] = start_ms
            job['trim_start_ms'] = start_ms
            job['trim_end_ms'] = end_ms
            job['reframe_plan_data'] = cls._shift_reframe_plan_time(
                job['reframe_plan_data'], start_ms,
            )
            bounded_jobs.add(job_index)
        for interval in translated_intervals:
            job_index = int(interval['source_index'])
            if job_index not in bounded_jobs:
                continue
            envelope_start = interval_bounds[job_index][0]
            interval['start_ms'] = int(interval['start_ms']) - envelope_start
            interval['end_ms'] = int(interval['end_ms']) - envelope_start
        if bounded_jobs:
            logger.info(
                'external_media_normalization_envelopes jobs=%s encoded_duration_ms=%s selected_duration_ms=%s',
                len(bounded_jobs),
                sum(interval_bounds[index][1] - interval_bounds[index][0] for index in bounded_jobs),
                sum(int(item['end_ms']) - int(item['start_ms']) for item in translated_intervals),
            )
        if len(unique_jobs) < len(jobs):
            logger.info(
                'external_media_source_reuse source_entries=%s unique_recipes=%s reused_entries=%s',
                len(jobs), len(unique_jobs), len(jobs) - len(unique_jobs),
            )
        return unique_jobs, unique_outputs, translated_intervals, job_indexes

    @staticmethod
    def _shift_reframe_plan_time(plan_data, trim_start_ms):
        if not plan_data or plan_data.get('disabled') or not plan_data.get('plan') or not trim_start_ms:
            return plan_data
        plan = plan_data['plan']
        offset_seconds = int(trim_start_ms) / 1000
        return {
            **plan_data,
            'plan': {
                **plan,
                'keyframes': [
                    {
                        **keyframe,
                        'time_seconds': float(keyframe.get('time_seconds') or 0) - offset_seconds,
                    }
                    for keyframe in (plan.get('keyframes') or [])
                ],
            },
        }

    @staticmethod
    def _normalization_recipe_key(job):
        source = job['source']
        analysis_source = job.get('analysis_source')
        source_key = getattr(source, 'storage_name', '') or str(source)
        analysis_key = getattr(analysis_source, 'storage_name', '') or str(analysis_source)
        plan = job.get('reframe_plan_data') or {}
        return json.dumps({
            'source': source_key,
            'analysis_source': analysis_key,
            'width': int(job['width']),
            'height': int(job['height']),
            'lut_path': str(job.get('lut_path') or ''),
            'lut_intensity': int(job.get('lut_intensity') or 0),
            'auto_reframe': job.get('auto_reframe_config') or {},
            'reframe_plan': plan,
            'color_adjustment': job.get('color_adjustment') or {},
            'preserve_framing': bool(job.get('preserve_framing')),
        }, sort_keys=True, default=str)

    @profiled('concat')
    def _concat_normalized(self, paths, output_path, workdir, intervals=None):
        """Join normalized clips with a bounded number of FFmpeg inputs.

        A concat filter allocates decode/filter queues for every input. A
        project with 40+ takes used to open every S3 stream in one process,
        which can be killed by the container OOM killer even though each take
        is small on disk. Build a small concat tree instead, preserving the
        same timestamp rebasing at every level. With S3, stage each completed
        group before rendering the next one to bound local scratch usage.
        """
        batch_size = max(2, int(getattr(settings, 'EXTERNAL_MEDIA_CONCAT_BATCH_SIZE', 8)))
        current = list(paths)
        if intervals is not None and len(intervals) != len(current):
            raise ExternalMediaError('Os trechos aprovados não correspondem aos vídeos disponíveis.')
        current_intervals = list(intervals) if intervals is not None else None
        temporary_batches = []
        staged_batches = []
        cache = self._render_checkpoints() if settings.USE_S3 else None
        pass_index = 0
        try:
            while len(current) > batch_size:
                next_paths = []
                next_intervals = [] if current_intervals is not None else None
                batch_start_ms = 0
                for batch_index, offset in enumerate(range(0, len(current), batch_size)):
                    destination = workdir / f'concat-{pass_index:02d}-{batch_index:03d}.mp4'
                    batch_intervals = current_intervals[offset:offset + batch_size] if current_intervals is not None else None
                    if batch_intervals:
                        batch_intervals = [
                            dict(interval) if isinstance(interval, dict)
                            else {'start_ms': interval[0], 'end_ms': interval[1]}
                            for interval in batch_intervals
                        ]
                        batch_intervals[0]['frame_phase_ms'] = (batch_start_ms * 30 % 1000) / 30
                    temporary_batches.append(destination)
                    if cache is not None:
                        cache.keys.pop(str(destination), None)
                    self._concat_group(
                        current[offset:offset + batch_size], destination,
                        intervals=batch_intervals,
                    )
                    batch_input = destination
                    if cache is not None:
                        key = cache.keys.get(str(destination))
                        checkpoint = cache.stream(key)
                        if checkpoint is not None:
                            _, batch_input = checkpoint
                            destination.unlink()
                        else:
                            batch_input, temporary_name = self.storage.stage_temporary(destination, 'assembly-concat')
                            staged_batches.append(temporary_name)
                            if isinstance(batch_input, RemoteMediaSource):
                                batch_input.render_cache_key = key
                    next_paths.append(batch_input)
                    if next_intervals is not None:
                        duration = sum(end - start for start, end in map(self._concat_interval_bounds, batch_intervals))
                        next_intervals.append({'start_ms': 0, 'end_ms': duration})
                        batch_start_ms += duration
                current = next_paths
                # Each batch starts at zero and has its own planned duration.
                # Carry it forward to discard frame rounding and AAC padding.
                current_intervals = next_intervals
                pass_index += 1
            self._concat_group(current, output_path, intervals=current_intervals)
        finally:
            for temporary_name in staged_batches:
                self.storage.delete_temporary(temporary_name)
            for path in temporary_batches:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.warning('Não foi possível remover intermediário de concatenação %s.', path)

    @staticmethod
    def _manual_framing_canvas(source_width, source_height, width, height):
        factor = max(width / source_width, height / source_height)
        return (
            math.ceil(source_width * factor / 2) * 2,
            math.ceil(source_height * factor / 2) * 2,
        )

    def _render_checkpoints(self):
        from .render_cache import RenderCheckpointCache
        if not hasattr(self, '_checkpoint_cache'):
            self._checkpoint_cache = RenderCheckpointCache(self.runner)
        return self._checkpoint_cache

    def _concat_group(self, paths, output_path, intervals=None):
        cache = self._render_checkpoints()
        key = None
        expected_duration = None
        if cache.enabled:
            try:
                expected_duration = (
                    sum(end - start for start, end in map(self._concat_interval_bounds, intervals))
                    if intervals is not None
                    else sum(SpeechEditService(self.runner).duration_ms(path) for path in paths)
                )
                key = cache.key('concat', {'sources': cache.identities_for_batch(paths), 'intervals': intervals})
            except Exception:
                logger.info('render_checkpoint_identity_unavailable')
        if cache.restore(key, output_path, expected_duration) is not None:
            return
        try:
            self._concat_group_uncached(paths, output_path, intervals)
        except ExternalMediaError as error:
            seek_error = any(word in str(error).lower() for word in ('seek', 'seeking', 'busca'))
            if not intervals or not seek_error:
                raise
            logger.warning('concat_seek_fallback intervals=%s', len(intervals))
            self._concat_group_uncached(paths, output_path, intervals, seek_inputs=False)
        cache.publish(key, output_path, expected_duration_ms=expected_duration)

    def _concat_group_uncached(self, paths, output_path, intervals=None, *, seek_inputs=True):
        if not paths:
            raise ExternalMediaError('Não há trechos de vídeo para concatenar.')
        concat_filters, concat_inputs = [], []
        # Keeping filter-complex single-threaded bounds the queue allocation
        # for each batch. Parallelism belongs at the job/worker level here.
        command = [settings.FFMPEG_BINARY, '-y', '-threads', '1', '-filter_complex_threads', '1']
        for index, path in enumerate(paths):
            seek_ms = 0
            if intervals is not None:
                interval = intervals[index]
                start_ms, end_ms = self._concat_interval_bounds(interval)
            if intervals is not None and seek_inputs:
                seek_ms = max(0, (start_ms // 1000 - 1) * 1000)
            if seek_ms:
                command.extend(['-ss', f'{seek_ms / 1000:.3f}', '-accurate_seek'])
            command.extend(['-i', self.runner.input_arg(path)])
            video_trim = audio_trim = ''
            transform_filter = ''
            video_clock = 'setpts=PTS-STARTPTS'
            audio_clock = 'asetpts=PTS-STARTPTS,aresample=async=1000:first_pts=0'
            if intervals is not None:
                if start_ms < 0 or end_ms <= start_ms:
                    raise ExternalMediaError('A revisão contém um trecho de vídeo inválido.')
                bounds = f'start={(start_ms-seek_ms) / 1000:.3f}:end={(end_ms-seek_ms) / 1000:.3f}'
                video_trim, audio_trim = f'trim={bounds},', f'atrim={bounds},'
                video_clock, audio_clock = self._concat_clip_clocks(end_ms - start_ms)
                transform = interval.get('manual_transform') if isinstance(interval, dict) else None
                framing_width = interval.get('framing_width') if isinstance(interval, dict) else None
                framing_height = interval.get('framing_height') if isinstance(interval, dict) else None
                automatic_crop = interval.get('concat_auto_reframe') if isinstance(interval, dict) else None
                if automatic_crop:
                    # Evaluate the approved curve on this cut's original source
                    # clock, independently of source-envelope reuse/reordering.
                    filters = AutoReframePlan.from_dict(automatic_crop).ffmpeg_filters(
                        int(framing_width), int(framing_height),
                    )
                    transform_filter = 'setpts=PTS-STARTPTS,' + ','.join(filters) + ',setsar=1,format=yuv420p,'
                elif isinstance(interval, dict) and interval.get('fit_contain') and not transform:
                    dimensions = f'{int(framing_width)}:{int(framing_height)}'
                    transform_filter = (
                        f'scale={dimensions}:force_original_aspect_ratio=decrease:flags=lanczos,'
                        f'pad={dimensions}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=yuv420p,'
                    )
                elif transform or (framing_width and framing_height):
                    transform = transform or {}
                    scale = min(2.0, max(1.0, float(transform.get('scale') or 1)))
                    x = min(1.0, max(-1.0, float(transform.get('x') or 0)))
                    y = min(1.0, max(-1.0, float(transform.get('y') or 0)))
                    # ``crop`` rounds to even pixels for yuv420p. Scaling it
                    # back by the inverse zoom can therefore miss the source
                    # canvas by one or two pixels (e.g. 1078 instead of
                    # 1080), which makes FFmpeg's concat reject the segment.
                    # Probe the normalized input and restore that exact canvas.
                    target_width, target_height = (
                        (int(framing_width), int(framing_height))
                        if framing_width and framing_height else self._video_dimensions(path)
                    )
                    crop_width = str(target_width) if framing_width else 'iw'
                    crop_height = str(target_height) if framing_height else 'ih'
                    rotation = min(180.0, max(-180.0, float(transform.get('rotation') or 0)))
                    if rotation or transform.get('fit') or interval.get('fit_contain'):
                        # Apply rotation before fitting to preserve the full source.
                        angle = f'{rotation:.5f}*PI/180'
                        fit = transform.get('fit') or ('contain' if interval.get('fit_contain') else 'cover')
                        aspect = 'decrease' if fit == 'contain' else 'increase'
                        rotate = f'rotate={angle}:ow=ceil(rotw({angle})/2)*2:oh=ceil(roth({angle})/2)*2:c=black,' if rotation else ''
                        transform_filter = (
                            f'{rotate}scale={target_width * scale:.6f}:{target_height * scale:.6f}:'
                            f'force_original_aspect_ratio={aspect}:force_divisible_by=2:flags=lanczos,'
                            f'pad=max(iw\\,{target_width}):max(ih\\,{target_height}):(ow-iw)/2:(oh-ih)/2:color=black,'
                            f'crop={target_width}:{target_height}:(iw-ow)/2-({x:.5f})*(iw-ow)/2:'
                            f'(ih-oh)/2-({y:.5f})*(ih-oh)/2,setsar=1,format=yuv420p,'
                        )
                    else:
                        transform_filter = (
                            f'crop=trunc({crop_width}/{scale:.5f}/2)*2:trunc({crop_height}/{scale:.5f}/2)*2:'
                            f'(iw-ow)/2-({x:.5f})*(iw-ow)/2:(ih-oh)/2-({y:.5f})*(ih-oh)/2,'
                            f'scale={target_width}:{target_height}:flags=lanczos,setsar=1,format=yuv420p,'
                        )
            concat_filters.extend([
                f'[{index}:v:0]{video_trim}{transform_filter}{video_clock}[v{index}]',
                f'[{index}:a:0]{audio_trim}{audio_clock}[a{index}]',
            ])
            concat_inputs.append(f'[v{index}][a{index}]')
        phase = float(intervals[0].get('frame_phase_ms', 0)) if intervals and isinstance(intervals[0], dict) else 0
        video_output = f'setpts=PTS-{phase / 1000:.9f}/TB,fps=30,setpts=PTS-STARTPTS' if phase else 'fps=30'
        if intervals is not None:
            duration_ms = sum(end - start for start, end in map(self._concat_interval_bounds, intervals))
            frame_count = max(1, (duration_ms * 30 + 500) // 1000)
            # FFmpeg can round the last segment's EOF down by a frame after
            # rebasing its PTS. Keep the approved output length on the 30 fps grid.
            video_output += f',tpad=stop_mode=clone:stop=1,trim=end_frame={frame_count}'
        concat_filters.append(
            f"{''.join(concat_inputs)}concat=n={len(paths)}:v=1:a=1[vjoined][aout];[vjoined]{video_output}[vout]"
        )
        command.extend([
            '-filter_complex', ';'.join(concat_filters), '-map', '[vout]', '-map', '[aout]',
            '-c:v', 'libx264', '-preset', settings.EXTERNAL_MEDIA_INTERMEDIATE_PRESET,
            '-crf', str(settings.EXTERNAL_MEDIA_INTERMEDIATE_CRF), '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-ac', '2',
            # Preserve presentation time zero. B-frame DTS and AAC priming may
            # be negative; shifting them to zero also shifts actual content.
            # MP4 edit lists account for that encoder delay without moving PTS.
            '-avoid_negative_ts', 'disabled', '-movflags', '+faststart', str(output_path),
        ])
        self.runner.run(command)

    @staticmethod
    def _concat_interval_bounds(interval):
        if isinstance(interval, dict):
            return int(interval['start_ms']), int(interval['end_ms'])
        return int(interval[0]), int(interval[1])

    @staticmethod
    def _concat_clip_clocks(duration_ms):
        duration = f'{duration_ms / 1000:.3f}'
        # FFmpeg's concat advances by its longest stream. Fit any fractional
        # video frame in the approved duration so it cannot insert silence
        # before the next clip. The final fps filter restores the 30 fps grid.
        max_frames = (duration_ms * 30 + 999) // 1000
        video = f"settb=AVTB,setpts='min(PTS-STARTPTS,N*{duration}/{max_frames}/TB)'"
        audio = f'asetpts=PTS-STARTPTS,aresample=async=1000:first_pts=0,apad,atrim=duration={duration}'
        return video, audio

    def create_proxy(self, source, destination, trim_start_ms=0, trim_end_ms=None, profile=None):
        source_width, source_height = self._video_dimensions(source, display_aspect=True)
        from website.processing_costs.instrumentation import update_comparison_context
        update_comparison_context(width=source_width, height=source_height)
        max_width = int(getattr(profile, 'max_width', 0) or settings.EXTERNAL_MEDIA_PROXY_WIDTH)
        proxy_width = self._even(min(source_width, max_width))
        proxy_height = self._even(proxy_width * source_height / source_width)
        fps = int(getattr(profile, 'fps', 0) or 30)
        crf = int(getattr(profile, 'video_crf', 0) or settings.EXTERNAL_MEDIA_PROXY_CRF)
        audio_bitrate = int(getattr(profile, 'audio_bitrate_kbps', 0) or 96)
        video_filters = [
            *self._timeline_trim_filters(trim_start_ms, trim_end_ms, 'trim'),
            f'scale={proxy_width}:{proxy_height}:flags=fast_bilinear', f'fps={fps}', 'setsar=1',
        ]
        audio_filters = [
            *self._audio_timeline_filters(source, trim_start_ms, trim_end_ms),
            # Keep video authoritative for -shortest. Without padding, AAC
            # packet cadence can drop a video frame or truncate audio again
            # on the extra proxy encode, accumulating drift across takes.
            'apad',
        ]
        command = [settings.FFMPEG_BINARY, '-y', '-i', FFmpegRunner.input_arg(source)]
        duration_ms = self._duration_ms(source)
        end_ms = min(duration_ms, int(trim_end_ms)) if trim_end_ms else duration_ms
        output_duration_ms = max(1, end_ms - max(0, int(trim_start_ms or 0)))
        command.extend([
            '-vf', ','.join(video_filters),
            '-map', '0:v:0', '-map', '0:a:0?', '-c:v', 'libx264',
            '-preset', settings.EXTERNAL_MEDIA_PROXY_PRESET,
            '-crf', str(crf), '-g', str(fps * 2), '-keyint_min', str(fps * 2),
            '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', f'{audio_bitrate}k',
            # Every proxy has a zero-based, 48 kHz audio timeline.  This makes the
            # proxy reliable for analysis and prevents timestamp drift when it is
            # later used as the source of an edit decision.
            # `async=1` can only correct one sample per second (~0.02 ms/s),
            # which is not enough for VFR phone recordings after CFR video
            # normalization. 1000 keeps speech locked to the 30 fps clock.
            '-af', ','.join(audio_filters),
            '-ar', '48000', '-ac', '2', '-t', f'{output_duration_ms / 1000:.3f}',
            '-shortest', '-avoid_negative_ts', 'disabled',
            '-movflags', '+faststart', str(destination),
        ])
        self.runner.run(command)
        return destination

    def proxy_preset(self, preset):
        width = preset.width or 1920
        height = preset.height or 1080
        if width <= settings.EXTERNAL_MEDIA_PROXY_WIDTH:
            return preset
        proxy_width = settings.EXTERNAL_MEDIA_PROXY_WIDTH
        proxy_height = self._even(proxy_width * height / width)
        return SimpleNamespace(width=proxy_width, height=proxy_height)

    @profiled('normalization')
    def _normalize(self, *args, stream_checkpoint=False, **kwargs):
        from .render_cache import digest_file
        cache = self._render_checkpoints()
        bound = inspect.signature(self._normalize_uncached).bind(*args, **kwargs)
        bound.apply_defaults()
        recipe = dict(bound.arguments)
        destination = recipe.pop('destination')
        cache.keys.pop(str(destination), None)
        cache.streamed_inputs.pop(str(destination), None)
        key = None
        expected_duration = None
        # A fresh detector run has no frozen plan and cannot be reused safely.
        if cache.enabled and not (recipe.get('auto_reframe_config') and recipe.get('reframe_plan_data') is None):
            try:
                expected_duration = max(1, int(recipe.get('trim_end_ms') or SpeechEditService(self.runner).duration_ms(recipe['source'])) - int(recipe.get('trim_start_ms') or 0))
                if recipe.get('reframe_plan_data') is not None:
                    recipe['analysis_source'] = None
                for name in ('source', 'analysis_source'):
                    recipe[name] = cache.identity(recipe[name]) if recipe.get(name) is not None else None
                recipe['lut_path'] = digest_file(recipe['lut_path']) if recipe.get('lut_path') else None
                recipe.pop('source_index', None)
                key = cache.key('normalize', recipe)
            except Exception:
                logger.info('render_checkpoint_identity_unavailable')
        remote = cache.stream(key, expected_duration) if stream_checkpoint else None
        cached = remote[0] if remote else cache.restore(key, destination, expected_duration)
        if cached is not None:
            try:
                plan = AutoReframePlan.from_dict(cached['plan']) if cached.get('plan') else None
                if remote:
                    cache.streamed_inputs[str(destination)] = remote[1]
                return plan
            except (KeyError, TypeError, ValueError, AttributeError):
                logger.warning('render_checkpoint_plan_invalid key=%s', key)
                Path(destination).unlink(missing_ok=True)
                cache.keys.pop(str(destination), None)
        result = self._normalize_uncached(*args, **kwargs)
        published = cache.publish(
            key, destination, expected_duration_ms=expected_duration, plan=result.as_dict() if result else None,
        )
        if stream_checkpoint and published is not None:
            remote = cache.stream(key, expected_duration, published_sha256=published['sha256'])
            if remote is not None:
                Path(destination).unlink()
                cache.streamed_inputs[str(destination)] = remote[1]
        return result

    def _normalize_uncached(
        self, source, destination, width, height, lut_path, lut_intensity=50, auto_reframe_config=None,
        analysis_source=None, reframe_plan_data=None, trim_start_ms=0, trim_end_ms=None,
        preserve_framing=False, source_index=None, color_adjustment=None, early_fps=True,
        preserve_source_frame_grid=False,
    ):
        source_probe = self._probe_remote_normalization(source) if isinstance(source, RemoteMediaSource) else None
        if source_probe is None:
            has_audio = self._has_audio(source)
            metadata = RenderService(runner=self.runner).probe_video(source)
            audio_offset = None
        else:
            metadata, has_audio, audio_offset = source_probe
        command = [settings.FFMPEG_BINARY, '-y', '-i', FFmpegRunner.input_arg(source)]
        if not has_audio:
            command.extend(['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo'])
        # Source offsets are measured from the normalized streams used in the
        # editor. Reset PTS before selecting the envelope and again afterwards.
        filters = self._timeline_trim_filters(trim_start_ms, trim_end_ms, 'trim')
        static_sampling = early_fps and (not auto_reframe_config or bool((reframe_plan_data or {}).get('disabled')))
        if preserve_source_frame_grid:
            filters[1:1] = ['fps=30']
        elif static_sampling:
            filters.append('fps=30')
        if metadata.is_hdr:
            filters.extend(RenderService.hdr_to_sdr_filters(metadata))
        reframe_plan = None
        if auto_reframe_config:
            analysis_source = analysis_source or source
            if reframe_plan_data is not None:
                # A reviewer can opt out of Auto Reframe for one take. Keep a
                # sentinel in the persisted plan list so the final pass does
                # not analyze that take again and silently restore the crop.
                if reframe_plan_data.get('disabled'):
                    auto_reframe_config = None
                    plan_payload = None
                else:
                    plan_payload = reframe_plan_data.get('plan')
                if plan_payload:
                    reframe_plan = AutoReframePlan.from_dict(plan_payload)
                    analysis_width = int(reframe_plan_data.get('analysis_width') or 0)
                    analysis_height = int(reframe_plan_data.get('analysis_height') or 0)
                    source_width, source_height = self._video_dimensions(source)
                    if analysis_width and analysis_height:
                        reframe_plan = reframe_plan.scaled(
                            source_width / max(1, analysis_width),
                            source_height / max(1, analysis_height),
                        )
            else:
                reframe_plan = AutoReframeService(
                    priority=auto_reframe_config.get('priority', 'face'),
                    safe_margin=auto_reframe_config.get('safe_margin', 0.15),
                    top_margin=auto_reframe_config.get('top_margin'),
                    interval_frames=auto_reframe_config.get('interval_frames'),
                    smoothing=auto_reframe_config.get('smoothing', 0.18),
                    horizontal_smoothing=auto_reframe_config.get('horizontal_smoothing'),
                    vertical_lock=auto_reframe_config.get('vertical_lock'),
                ).analyze(analysis_source, width, height)
                if reframe_plan and analysis_source != source:
                    source_width, source_height = self._video_dimensions(source)
                    analysis_width, analysis_height = self._video_dimensions(analysis_source)
                    reframe_plan = reframe_plan.scaled(
                        source_width / max(1, analysis_width),
                        source_height / max(1, analysis_height),
                    )
        if reframe_plan:
            filters.extend(reframe_plan.ffmpeg_filters(width, height))
        elif preserve_framing:
            filters.extend([
                f'scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos',
                f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black',
            ])
        else:
            filters.extend([
                f'scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos',
                f'crop={width}:{height}:(iw-ow)/2:(ih-oh)/2',
            ])
        if not static_sampling and not preserve_source_frame_grid:
            filters.append('fps=30')
        filters.append('setsar=1')
        if lut_path and int(lut_intensity or 0) > 0:
            escaped = str(lut_path).replace('\\', r'\\').replace(':', r'\:').replace("'", r"\'")
            intensity = min(100, max(0, int(lut_intensity))) / 100
            if intensity >= 1:
                filters.append(f"lut3d='{escaped}'")
            else:
                # Blend original and graded images, matching Premiere's LUT intensity.
                filters.extend([
                    'split=2[lut_original][lut_graded_source]',
                    f"[lut_graded_source]lut3d='{escaped}'[lut_graded]",
                    f"[lut_original][lut_graded]blend=all_expr='A*{1 - intensity:.3f}+B*{intensity:.3f}'",
                ])
        if color_adjustment:
            brightness = min(100, max(-100, float(color_adjustment.get('brightness') or 0))) / 200
            contrast = min(200, max(0, float(color_adjustment.get('contrast', 100)))) / 100
            saturation = min(200, max(0, float(color_adjustment.get('saturation', 100)))) / 100
            temperature = min(100, max(-100, float(color_adjustment.get('temperature') or 0))) / 100
            red = float(color_adjustment.get('red') or 0) + float(color_adjustment.get('yellow') or 0) + float(color_adjustment.get('magenta') or 0)
            green = float(color_adjustment.get('green') or 0) + float(color_adjustment.get('yellow') or 0) + float(color_adjustment.get('cyan') or 0)
            blue = float(color_adjustment.get('blue') or 0) + float(color_adjustment.get('cyan') or 0) + float(color_adjustment.get('magenta') or 0)
            red = max(0.0, min(2.0, 1 + ((red / 300) + temperature) * .28))
            green = max(0.0, min(2.0, 1 + (green / 300) * .28))
            blue = max(0.0, min(2.0, 1 + ((blue / 300) - temperature) * .28))
            filters.extend([
                f'colorchannelmixer=rr={red:.4f}:gg={green:.4f}:bb={blue:.4f}',
                f'eq=brightness={brightness:.4f}:contrast={contrast:.4f}:saturation={saturation:.4f}',
            ])
        command.extend([
            '-vf', ','.join(filters), '-map', '0:v:0', '-map', '0:a:0' if has_audio else '1:a:0',
            '-c:v', 'libx264', '-preset', settings.EXTERNAL_MEDIA_INTERMEDIATE_PRESET,
            '-crf', str(settings.EXTERNAL_MEDIA_INTERMEDIATE_CRF), '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k',
            # Reset and actively compensate the audio clock at the one place
            # every source passes through before concat. A VFR upload converted
            # to 30 fps otherwise retains timestamps that make speech drift.
            '-af', ','.join([
                *(self._audio_timeline_filters(source, trim_start_ms, trim_end_ms, offset=audio_offset)
                  if has_audio else self._timeline_trim_filters(trim_start_ms, trim_end_ms, 'atrim')),
                'apad',
            ]),
            '-ar', '48000', '-ac', '2', '-colorspace', 'bt709', '-color_primaries', 'bt709',
            '-color_trc', 'bt709', '-shortest', '-avoid_negative_ts', 'disabled', str(destination),
        ])
        self.runner.run(command)
        return reframe_plan

    def _serialize_reframe_plan(self, plan, analysis_source):
        width, height = self._video_dimensions(analysis_source)
        return {
            'analysis_width': width,
            'analysis_height': height,
            'plan': plan.as_dict() if plan else None,
        }

    def _probe_remote_normalization(self, source):
        """Read audio timing and video color in one S3 probe."""
        try:
            output = self.runner.run([
                settings.FFPROBE_BINARY, '-v', 'error', '-show_entries',
                'stream=codec_type,start_time,width,height,color_space,color_transfer,color_primaries',
                '-of', 'json', FFmpegRunner.input_arg(source),
            ])
            streams = json.loads(output)['streams']
            video = next(stream for stream in streams if stream.get('codec_type') == 'video')
            audio = next((stream for stream in streams if stream.get('codec_type') == 'audio'), None)
            metadata = VideoMetadata.from_stream(video)
            if not metadata.width or not metadata.height:
                return None
            offset = self._stream_audio_offset(video, audio)
            return metadata, audio is not None, offset
        except (ExternalMediaError, AttributeError, ValueError, TypeError, StopIteration, KeyError):
            return None

    def _has_audio(self, source):
        output = self.runner.run([
            settings.FFPROBE_BINARY, '-v', 'error', '-select_streams', 'a:0',
            '-show_entries', 'stream=index', '-of', 'csv=p=0', FFmpegRunner.input_arg(source),
        ])
        return bool(output.strip())

    def _duration_ms(self, source):
        output = self.runner.run([
            settings.FFPROBE_BINARY, '-v', 'error', '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1', FFmpegRunner.input_arg(source),
        ]).strip()
        try:
            return max(1, round(float(output) * 1000))
        except (TypeError, ValueError) as exc:
            raise ExternalMediaError('Não foi possível identificar a duração do vídeo.') from exc

    def _effective_duration_ms(self, source_item):
        if source_item.timeline_duration_ms is not None:
            return max(1, int(source_item.timeline_duration_ms))
        duration = self._duration_ms(source_item.path)
        start = max(0, int(source_item.trim_start_ms or 0))
        end = int(source_item.trim_end_ms) if source_item.trim_end_ms else duration
        end = min(duration, max(start + 1, end))
        return max(1, end - start)

    def _video_dimensions(self, source, *, display_aspect=False):
        # Mobile/Reels uploads are frequently MOV/HEVC or MP4 files with their
        # metadata atom at the end of a large object. Give ffprobe enough data to
        # identify the stream and use JSON instead of the locale/format-sensitive
        # ``WIDTHxHEIGHT`` CSV representation.
        output = self.runner.run([
            settings.FFPROBE_BINARY, '-v', 'error', '-probesize', '50M', '-analyzeduration', '50M',
            '-select_streams', 'v:0',
            # Older ffprobe versions do not expose stream_side_data as a
            # selectable section. Full stream JSON includes display matrices
            # across versions without probing every packet or frame.
            '-show_streams', '-of', 'json',
            FFmpegRunner.input_arg(source),
        ])
        try:
            streams = json.loads(output).get('streams') or []
            stream = streams[0] if streams else {}
            width = int(stream.get('width') or 0)
            height = int(stream.get('height') or 0)
            if width < 2 or height < 2:
                raise ValueError('missing dimensions')
            # FFmpeg automatically applies an MP4/MOV display matrix before
            # `-vf`.  A phone recording can therefore report 1920x1080 pixels
            # while its rendered frame is 1080x1920.  Using the encoded size to
            # calculate a proxy or an Auto Reframe crop makes FFmpeg scale the
            # already-rotated image into the wrong aspect ratio, visibly
            # stretching people in vertical projects.
            side_data = stream.get('side_data_list') or []
            rotation = next((item.get('rotation') for item in side_data if item.get('rotation') is not None), None)
            if rotation is None:
                rotation = (stream.get('tags') or {}).get('rotate')
            try:
                rotation = int(round(float(rotation or 0))) % 360
            except (TypeError, ValueError):
                rotation = 0
            if display_aspect:
                # Apply sample aspect ratio to the encoded horizontal axis
                # before accounting for the display matrix rotation.
                from fractions import Fraction
                try:
                    sar = Fraction(str(stream.get('sample_aspect_ratio') or '1:1').replace(':', '/'))
                    if sar <= 0:
                        sar = Fraction(1, 1)
                except (ValueError, ZeroDivisionError):
                    sar = Fraction(1, 1)
                width = max(2, round(width * sar))
            if rotation in {90, 270}:
                width, height = height, width
            return width, height
        except (TypeError, ValueError, KeyError, IndexError, json.JSONDecodeError) as exc:
            logger.warning(
                'media_probe_invalid_video_stream input_mode=%s output_length=%s',
                'S3_STREAM' if isinstance(source, RemoteMediaSource) else 'LOCAL', len(output or ''),
            )
            raise ExternalMediaError(
                'O arquivo enviado não possui uma faixa de vídeo válida ou seus metadados não puderam ser lidos. '
                'Exporte o Reels como MP4 (H.264) e envie-o novamente.'
            ) from exc

    @staticmethod
    def _even(value):
        return max(2, int(round(value)) // 2 * 2)

    @staticmethod
    def _coerce_source(source):
        if isinstance(source, AssemblySource):
            return source
        if isinstance(source, MediaInput):
            source = source.get_ffmpeg_input()
        if isinstance(source, RemoteMediaSource) or str(source).startswith(('http://', 'https://')):
            return AssemblySource(source)
        return AssemblySource(Path(source))

    @staticmethod
    def _timeline_trim_filters(trim_start_ms=0, trim_end_ms=None, filter_name='trim'):
        """Trim a stream and reset its timestamps to the edited timeline."""
        start_ms = max(0, int(trim_start_ms or 0))
        end_ms = max(0, int(trim_end_ms or 0)) if trim_end_ms else None
        reset = 'asetpts=PTS-STARTPTS' if filter_name == 'atrim' else 'setpts=PTS-STARTPTS'
        filters = [reset]
        if start_ms or end_ms:
            options = []
            if start_ms:
                options.append(f'start={start_ms / 1000:.3f}')
            if end_ms:
                options.append(f'end={max(start_ms + 1, end_ms) / 1000:.3f}')
            filters.append(f"{filter_name}={':'.join(options)}")
            filters.append(reset)
        return filters

    @staticmethod
    def _stream_audio_offset(video, audio):
        offset = float(audio.get('start_time') or 0) - float(video.get('start_time') or 0) if audio else 0
        if not math.isfinite(offset):
            raise ValueError('invalid stream start time')
        return offset

    def _audio_timeline_filters(self, source, trim_start_ms=0, trim_end_ms=None, *, offset=None):
        if offset is None:
            output = self.runner.run([
                settings.FFPROBE_BINARY, '-v', 'error', '-show_entries',
                'stream=codec_type,start_time', '-of', 'json', FFmpegRunner.input_arg(source),
            ])
            try:
                streams = json.loads(output).get('streams') or []
                video = next(stream for stream in streams if stream.get('codec_type') == 'video')
                audio = next((stream for stream in streams if stream.get('codec_type') == 'audio'), None)
                offset = self._stream_audio_offset(video, audio)
            except (ValueError, TypeError, StopIteration) as exc:
                raise ExternalMediaError('Não foi possível identificar os timestamps das faixas de mídia.') from exc
        filters = [f'asetpts=PTS-STARTPTS+({offset:.6f})/TB', 'aresample=async=1000:first_pts=0']
        start_ms = max(0, int(trim_start_ms or 0))
        end_ms = int(trim_end_ms) if trim_end_ms else None
        if start_ms or end_ms is not None:
            bounds = [f'start={start_ms / 1000:.3f}']
            if end_ms is not None:
                bounds.append(f'end={max(start_ms + 1, end_ms) / 1000:.3f}')
            filters.extend([f"atrim={':'.join(bounds)}", f'asetpts=PTS-{start_ms / 1000:.3f}/TB'])
        return filters

    def _consistent_portrait_body_plans(self, analysis_sources, output_width, output_height, config):
        """Create compatible stable body plans with one shared composition per recording."""
        plans = [None] * len(analysis_sources)
        candidates = []
        for index, source in enumerate(analysis_sources):
            try:
                source_width, source_height = self._video_dimensions(source)
            except ExternalMediaError:
                continue
            if source_height <= source_width:
                continue
            plan = AutoReframeService(
                priority=config.get('priority', 'body'),
                safe_margin=config.get('safe_margin', 0.15),
                top_margin=config.get('top_margin'),
                interval_frames=config.get('interval_frames'),
                smoothing=config.get('smoothing', 0.18),
                horizontal_smoothing=config.get('horizontal_smoothing'),
                vertical_lock=config.get('vertical_lock'),
            ).analyze(source, output_width, output_height)
            if not plan or not plan.keyframes:
                continue
            max_y = max(0, source_height - plan.crop_height)
            candidates.append((index, source_width, source_height, plan, max_y))

        # A single take gains nothing from a shared reference. With two or more,
        # use the widest *detected* group crop and a lower-quartile Y anchor.
        # A full-frame plan is a detector fallback, not a valid vote for the
        # composition: letting it participate would erase the crop for every
        # other take and reintroduce the empty ceiling.
        if len(candidates) < 2:
            return []
        framed_candidates = [
            candidate for candidate in candidates
            if candidate[3].crop_width / candidate[1] < 0.97
        ]
        reference_candidates = framed_candidates or candidates
        crop_width_ratio = (
            max(plan.crop_width / source_width for _, source_width, _, plan, _ in reference_candidates)
            if framed_candidates else 0.84
        )
        y_ratios = sorted(
            keyframe.y / max_y for _, _, _, plan, max_y in reference_candidates if max_y > 0
            for keyframe in plan.keyframes[:1]
        )
        x_ratios = sorted(
            keyframe.x / max(1, source_width - plan.crop_width)
            for _, source_width, _, plan, _ in reference_candidates
            if source_width > plan.crop_width
            for keyframe in plan.keyframes[:1]
        )
        shared_y_ratio = y_ratios[max(0, (len(y_ratios) - 1) // 4)] if y_ratios else 0.65
        shared_x_ratio = x_ratios[len(x_ratios) // 2] if x_ratios else 0.5
        output_ratio = output_width / output_height
        for index, source_width, source_height, _plan, _max_y in candidates:
            crop_width = self._even(min(source_width, source_width * crop_width_ratio))
            crop_height = self._even(crop_width / output_ratio)
            if crop_height > source_height:
                crop_height = self._even(source_height)
                crop_width = self._even(crop_height * output_ratio)
            max_x = max(0, source_width - crop_width)
            max_y = max(0, source_height - crop_height)
            plan = AutoReframePlan(
                crop_width=crop_width,
                crop_height=crop_height,
                keyframes=(
                    ReframeKeyframe(
                        0.0,
                        min(max_x, max(0, max_x * shared_x_ratio)),
                        min(max_y, max(0, max_y * shared_y_ratio)),
                    ),
                ),
            )
            plans[index] = {
                'analysis_width': source_width,
                'analysis_height': source_height,
                'plan': plan.as_dict(),
            }
        return plans


class ExternalMediaProjectPipeline:
    """Prepares model-based projects and renders approved project timelines."""

    def __init__(self):
        self.storage = StorageService()
        self.templates = TemplateService()
        self.projects = ProjectService()
        self.assembly = VideoAssemblyService(storage=self.storage)
        self.lut = LUTService()
        self.intro_outro = IntroOutroService()
        self.music = MusicService()
        self.quality = MediaQualityService(self.assembly.runner)
        self._source_manifest = None

    def run(self, project_id):
        project = self._get_project(project_id)
        if getattr(project, 'is_free', False):
            raise ExternalMediaError('Projetos de edição livre são renderizados a partir da revisão aprovada.')
        version = project_editor_settings(project)
        try:
            import_missing_template_brolls(project)
            errors = self.projects.validate_uploads(project)
            if errors:
                raise ExternalMediaError(' '.join(errors))
            plugins = self.templates.enabled_plugins(project)
            plugin_codes = {plugin.code for plugin in plugins}
            wants_subtitles = bool({
                MediaTemplatePlugin.Code.SUBTITLE_PT,
                MediaTemplatePlugin.Code.TRANSLATION_EN,
            } & plugin_codes)
            # A multicamera edit needs the same word-level timing used by
            # subtitles, even when the template does not display captions.
            # Without it, the cameras can be aligned but there is no editorial
            # context from which to create automatic timeline decisions.
            needs_editorial_transcript = wants_subtitles or project.block_media.filter(
                camera_role='SECONDARY',
            ).exists()
            self.projects.initialize_steps(project, plugins)
            self._step(project, 'upload', ProjectPipelineStep.Status.FINISHED, 'Uploads conferidos')
            self._update(project, ExternalMediaProject.Status.ASSEMBLING, 8, 'Organizando seus vídeos')
            with JobWorkspace(
                project.public_id,
                'project',
                estimated_bytes=self._project_workspace_estimate(project, needs_proxy=wants_subtitles),
            ) as workspace:
                workdir = workspace.path
                sources, lut_path, music_path = self._materialize(project, plugins, workdir)
                assembly_sources = sources
                assembly_preset = version.preset
                if wants_subtitles:
                    self._update(project, ExternalMediaProject.Status.ASSEMBLING, 10, 'Preparando seus vídeos')
                    assembly_sources = self._create_proxies(
                        sources, workdir, project=project,
                        on_progress=lambda completed, total: self._update(
                            project,
                            ExternalMediaProject.Status.ASSEMBLING,
                            10 + round((completed / max(1, total)) * 8),
                            'Preparando seus vídeos',
                        ),
                    )
                    assembly_preset = self.assembly.proxy_preset(version.preset)
                assembled = workdir / 'project_source.mp4'
                self._update(project, ExternalMediaProject.Status.ASSEMBLING, 19, 'Organizando seu vídeo')
                self._step(project, 'assembly', ProjectPipelineStep.Status.RUNNING)
                auto_reframe_plugin = next(
                    (plugin for plugin in plugins if plugin.code == MediaTemplatePlugin.Code.AUTO_TRACKING),
                    None,
                )
                if auto_reframe_plugin:
                    self._step(project, MediaTemplatePlugin.Code.AUTO_TRACKING, ProjectPipelineStep.Status.RUNNING)
                speech_edit_enabled = bool({
                    MediaTemplatePlugin.Code.SILENCE_REMOVAL,
                    MediaTemplatePlugin.Code.FILLER_REMOVAL,
                } & {plugin.code for plugin in plugins})
                used_auto_reframe = self.assembly.assemble(
                    assembly_sources, assembled, assembly_preset, workdir,
                    lut_path=lut_path,
                    lut_intensity=version.lut_intensity,
                    # Music is deferred until after VAD/transcription so it cannot mask silence.
                    music_path=None if speech_edit_enabled else music_path,
                    music_volume=version.music_volume,
                    auto_reframe_config=(
                        auto_reframe_plugin.configuration or {'priority': 'face'}
                    ) if auto_reframe_plugin else None,
                    progress_callback=lambda completed, total: self._update(
                        project,
                        ExternalMediaProject.Status.ASSEMBLING,
                        19 + round((completed / max(1, total)) * 3),
                        'Organizando seu vídeo',
                    ),
                )
                if auto_reframe_plugin:
                    self._step(
                        project,
                        MediaTemplatePlugin.Code.AUTO_TRACKING,
                        ProjectPipelineStep.Status.FINISHED,
                        '' if used_auto_reframe else (
                            'Nenhuma pessoa foi detectada; aplicado enquadramento central preenchendo o canvas.'
                        ),
                    )
                self._step(project, 'assembly', ProjectPipelineStep.Status.FINISHED)
                job = self._create_render_job(project, assembled)
                self._persist_canonical_state(project, job.pk, self._source_manifest)
                project.configuration = {
                    **(project.configuration or {}),
                    'proxy_pipeline': True,
                    'analysis_source_duration_ms': self.assembly._duration_ms(assembled),
                    'analysis_timing_version': ASSEMBLY_TIMING_VERSION,
                    'analysis_source_block_ranges': self.assembly.last_block_ranges,
                    'auto_reframe_plan_version': AUTO_REFRAME_PLAN_VERSION,
                    'auto_reframe_plans': self.assembly.last_reframe_plans if auto_reframe_plugin else [],
                    'protected_block_ranges': self.assembly.last_protected_ranges,
                    'block_ranges': self.assembly.last_block_ranges,
                }
                project.save(update_fields=['configuration', 'update_at'])
                self._persist_canonical_state(project, job.pk, self._source_manifest)
            self._update(project, ExternalMediaProject.Status.PROCESSING, 22, 'Preparando seu projeto')
            if needs_editorial_transcript:
                media_pipeline = ExternalMediaPipeline()
                media_pipeline.prepare_subtitle_tracks(job.pk)
                for code in (MediaTemplatePlugin.Code.SUBTITLE_PT, MediaTemplatePlugin.Code.TRANSLATION_EN):
                    if code in plugin_codes:
                        self._step(project, code, ProjectPipelineStep.Status.FINISHED)
            elif version.audio_noise_cleanup_enabled:
                media_input = media_input_factory(job.original_video)
                with JobWorkspace(
                    project.public_id,
                    'noise-analysis',
                    estimated_bytes=media_input.workspace_estimate(),
                ) as workspace:
                    ExternalMediaPipeline()._apply_noise_analysis(
                        job,
                        media_input.get_ffmpeg_input(),
                        workdir=workspace.path,
                    )
            # The AI only proposes editorial placement. The resulting structured
            # decisions are frozen into the initial InternalTimeline revision.
            project.refresh_from_db(fields=['configuration'])
            if project.block_media.filter(camera_role='SECONDARY').exists():
                from .multicam import MulticamService
                with JobWorkspace(project.public_id, 'multicam-sync', estimated_bytes=8 * 1024 * 1024) as workspace:
                    MulticamService.prepare(project, self.storage, self.assembly.runner, workspace.path)
                MulticamService.review_candidates(project)
                self._persist_canonical_state(project, job.pk)
            broll_decisions = BrollTimelineService.ensure_auto_decisions(project)
            logger.info('project_broll_placement project=%s placements=%s', project.public_id, len(broll_decisions))
            if MediaTemplatePlugin.Code.BROLL in plugin_codes:
                self._step(project, MediaTemplatePlugin.Code.BROLL, ProjectPipelineStep.Status.FINISHED)
            from .preview import ProjectProxyService, TimelineRevisionService

            if not version.interactive_preview_enabled and not (project.configuration or {}).get('multicam_alignments'):
                if broll_decisions:
                    TimelineRevisionService.ensure_initial(project)
                self.render(project_id)
                return

            self._update(project, ExternalMediaProject.Status.PROCESSING, 64, 'Preparando a revisão')
            ProjectProxyService.prepare(project)
            TimelineRevisionService.ensure_initial(project)
            if not version.interactive_preview_enabled:
                self.render(project_id)
                return
            job.status = ExternalMediaJob.Status.AWAITING_REVIEW
            job.progress = 66
            job.current_step = 'Aguardando sua revisão'
            job.save(update_fields=['status', 'progress', 'current_step', 'update_at'])
            project.status = ExternalMediaProject.Status.AWAITING_REVIEW
            project.progress = 66
            project.current_step = 'Revise as decisões antes de finalizar'
            project.finished_at = None
            project.save(update_fields=['status', 'progress', 'current_step', 'finished_at', 'update_at'])
        except (ExternalMediaError, AIServiceError) as exc:
            self._fail(project, str(exc))
            raise
        except Exception:
            logger.exception('Erro inesperado no projeto de mídia %s', project_id)
            self._fail(project, 'Ocorreu um erro inesperado durante o projeto.')
            raise

    def render(self, project_id):
        project = self._get_project(project_id)
        version = project_editor_settings(project)
        if not project.render_job_id:
            raise ExternalMediaError('O projeto ainda não possui conteúdo preparado.')
        if version.interactive_preview_enabled and not project.approved_timeline_revision_id:
            raise ExternalMediaError('A edição precisa ser aprovada antes da renderização final.')
        if (
            version.interactive_preview_enabled
            and (
                project.preview_dirty
                or project.current_timeline_revision_id != project.approved_timeline_revision_id
            )
        ):
            raise ExternalMediaError(
                'A revisão atual difere da revisão aprovada. Aprove novamente antes de renderizar.'
            )
        from .video_enhancement import OPTION
        intensity = (project.configuration or {}).get(OPTION, 0)
        try:
            if intensity and not settings.EXTERNAL_MEDIA_VIDEO_ENHANCEMENT_ENABLED:
                raise ExternalMediaError('O aprimoramento com IA está indisponível. Você pode tentar sem IA.')
            # Automatic pipelines enter rendering directly, while approved or
            # retried renders already started their clock when queued.
            if project.current_step not in {
                'Renderização aprovada e adicionada à fila', 'Renderização adicionada à fila',
            } or not project.stage_started_at:
                project.stage_started_at = timezone.now()
                project.save(update_fields=['stage_started_at', 'update_at'])
            self._update(project, ExternalMediaProject.Status.PROCESSING, 68, 'Preparando a versão final')
            self._step(project, 'render', ProjectPipelineStep.Status.RUNNING)
            # Cues already use edited time. Validate against the approved clip
            # sequence before spending time assembling/mastering the final file.
            from .caption_visibility import editorial_captions_enabled, visible_caption_tracks
            revision = project.approved_timeline_revision or project.current_timeline_revision
            record_workflow_revision(revision)
            visible_tracks = visible_caption_tracks(ExternalMediaPipeline._ordered_output_tracks(project.render_job), revision)
            if not editorial_captions_enabled(version, revision.timeline if revision else None):
                visible_tracks = []
            elif getattr(project, 'is_free', False):
                active_tracks = {cue['track_id'] for cue in revision.timeline.get('captions', [])}
                visible_tracks = [track for track in visible_tracks if track.pk in active_tracks]
            protected_ranges = self._subtitle_protected_ranges(project)
            subtitle_report = self.quality.validate_subtitles(
                visible_tracks, protected_ranges,
            )
            if not subtitle_report.ok:
                logger.error(
                    'external_media_protected_subtitle_overlap project=%s revision=%s protected_ranges=%s overlaps=%s',
                    project.public_id, getattr(project.approved_timeline_revision, 'revision', None),
                    protected_ranges, subtitle_report.metrics.get('protected_subtitle_overlaps'),
                )
            subtitle_report.require_ok()
            if intensity or project.approved_timeline_revision_id or (project.configuration or {}).get('proxy_pipeline'):
                with JobWorkspace(
                    project.public_id,
                    'project-final',
                    estimated_bytes=(
                        self._project_workspace_estimate(project) if getattr(project, 'is_free', False)
                        else self._job_workspace_estimate(project.render_job)
                    ),
                ) as workspace:
                    with timed_step('prepare_final_master', project=project.public_id):
                        if intensity:
                            with ExitStack() as enhancement_workspace:
                                self._prepare_final_master(
                                    project, workspace.path, intensity=intensity, enhancement_workspace=enhancement_workspace,
                                    has_caption_video=bool(visible_tracks),
                                )
                        else:
                            self._prepare_final_master(project, workspace.path)
            self._update(project, ExternalMediaProject.Status.PROCESSING, 91, 'Finalizando seu vídeo')
            if visible_tracks:
                with timed_step('render_outputs', project=project.public_id):
                    stream_options = {'stream_video': True, 'project_progress': lambda label: self._update(
                        project, ExternalMediaProject.Status.PROCESSING, 96, label,
                    )} if intensity and settings.USE_S3 else {}
                    ExternalMediaPipeline().render_outputs(project.render_job_id, revision=revision, **stream_options)
            else:
                with JobWorkspace(
                    project.public_id,
                    'project-output',
                    estimated_bytes=self._job_workspace_estimate(project.render_job),
                ) as workspace:
                    source = self.storage.ffmpeg_input(project.render_job.original_video)
                    silent_mix = {'allow_silence': True} if (
                        getattr(project, 'is_free', False) or (revision and 'source_audio_clips' in revision.timeline)
                    ) else {}
                    self.quality.validate_media(source, deep_audio=True, **silent_mix).require_ok()
                    ExternalMediaPipeline._remove_stale_video_assets(project.render_job, project.render_job.original_language)
                    if intensity and isinstance(source, RemoteMediaSource):
                        self._update(project, ExternalMediaProject.Status.PROCESSING, 97, 'Enviando vídeo ao armazenamento')
                        self.storage.save_asset(
                            project.render_job, MediaAsset.Kind.VIDEO, project.render_job.original_language,
                            source, 'video_final.mp4',
                        )
                    else:
                        self.storage.save_asset_from_field(
                            project.render_job, MediaAsset.Kind.VIDEO, project.render_job.original_language,
                            project.render_job.original_video, 'video_final.mp4',
                        )
                    ExternalMediaPipeline().create_dashboard_thumbnail(
                        project.render_job,
                        source,
                        workspace.path,
                    )
                project.render_job.status = ExternalMediaJob.Status.FINISHED
                project.render_job.progress = 100
                project.render_job.current_step = 'Processamento finalizado'
                project.render_job.finished_at = timezone.now()
                project.render_job.save(update_fields=[
                    'status', 'progress', 'current_step', 'finished_at', 'update_at',
                ])
            self._step(project, 'render', ProjectPipelineStep.Status.FINISHED)
            self._step(project, 'storage', ProjectPipelineStep.Status.FINISHED)
            project.status = ExternalMediaProject.Status.FINISHED
            project.progress = 100
            project.current_step = 'Processamento finalizado'
            project.finished_at = timezone.now()
            project.error_message = ''
            project.final_render_outdated = False
            project.save(update_fields=[
                'status', 'progress', 'current_step', 'finished_at', 'error_message',
                'final_render_outdated', 'update_at',
            ])
            if project.approved_timeline_revision_id:
                project.render_job.rendered_from_timeline_revision = project.approved_timeline_revision.revision
                project.render_job.save(update_fields=['rendered_from_timeline_revision', 'update_at'])
        except Exception as exc:
            self._fail(project, str(exc) if isinstance(exc, ExternalMediaError) else 'Erro durante a renderização.')
            raise

    def _job_workspace_estimate(self, job):
        if not job or not job.original_video:
            return 0
        return media_input_factory(job.original_video).workspace_estimate()

    def _project_workspace_estimate(self, project, *, needs_proxy=False):
        primary = next((
            item for item in project.block_media.all()
            if item.camera_role == item.CameraRole.PRIMARY and item.file
        ), None)
        if not primary:
            return 0
        return media_input_factory(primary.file).workspace_estimate(needs_proxy=needs_proxy)

    def _materialize(self, project, plugins, workdir, *, revision=None, include_music=True):
        codes = {plugin.code for plugin in plugins}
        sources = []

        def materialize_small_asset(field_file, name):
            path = workdir / f'{name}{Path(field_file.name).suffix.lower()}'
            self.storage.copy_to_local(field_file, path, purpose=name)
            return path

        version = project_editor_settings(project)
        if revision and getattr(project, 'version_root_id', None):
            self._source_manifest = revision.source_manifest
            render_sources = self._source_manifest['sources']
        else:
            self._source_manifest = SourceManifestBuilder.build(project)
            render_sources = self._source_manifest['sources']
            if revision:
                editorial_sources = [
                    item for item in revision.source_manifest.get('sources', []) if item.get('proxy_source_id')
                ]
                render_sources = [*render_sources, *editorial_sources]
        for item in render_sources:
            if not (item.get('metadata') or {}).get('render_enabled', True):
                continue
            field = SourceManifestBuilder.resolve_field(project, item)
            metadata = item['metadata']
            sources.append(AssemblySource(
                self.storage.ffmpeg_input(field),
                label=item['id'],
                block_id=item.get('block_id'),
                block_key=item.get('block_key') or '',
                block_name=item.get('block_name') or '',
                skip_extra_processing=bool(metadata.get('skip_extra_processing')),
                remove_background_voice=bool(metadata.get('remove_background_voice')),
                trim_start_ms=int((item.get('trim') or {}).get('start_ms') or 0),
                trim_end_ms=(item.get('trim') or {}).get('end_ms'),
            ))
        if not sources and not (revision and not revision.timeline.get('clips') and (
            revision.timeline.get('source_audio_clips') or revision.timeline.get('brolls')
        )):
            raise ExternalMediaError('Nenhum vídeo foi encontrado para montar o projeto.')
        lut_field = self.lut.selected_file(version, codes)
        lut = materialize_small_asset(lut_field, 'template_lut') if lut_field else None
        if not include_music:
            return sources, lut, None
        # Editorial choices are frozen in the approved timeline revision.  The
        # configuration fallback only preserves projects edited before music
        # became a revisioned setting.
        music_revision = revision or project.approved_timeline_revision or project.current_timeline_revision
        music_timeline = (music_revision.timeline if music_revision else {}) or {}
        music_tracks = self.music.selected_tracks(version, music_timeline, project.configuration or {})
        local_music_tracks = [
            materialize_small_asset(item['file'], f'template_music_{index + 1}')
            for index, item in enumerate(music_tracks) if item.get('file')
        ]
        has_timeline_timing = any(
            item.get('start_ms') is not None and item.get('end_ms') is not None
            for item in music_tracks
        )
        if len(local_music_tracks) > 1 or has_timeline_timing:
            music = AudioMixingService(self.assembly.runner).build_playlist(
                local_music_tracks,
                workdir / 'template_music_playlist.wav',
                [item.get('transition') if item.get('layer') == music_tracks[index - 1].get('layer') else 'NONE'
                 for index, item in enumerate(music_tracks) if index],
                [item.get('transition_duration_ms') for item in music_tracks[1:]],
                [
                    max(0, int(item.get('end_ms') or 0) - int(item.get('start_ms') or 0))
                    if item.get('end_ms') is not None and item.get('start_ms') is not None else None
                    for item in music_tracks
                ],
                [
                    (item.get('start_ms'), item.get('end_ms'))
                    if item.get('start_ms') is not None and item.get('end_ms') is not None else None
                    for item in music_tracks
                ],
                [item.get('source_in_ms') for item in music_tracks],
                [item.get('audio_transition') if index and item.get('layer') == music_tracks[index - 1].get('layer') else None
                 for index, item in enumerate(music_tracks)],
                [item.get('clip_id') or item.get('id') for item in music_tracks],
                sequence_duration_ms=(music_timeline.get('sequence') or {}).get('duration_ms'),
                clip_volumes=[item.get('volume', 1) for item in music_tracks],
                clip_effects=[item.get('audio_effects') for item in music_tracks],
            )
        else:
            music = local_music_tracks[0] if local_music_tracks else None
        available = {
            MediaTemplatePlugin.Code.INTRO: any(item['role'] == 'intro' for item in self._source_manifest['sources']),
            MediaTemplatePlugin.Code.OUTRO: any(item['role'] == 'outro' for item in self._source_manifest['sources']),
            MediaTemplatePlugin.Code.LUT: bool(lut),
            MediaTemplatePlugin.Code.MUSIC: bool(music),
        }
        for code, has_asset in available.items():
            if code in codes:
                self._step(
                    project,
                    code,
                    ProjectPipelineStep.Status.FINISHED if has_asset else ProjectPipelineStep.Status.SKIPPED,
                    '' if has_asset else 'O template não possui um arquivo configurado para esta etapa.',
                )
        return sources, lut, music

    @staticmethod
    def _persist_canonical_state(project, processing_job_id=None, source_manifest=None):
        """Dual-writes snapshots while the legacy configuration remains active."""
        state = ProjectProcessingState(project)
        manifest = source_manifest or SourceManifestBuilder.build(project, processing_job_id)
        manifest['processing_job_id'] = str(processing_job_id) if processing_job_id else manifest.get('processing_job_id')
        state.set_source_manifest(manifest)
        state.set_edit_decision_set(EditDecisionSetBuilder.build(project, manifest, processing_job_id))
        state.apply()
        project.save(update_fields=['configuration', 'update_at'])

    def _create_proxies(self, sources, workdir, on_progress=None, *, project=None):
        proxies = []
        source_fields = {}
        shared_profile = None
        if project and self._source_manifest:
            try:
                from .preview import ProjectProxyService
                profile = ProjectProxyService._profile(project)
                # A reused source must have exactly the recipe used by this
                # preparation step; a different profile remains a cache miss.
                if (int(profile.max_width or settings.EXTERNAL_MEDIA_PROXY_WIDTH) == settings.EXTERNAL_MEDIA_PROXY_WIDTH
                        and int(profile.fps or 30) == 30
                        and int(profile.video_crf or settings.EXTERNAL_MEDIA_PROXY_CRF) == settings.EXTERNAL_MEDIA_PROXY_CRF
                        and int(profile.audio_bitrate_kbps or 96) == 96):
                    shared_profile = profile
                    source_fields = {str(item['id']): item for item in self._source_manifest.get('sources', [])}
            except Exception:
                logger.warning('shared_analysis_proxy_configuration_unavailable', exc_info=True)
        try:
            for index, source in enumerate(sources):
                source_item = VideoAssemblyService._coerce_source(source)
                # A trimmed source is intentionally re-encoded: applying trim
                # before or after CFR conversion can shift boundaries by a frame.
                reused_source = None
                if shared_profile and not source_item.trim_start_ms and source_item.trim_end_ms is None:
                    try:
                        from .source_proxies import SharedSourceProxyService
                        manifest_item = source_fields.get(str(source_item.label))
                        if manifest_item:
                            field = SourceManifestBuilder.resolve_field(project, manifest_item)
                            source_matches = (
                                isinstance(source_item.path, RemoteMediaSource)
                                and source_item.path.storage_name == field.name
                            ) or (
                                not isinstance(source_item.path, RemoteMediaSource)
                                and Path(source_item.path).resolve() == Path(field.path).resolve()
                            )
                            if source_matches:
                                shared = SharedSourceProxyService.resolve(field, shared_profile, project.public_id,
                                    project_id=project.pk, operation='project-run')
                                proxy_input = self.storage.ffmpeg_input(shared.file)
                                reused_source = AssemblySource(
                                    proxy_input, label=source_item.label, block_id=source_item.block_id,
                                    block_key=source_item.block_key, block_name=source_item.block_name,
                                    skip_extra_processing=source_item.skip_extra_processing,
                                    remove_background_voice=source_item.remove_background_voice,
                                    trim_start_ms=0, trim_end_ms=None,
                                )
                    except Exception:
                        # Preserve the old path if identity, storage or the
                        # shared-cache service is unavailable.
                        logger.warning('shared_analysis_proxy_reuse_unavailable', exc_info=True)
                        if settings.USE_S3:
                            # Do not turn an origin-version or conditional-read
                            # failure into an unpinned remote input.
                            raise
                if reused_source is not None:
                    proxies.append(reused_source)
                    if on_progress:
                        on_progress(index + 1, len(sources))
                    continue
                proxy = workdir / f'proxy_{index:03d}.mp4'
                self.assembly.create_proxy(
                    source_item.path,
                    proxy,
                    trim_start_ms=source_item.trim_start_ms,
                    trim_end_ms=source_item.trim_end_ms,
                )
                temporary_name = ''
                proxy_input = proxy
                if settings.USE_S3:
                    proxy_input, temporary_name = self.storage.stage_temporary(
                        proxy,
                        f'proxy-{uuid.uuid4().hex[:12]}-{index:03d}',
                    )
                proxies.append(AssemblySource(
                    proxy_input,
                    label=source_item.label,
                    block_id=source_item.block_id,
                    block_key=source_item.block_key,
                    block_name=source_item.block_name,
                    skip_extra_processing=source_item.skip_extra_processing,
                    remove_background_voice=source_item.remove_background_voice,
                    trim_start_ms=0,
                    trim_end_ms=None,
                    temporary_storage_name=temporary_name,
                    timeline_duration_ms=(
                        max(1, source_item.trim_end_ms - source_item.trim_start_ms)
                        if source_item.trim_end_ms is not None else None
                    ),
                ))
                if on_progress:
                    on_progress(index + 1, len(sources))
        except Exception:
            for proxy_source in proxies:
                self.storage.delete_temporary(proxy_source.temporary_storage_name)
            raise
        return proxies

    def _assemble_revision_base(self, project, workdir, revision, *, preview=False):
        approved_revision = revision if preview else project.approved_timeline_revision
        if revision and (revision.timeline or {}).get('camera_segments'):
            from .multicam import MulticamRenderService
            MulticamRenderService.validate_timing(
                revision.timeline['camera_segments'],
                (revision.timeline.get('sequence') or {}).get('duration_ms'),
            )
        version = project_editor_settings(project)
        plugins = self.templates.enabled_plugins(project)
        has_editorial_sources = bool(revision and any(
            source.get('proxy_source_id') for source in revision.source_manifest.get('sources', [])
        ))
        if preview:
            sources, lut_path, music_path = self._materialize(
                project, plugins, workdir, revision=revision, include_music=False,
            )
        elif has_editorial_sources or getattr(project, 'version_root_id', None) or (
            revision and not revision.timeline.get('clips') and (
                revision.timeline.get('source_audio_clips') or revision.timeline.get('brolls')
            )
        ):
            sources, lut_path, music_path = self._materialize(project, plugins, workdir, revision=revision)
        else:
            sources, lut_path, music_path = self._materialize(project, plugins, workdir)
        assembled = workdir / 'project_master_original.mp4'
        if not preview and revision and not revision.timeline.get('clips') and (
            revision.timeline.get('source_audio_clips') or revision.timeline.get('brolls')
        ):
            sequence = revision.timeline['sequence']
            width = version.preset.width or sequence['width']
            height = version.preset.height or sequence['height']
            self.assembly.runner.run([
                settings.FFMPEG_BINARY, '-y', '-f', 'lavfi', '-i', f'color=c=black:s={width}x{height}:r=30',
                '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo',
                '-t', f'{sequence["duration_ms"] / 1000:.3f}', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
                '-c:a', 'aac', '-movflags', '+faststart', str(assembled),
            ])
            self.assembly.last_block_ranges = []
            return assembled, music_path, [], {'ok': True, 'coordinate_space': 'source_local'}
        source_intervals = (
            self._approved_source_intervals(approved_revision, sources) if approved_revision else None
        )
        auto_reframe_plugin = next(
            (plugin for plugin in plugins if plugin.code == MediaTemplatePlugin.Code.AUTO_TRACKING),
            None,
        )
        configuration = project.configuration or {}
        format_framing = (revision.timeline.get('sequence') or {}).get('format_framing') if revision else None
        if format_framing:
            # The decisions already hold the reviewed crop curves. Analysis at
            # render time would make the editor preview disagree with delivery.
            auto_reframe_plugin = None
        saved_reframe_plans = configuration.get('auto_reframe_plans') or []
        approved_color_adjustments = {
            str(item.get('source_id')): (item.get('metadata') or {}).get('adjustment')
            for item in ((approved_revision.edit_decision_set.get('operations') if approved_revision else []) or [])
            if item.get('type') == 'color_adjustment' and item.get('enabled', True)
        }
        if approved_revision:
            # The review screen is an approval of this exact framing plan. Its
            # plan references are immutable revision data and must win over a
            # newer Auto Reframe algorithm/version when the project is later
            # rendered. Otherwise a reprocess can visibly change the crop
            # that the member approved in the editor.
            approved_reframes = [
                item for item in (approved_revision.edit_decision_set.get('operations') or [])
                if item.get('type') == 'reframe' and item.get('plan_reference')
            ]
            if approved_reframes:
                saved_reframe_plans = self._approved_reframe_plans(project, saved_reframe_plans)
            elif configuration.get('auto_reframe_plan_version') != AUTO_REFRAME_PLAN_VERSION:
                saved_reframe_plans = []
        elif configuration.get('auto_reframe_plan_version') != AUTO_REFRAME_PLAN_VERSION:
            # Without an approved revision there is no visual contract yet, so
            # refresh stale plans using the current framing implementation.
            saved_reframe_plans = []
        analysis_sources = None
        if auto_reframe_plugin and not saved_reframe_plans:
            with timed_step('create_final_analysis_proxies', count=len(sources)):
                analysis_sources = self._create_proxies(
                    sources, workdir,
                    on_progress=None if preview else lambda completed, total: self._update(
                        project,
                        ExternalMediaProject.Status.PROCESSING,
                        69 + round((completed / max(1, total)) * 2),
                        'Preparando seu vídeo',
                    ),
                )
        if not preview:
            self._update(project, ExternalMediaProject.Status.PROCESSING, 72, 'Montando seu vídeo')
        preflight_report = {}

        def validate_source_timeline(ranges):
            if source_intervals is not None and not configuration.get('analysis_source_duration_ms'):
                preflight_report.update({'ok': True, 'coordinate_space': 'source_local'})
                return
            if getattr(project, 'is_free', False) or has_editorial_sources:
                # Main-track edits use source-local intervals. The appended
                # footage has never been part of the template analysis master.
                if not project.is_free:
                    original_count = sum(
                        source.get('metadata', {}).get('render_enabled', True)
                        for source in self._source_manifest['sources']
                    )
                    original_ranges = ranges[:original_count]
                    if original_ranges:
                        self._validate_analysis_timeline(
                            configuration, int(original_ranges[-1]['end_ms']), original_ranges,
                            source_intervals=source_intervals,
                        )
                preflight_report.update({'ok': True, 'coordinate_space': 'source_local'})
                return
            preflight_report.update(self._validate_analysis_timeline(
                configuration, int(ranges[-1]['end_ms']), ranges,
                source_intervals=source_intervals,
            ))

        with timed_step('assemble_final_master', clips=len(sources), reused_reframe_plans=bool(saved_reframe_plans)):
            self.assembly.assemble(
                sources,
                assembled,
                version.preset,
                workdir,
                lut_path=lut_path,
                lut_intensity=version.lut_intensity,
                # Music is never baked in here: mixing (with ducking, if enabled) always
                # happens afterwards in `_finalize_audio`, once the speech-edit cuts (if
                # any) have already reshaped the timeline.
                music_path=None,
                music_volume=version.music_volume,
                auto_reframe_config=(
                    auto_reframe_plugin.configuration or {'priority': 'face'}
                ) if auto_reframe_plugin else None,
                analysis_sources=analysis_sources,
                reframe_plans=saved_reframe_plans,
                source_intervals=source_intervals,
                source_color_adjustments=approved_color_adjustments,
                **({'format_framing': format_framing} if format_framing else {}),
                preflight=validate_source_timeline if source_intervals is not None and not preview else None,
                progress_callback=None if preview else lambda completed, total: self._update(
                    project,
                    ExternalMediaProject.Status.PROCESSING,
                    72 + round((completed / max(1, total)) * 8),
                    'Montando seu vídeo',
                ),
            )
        return assembled, music_path, source_intervals, preflight_report

    def _prepare_final_master(
        self, project, workdir, *, intensity=0, enhancement_workspace=None, has_caption_video=False,
    ):
        revision = project.approved_timeline_revision or project.current_timeline_revision
        from .person_composition import require_masks_for_export
        cutout_masks = require_masks_for_export(project, revision)
        assembled, music_path, source_intervals, preflight_report = self._assemble_revision_base(project, workdir, revision)
        version = project_editor_settings(project)
        configuration = project.configuration or {}
        final_path = assembled
        approved = project.approved_timeline_revision
        background_plan_data = (project.configuration or {}).get('background_voice_plan')
        background_plan = SpeechEditPlan.from_dict(background_plan_data) if background_plan_data else None
        plan_data = (project.configuration or {}).get('speech_edit_plan')
        plan = SpeechEditPlan.from_dict(plan_data) if plan_data else None
        # Speech-edit timestamps are created after background-voice cuts. Convert
        # them back to the original master and apply both plans in one FFmpeg pass.
        # This removes an entire 4K re-encode without changing the resulting cuts.
        combined_cuts = []
        original_duration_ms = (
            int(self.assembly.last_block_ranges[-1]['end_ms'])
            if source_intervals
            else SpeechEditService(self.assembly.runner).duration_ms(assembled)
        )
        timeline_report = preflight_report or self._validate_analysis_timeline(
            configuration,
            original_duration_ms,
            self.assembly.last_block_ranges,
            source_intervals=source_intervals,
        )
        exact_approved_timeline_cuts = False
        if approved and source_intervals != []:
            snapshot_cuts = self._cuts_from_approved_timeline(
                approved, self.assembly.last_block_ranges, original_duration_ms,
            )
            if snapshot_cuts is not None:
                exact_approved_timeline_cuts = True
                # The immutable clip list is the exact sequence played by the
                # editor and by its continuous review proxy. Deriving the
                # delivery cuts from those kept clips makes the final output
                # obey that visual contract even when proxy durations differ
                # from the high-resolution takes by a frame.
                combined_cuts.extend(snapshot_cuts)
            else:
                approved_cuts = [
                    SpeechCut(
                        int(item.get('source_in_ms') or 0),
                        int(item.get('source_out_ms') or 0),
                        (item.get('metadata') or {}).get('kind', 'silence'),
                        item.get('reason') or '',
                    )
                    for item in (approved.edit_decision_set.get('operations') or [])
                    if item.get('type') == 'remove_segment' and item.get('enabled', True)
                ]
                combined_cuts.extend(self._remap_analysis_cuts_to_final(
                    approved_cuts,
                    configuration.get('analysis_source_block_ranges') or [],
                    self.assembly.last_block_ranges,
                    original_duration_ms,
                ))
        elif not approved:
            if background_plan and background_plan.cuts:
                combined_cuts.extend(background_plan.cuts)
            if plan and plan.cuts:
                if background_plan and background_plan.cuts:
                    combined_cuts.extend(
                        type(cut)(
                            background_plan.source_time(cut.start_ms),
                            background_plan.source_time(cut.end_ms),
                            cut.kind,
                            cut.label,
                        )
                        for cut in plan.cuts
                    )
                else:
                    combined_cuts.extend(plan.cuts)
        if combined_cuts:
            self._update(project, ExternalMediaProject.Status.PROCESSING, 82, 'Ajustando seu vídeo')
            edited = workdir / 'project_master_speech_edited.mp4'
            crossfade_ms = max(
                getattr(background_plan, 'crossfade_ms', 0) or 0,
                getattr(plan, 'crossfade_ms', 0) or 0,
                40,
            )
            combined_plan = (
                SpeechEditPlan(tuple(combined_cuts), original_duration_ms, crossfade_ms)
                if exact_approved_timeline_cuts
                else SpeechEditPlan.normalized(combined_cuts, original_duration_ms, crossfade_ms)
            )
            cut_report = self.quality.validate_cuts(combined_plan.cuts, original_duration_ms)
            cut_report.require_ok()
            if source_intervals is None:
                with timed_step('apply_combined_speech_edits_to_final_master', cuts=len(combined_plan.cuts)):
                    with self.storage.staged_processing_input(
                        final_path, f'project-{project.public_id}-speech-edit',
                    ) as processing_input:
                        SpeechEditService(self.assembly.runner).apply(processing_input, edited, combined_plan)
                final_path = edited
        else:
            combined_plan = SpeechEditPlan.normalized((), original_duration_ms)
        expected_duration_ms = (
            sum(item['end_ms'] - item['start_ms'] for item in source_intervals)
            if source_intervals
            else max(1, original_duration_ms - combined_plan.saved_ms)
        )
        if revision and 'source_audio_clips' in revision.timeline:
            video_duration = max((clip['timeline_out_ms'] for clip in revision.timeline['clips']), default=0)
            duration = revision.timeline['sequence']['duration_ms']
            tail = max(0, duration - video_duration) if video_duration else 0
            if tail or source_audio.needs_source_audio_mix(revision.timeline):
                final_path = self._replace_source_audio(project, revision, final_path, workdir, duration, tail)
                expected_duration_ms = duration
        timing_report = self.quality.validate_media(final_path, expected_duration_ms=expected_duration_ms, deep_audio=False)
        logger.info('final_master_duration_checkpoint project=%s stage=assembly expected_ms=%s actual_ms=%s',
                    project.public_id, expected_duration_ms, timing_report.metrics.get('duration_ms'))
        timing_report.require_ok()
        revision = project.approved_timeline_revision or project.current_timeline_revision
        if revision and (revision.timeline or {}).get('camera_segments'):
            from .multicam import MulticamRenderService
            MulticamRenderService.validate_timing(revision.timeline['camera_segments'], expected_duration_ms)
        job = project.render_job
        if (
            music_path
            or (revision and revision.timeline.get('narration_clips'))
            or (revision and (revision.timeline.get('audio_mix') or {}).get('buses', {}).get('original'))
            or version.audio_mastering_enabled
            or version.dialogue_processing_enabled
            or version.audio_noise_cleanup_enabled
        ):
            self._update(project, ExternalMediaProject.Status.PROCESSING, 87, 'Ajustando o áudio')
            with timed_step('finalize_audio_final_master'):
                final_path = self._finalize_audio(project, job, workdir, final_path, music_path, combined_plan)
            timing_report = self.quality.validate_media(final_path, expected_duration_ms=expected_duration_ms, deep_audio=False)
            logger.info('final_master_duration_checkpoint project=%s stage=audio expected_ms=%s actual_ms=%s',
                        project.public_id, expected_duration_ms, timing_report.metrics.get('duration_ms'))
            timing_report.require_ok()
        revision = project.approved_timeline_revision or project.current_timeline_revision
        if revision and (revision.timeline or {}).get('camera_segments'):
            from .multicam import MulticamRenderService
            metadata = RenderService(self.assembly.runner).probe_video(final_path)
            retained_temporary_names = getattr(final_path, 'retained_temporary_names', ())
            try:
                with self.storage.staged_processing_input(
                    final_path, f'project-{project.public_id}-multicam',
                ) as processing_input:
                    final_path = MulticamRenderService(self.assembly.runner, self.storage).apply(
                        project, revision, processing_input, workdir / 'project_master_multicam.mp4',
                        version.preset.width or metadata.width, version.preset.height or metadata.height,
                        duration_ms=expected_duration_ms,
                    )
            finally:
                for temporary_name in retained_temporary_names:
                    self.storage.delete_temporary(temporary_name)
            timing_report = self.quality.validate_media(final_path, expected_duration_ms=expected_duration_ms, deep_audio=False)
            logger.info('final_master_duration_checkpoint project=%s stage=multicam expected_ms=%s actual_ms=%s',
                        project.public_id, expected_duration_ms, timing_report.metrics.get('duration_ms'))
            timing_report.require_ok()
        brolls = list((revision.timeline if revision else {}).get('brolls') or [])
        overlays = list((revision.timeline if revision else {}).get('overlays') or [])
        if not revision:
            from .overlays import OverlayTimelineService

            overlay_clips = [
                {
                    'timeline_in_ms': combined_plan.remap_time(int(item.get('start_ms') or 0)),
                    'timeline_out_ms': combined_plan.remap_time(int(item.get('end_ms') or 0)),
                    'block': {'id': item.get('block_id')},
                }
                for item in self.assembly.last_block_ranges
                if item.get('block_id')
            ]
            overlays = OverlayTimelineService.compose(project, overlay_clips, expected_duration_ms)

        # A staged input may have been removed from local scratch. Keep its
        # temporary S3 object until the pass actually replaces the input.
        def apply_visual_pass(path, namespace, render):
            if not cutout_masks:
                with self.storage.staged_processing_input(path, namespace) as processing_input:
                    return render(processing_input)
            retained = list(getattr(path, 'retained_temporary_names', ()))
            processing_input, staged_name = (
                self.storage.stage_temporary(path, namespace) if isinstance(path, Path) else (path, None)
            )
            if staged_name:
                retained.append(staged_name)
            result = None
            try:
                result = render(processing_input)
                if result is processing_input and retained:
                    result.retained_temporary_names = tuple(retained)
                return result
            finally:
                if result is not processing_input:
                    for name in retained:
                        self.storage.delete_temporary(name)

        def compose_brolls(path, items, suffix=""):
            if not items:
                return path
            self._update(project, ExternalMediaProject.Status.PROCESSING, 88, 'Aplicando B-rolls')
            metadata = RenderService(self.assembly.runner).probe_video(path)
            canvas_width = version.preset.width or metadata.width or 1920
            canvas_height = version.preset.height or metadata.height or 1080
            with timed_step('render_timeline_broll', count=len(items)):
                return apply_visual_pass(path, f'project-{project.public_id}-broll', lambda input_path:
                    BrollRenderService(self.assembly.runner, self.storage).apply(
                        project, input_path, workdir / f'project_master_broll{suffix}.mp4',
                        items, canvas_width, canvas_height, duration_ms=expected_duration_ms,
                    ))

        def stream_visual_output(command):
            from .video_stream_output import encode_mp4

            self._update(project, ExternalMediaProject.Status.PROCESSING, 89, 'Codificando vídeo final')
            return enhancement_workspace.enter_context(self.storage.streamed_video(
                f'project-{project.public_id}-composition', lambda storage, name: encode_mp4(
                    command, storage=storage, name=name, finish_upload=lambda: self._update(
                        project, ExternalMediaProject.Status.PROCESSING, 89, 'Enviando vídeo ao armazenamento',
                    ),
                ),
            ))

        def compose_overlays(path, items, suffix=""):
            if not items:
                return path
            from .overlays import OverlayRenderService

            self._update(project, ExternalMediaProject.Status.PROCESSING, 89, 'Aplicando elementos visuais')
            metadata = RenderService(self.assembly.runner).probe_video(path)
            canvas_width = version.preset.width or metadata.width or 1920
            canvas_height = version.preset.height or metadata.height or 1080
            output_options = {}
            if intensity and settings.USE_S3:
                output_options['encode'] = stream_visual_output
            if intensity and not suffix and not has_caption_video:
                output_options['preset'] = version.preset
            with timed_step('render_timeline_overlays', count=len(items)):
                return apply_visual_pass(path, f'project-{project.public_id}-overlays', lambda input_path:
                    OverlayRenderService(self.assembly.runner).apply(
                        input_path, workdir / f'project_master_overlays{suffix}.mp4',
                        items, canvas_width, canvas_height, workdir,
                        sequence=(revision.timeline or {}).get('sequence') if revision else None,
                        **output_options,
                    ))

        def compose_depth(original, composition, rear_brolls, rear_overlays):
            # Front and rear share the same original-backed master. The rear
            # service may move its input onto S3 to free scratch, so stage it
            # here once and keep that object through foreground restoration.
            temp_names = list(getattr(original, 'retained_temporary_names', ()))
            source, staged_name = (
                self.storage.stage_temporary(original, f'project-{project.public_id}-depth-source')
                if isinstance(original, Path) else (original, None)
            )
            if staged_name:
                temp_names.append(staged_name)
            if temp_names:
                # Prevent the rear pass from releasing this shared input.
                source.retained_temporary_names = ()
            result = None
            try:
                behind = compose_overlays(compose_brolls(source, rear_brolls, '_behind'), rear_overlays, '_behind')
                if behind is source:
                    result = source
                    if temp_names:
                        result.retained_temporary_names = tuple(temp_names)
                    return result
                canvas = RenderService(self.assembly.runner).probe_video(source)
                with timed_step('render_person_depth', count=len(composition)):
                    result = apply_visual_pass(behind, f'project-{project.public_id}-depth-background',
                        lambda input_path: restore_foreground(self.assembly.runner, input_path, source,
                            workdir / 'project_master_depth.mp4', composition, canvas.width, canvas.height))
                    return result
            finally:
                if result is not source:
                    for name in temp_names:
                        self.storage.delete_temporary(name)

        def enhance_content(path, *, final_encode=False):
            from .video_enhancement import enhance_video

            destination = workdir / 'project_master_enhanced.mp4'

            def progress(label, fraction):
                self._update(project, ExternalMediaProject.Status.PROCESSING, 88 + int(fraction), label)

            def render(processing_input, storage=None, name=None):
                return enhance_video(
                    self.assembly.runner, processing_input, destination, intensity, expected_duration_ms, progress,
                    storage=storage, name=name, preset=version.preset if final_encode else None,
                    protected_ranges=self._protected_ranges_ms(project, combined_plan),
                )

            if not settings.USE_S3:
                render(path)
                return destination
            namespace = f'project-{project.public_id}-enhancement'
            for name in getattr(path, 'retained_temporary_names', ()):
                enhancement_workspace.callback(self.storage.delete_temporary, name)
            with self.storage.staged_processing_input(path, namespace) as processing_input:
                result = enhancement_workspace.enter_context(self.storage.streamed_video(
                    namespace, lambda storage, name: render(processing_input, storage, name),
                ))
            return result

        # Depth needs the clean foreground before adding any rear graphics.
        if intensity and cutout_masks:
            final_path = enhance_content(final_path)
        if cutout_masks:
            from .person_composition import placements, restore_foreground, split_depth
            timeline = revision.timeline
            composition = list(placements(timeline, cutout_masks, source_intervals or (),
                                          getattr(self.assembly, 'last_reframe_plans', ())))
            if composition:
                rear_brolls, brolls = split_depth(timeline, 'broll', brolls)
                rear_overlays, overlays = split_depth(timeline, 'overlay', overlays)
                if rear_brolls or rear_overlays:
                    final_path = compose_depth(final_path, composition, rear_brolls, rear_overlays)
        final_path = compose_brolls(final_path, brolls)
        if intensity and not cutout_masks:
            final_path = enhance_content(
                final_path, final_encode=not overlays and not has_caption_video,
            )
        final_path = compose_overlays(final_path, overlays)
        all_brolls = list((revision.timeline if revision else {}).get('brolls') or [])
        if any(item.get('enabled', True) and item.get('audio_gain', 0) > 0 for item in all_brolls):
            output_options = {'encode': stream_visual_output} if intensity and settings.USE_S3 else {}
            final_path = apply_visual_pass(final_path, f'project-{project.public_id}-broll-audio', lambda input_path:
                BrollRenderService(self.assembly.runner, self.storage).mix_audio(
                    project, input_path, workdir / 'project_master_broll_audio.mp4',
                    all_brolls, expected_duration_ms, **output_options,
                ))
        silent_mix = {'allow_silence': True} if (
            getattr(project, 'is_free', False) or (revision and 'source_audio_clips' in revision.timeline)
        ) else {}
        quality_report = self.quality.validate_media(
            final_path,
            expected_duration_ms=expected_duration_ms,
            deep_audio=True,
            **silent_mix,
        )
        quality_report.require_ok()
        render_contract = {
            'timing_version': ASSEMBLY_TIMING_VERSION,
            'analysis_timing_version': configuration.get('analysis_timing_version'),
            'approved_revision': approved.revision if approved else None,
            'approved_revision_id': approved.pk if approved else None,
            'cut_source': 'approved_source_intervals' if source_intervals is not None else (
                'approved_timeline_clips' if exact_approved_timeline_cuts else 'edit_decisions'
            ),
            'source_intervals': source_intervals,
            'protected_block_ranges': self._subtitle_protected_ranges(project),
            'source_duration_ms': original_duration_ms,
            'expected_duration_ms': expected_duration_ms,
            'cuts': [cut.as_dict() for cut in combined_plan.cuts],
        }
        logger.info(
            'external_media_render_contract project=%s revision=%s source=%s duration_ms=%s expected_ms=%s cuts=%s',
            project.public_id,
            render_contract['approved_revision'],
            render_contract['cut_source'],
            original_duration_ms,
            expected_duration_ms,
            len(combined_plan.cuts),
        )
        project.configuration = {
            **(project.configuration or {}),
            'timeline_validation': timeline_report,
            'quality_report': quality_report.as_dict(),
            'render_contract': render_contract,
        }
        project.save(update_fields=['configuration', 'update_at'])
        if not approved:
            self._persist_canonical_state(project, job.pk, self._source_manifest)
        retained_temporary_names = getattr(final_path, 'retained_temporary_names', ())
        try:
            replacement_options = {'server_side': True} if intensity and settings.USE_S3 else {}
            replace_file_safely(
                job, 'original_video', final_path, 'project_source.mp4', ('update_at',), **replacement_options,
            )
        finally:
            for temporary_name in retained_temporary_names:
                self.storage.delete_temporary(temporary_name)
        self._update(project, ExternalMediaProject.Status.PROCESSING, 90, 'Finalizando seu vídeo')

    @staticmethod
    def _approved_reframe_plans(project, fallback_plans):
        """Applies user transform overrides to the plans already computed by analysis."""
        revision = project.approved_timeline_revision
        manifest = revision.source_manifest or {}
        operations = revision.edit_decision_set.get('operations') or []
        by_source = {
            item.get('source_id'): item
            for item in operations
            if item.get('type') == 'reframe' and item.get('enabled', True)
            # A scoped editor decision is rendered faithfully by the review
            # proxy.  The final assembler still normalizes one source at a
            # time, so it must never pick an arbitrary side of a blade and
            # apply it to the entire source.
            and 'segment_start_ms' not in (item.get('metadata') or {})
        }
        disabled_sources = {
            item.get('source_id')
            for item in operations
            if item.get('type') == 'reframe' and not item.get('enabled', True)
        }
        scoped_manual_sources = {
            item.get('source_id')
            for item in operations
            if item.get('type') == 'reframe'
            and item.get('enabled', True)
            and (item.get('metadata') or {}).get('manual_transform')
            and 'segment_start_ms' in (item.get('metadata') or {})
        }
        fallback_plans = list(fallback_plans or [])
        result = []
        for index, source in enumerate(manifest.get('sources') or []):
            if source.get('id') in disabled_sources or source.get('id') in scoped_manual_sources:
                result.append({'disabled': True})
                continue
            raw_fallback = fallback_plans[index] if index < len(fallback_plans) else None
            fallback = dict(raw_fallback) if raw_fallback else None
            operation = by_source.get(source.get('id'))
            plan_data = dict((operation or {}).get('plan_reference') or fallback or {})
            manual = ((operation or {}).get('metadata') or {}).get('manual_transform')
            plan = dict(plan_data.get('plan') or {})
            if not manual or not plan:
                result.append(plan_data or fallback)
                continue
            analysis_width = int(plan_data.get('analysis_width') or plan.get('crop_width') or 1)
            analysis_height = int(plan_data.get('analysis_height') or plan.get('crop_height') or 1)
            old_width = int(plan.get('crop_width') or analysis_width)
            old_height = int(plan.get('crop_height') or analysis_height)
            scale = min(2.0, max(1.0, float(manual.get('scale') or 1)))
            # A manual transform is an absolute editor composition over the
            # original take. It replaces Auto Reframe; applying it on top of
            # the automatic crop multiplies zoom and Y displacement. Recover
            # the largest cover crop with the delivery aspect ratio. X/Y then
            # choose the crop across the whole original take, including the
            # source area outside the centered cover crop. This is what lets a
            # member recover headroom or lateral content after choosing
            # "Voltar ao original".
            target_ratio = old_width / max(1, old_height)
            source_ratio = analysis_width / max(1, analysis_height)
            if source_ratio >= target_ratio:
                cover_height = analysis_height
                cover_width = min(analysis_width, round(cover_height * target_ratio))
            else:
                cover_width = analysis_width
                cover_height = min(analysis_height, round(cover_width / max(target_ratio, .000001)))
            cover_width = max(2, round(cover_width / 2) * 2)
            cover_height = max(2, round(cover_height / 2) * 2)
            new_width = max(2, round(cover_width / scale / 2) * 2)
            new_height = max(2, round(cover_height / scale / 2) * 2)
            available_x = max(0, analysis_width - new_width)
            available_y = max(0, analysis_height - new_height)
            crop_x = available_x / 2 - float(manual.get('x') or 0) * available_x / 2
            crop_y = available_y / 2 - float(manual.get('y') or 0) * available_y / 2
            crop_x = min(analysis_width - new_width, max(0, crop_x))
            crop_y = min(analysis_height - new_height, max(0, crop_y))
            source_keyframes = plan.get('keyframes') or [{'time_seconds': 0}]
            keyframes = [
                {**keyframe, 'x': crop_x, 'y': crop_y}
                for keyframe in source_keyframes
            ]
            plan_data['plan'] = {
                **plan, 'crop_width': new_width, 'crop_height': new_height, 'keyframes': keyframes,
            }
            result.append(plan_data)
        return result

    @staticmethod
    def _validate_analysis_timeline(configuration, original_duration_ms, final_ranges, *, source_intervals=None):
        analysis_duration_ms = int(configuration.get('analysis_source_duration_ms') or 0)
        analysis_ranges = configuration.get('analysis_source_block_ranges') or []
        if not analysis_duration_ms:
            raise ExternalMediaError('A duração da timeline de análise não foi registrada.')
        duration_drift_ms = abs(original_duration_ms - analysis_duration_ms)
        duration_tolerance_ms = max(1000, round(original_duration_ms * 0.01))
        # Only cuts positioned on a joined master depend on its cumulative
        # clock. Approved source-local cuts do not: old proxy encoder padding
        # can accumulate across dozens of takes without changing any selected
        # source interval. Keep recording this drift, and still validate every
        # take below, but do not use that obsolete global clock to reject them.
        if source_intervals is None and duration_drift_ms > duration_tolerance_ms:
            raise ExternalMediaError(
                'O proxy e o vídeo original perderam sincronismo '
                f'({duration_drift_ms / 1000:.2f}s de diferença).'
            )
        if len(analysis_ranges) != len(final_ranges):
            raise ExternalMediaError('A quantidade de blocos difere entre o proxy e o vídeo original.')
        largest_block_drift_ms = 0
        for analysis, final in zip(analysis_ranges, final_ranges):
            if analysis.get('block_key') != final.get('block_key'):
                raise ExternalMediaError('A ordem dos blocos mudou depois da análise do proxy.')
            analysis_ms = int(analysis.get('end_ms') or 0) - int(analysis.get('start_ms') or 0)
            final_ms = int(final.get('end_ms') or 0) - int(final.get('start_ms') or 0)
            block_drift_ms = abs(analysis_ms - final_ms)
            largest_block_drift_ms = max(largest_block_drift_ms, block_drift_ms)
            if block_drift_ms > max(500, round(max(analysis_ms, final_ms) * 0.01)):
                raise ExternalMediaError(
                    f'O bloco "{analysis.get("block_name") or analysis.get("block_key")}" '
                    'não está sincronizado entre o proxy e o original.'
                )
        return {
            'ok': True,
            'coordinate_space': 'source_local' if source_intervals is not None else 'assembled_master',
            'cumulative_drift_exceeds_master_tolerance': duration_drift_ms > duration_tolerance_ms,
            'analysis_duration_ms': analysis_duration_ms,
            'original_duration_ms': original_duration_ms,
            'duration_drift_ms': duration_drift_ms,
            'largest_block_drift_ms': largest_block_drift_ms,
        }

    @classmethod
    def _remap_analysis_cuts_to_final(cls, cuts, analysis_ranges, final_ranges, final_duration_ms):
        """Translate review-clock cuts onto the freshly assembled delivery clock."""
        if not cuts or not analysis_ranges or len(analysis_ranges) != len(final_ranges):
            return list(cuts)
        remapped = []
        for cut in cuts:
            start_ms = cls._remap_analysis_time_to_final(
                cut.start_ms, analysis_ranges, final_ranges, final_duration_ms,
            )
            end_ms = cls._remap_analysis_time_to_final(
                cut.end_ms, analysis_ranges, final_ranges, final_duration_ms,
            )
            if end_ms <= start_ms:
                continue
            remapped.append(SpeechCut(start_ms, end_ms, cut.kind, cut.label))
        return remapped

    @staticmethod
    def _approved_source_intervals(revision, sources):
        """Resolve kept clips without projecting them onto a new master clock."""
        clips = (revision.timeline or {}).get('clips') or []
        if not clips:
            raise ExternalMediaError('A revisão aprovada não possui trechos de vídeo para renderizar.')
        by_id = {str(source.label): (index, source) for index, source in enumerate(sources)}
        manifest = {
            str(item['id']): item for item in (revision.source_manifest or {}).get('sources', [])
            if (item.get('metadata') or {}).get('render_enabled', True)
        }
        source_master_starts, cursor = {}, 0
        for source in (revision.source_manifest or {}).get('sources', []):
            if not (source.get('metadata') or {}).get('render_enabled', True):
                continue
            trim = source.get('trim') or {}
            start = int(trim.get('start_ms') or 0)
            end = int(trim.get('end_ms') or source.get('duration_ms') or start)
            source_master_starts[str(source.get('id'))] = (cursor, start)
            cursor += max(1, end - start)
        reframe_operations = [
            item for item in ((getattr(revision, 'edit_decision_set', {}) or {}).get('operations') or [])
            if item.get('type') == 'reframe'
        ]
        scoped_reframes = [item for item in reframe_operations if 'segment_start_ms' in (item.get('metadata') or {})]
        result = []
        for clip in clips:
            source_id = str(clip.get('asset_id') or '')
            if source_id not in by_id or source_id not in manifest:
                raise ExternalMediaError('Um vídeo da revisão aprovada não está mais disponível para renderizar.')
            index, source = by_id[source_id]
            approved_trim = manifest[source_id].get('trim') or {}
            if (
                int(approved_trim.get('start_ms') or 0) != int(source.trim_start_ms or 0)
                or (approved_trim.get('end_ms') is not None
                    and int(approved_trim['end_ms']) != source.trim_end_ms)
            ):
                raise ExternalMediaError('Os limites de um take mudaram após a aprovação. Revise a edição antes de renderizar.')
            start = int(clip.get('source_in_ms') or 0) - int(source.trim_start_ms or 0)
            end = int(clip.get('source_out_ms') or 0) - int(source.trim_start_ms or 0)
            if start < 0 or end <= start:
                raise ExternalMediaError('A revisão aprovada contém um trecho de vídeo inválido.')
            master_base, trim_start = source_master_starts.get(source_id, (0, int(source.trim_start_ms or 0)))
            master_start = int(clip.get('master_in_ms', master_base + int(clip.get('source_in_ms') or 0) - trim_start))
            master_end = int(clip.get('master_out_ms', master_base + int(clip.get('source_out_ms') or 0) - trim_start))
            boundaries = {master_start, master_end}
            matching = [
                item for item in scoped_reframes
                if str(item.get('source_id')) == source_id
            ]
            for item in matching:
                metadata = item.get('metadata') or {}
                for boundary in (metadata.get('segment_start_ms'), metadata.get('segment_end_ms')):
                    if boundary is not None and master_start < int(boundary) < master_end:
                        boundaries.add(int(boundary))
            for part_start, part_end in zip(sorted(boundaries), sorted(boundaries)[1:]):
                candidates = [
                    item for item in matching
                    if int((item.get('metadata') or {}).get('segment_start_ms') or 0) <= part_start
                    < int((item.get('metadata') or {}).get('segment_end_ms') or 0)
                ]
                # Revisions retain earlier operations for audit/undo. Match the
                # editor: the latest explicit manual/disabled choice wins over
                # an inherited auto-reframe covering the same range.
                selected = next(
                    (
                        item for item in reversed(candidates)
                        if not item.get('enabled', True)
                        or (item.get('metadata') or {}).get('manual_transform') is not None
                    ),
                    candidates[-1] if candidates else None,
                )
                if selected is None:
                    global_reframes = [item for item in reframe_operations
                                       if str(item.get('source_id')) == source_id
                                       and 'segment_start_ms' not in (item.get('metadata') or {})]
                    selected = next(
                        (item for item in reversed(global_reframes)
                         if not item.get('enabled', True)
                         or (item.get('metadata') or {}).get('manual_transform') is not None),
                        global_reframes[-1] if global_reframes else None,
                    )
                transform = (
                    (selected.get('metadata') or {}).get('manual_transform')
                    if selected and selected.get('enabled', True)
                    else None
                )
                if not transform and (selected is None or selected.get('enabled', True)):
                    transform = next(({key: effect[key] for key in ('scale', 'x', 'y', 'rotation', 'fit') if key in effect}
                                      for effect in clip.get('effects') or [] if effect.get('type') == 'transform'), None)
                automatic_plan = (selected or {}).get('plan_reference') if selected and selected.get('enabled', True) and not transform else None
                if selected and selected.get('enabled', True) and not transform and not automatic_plan:
                    automatic_plan = next((item.get('plan_reference') for item in reframe_operations
                                           if str(item.get('source_id')) == source_id
                                           and item.get('enabled', True) and item.get('plan_reference')
                                           and 'segment_start_ms' not in (item.get('metadata') or {})), None)
                if automatic_plan and not automatic_plan.get('plan'):
                    automatic_plan = None
                result.append({
                    'source_id': source_id, 'source_index': index,
                    'start_ms': start + part_start - master_start,
                    'end_ms': start + part_end - master_start,
                    'manual_transform': transform,
                    'restore_original': bool(selected and not selected.get('enabled', True)),
                    'auto_reframe_plan': automatic_plan,
                })
        return result

    @staticmethod
    def _cuts_from_approved_timeline(revision, final_ranges, final_duration_ms):
        """Build delivery cuts from the exact kept clips approved in the editor."""
        timeline = revision.timeline or {}
        clips = timeline.get('clips') or []
        manifest_sources = [
            source for source in (revision.source_manifest or {}).get('sources', [])
            if (source.get('metadata') or {}).get('render_enabled', True)
        ]
        if not clips or len(manifest_sources) != len(final_ranges):
            return None
        source_ranges = {}
        for source, final in zip(manifest_sources, final_ranges):
            trim = source.get('trim') or {}
            trim_start_ms = int(trim.get('start_ms') or 0)
            source_duration_ms = int(
                source.get('duration_ms')
                or (source.get('metadata') or {}).get('duration_ms')
                or trim.get('end_ms')
                or trim_start_ms
            )
            trim_end_ms = min(source_duration_ms, int(trim.get('end_ms') or source_duration_ms))
            source_ranges[str(source.get('id'))] = {
                'trim_start_ms': trim_start_ms,
                'analysis_duration_ms': max(0, trim_end_ms - trim_start_ms),
                'final_start_ms': int(final.get('start_ms') or 0),
                'final_end_ms': int(final.get('end_ms') or 0),
            }
        kept = []
        for clip in clips:
            target = source_ranges.get(str(clip.get('asset_id') or ''))
            if not target:
                return None
            local_start = max(0, int(clip.get('source_in_ms') or 0) - target['trim_start_ms'])
            local_end = max(local_start, int(clip.get('source_out_ms') or 0) - target['trim_start_ms'])
            start_ms = (
                target['final_start_ms'] if local_start <= 0
                else min(target['final_end_ms'], target['final_start_ms'] + local_start)
            )
            end_ms = (
                target['final_end_ms']
                if local_end >= target['analysis_duration_ms']
                else min(target['final_end_ms'], target['final_start_ms'] + local_end)
            )
            if end_ms > start_ms:
                kept.append((start_ms, end_ms))
        if not kept:
            return None
        merged = []
        for start_ms, end_ms in sorted(kept):
            if merged and start_ms <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end_ms))
            else:
                merged.append((start_ms, end_ms))
        cuts, cursor = [], 0
        for start_ms, end_ms in merged:
            if start_ms > cursor:
                cuts.append(SpeechCut(cursor, start_ms, 'timeline', 'Corte aprovado no editor'))
            cursor = max(cursor, end_ms)
        if cursor < int(final_duration_ms):
            cuts.append(SpeechCut(cursor, int(final_duration_ms), 'timeline', 'Corte aprovado no editor'))
        return cuts

    @staticmethod
    def _remap_analysis_time_to_final(value_ms, analysis_ranges, final_ranges, final_duration_ms):
        value_ms = max(0, int(value_ms))
        for analysis, final in zip(analysis_ranges, final_ranges):
            analysis_start = int(analysis.get('start_ms') or 0)
            analysis_end = int(analysis.get('end_ms') or analysis_start)
            if value_ms > analysis_end:
                continue
            final_start = int(final.get('start_ms') or 0)
            final_end = int(final.get('end_ms') or final_start)
            # The media is never time-stretched between analysis and delivery.
            # Preserve the offset inside the take, while clamping a proxy-only
            # trailing frame to the real end of its high-resolution source.
            offset = max(0, value_ms - analysis_start)
            return min(final_end, final_start + offset)
        return min(max(0, int(final_duration_ms)), value_ms)

    def _replace_source_audio(self, project, revision, video_path, workdir, duration_ms, tail):
        clips = [
            clip for clip in revision.timeline['source_audio_clips']
            if clip.get('enabled', True) and not clip['muted'] and clip['volume'] > 0
        ]
        manifest = {source['id']: source for source in revision.source_manifest['sources']}
        paths = {}

        def source_path(asset_id):
            source = manifest[asset_id]
            storage_name = source['storage_name']
            if storage_name not in paths:
                field = SourceManifestBuilder.resolve_field(project, source)
                paths[storage_name] = self.storage.ffmpeg_input(field)
            return paths[storage_name]

        # Keep the legacy audio on any source whose streams could not be
        # identified when this snapshot was saved.
        for video in revision.timeline['clips']:
            if not video.get('source_audio_managed') and self.assembly._has_audio(source_path(video['asset_id'])):
                clips.append(source_audio.original_audio(video, None))
        clip_paths = [source_path(clip['asset_id']) for clip in clips]
        source_filters = {
            path: ','.join(self.assembly._audio_timeline_filters(path)) + ',' for path in set(clip_paths)
        }
        return AudioMixingService(self.assembly.runner).replace_source_audio(
            video_path, clip_paths, clips, workdir / 'source-audio-mixed.mp4', duration_ms,
            source_filters=source_filters, black_tail_ms=tail,
        )

    def _mix_narrations(self, project, timeline, video_path, workdir):
        from ..models.external_media import ProjectNarration
        from .editor_audio_mix import bus_gain
        from .narration import timeline_clips

        gain = bus_gain(timeline.get('audio_mix') or {}, 'narration')
        clips = [{**clip, 'volume': clip['volume'] * gain} for clip in timeline_clips(timeline)
                 if gain and not clip['muted'] and clip['volume'] > 0]
        if not clips:
            return video_path
        ids = {clip['narration_id'] for clip in clips}
        media = {
            str(item.public_id): item for item in project.narrations.filter(
                public_id__in=ids, status=ProjectNarration.Status.READY,
            ).exclude(audio_file='')
        }
        if media.keys() != ids:
            raise ExternalMediaError('Uma narração aprovada está indisponível para renderização.')
        paths = {}
        for source_id, narration in media.items():
            path = workdir / f'narration-{source_id}.mp3'
            self.storage.copy_to_local(narration.audio_file, path, purpose='narration-render')
            paths[source_id] = path
        runner = self.assembly.runner
        duration_ms = SpeechEditService(runner).duration_ms(video_path)
        return AudioMixingService(runner).mix_narrations(
            video_path, [paths[clip['narration_id']] for clip in clips], clips,
            workdir / 'narration-mixed.mp4', duration_ms,
            protect_peaks=self._has_clip_audio_effects(timeline),
        )

    @staticmethod
    def _has_clip_audio_effects(timeline):
        return any(
            is_processed(clip.get('audio_effects'))
            for lane in ('music_tracks', 'narration_clips', 'source_audio_clips')
            for clip in timeline.get(lane, [])
        )

    def _finalize_audio(self, project, job, workdir, video_path, music_path, plan):
        """Process dialogue, mix music and narration, then master the result."""
        from .editor_audio_mix import bus_gain, editor_ducking

        version = project_editor_settings(project)
        revision = project.approved_timeline_revision or project.current_timeline_revision
        revision_timeline = (revision.timeline if revision else {}) or {}
        revision_mix = dict(revision_timeline.get('audio_mix') or {})
        music_volume = bus_gain(revision_mix, 'music', max(0.0, min(1.0, float(
            revision_timeline.get('music_volume', revision_mix.get('music_volume', version.music_volume))
        ))))
        original_gain = bus_gain(revision_mix, 'original')
        final_path = video_path
        retained_temporary_names = []
        noise_metrics = None
        if version.audio_noise_cleanup_enabled:
            cleanup_settings = NoiseCleanupSettings.from_config(version.audio_noise_cleanup_config)
            decisions = self._noise_reduction_decisions(project)
            if decisions:
                cleaned_path = workdir / 'noise_cleaned.mp4'
                with self.storage.staged_processing_input(
                    final_path, f'project-{project.public_id}-noise-cleanup', retain_temporary=True,
                ) as processing_input:
                    cleanup_result = AudioCleanupService(self.assembly.runner).apply(
                        processing_input, cleaned_path, decisions, settings_=cleanup_settings,
                    )
                temporary_name = getattr(processing_input, 'storage_name', '')
                if isinstance(cleanup_result.path, RemoteMediaSource):
                    # The no-op result still points at this staged S3 object.
                    # Keep it through the remaining audio stages or until it is
                    # persisted as the job's final original video below.
                    retained_temporary_names.append(temporary_name)
                else:
                    self.storage.delete_temporary(temporary_name)
                final_path = cleanup_result.path
                noise_metrics = cleanup_result.metrics
            self._step(project, 'audio_noise_cleanup', ProjectPipelineStep.Status.FINISHED)
        dialogue_metrics = None
        if version.dialogue_processing_enabled:
            speech_blocks = self._speech_blocks_for_job(job)
            protected_ranges = self._protected_ranges_ms(project, plan)
            # The preceding noise pass may have staged and removed the original
            # local master. Measure the current output, not that stale path.
            duration_ms = SpeechEditService(self.assembly.runner).duration_ms(final_path)
            dialogue_settings = DialogueSettings.from_config(version.dialogue_processing_config)
            processed_path = workdir / 'dialogue_processed.mp4'
            with self.storage.staged_processing_input(
                final_path, f'project-{project.public_id}-dialogue',
            ) as processing_input:
                dialogue_result = DialogueProcessor(self.assembly.runner).process(
                    processing_input, processed_path,
                    duration_ms=duration_ms,
                    speech_blocks=speech_blocks,
                    protected_ranges=protected_ranges,
                    settings_=dialogue_settings,
                )
            final_path = dialogue_result.path
            dialogue_metrics = dialogue_result.metrics
            self._step(project, 'dialogue_processing', ProjectPipelineStep.Status.FINISHED)
        mix_metrics = None
        if music_path:
            mixing_enabled = version.audio_mixing_enabled
            editor_duck = editor_ducking(revision_timeline, version)
            speech_blocks = self._speech_blocks_for_job(job) if editor_duck is None and mixing_enabled else []
            protected_ranges = self._protected_ranges_ms(project, plan) if mixing_enabled else []
            duration_ms = SpeechEditService(self.assembly.runner).duration_ms(final_path)
            ducking_settings = DuckingSettings.from_config(
                revision_mix or version.audio_mixing_config,
            )
            revision_ducking = ducking_options(revision_mix)
            mixed_path = workdir / 'audio_mixed.mp4'
            with self.storage.staged_processing_input(
                final_path, f'project-{project.public_id}-audio-mix',
            ) as processing_input:
                mix_result = AudioMixingService(self.assembly.runner).mix(
                    processing_input, music_path, mixed_path,
                    music_volume=music_volume,
                    duration_ms=duration_ms,
                    speech_blocks=speech_blocks,
                    protected_ranges=protected_ranges,
                    settings_=ducking_settings,
                    ducking_enabled=mixing_enabled and bool(
                        revision_ducking.get('enabled', version.audio_ducking_enabled)
                    ),
                    spectral_enabled=mixing_enabled and bool(
                        revision_ducking.get('spectral_enabled', version.audio_spectral_ducking_enabled)
                    ),
                    music_keyframes=revision_mix.get('music_keyframes') or [],
                    editor_envelope=(editor_duck['envelope'] or [(0, 1), (duration_ms, 1)]) if editor_duck is not None else None,
                    original_gain=original_gain,
                    protect_peaks=self._has_clip_audio_effects(revision_timeline),
                    scheduled_music=any(
                        clip.get('start_ms') is not None and clip.get('end_ms') is not None
                        for clip in (revision_timeline.get('music_tracks') or [])
                    ),
                )
            final_path = mix_result.path
            mix_metrics = mix_result.metrics
            self._step(project, 'audio_mixing', ProjectPipelineStep.Status.FINISHED)
        elif original_gain != 1:
            output = workdir / 'editor-original-gain.mp4'
            self.assembly.runner.run([
                settings.FFMPEG_BINARY, '-y', '-i', FFmpegRunner.input_arg(final_path),
                '-map', '0:v:0', '-map', '0:a:0?', '-c:v', 'copy', '-af', f'volume={original_gain:.6f}',
                '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', str(output),
            ])
            final_path = output
        if revision_timeline.get('narration_clips'):
            final_path = self._mix_narrations(project, revision_timeline, final_path, workdir)
        master_metrics = None
        if version.audio_mastering_enabled and version.mastering_profile:
            mastered_path = workdir / 'audio_mastered.mp4'
            target = MasteringTarget.from_profile(version.mastering_profile)
            with self.storage.staged_processing_input(
                final_path, f'project-{project.public_id}-mastering',
            ) as processing_input:
                master_result = AudioMasteringService(self.assembly.runner).master(
                    processing_input, mastered_path, target,
                )
            final_path = master_result.path
            master_metrics = {
                **master_result.metrics,
                'validation': AudioValidationService().validate(final_path, version.mastering_profile),
            }
            self._step(project, 'audio_mastering', ProjectPipelineStep.Status.FINISHED)
        if dialogue_metrics or mix_metrics or master_metrics or noise_metrics:
            audio_metrics = {}
            if noise_metrics:
                audio_metrics['noise_cleanup'] = noise_metrics
            if dialogue_metrics:
                audio_metrics['dialogue'] = dialogue_metrics
            if mix_metrics:
                audio_metrics['mixing'] = mix_metrics
            if master_metrics:
                audio_metrics['mastering'] = master_metrics
            project.configuration = {**(project.configuration or {}), 'audio_metrics': audio_metrics}
            project.save(update_fields=['configuration', 'update_at'])
        if retained_temporary_names:
            if isinstance(final_path, RemoteMediaSource):
                final_path.retained_temporary_names = tuple(retained_temporary_names)
            else:
                for temporary_name in retained_temporary_names:
                    self.storage.delete_temporary(temporary_name)
        return final_path

    @staticmethod
    def _noise_reduction_decisions(project):
        revision = project.approved_timeline_revision or project.current_timeline_revision
        operations = []
        if revision:
            operations = revision.edit_decision_set.get('operations') or []
        else:
            operations = ((project.configuration or {}).get('edit_decision_set') or {}).get('operations') or []
        decisions = []
        for item in operations:
            if item.get('type') != 'audio_noise_reduction':
                continue
            metadata = item.get('metadata') or {}
            start_ms = int(item.get('source_in_ms') or 0)
            end_ms = int(item.get('source_out_ms') or start_ms)
            if metadata.get('mode') == ReductionMode.GLOBAL:
                end_ms = max(end_ms, start_ms + 1)
            decisions.append(NoiseReductionDecision(
                start_ms,
                end_ms,
                metadata.get('mode', ReductionMode.LOCAL),
                metadata.get('strength', 'LIGHT'),
                metadata.get('source', 'AUTO_NOISE_ANALYSIS'),
                metadata.get('noise_type', 'UNKNOWN_NOISE'),
                bool(item.get('enabled', False)),
                metadata.get('recommended_action', 'REVIEW'),
                bool(metadata.get('speech_overlap')),
                float(item.get('confidence') or 0),
                metadata.get('label') or item.get('reason') or '',
                metadata.get('event_index'),
            ))
        if decisions:
            return decisions
        stored = (project.configuration or {}).get('noise_reduction_decisions') or []
        return [NoiseReductionDecision.from_dict(item) for item in stored if item.get('enabled')]

    @staticmethod
    def _speech_blocks_for_job(job, gap_threshold_ms=450):
        """Speech Blocks for ducking, derived from the already-grouped subtitle cues.

        Cue timestamps live in the same (post speech-edit) timeline as the final master
        video, so no extra remapping is needed here.
        """
        track = job.subtitle_tracks.filter(is_source=True).prefetch_related('cues').first()
        if not track:
            return []
        return group_speech_blocks(
            [(cue.start_ms, cue.end_ms) for cue in track.cues.all()],
            gap_threshold_ms=gap_threshold_ms,
        )

    @staticmethod
    def _subtitle_protected_ranges(project):
        """Protected spans in the same edited clock as the approved captions.

        Analysis configuration is retained for transcription/source processing.
        It cannot describe the delivery positions after member cuts/reordering.
        """
        revision = getattr(project, 'approved_timeline_revision', None)
        if not revision:
            return (project.configuration or {}).get('protected_block_ranges') or []
        sources = {
            str(source.get('id')): source
            for source in (revision.source_manifest or {}).get('sources') or []
        }
        ranges = []
        for clip in (revision.timeline or {}).get('clips') or []:
            source = sources.get(str(clip.get('asset_id')), {})
            if not (clip.get('skip_extra_processing') or (source.get('metadata') or {}).get('skip_extra_processing')):
                continue
            start, end = int(clip['timeline_in_ms']), int(clip['timeline_out_ms'])
            if end > start:
                ranges.append({
                    'start_ms': start, 'end_ms': end,
                    'source_id': clip.get('asset_id'),
                    'block_key': source.get('block_key') or (clip.get('block') or {}).get('key'),
                })
        return ranges

    @staticmethod
    def _protected_ranges_ms(project, plan):
        """"Manter bloco intacto" ranges, remapped onto the post speech-edit timeline."""
        if getattr(project, 'approved_timeline_revision', None):
            # Approved source intervals already include every cut and move.
            # Remapping with the original speech plan again shifts them twice.
            return [(item['start_ms'], item['end_ms'])
                    for item in ExternalMediaProjectPipeline._subtitle_protected_ranges(project)]
        ranges = (project.configuration or {}).get('protected_block_ranges') or []
        remap = plan.remap_time if plan else (lambda ms: ms)
        return [
            (remap(item.get('start_ms') or 0), remap(item.get('end_ms') or 0))
            for item in ranges
        ]

    @staticmethod
    def ensure_editor_render_job(project, *, subtitle_style=None):
        if project.render_job_id:
            return project.render_job
        version = project_editor_settings(project)
        style = subtitle_style or version.subtitle_style or SubtitleStyle.objects.filter(is_active=True).first()
        if not style:
            raise ValueError('Cadastre um estilo de legenda ativo para finalizar o projeto.')
        job = ExternalMediaJob.objects.create(
            created_by=project.created_by, processing_project=project, name=project.name,
            original_language=version.original_language, output_languages=list(version.output_languages),
            preset=version.preset, subtitle_style=style, status=ExternalMediaJob.Status.AWAITING_REVIEW,
        )
        project.render_job = job
        project.save(update_fields=['render_job', 'update_at'])
        return job

    def _create_render_job(self, project, assembled):
        version = project_editor_settings(project)
        output_languages = list(version.output_languages)
        plugin_codes = {plugin.code for plugin in self.templates.enabled_plugins(project)}
        if MediaTemplatePlugin.Code.TRANSLATION_EN not in plugin_codes:
            output_languages = [version.original_language]
        # Cada reprocessamento recebe um job próprio. Isso preserva o histórico do
        # projeto e evita que os resultados de uma execução antiga sejam sobrescritos.
        job = ExternalMediaJob(created_by=project.created_by, processing_project=project)
        job.name = project.name
        job.original_language = version.original_language
        job.output_languages = output_languages
        job.translation_model = project.configuration.get('translation_model', 'gpt-4.1-mini')
        job.preset = version.preset
        job.subtitle_style = version.subtitle_style or SubtitleStyle.objects.filter(is_active=True).first()
        job.translated_subtitle_style = version.translated_subtitle_style or job.subtitle_style
        if not job.subtitle_style:
            raise ExternalMediaError('O template precisa de um estilo de legenda ativo.')
        job.status = ExternalMediaJob.Status.PENDING
        job.progress = 5
        with assembled.open('rb') as source:
            job.original_video.save('project_source.mp4', File(source), save=False)
        job.save()
        project.render_job = job
        project.save(update_fields=['render_job', 'update_at'])
        return job

    @staticmethod
    def _get_project(project_id):
        queryset = ExternalMediaProject.objects.select_related(
            'template_version__preset',
            'template_version__subtitle_style',
            'template_version__translated_subtitle_style',
            'created_by',
            'render_job',
            'current_timeline_revision',
            'approved_timeline_revision',
        ).prefetch_related('template_version__blocks', 'template_version__plugins', 'block_media')
        if isinstance(project_id, str):
            try:
                return queryset.get(public_id=uuid.UUID(project_id))
            except ValueError:
                pass
        return queryset.get(pk=project_id)

    @staticmethod
    def _update(project, status, progress, step):
        project.status = status
        project.progress = progress
        project.current_step = step
        project.error_message = ''
        if not project.started_at:
            project.started_at = timezone.now()
        project.save(update_fields=[
            'status', 'progress', 'current_step', 'error_message', 'started_at', 'update_at',
        ])

    @staticmethod
    def _step(project, code, status, message=''):
        now = timezone.now()
        values = {'status': status, 'message': message}
        if status == ProjectPipelineStep.Status.RUNNING:
            values.update(started_at=now, progress=20)
        elif status in {ProjectPipelineStep.Status.FINISHED, ProjectPipelineStep.Status.SKIPPED}:
            values.update(finished_at=now, progress=100)
        ProjectPipelineStep.objects.filter(project=project, code=code).update(**values)

    @staticmethod
    def _fail(project, message):
        project.status = ExternalMediaProject.Status.ERROR
        project.current_step = 'Processamento interrompido'
        project.error_message = message
        project.save(update_fields=['status', 'current_step', 'error_message', 'update_at'])
        ProjectPipelineStep.objects.filter(
            project=project, status=ProjectPipelineStep.Status.RUNNING,
        ).update(
            status=ProjectPipelineStep.Status.ERROR,
            # ProjectPipelineStep.message is a CharField(255); the project itself
            # retains the complete diagnostic in its TextField.
            message=(message or '')[:255],
            finished_at=timezone.now(),
        )


class ExternalMediaPipeline:
    def __init__(self):
        self.storage = StorageService()
        self.audio = AudioExtractor()
        self.transcription = TranscriptionService()
        self.translation = TranslationService()
        self.subtitles = SubtitleService()
        self.renderer = RenderService(subtitle_service=self.subtitles)
        self.speech_analyzer = SpeechEditAnalyzer()
        self.speech_editor = SpeechEditService(self.audio.runner)
        self.off_context_analyzer = OffContextAnalyzer()
        self.quality = MediaQualityService(self.audio.runner)

    def create_dashboard_thumbnail(self, job, source, workdir):
        """Persist a compact still from the final video for project cards.

        A thumbnail is helpful metadata only, so an extraction failure must not
        invalidate an otherwise successful render.
        """
        thumbnail_path = workdir / 'dashboard-thumbnail.jpg'
        try:
            self.audio.runner.run([
                settings.FFMPEG_BINARY, '-y', '-ss', '1',
                '-i', FFmpegRunner.input_arg(source), '-frames:v', '1',
                '-vf', 'scale=640:-2', '-q:v', '3', str(thumbnail_path),
            ])
            if not thumbnail_path.exists() or not thumbnail_path.stat().st_size:
                raise ExternalMediaError('O vídeo não possui um quadro disponível para a miniatura.')
            self.storage.save_asset(
                job,
                MediaAsset.Kind.THUMBNAIL,
                job.original_language,
                thumbnail_path,
                thumbnail_path.name,
            )
        except Exception:
            logger.warning('dashboard_thumbnail_failed job=%s', job.pk, exc_info=True)

    def prepare_subtitle_tracks(self, job_id):
        job = self._get_job(job_id)
        try:
            self._update(job, ExternalMediaJob.Status.EXTRACTING_AUDIO, 12, 'Preparando o áudio')
            media_input = media_input_factory(job.original_video)
            with JobWorkspace(
                job.public_id,
                'subtitle-analysis',
                estimated_bytes=media_input.workspace_estimate(needs_proxy=True),
            ) as workspace:
                workdir = workspace.path
                video_path = media_input.get_ffmpeg_input()
                self._update(job, ExternalMediaJob.Status.TRANSCRIBING, 30, 'Preparando as legendas')
                project = getattr(job, 'project', None)
                preserve_disfluencies = bool(project and any(
                    plugin.code == MediaTemplatePlugin.Code.FILLER_REMOVAL
                    for plugin in TemplateService.enabled_plugins(project)
                ))
                from .take_suggestions import cached_project_transcript
                detailed = cached_project_transcript(
                    project, self._transcription_language(job), source=video_path,
                ) if project else None
                if detailed is None:
                    chunks = self.audio.extract(video_path, workdir)
                    detailed = self.transcription.transcribe_detailed(
                        chunks,
                        self._transcription_language(job),
                        preserve_disfluencies=preserve_disfluencies,
                    )
                    if project and any(item.granularity != 'word' for item in detailed):
                        cached_words = cached_project_transcript(
                            project, self._transcription_language(job),
                            source=video_path, allow_partial=True,
                        ) or []
                        detailed = self.transcription.recover_cached_words(detailed, cached_words)
                # Off-context detection reasons about the raw, un-edited transcript
                # (same timeline as the freshly assembled master) so its suggested
                # cuts line up with `remove_segment` operations at final render.
                self._apply_off_context_detection(job, video_path, detailed)
                self._update(job, ExternalMediaJob.Status.TRANSCRIBING, 36, 'Ajustando o áudio do vídeo')
                video_path, detailed = self._apply_background_voice_removal(job, video_path, workdir, detailed)
                detailed = self._apply_speech_edit(job, video_path, workdir, detailed)
                detailed = self.transcription.exclude_protected_ranges(
                    detailed,
                    (project.configuration or {}).get('protected_block_ranges') if project else [],
                )
                if project and project.block_media.filter(camera_role='SECONDARY').exists():
                    project.configuration = {**(project.configuration or {}), 'multicam_words': [
                        {'start_ms': item.start_ms, 'end_ms': item.end_ms, 'text': item.text}
                        for item in detailed if item.granularity == 'word'
                    ]}
                    project.save(update_fields=['configuration', 'update_at'])
                boundaries = self._block_boundaries_ms(job)
                segments = self.transcription.group_for_subtitles(detailed, boundaries)
                self._update(job, ExternalMediaJob.Status.GENERATING_SUBTITLES, 52, 'Sincronizando as legendas')
                source_track = self._save_source_track(job, segments)
                if project and not source_track.human_reviewed:
                    ambiguous = [
                        item for item in detailed
                        if item.granularity != 'word'
                        and any(item.start_ms < boundary < item.end_ms for boundary in boundaries)
                    ]
                    review_cues = [
                        {'index': index, 'text': segment.text, 'start_ms': segment.start_ms, 'end_ms': segment.end_ms}
                        for index, segment in enumerate(segments, 1)
                        if any(segment.text == item.text and segment.start_ms >= item.start_ms
                               and segment.end_ms <= item.end_ms for item in ambiguous)
                    ]
                    project.configuration = {
                        **(project.configuration or {}),
                        'caption_timing_review': {'job_id': job.pk, 'cues': review_cues},
                    }
                    project.save(update_fields=['configuration', 'update_at'])
                targets = [language for language in job.output_languages if language != job.original_language]
                for index, language in enumerate(targets):
                    progress = 58 + round((index / max(1, len(targets))) * 22)
                    self._update(job, ExternalMediaJob.Status.TRANSLATING, progress, f'Preparando legendas em {language.upper()}')
                    self.translation.translate_track(source_track, language, job.translation_model)
                noise_input = media_input_factory(job.original_video).get_ffmpeg_input()
                self._apply_noise_analysis(job, noise_input, source_track, workdir=workdir)
            self._update(job, ExternalMediaJob.Status.TRANSLATING, 82, 'Legendas prontas')
        except (ExternalMediaError, AIServiceError) as exc:
            self._fail(job, str(exc))
            raise
        except Exception:
            logger.exception('Erro inesperado no job de mídia %s', job_id)
            self._fail(job, 'Ocorreu um erro inesperado durante o processamento.')
            raise

    def prepare_subtitles(self, job_id):
        self.prepare_subtitle_tracks(job_id)
        self.render_outputs(job_id)

    def render_outputs(self, job_id, revision=None, *, stream_video=False, project_progress=None):
        job = self._get_job(job_id)
        try:
            if not job.processing_project_id:
                job.started_at = timezone.now()
                job.finished_at = None
                job.save(update_fields=['started_at', 'finished_at', 'update_at'])
            self._update(job, ExternalMediaJob.Status.RENDERING, 86, 'Finalizando seu vídeo')
            media_input = media_input_factory(job.original_video)
            with JobWorkspace(
                job.public_id,
                'subtitle-render',
                estimated_bytes=media_input.workspace_estimate(
                    output_count=max(1, len(job.output_languages)),
                ),
            ) as workspace:
                workdir = workspace.path
                video_path = media_input.get_ffmpeg_input()
                source_report = self.quality.validate_media(video_path)
                source_report.require_ok()
                source_duration_ms = source_report.metrics['duration_ms']
                from .caption_visibility import visible_caption_tracks
                tracks = visible_caption_tracks(self._ordered_output_tracks(job), revision)
                if not tracks:
                    raise ExternalMediaError('Nenhuma legenda foi encontrada para renderização.')
                from .caption_design import resolve_caption_style

                source_style = resolve_caption_style(job, revision, 'source')
                translated_style = resolve_caption_style(job, revision, 'translated')
                for track in tracks:
                    srt_path = workdir / f'legenda_{track.language}.srt'
                    vtt_path = workdir / f'legenda_{track.language}.vtt'
                    style = source_style if track.language == job.original_language else translated_style
                    self.subtitles.write_srt(track, srt_path, style)
                    self.subtitles.write_vtt(track, vtt_path, style)
                    self.storage.save_asset(job, MediaAsset.Kind.SRT, track.language, srt_path, srt_path.name)
                    self.storage.save_asset(job, MediaAsset.Kind.VTT, track.language, vtt_path, vtt_path.name)

                def save_streamed_video(selected, output, language, style, translated=None):
                    project_progress('Codificando vídeo final')
                    with self.storage.streamed_video(
                        f'job-{job.public_id}-subtitle',
                        lambda storage, name: self.renderer.render_tracks(
                            video_path, selected, output, job.preset, style, workdir,
                            job.original_language, translated, stream_target=(storage, name),
                        ),
                    ) as result:
                        self.quality.validate_media(result, expected_duration_ms=source_duration_ms).require_ok()
                        project_progress('Enviando vídeo ao armazenamento')
                        self.storage.save_asset(job, MediaAsset.Kind.VIDEO, language, result, output.name)
                        if len(tracks) == 1 or len(selected) > 1:
                            self._remove_stale_video_assets(job, keep_language=language)

                if self._should_render_dual_subtitle_video(job, tracks):
                    languages = '_'.join(track.language for track in tracks[:2])
                    video_output = workdir / f'video_{languages}.mp4'
                    with timed_step('render_dual_subtitle_video', languages=languages):
                        if stream_video:
                            save_streamed_video(tracks[:2], video_output, job.original_language, source_style, translated_style)
                        else:
                            self.renderer.render_tracks(
                                video_path, tracks[:2], video_output, job.preset,
                                source_style,
                                workdir,
                                job.original_language,
                                translated_style,
                            )
                            output_report = self.quality.validate_media(
                                video_output, expected_duration_ms=source_duration_ms,
                            )
                            output_report.require_ok()
                            self._remove_stale_video_assets(job, keep_language=job.original_language)
                            self.storage.save_asset(
                                job, MediaAsset.Kind.VIDEO, job.original_language, video_output, video_output.name,
                            )
                            video_output.unlink(missing_ok=True)
                    self._update(job, ExternalMediaJob.Status.RENDERING, 99, 'Vídeo bilingue concluído')
                else:
                    if revision and len(tracks) == 1 and not stream_video:
                        self._remove_stale_video_assets(job, tracks[0].language)
                    for index, track in enumerate(tracks):
                        video_output = workdir / f'video_{track.language}.mp4'
                        with timed_step('render_language_video', language=track.language):
                            if stream_video:
                                save_streamed_video(
                                    [track], video_output, track.language,
                                    source_style if track.language == job.original_language else translated_style,
                                )
                            else:
                                self.renderer.render(
                                    video_path,
                                    track,
                                    video_output,
                                    job.preset,
                                    source_style if track.language == job.original_language else translated_style,
                                    workdir,
                                )
                                output_report = self.quality.validate_media(
                                    video_output, expected_duration_ms=source_duration_ms,
                                )
                                output_report.require_ok()
                                self.storage.save_asset(
                                    job, MediaAsset.Kind.VIDEO, track.language, video_output, video_output.name,
                                )
                                video_output.unlink(missing_ok=True)
                        self._update(
                            job,
                            ExternalMediaJob.Status.RENDERING,
                            88 + round(((index + 1) / len(tracks)) * 11),
                            f'Vídeo {track.language.upper()} concluído',
                        )
                output_asset = job.assets.filter(kind=MediaAsset.Kind.VIDEO).order_by('pk').first()
                if output_asset:
                    self.create_dashboard_thumbnail(
                        job,
                        media_input_factory(output_asset.file).get_ffmpeg_input(),
                        workdir,
                    )
            job.status = ExternalMediaJob.Status.FINISHED
            job.progress = 100
            job.current_step = 'Processamento finalizado'
            job.finished_at = timezone.now()
            job.error_message = ''
            job.save(update_fields=['status', 'progress', 'current_step', 'finished_at', 'error_message', 'update_at'])
        except ExternalMediaError as exc:
            self._fail(job, str(exc))
            raise
        except Exception:
            logger.exception('Erro inesperado na renderização do job %s', job_id)
            self._fail(job, 'Ocorreu um erro inesperado durante a renderização.')
            raise

    @staticmethod
    def _get_job(job_id):
        queryset = ExternalMediaJob.objects.select_related(
            'subtitle_style', 'translated_subtitle_style', 'preset', 'project__template_version',
        )
        if isinstance(job_id, str):
            try:
                public_id = uuid.UUID(job_id)
            except ValueError:
                return queryset.get(pk=job_id)
            return queryset.get(public_id=public_id)
        return queryset.get(pk=job_id)

    @staticmethod
    def _ordered_output_tracks(job):
        tracks = list(job.subtitle_tracks.filter(language__in=job.output_languages).prefetch_related('cues'))
        language_order = {language: index for index, language in enumerate(job.output_languages)}
        return sorted(tracks, key=lambda track: language_order.get(track.language, 999))

    @staticmethod
    def _should_render_dual_subtitle_video(job, tracks):
        project = getattr(job, 'project', None)
        version = project_editor_settings(project) if project else None
        default_settings = getattr(version, 'default_settings', None) or {}
        return (
            (default_settings.get('language_mode') == 'translated'
             or bool(project and getattr(project, 'is_free', False)
                     and (project.configuration or {}).get('bilingual_captions')))
            and len(tracks) >= 2
            and any(track.language != job.original_language for track in tracks)
        )

    @staticmethod
    def _remove_stale_video_assets(job, keep_language):
        stale_assets = MediaAsset.objects.filter(job=job, kind=MediaAsset.Kind.VIDEO).exclude(language=keep_language)
        for asset in stale_assets:
            from website.services.content_deliveries import is_retained_file
            if not is_retained_file(asset.file.name):
                asset.file.delete(save=False)
            asset.delete(force_policy=HARD_DELETE)

    @staticmethod
    def _block_boundaries_ms(job):
        """Interior timeline points where one template block ends and the next begins.

        Used so subtitle cues are grouped independently per block and never mix the
        tail of one block's speech with the start of the next one's.
        """
        project = getattr(job, 'project', None)
        if not project:
            return []
        ranges = (project.configuration or {}).get('block_ranges') or []
        valid = [
            item for item in ranges
            if int(item.get('end_ms') or 0) > int(item.get('start_ms') or 0)
        ]
        boundaries = []
        for left, right in zip(valid, valid[1:]):
            left_identity = (left.get('block_id'), left.get('block_key'))
            right_identity = (right.get('block_id'), right.get('block_key'))
            if left_identity != right_identity or left_identity == (None, None):
                boundaries.append(int(left['end_ms']))
        return sorted(set(boundaries))

    @staticmethod
    def _transcription_language(job):
        project = getattr(job, 'project', None)
        version = project_editor_settings(project) if project else None
        default_settings = getattr(version, 'default_settings', None) or {}
        if default_settings.get('language_mode') == 'bilingual_source':
            return None
        return job.original_language

    def _apply_off_context_detection(self, job, video_path, detailed):
        """Flags transcript spans the member should consider cutting (never destructive).

        Unlike silence/filler removal, this never edits audio or timestamps on its
        own: the resulting cuts are stored disabled and only take effect once a
        member enables them in the interactive review screen.
        """
        project = getattr(job, 'project', None)
        if not project:
            return
        code = MediaTemplatePlugin.Code.OFF_CONTEXT_DETECTION
        plugin = next(
            (
                item for item in TemplateService.enabled_plugins(project)
                if item.code == code
            ),
            None,
        )
        if not plugin or not detailed:
            return
        ExternalMediaProjectPipeline._step(project, code, ProjectPipelineStep.Status.RUNNING)
        try:
            duration_ms = self.speech_editor.duration_ms(video_path)
            plan = self.off_context_analyzer.analyze(
                detailed, duration_ms, configuration=plugin.configuration or {},
            )
        except AIServiceError as exc:
            # This is a helpful suggestion, not a required edit. A flaky AI call
            # must never fail the whole project.
            logger.warning('Detecção de trechos fora de contexto indisponível: %s', exc)
            ExternalMediaProjectPipeline._step(
                project, code, ProjectPipelineStep.Status.FINISHED, 'IA indisponível; etapa ignorada.',
            )
            return
        configuration = project.configuration or {}
        project.configuration = {**configuration, 'off_context_plan': plan.as_dict()}
        project.save(update_fields=['configuration', 'update_at'])
        ExternalMediaProjectPipeline._persist_canonical_state(project, project.render_job_id)
        count = len(plan.cuts)
        message = f'{count} trecho(s) sinalizado(s) para revisão.' if count else 'Nenhum trecho sinalizado.'
        ExternalMediaProjectPipeline._step(project, code, ProjectPipelineStep.Status.FINISHED, message)

    def _apply_background_voice_removal(self, job, video_path, workdir, detailed):
        """Remove off-camera interviewer turns only from opted-in blocks."""
        project = getattr(job, 'project', None)
        if not project:
            return video_path, detailed
        configuration = project.configuration or {}
        selected_ranges = [
            item for item in (configuration.get('block_ranges') or [])
            if item.get('remove_background_voice') and not item.get('skip_extra_processing')
        ]
        if not selected_ranges:
            return video_path, detailed
        service = BackgroundVoiceRemovalService(self.audio.runner)
        plan = service.analyze(video_path, detailed, selected_ranges, workspace=workdir)
        if not plan.cuts:
            configuration['background_voice_plan'] = plan.as_dict()
            project.configuration = configuration
            project.save(update_fields=['configuration', 'update_at'])
            ExternalMediaProjectPipeline._persist_canonical_state(project, project.render_job_id)
            return video_path, detailed
        edited_path = workdir / 'background_voice_removed.mp4'
        service.apply(video_path, edited_path, plan)
        replace_file_safely(
            job, 'original_video', edited_path, 'project_source.mp4', ('update_at',),
        )
        remap = SpeechEditPlan(plan.cuts, plan.duration_ms).remap_time
        for key in ('block_ranges', 'protected_block_ranges'):
            if configuration.get(key):
                configuration[key] = [
                    {
                        **item,
                        'start_ms': remap(item.get('start_ms') or 0),
                        'end_ms': remap(item.get('end_ms') or 0),
                    }
                    for item in configuration[key]
                ]
        configuration['background_voice_plan'] = plan.as_dict()
        project.configuration = configuration
        project.save(update_fields=['configuration', 'update_at'])
        ExternalMediaProjectPipeline._persist_canonical_state(project, project.render_job_id)
        return edited_path, SpeechEditPlan(plan.cuts, plan.duration_ms).remap_words(detailed)

    def _apply_noise_analysis(self, job, video_path, source_track=None, speech_blocks=None, workdir=None):
        project = getattr(job, 'project', None)
        if not project or not project_editor_settings(project).audio_noise_cleanup_enabled:
            return
        version = project_editor_settings(project)
        settings_ = NoiseCleanupSettings.from_config(version.audio_noise_cleanup_config)
        if speech_blocks is None:
            speech_blocks = group_speech_blocks(
                [(cue.start_ms, cue.end_ms) for cue in source_track.cues.all()],
            ) if source_track else []
        ExternalMediaProjectPipeline._step(project, 'audio_noise_cleanup', ProjectPipelineStep.Status.RUNNING)
        plan = AudioNoiseAnalysisService(self.audio.runner).analyze(
            video_path,
            speech_blocks=speech_blocks,
            settings_=settings_,
            workspace=workdir,
        )
        decisions = NoiseReductionDecisionBuilder.build(plan, settings_)
        state = ProjectProcessingState(project)
        state.set_noise_analysis_plan(plan.as_dict())
        state.set_noise_reduction_decisions([item.as_dict() for item in decisions])
        manifest = state.get_source_manifest() or SourceManifestBuilder.build(project, job.pk)
        state.set_edit_decision_set(EditDecisionSetBuilder.build(project, manifest, job.pk))
        state.apply()
        project.save(update_fields=['configuration', 'update_at'])
        ExternalMediaProjectPipeline._step(project, 'audio_noise_cleanup', ProjectPipelineStep.Status.FINISHED)
        ExternalMediaProjectPipeline._persist_canonical_state(project, job.pk, manifest)

    def _apply_speech_edit(self, job, video_path, workdir, detailed):
        project = getattr(job, 'project', None)
        if not project:
            return detailed
        enabled_plugins = TemplateService.enabled_plugins(project)
        plugins = {
            plugin.code: plugin
            for plugin in enabled_plugins
            if plugin.code in {
                MediaTemplatePlugin.Code.SILENCE_REMOVAL,
                MediaTemplatePlugin.Code.FILLER_REMOVAL,
            }
        }
        if not plugins:
            return detailed
        remove_silence = MediaTemplatePlugin.Code.SILENCE_REMOVAL in plugins
        remove_fillers = MediaTemplatePlugin.Code.FILLER_REMOVAL in plugins
        for code in plugins:
            ExternalMediaProjectPipeline._step(project, code, ProjectPipelineStep.Status.RUNNING)
        configuration = {}
        for plugin in plugins.values():
            configuration.update(plugin.configuration or {})
        wav_path = workdir / 'speech_analysis.wav'
        self.speech_editor.extract_analysis_audio(video_path, wav_path)
        plan = self.speech_analyzer.analyze(
            detailed,
            wav_path,
            self.speech_editor.duration_ms(video_path),
            remove_silence=remove_silence,
            remove_fillers=remove_fillers,
            configuration=configuration,
            block_ranges=(project.configuration or {}).get('block_ranges'),
        )
        plan = plan.without_ranges((project.configuration or {}).get('protected_block_ranges'))
        proxy_pipeline = bool((project.configuration or {}).get('proxy_pipeline'))
        final_path = video_path
        if plan.cuts and not proxy_pipeline:
            edited_path = workdir / 'speech_edited.mp4'
            self.speech_editor.apply(video_path, edited_path, plan)
            final_path = edited_path
        enabled_codes = {plugin.code for plugin in enabled_plugins}
        music_field = MusicService.selected_file(project_editor_settings(project), enabled_codes)
        if music_field and not proxy_pipeline:
            music_path = workdir / f'speech_music{Path(music_field.name).suffix.lower()}'
            self.storage.copy_to_local(music_field, music_path, purpose='speech_music')
            mixed_path = workdir / 'speech_edited_with_music.mp4'
            final_path = AudioMixingService(self.audio.runner).mix(
                final_path, music_path, mixed_path,
                music_volume=project_editor_settings(project).music_volume,
                duration_ms=self.speech_editor.duration_ms(final_path),
                ducking_enabled=False,
            ).path
        if final_path != video_path:
            replace_file_safely(
                job, 'original_video', final_path, 'project_source.mp4', ('update_at',),
            )
        configuration = project.configuration or {}
        remapped_ranges = {}
        for key in ('block_ranges', 'protected_block_ranges'):
            ranges = configuration.get(key)
            if ranges:
                remapped_ranges[key] = [
                    {
                        **item,
                        'start_ms': plan.remap_time(item.get('start_ms') or 0),
                        'end_ms': plan.remap_time(item.get('end_ms') or 0),
                    }
                    for item in ranges
                ]
        project.configuration = {
            **configuration,
            'speech_edit_preview': plan.as_preview(),
            'speech_edit_plan': plan.as_dict(),
            **remapped_ranges,
        }
        project.save(update_fields=['configuration', 'update_at'])
        ExternalMediaProjectPipeline._persist_canonical_state(project, project.render_job_id)
        messages = {
            MediaTemplatePlugin.Code.SILENCE_REMOVAL: f'{plan.silence_count} silêncio(s) ajustado(s).',
            MediaTemplatePlugin.Code.FILLER_REMOVAL: f'{plan.filler_count} vício(s) de fala removido(s).',
        }
        for code in plugins:
            ExternalMediaProjectPipeline._step(
                project, code, ProjectPipelineStep.Status.FINISHED, messages[code],
            )
        return plan.remap_words(detailed)

    @staticmethod
    def _save_source_track(job, segments):
        with transaction.atomic():
            track, _ = SubtitleTrack.objects.get_or_create(
                job=job,
                language=job.original_language,
                defaults={'is_source': True},
            )
            if track.human_reviewed:
                return track
            track.is_source = True
            track.save(update_fields=['is_source', 'update_at'])
            hard_delete_track_cues(track)
            SubtitleCue.objects.bulk_create([
                SubtitleCue(
                    track=track,
                    cue_index=index,
                    start_ms=segment.start_ms,
                    end_ms=segment.end_ms,
                    text=segment.text,
                )
                for index, segment in enumerate(segments, start=1)
            ])
        return track

    @staticmethod
    def _update(job, status, progress, step):
        job.status = status
        job.progress = progress
        job.current_step = step
        job.error_message = ''
        if status != ExternalMediaJob.Status.FINISHED:
            job.finished_at = None
        if not job.started_at:
            job.started_at = timezone.now()
        job.save(update_fields=[
            'status', 'progress', 'current_step', 'error_message',
            'finished_at', 'started_at', 'update_at',
        ])
        project_id = getattr(job, 'processing_project_id', None)
        if not project_id:
            return
        if status == ExternalMediaJob.Status.RENDERING:
            project_progress = 91 + round((max(86, min(100, progress)) - 86) / 14 * 8)
        else:
            project_progress = 24 + round(max(0, min(82, progress)) / 82 * 43)
        ExternalMediaProject.objects.filter(pk=project_id).update(
            status=ExternalMediaProject.Status.PROCESSING,
            progress=min(99, project_progress),
            current_step=step,
            error_message='',
            update_at=timezone.now(),
        )

    @staticmethod
    def _fail(job, message):
        job.status = ExternalMediaJob.Status.ERROR
        job.current_step = 'Falha no processamento'
        job.error_message = message
        job.finished_at = timezone.now()
        job.save(update_fields=['status', 'current_step', 'error_message', 'finished_at', 'update_at'])
