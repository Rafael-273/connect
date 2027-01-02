import json
import uuid
from copy import copy
from pathlib import Path

from django.core.validators import MaxValueValidator, MinValueValidator
from django.core.serializers.json import DjangoJSONEncoder
from django.core.files.storage import storages
from django.db import models
from django.utils import timezone

from ._base import BaseModel
from .member import Member


def external_media_upload_path(instance, filename):
    suffix = Path(filename).suffix.lower()
    job_id = getattr(instance, 'public_id', None) or getattr(instance, 'job_id', 'pending')
    return f'external_media/{job_id}/source/original{suffix}'


def external_media_asset_path(instance, filename):
    return f'external_media/{instance.job.public_id}/outputs/{filename}'


def external_media_template_path(instance, filename):
    template_id = getattr(instance, 'template_id', None) or getattr(instance, 'pk', 'pending')
    return f'external_media/templates/{template_id}/{filename}'


def background_music_upload_path(instance, filename):
    suffix = Path(filename).suffix.lower()
    track_id = getattr(instance, 'pk', None) or 'pending'
    return f'external_media/background_music/{track_id}{suffix}'


def color_lut_upload_path(instance, filename):
    suffix = Path(filename).suffix.lower()
    lut_id = getattr(instance, 'pk', None) or 'pending'
    return f'external_media/color_luts/{lut_id}{suffix}'


def video_mastering_upload_path(instance, filename):
    suffix = Path(filename).suffix.lower()
    return f'external_media/mastering/{instance.public_id}/source/original{suffix}'


def video_mastering_output_path(instance, filename):
    suffix = Path(filename).suffix.lower() or '.mp4'
    return f'external_media/mastering/{instance.public_id}/output/mastered{suffix}'


def project_export_path(instance, filename):
    return f'external_media/projects/{instance.project.public_id}/exports/{instance.public_id}/{filename}'


def subtitle_review_preview_path(instance, filename):
    return f'external_media/projects/{instance.project.public_id}/reviews/{instance.public_id}/preview.mp4'


def subtitle_video_version_asset_path(instance, filename):
    return (
        f'external_media/projects/{instance.version.project.public_id}/versions/'
        f'v{instance.version.version}/{instance.language}_{instance.kind.lower()}{Path(filename).suffix.lower()}'
    )


def external_media_project_upload_path(instance, filename):
    suffix = Path(filename).suffix.lower()
    if getattr(instance, 'editor_only', False):
        return f'external_media/projects/{instance.project.public_id}/editor/{uuid.uuid4().hex}{suffix}'
    block_ref = getattr(instance, 'block_id', None) or getattr(instance.block, 'pk', 'block')
    return (
        f'external_media/projects/{instance.project.public_id}/b{block_ref}/'
        f'{instance.position:03d}{suffix}'
    )


def external_media_project_preview_path(instance, filename):
    if instance.editor_only:
        return f'external_media/projects/{instance.project.public_id}/editor/previews/{instance.pk}.mp4'
    block_ref = getattr(instance, 'block_id', None) or getattr(instance.block, 'pk', 'block')
    return f'external_media/projects/{instance.project.public_id}/b{block_ref}/previews/{instance.position:03d}.mp4'


def external_media_overlay_asset_path(instance, filename):
    suffix = Path(filename).suffix.lower()
    return f'external_media/projects/{instance.project.public_id}/overlays/{instance.overlay_id}{suffix}'


def external_media_broll_asset_path(instance, filename):
    suffix = Path(filename).suffix.lower()
    return f'external_media/projects/{instance.project.public_id}/broll/{instance.public_id}{suffix}'


def external_media_broll_preview_path(instance, filename):
    suffix = '.webm' if Path(filename).suffix.lower() == '.webm' else '.mp4'
    return f'external_media/projects/{instance.project.public_id}/broll/previews/{instance.public_id}{suffix}'


def external_media_source_proxy_path(instance, filename):
    return (
        f'external_media/projects/{instance.project.public_id}/preview/'
        f'{instance.source_id}/{instance.profile.code}.mp4'
    )


def default_preview_capabilities():
    return ['CUTS', 'SUBTITLES', 'TRANSFORMS']


def default_preview_confidence_thresholds():
    return {'flag_below': 0.72, 'auto_accept_above': 0.92}


def default_output_languages():
    return ['pt', 'en']


def get_external_media_storage():
    return storages['external_media']


def format_processing_duration(seconds):
    if seconds is None:
        return ''
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    parts = []
    if hours:
        parts.append(f'{hours}h')
    if minutes:
        parts.append(f'{minutes}min')
    if secs or not parts:
        parts.append(f'{secs}s')
    return ' '.join(parts)


class SubtitleStyle(BaseModel):
    class FontWeight(models.IntegerChoices):
        REGULAR = 400, 'Regular'
        MEDIUM = 500, 'Medium'
        SEMIBOLD = 600, 'SemiBold'
        BOLD = 700, 'Bold'
        EXTRABOLD = 800, 'ExtraBold'
        BLACK = 900, 'Black'

    class Alignment(models.IntegerChoices):
        BOTTOM_LEFT = 1, 'Inferior esquerdo'
        BOTTOM_CENTER = 2, 'Inferior centro'
        BOTTOM_RIGHT = 3, 'Inferior direito'
        MIDDLE_LEFT = 4, 'Meio esquerdo'
        MIDDLE_CENTER = 5, 'Meio centro'
        MIDDLE_RIGHT = 6, 'Meio direito'
        TOP_LEFT = 7, 'Superior esquerdo'
        TOP_CENTER = 8, 'Superior centro'
        TOP_RIGHT = 9, 'Superior direito'

    name = models.CharField(max_length=100, unique=True)
    font_name = models.CharField(max_length=100, default='Arial')
    font_weight = models.PositiveSmallIntegerField(
        choices=FontWeight.choices,
        default=FontWeight.BOLD,
    )
    font_size = models.PositiveIntegerField(default=48)
    primary_color = models.CharField(max_length=10, default='#FFFFFF')
    primary_opacity = models.PositiveSmallIntegerField(default=100)
    uppercase = models.BooleanField(default=False)
    background_enabled = models.BooleanField(default=False)
    background_color = models.CharField(max_length=10, default='#000000')
    background_opacity = models.PositiveSmallIntegerField(default=70)
    background_padding_x = models.PositiveSmallIntegerField(default=14)
    background_padding_y = models.PositiveSmallIntegerField(default=8)
    background_height_percent = models.PositiveSmallIntegerField(default=100)
    background_radius = models.PositiveSmallIntegerField(default=10)
    outline_color = models.CharField(max_length=10, default='#000000')
    outline_width = models.PositiveIntegerField(default=3)
    shadow = models.PositiveIntegerField(default=1)
    shadow_angle = models.PositiveSmallIntegerField(default=45)
    shadow_size = models.PositiveSmallIntegerField(default=0)
    shadow_blur = models.PositiveSmallIntegerField(default=0)
    shadow_opacity = models.PositiveSmallIntegerField(default=70)
    margin_bottom = models.PositiveIntegerField(default=60)
    alignment = models.PositiveSmallIntegerField(
        choices=Alignment.choices,
        default=Alignment.BOTTOM_CENTER,
    )
    max_lines = models.PositiveSmallIntegerField(default=2)
    max_characters = models.PositiveSmallIntegerField(default=42)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Estilo de legenda'
        verbose_name_plural = 'Estilos de legenda'

    def __str__(self):
        return self.name


class OverlayPreset(BaseModel):
    """Reusable visual design for data-driven timeline overlays."""

    class Type(models.TextChoices):
        TEXT = 'TEXT', 'Texto'
        QR_CODE = 'QR_CODE', 'QR Code'
        QR_CODE_CARD = 'QR_CODE_CARD', 'QR Code + CTA'
        IMAGE = 'IMAGE', 'Imagem'

    name = models.CharField(max_length=120, unique=True)
    code = models.SlugField(max_length=80, unique=True)
    overlay_type = models.CharField(max_length=24, choices=Type.choices, default=Type.TEXT)
    style = models.JSONField(default=dict, blank=True)
    position = models.JSONField(default=dict, blank=True)
    animation = models.JSONField(default=dict, blank=True)
    timing_mode = models.CharField(
        max_length=24,
        choices=[
            ('BLOCK_START', 'Início do bloco'),
            ('BLOCK_END', 'Final do bloco'),
            ('AUTO_BEST_MOMENT', 'Melhor momento automático'),
        ],
        default='BLOCK_START',
    )
    duration_ms = models.PositiveIntegerField(default=5000)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Preset de overlay'
        verbose_name_plural = 'Presets de overlays'

    def __str__(self):
        return self.name


class RenderPreset(BaseModel):
    name = models.CharField(max_length=100, unique=True)
    code = models.SlugField(max_length=50, unique=True)
    width = models.PositiveIntegerField(blank=True, null=True)
    height = models.PositiveIntegerField(blank=True, null=True)
    video_codec = models.CharField(max_length=30, default='libx264')
    audio_codec = models.CharField(max_length=30, default='copy')
    video_crf = models.PositiveSmallIntegerField(default=23)
    extra_ffmpeg_args = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Preset de renderização'
        verbose_name_plural = 'Presets de renderização'

    def __str__(self):
        return self.name


class ProxyProfile(BaseModel):
    code = models.SlugField(max_length=50, unique=True)
    name = models.CharField(max_length=100)
    max_width = models.PositiveSmallIntegerField(default=960)
    fps = models.PositiveSmallIntegerField(default=30)
    video_crf = models.PositiveSmallIntegerField(default=27)
    audio_bitrate_kbps = models.PositiveSmallIntegerField(default=96)
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['-is_default', 'name']
        verbose_name = 'Perfil de proxy'
        verbose_name_plural = 'Perfis de proxy'

    def __str__(self):
        return self.name


class ExternalMediaJob(BaseModel):
    class Status(models.TextChoices):
        UPLOADING = 'UPLOADING', 'Enviando vídeo'
        PENDING = 'PENDING', 'Na fila'
        EXTRACTING_AUDIO = 'EXTRACTING_AUDIO', 'Extraindo áudio'
        TRANSCRIBING = 'TRANSCRIBING', 'Transcrevendo'
        GENERATING_SUBTITLES = 'GENERATING_SUBTITLES', 'Gerando legendas'
        TRANSLATING = 'TRANSLATING', 'Traduzindo'
        AWAITING_REVIEW = 'AWAITING_REVIEW', 'Aguardando revisão'
        RENDERING = 'RENDERING', 'Renderizando vídeos'
        FINISHED = 'FINISHED', 'Finalizado'
        ERROR = 'ERROR', 'Erro'
        CANCELLED = 'CANCELLED', 'Cancelado'

    LANGUAGE_CHOICES = [
        ('pt', 'Português'),
        ('en', 'Inglês'),
        ('es', 'Espanhol'),
        ('fr', 'Francês'),
        ('it', 'Italiano'),
    ]

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    rendered_from_timeline_revision = models.PositiveIntegerField(blank=True, null=True)
    name = models.CharField(max_length=180)
    created_by = models.ForeignKey(
        Member,
        on_delete=models.PROTECT,
        related_name='external_media_jobs',
    )
    processing_project = models.ForeignKey(
        'ExternalMediaProject',
        on_delete=models.CASCADE,
        related_name='processing_history',
        blank=True,
        null=True,
        help_text='Projeto que originou este processamento.',
    )
    original_video = models.FileField(
        upload_to=external_media_upload_path,
        storage=get_external_media_storage,
    )
    original_language = models.CharField(max_length=10, choices=LANGUAGE_CHOICES, default='pt')
    output_languages = models.JSONField(default=default_output_languages)
    translation_model = models.CharField(max_length=100, default='gpt-4.1-mini')
    preset = models.ForeignKey(RenderPreset, on_delete=models.PROTECT, related_name='jobs')
    subtitle_style = models.ForeignKey(SubtitleStyle, on_delete=models.PROTECT, related_name='jobs')
    translated_subtitle_style = models.ForeignKey(
        SubtitleStyle,
        on_delete=models.PROTECT,
        related_name='translated_jobs',
        blank=True,
        null=True,
    )
    status = models.CharField(max_length=32, choices=Status.choices, default=Status.UPLOADING)
    progress = models.PositiveSmallIntegerField(default=0)
    current_step = models.CharField(max_length=180, blank=True)
    error_message = models.TextField(blank=True)
    started_at = models.DateTimeField(blank=True, null=True)
    finished_at = models.DateTimeField(blank=True, null=True)
    celery_task_id = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['created_by', '-created_at']),
            models.Index(fields=['status']),
            models.Index(fields=['processing_project', '-created_at'], name='ext_job_project_created_idx'),
        ]
        verbose_name = 'Processamento de mídia externa'
        verbose_name_plural = 'Processamentos de mídia externa'

    def __str__(self):
        return self.name

    @property
    def duration_seconds(self):
        if not self.started_at:
            return None
        terminal = self.status in {self.Status.FINISHED, self.Status.ERROR, self.Status.CANCELLED, self.Status.AWAITING_REVIEW}
        end = (self.finished_at or self.update_at) if terminal else timezone.now()
        return max(0, int((end - self.started_at).total_seconds()))

    @property
    def duration_label(self):
        return format_processing_duration(self.duration_seconds)

    @property
    def download_count(self):
        return sum(asset.download_count for asset in self.assets.all())


class ExternalMediaTranscript(models.Model):
    """Unedited transcript in the original audio clock for a processing job."""

    job = models.OneToOneField(
        ExternalMediaJob, on_delete=models.CASCADE, primary_key=True, related_name='original_transcript',
    )
    segments = models.JSONField(editable=False)


class SubtitleTrack(BaseModel):
    class TranslationStatus(models.TextChoices):
        CURRENT = 'CURRENT', 'Atualizada'
        SOURCE_CHANGED = 'SOURCE_CHANGED', 'Texto original alterado'

    job = models.ForeignKey(ExternalMediaJob, on_delete=models.CASCADE, related_name='subtitle_tracks')
    language = models.CharField(max_length=10, choices=ExternalMediaJob.LANGUAGE_CHOICES)
    is_source = models.BooleanField(default=False)
    revision = models.PositiveIntegerField(default=1)
    human_reviewed = models.BooleanField(default=False)
    subtitle_dirty = models.BooleanField(default=False)
    translation_status = models.CharField(
        max_length=24, choices=TranslationStatus.choices, default=TranslationStatus.CURRENT,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['job', 'language'], name='unique_job_subtitle_language'),
        ]
        ordering = ['language']

    def __str__(self):
        return f'{self.job.name} ({self.language})'


class SubtitleCue(BaseModel):
    track = models.ForeignKey(SubtitleTrack, on_delete=models.CASCADE, related_name='cues')
    cue_index = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    start_ms = models.PositiveBigIntegerField()
    end_ms = models.PositiveBigIntegerField()
    text = models.TextField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['track', 'cue_index'], name='unique_track_cue_index'),
            models.CheckConstraint(check=models.Q(end_ms__gt=models.F('start_ms')), name='cue_end_after_start'),
        ]
        ordering = ['cue_index']

    def __str__(self):
        return f'{self.track} #{self.cue_index}'


class SubtitleReviewSession(BaseModel):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Em andamento'
        SUBMITTED = 'SUBMITTED', 'Aguardando aprovação'
        UNDER_REVIEW = 'UNDER_REVIEW', 'Em análise'
        APPROVED = 'APPROVED', 'Aprovada'
        PARTIALLY_APPROVED = 'PARTIALLY_APPROVED', 'Aprovada parcialmente'
        REJECTED = 'REJECTED', 'Rejeitada'

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    project = models.ForeignKey(
        'ExternalMediaProject', on_delete=models.CASCADE, related_name='subtitle_review_sessions',
    )
    job = models.ForeignKey(
        ExternalMediaJob, on_delete=models.CASCADE, related_name='subtitle_review_sessions',
    )
    token_hash = models.CharField(max_length=64, unique=True, editable=False)
    token_prefix = models.CharField(max_length=12, db_index=True, editable=False)
    languages = models.JSONField(default=list)
    base_revisions = models.JSONField(default=dict)
    reviewer_name = models.CharField(max_length=120, blank=True)
    reviewer_contact = models.CharField(max_length=180, blank=True)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.DRAFT)
    general_comment = models.TextField(blank=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(blank=True, null=True)
    first_accessed_at = models.DateTimeField(blank=True, null=True)
    submitted_at = models.DateTimeField(blank=True, null=True)
    created_by = models.ForeignKey(
        Member, on_delete=models.PROTECT, related_name='created_subtitle_review_sessions',
    )
    preview_file = models.FileField(
        upload_to=subtitle_review_preview_path,
        storage=get_external_media_storage,
        blank=True,
        max_length=255,
    )

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['project', 'status']),
            models.Index(fields=['expires_at']),
        ]

    def __str__(self):
        return f'{self.project} - {self.reviewer_name or self.token_prefix}'


class SubtitleSuggestion(BaseModel):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pendente'
        APPROVED = 'APPROVED', 'Aprovada'
        REJECTED = 'REJECTED', 'Rejeitada'
        CONFLICT = 'CONFLICT', 'Conflito'

    session = models.ForeignKey(
        SubtitleReviewSession, on_delete=models.CASCADE, related_name='suggestions',
    )
    cue = models.ForeignKey(SubtitleCue, on_delete=models.PROTECT, related_name='review_suggestions')
    language = models.CharField(max_length=10, choices=ExternalMediaJob.LANGUAGE_CHOICES)
    base_track_revision = models.PositiveIntegerField(default=1)
    original_text = models.TextField()
    suggested_text = models.TextField()
    resolved_text = models.TextField(blank=True)
    comment = models.TextField(blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    reviewed_by = models.ForeignKey(
        Member, on_delete=models.PROTECT, related_name='reviewed_subtitle_suggestions',
        blank=True, null=True,
    )
    reviewed_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ['language', 'cue__cue_index']
        constraints = [
            models.UniqueConstraint(fields=['session', 'cue'], name='unique_review_session_cue'),
        ]


class SubtitleRevision(BaseModel):
    track = models.ForeignKey(SubtitleTrack, on_delete=models.CASCADE, related_name='revisions')
    revision = models.PositiveIntegerField()
    cues_snapshot = models.JSONField(default=list)
    reason = models.CharField(max_length=120, blank=True)
    created_by = models.ForeignKey(
        Member, on_delete=models.PROTECT, related_name='subtitle_revisions', blank=True, null=True,
    )
    review_session = models.ForeignKey(
        SubtitleReviewSession, on_delete=models.SET_NULL, related_name='applied_revisions',
        blank=True, null=True,
    )

    class Meta:
        ordering = ['-revision']
        constraints = [
            models.UniqueConstraint(fields=['track', 'revision'], name='unique_subtitle_track_revision'),
        ]


class SubtitleReviewEvent(BaseModel):
    session = models.ForeignKey(
        SubtitleReviewSession, on_delete=models.CASCADE, related_name='events',
    )
    event = models.CharField(max_length=40)
    details = models.JSONField(default=dict, blank=True)
    actor = models.ForeignKey(
        Member, on_delete=models.SET_NULL, related_name='subtitle_review_events', blank=True, null=True,
    )

    class Meta:
        ordering = ['-created_at']


class SubtitleVideoVersion(BaseModel):
    project = models.ForeignKey(
        'ExternalMediaProject', on_delete=models.CASCADE, related_name='subtitle_video_versions',
    )
    job = models.ForeignKey(ExternalMediaJob, on_delete=models.CASCADE, related_name='subtitle_video_versions')
    version = models.PositiveIntegerField()
    subtitle_revisions = models.JSONField(default=dict)
    review_session = models.ForeignKey(
        SubtitleReviewSession, on_delete=models.SET_NULL, related_name='video_versions',
        blank=True, null=True,
    )

    class Meta:
        ordering = ['-version']
        constraints = [
            models.UniqueConstraint(fields=['project', 'version'], name='unique_project_subtitle_video_version'),
        ]


class SubtitleVideoVersionAsset(BaseModel):
    KIND_CHOICES = [
        ('VIDEO', 'Vídeo renderizado'),
        ('SRT', 'Legenda SRT'),
        ('VTT', 'Legenda VTT'),
    ]

    version = models.ForeignKey(
        SubtitleVideoVersion, on_delete=models.CASCADE, related_name='assets',
    )
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    language = models.CharField(max_length=10, choices=ExternalMediaJob.LANGUAGE_CHOICES)
    file = models.FileField(
        upload_to=subtitle_video_version_asset_path,
        storage=get_external_media_storage,
        max_length=255,
    )
    file_size = models.PositiveBigIntegerField(default=0)

    class Meta:
        ordering = ['language', 'kind']
        constraints = [
            models.UniqueConstraint(
                fields=['version', 'kind', 'language'], name='unique_subtitle_video_version_asset',
            ),
        ]


class GlossaryTerm(BaseModel):
    source_language = models.CharField(max_length=10, choices=ExternalMediaJob.LANGUAGE_CHOICES, default='pt')
    target_language = models.CharField(max_length=10, choices=ExternalMediaJob.LANGUAGE_CHOICES, default='en')
    source_text = models.CharField(max_length=255)
    translated_text = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['source_language', 'target_language', 'source_text'],
                name='unique_external_media_glossary_term',
            ),
        ]
        ordering = ['source_text']
        verbose_name = 'Termo do glossário'
        verbose_name_plural = 'Glossário de mídia externa'

    def __str__(self):
        return f'{self.source_text} → {self.translated_text}'


class MediaAsset(BaseModel):
    class Kind(models.TextChoices):
        VIDEO = 'VIDEO', 'Vídeo renderizado'
        THUMBNAIL = 'THUMBNAIL', 'Miniatura do vídeo'
        SRT = 'SRT', 'Legenda SRT'
        VTT = 'VTT', 'Legenda VTT'

    content_file = models.ForeignKey('ContentFile', on_delete=models.PROTECT, null=True, blank=True, related_name='editor_exports')
    job = models.ForeignKey(ExternalMediaJob, on_delete=models.CASCADE, related_name='assets')
    kind = models.CharField(max_length=20, choices=Kind.choices)
    language = models.CharField(max_length=10, choices=ExternalMediaJob.LANGUAGE_CHOICES)
    file = models.FileField(
        upload_to=external_media_asset_path,
        storage=get_external_media_storage,
    )
    file_size = models.PositiveBigIntegerField(default=0)
    download_count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['job', 'kind', 'language'], name='unique_job_asset_kind_language'),
        ]
        ordering = ['language', 'kind']

    def __str__(self):
        return f'{self.job.name} - {self.kind} ({self.language})'


class MediaTemplate(BaseModel):
    """Stable template identity. The admin edits the latest version as the current template."""

    class Category(models.TextChoices):
        ANNOUNCEMENT = 'ANNOUNCEMENT', 'Anúncios'
        STORIES = 'STORIES', 'Stories'
        TRANSLATION = 'TRANSLATION', 'Tradução'
        REELS = 'REELS', 'Reels'
        TESTIMONY = 'TESTIMONY', 'Testemunhos'
        OTHER = 'OTHER', 'Outros'

    name = models.CharField(max_length=140, unique=True)
    slug = models.SlugField(max_length=160, unique=True)
    category = models.CharField(max_length=24, choices=Category.choices, default=Category.OTHER)
    description = models.TextField(blank=True)
    thumbnail = models.ImageField(
        upload_to=external_media_template_path,
        storage=get_external_media_storage,
        blank=True,
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Template de mídia'
        verbose_name_plural = 'Templates de mídia'

    def __str__(self):
        return self.name

    @property
    def published_version(self):
        return self.versions.filter(status=MediaTemplateVersion.Status.PUBLISHED).order_by('-version').first()

    @property
    def current_version(self):
        return self.versions.order_by('-version').first()


class BackgroundMusicTrack(BaseModel):
    class Category(models.TextChoices):
        INSTRUMENTAL = 'instrumental', 'Instrumental'
        WORSHIP = 'worship', 'Adoração'
        CALM = 'calm', 'Calma'
        UPBEAT = 'upbeat', 'Animada'
        CINEMATIC = 'cinematic', 'Cinematográfica'
        ANNOUNCEMENT = 'announcement', 'Anúncio'
        OTHER = 'other', 'Outra'

    TEMPO_CHOICES = [
        ('rapida', 'Rápida'),
        ('media', 'Média'),
        ('lenta', 'Lenta'),
    ]

    name = models.CharField(max_length=200)
    category = models.CharField(
        max_length=32,
        choices=Category.choices,
        default=Category.INSTRUMENTAL,
        verbose_name='Categoria',
    )
    tempo = models.CharField(
        max_length=10,
        choices=TEMPO_CHOICES,
        blank=True,
        default='',
        verbose_name='Andamento',
    )
    audio_file = models.FileField(
        upload_to=background_music_upload_path,
        storage=get_external_media_storage,
        max_length=255,
        blank=True,
        help_text='Arquivo de áudio usado como trilha de fundo nos templates.',
    )

    class Meta:
        ordering = ['category', 'name']
        verbose_name = 'Trilha de fundo'
        verbose_name_plural = 'Trilhas de fundo'

    def __str__(self):
        return self.name


class ColorLUT(BaseModel):
    name = models.CharField(max_length=160, unique=True)
    description = models.TextField(blank=True)
    lut_file = models.FileField(
        upload_to=color_lut_upload_path,
        storage=get_external_media_storage,
        max_length=255,
        help_text='Arquivo .cube usado para aplicar a correção de cor.',
    )
    is_active = models.BooleanField(default=True)
    default_intensity = models.PositiveSmallIntegerField(
        default=50,
        validators=[MaxValueValidator(100)],
        verbose_name='Intensidade padrão (%)',
        help_text='Valor sugerido ao selecionar este LUT em um template.',
    )

    class Meta:
        ordering = ['name']
        verbose_name = 'LUT de cor'
        verbose_name_plural = 'LUTs de cor'

    def __str__(self):
        return self.name


class MasteringProfile(BaseModel):
    """Loudness/true-peak target used by AudioMasteringService for the final stereo mix.

    Kept independent from mixing settings on purpose: mastering only ever sees the
    finished mix, never individual dialogue/music elements (see AudioMasteringService).
    """

    name = models.CharField(max_length=100, unique=True)
    code = models.SlugField(max_length=50, unique=True)
    target_lufs = models.DecimalField(max_digits=4, decimal_places=1, default=-16.0, verbose_name='Loudness alvo (LUFS)')
    true_peak_db = models.DecimalField(max_digits=4, decimal_places=1, default=-1.0, verbose_name='True Peak máximo (dBTP)')
    bus_compression_enabled = models.BooleanField(default=False, verbose_name='Compressão de bus leve')
    limiter_enabled = models.BooleanField(default=True, verbose_name='Limiter de true peak')
    eq_profile = models.JSONField(default=dict, blank=True, verbose_name='Perfil de EQ')
    dynamic_range_target = models.DecimalField(
        max_digits=4, decimal_places=1, default=11.0, verbose_name='Faixa dinâmica alvo (LU)',
    )
    compression_limits = models.JSONField(default=dict, blank=True, verbose_name='Limites de compressão')
    limiter_settings = models.JSONField(default=dict, blank=True, verbose_name='Configuração do limiter')
    low_frequency_control = models.DecimalField(
        max_digits=4, decimal_places=1, default=0, verbose_name='Controle de graves (dB)',
    )
    high_frequency_control = models.DecimalField(
        max_digits=4, decimal_places=1, default=0, verbose_name='Controle de agudos (dB)',
    )
    max_gain_db = models.DecimalField(
        max_digits=4, decimal_places=1, default=12.0, verbose_name='Ganho máximo (dB)',
    )
    max_limiter_reduction_db = models.DecimalField(
        max_digits=4, decimal_places=1, default=4.0, verbose_name='Redução máxima do limiter (dB)',
    )
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False, verbose_name='Perfil padrão')

    class Meta:
        ordering = ['name']
        verbose_name = 'Perfil de masterização'
        verbose_name_plural = 'Perfis de masterização'

    def __str__(self):
        return self.name


class VideoMasteringJob(BaseModel):
    """Masterização independente de um vídeo finalizado.

    O original é imutável e sempre é a origem de qualquer reprocessamento. Este fluxo
    deliberadamente não conhece diálogo, música ou templates de edição.
    """

    class Status(models.TextChoices):
        UPLOADING = 'UPLOADING', 'Enviando vídeo'
        ANALYZING = 'ANALYZING', 'Analisando áudio'
        READY = 'READY', 'Pronto para masterizar'
        MASTERING = 'MASTERING', 'Masterizando áudio'
        VALIDATING = 'VALIDATING', 'Validando resultado'
        MUXING = 'MUXING', 'Finalizando vídeo'
        FINISHED = 'FINISHED', 'Finalizado'
        ERROR = 'ERROR', 'Erro'

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    name = models.CharField(max_length=180)
    created_by = models.ForeignKey(
        Member, on_delete=models.PROTECT, related_name='video_mastering_jobs',
    )
    original_video = models.FileField(
        upload_to=video_mastering_upload_path, storage=get_external_media_storage, max_length=255,
    )
    output_video = models.FileField(
        upload_to=video_mastering_output_path,
        storage=get_external_media_storage,
        max_length=255,
        blank=True,
    )
    mastering_profile = models.ForeignKey(
        MasteringProfile,
        on_delete=models.PROTECT,
        related_name='video_jobs',
        blank=True,
        null=True,
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.UPLOADING)
    progress = models.PositiveSmallIntegerField(default=0)
    current_step = models.CharField(max_length=180, blank=True)
    error_message = models.TextField(blank=True)
    input_metrics = models.JSONField(default=dict, blank=True)
    output_metrics = models.JSONField(default=dict, blank=True)
    input_lufs = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    output_lufs = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    input_true_peak = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    output_true_peak = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    gain_applied = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    limiter_gain_reduction = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    video_reencoded = models.BooleanField(default=False)
    download_count = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField(blank=True, null=True)
    finished_at = models.DateTimeField(blank=True, null=True)
    celery_task_id = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['created_by', '-created_at'], name='website_vid_created_ba1fd6_idx'),
            models.Index(fields=['status'], name='website_vid_status_c4fdda_idx'),
        ]
        verbose_name = 'Masterização de vídeo'
        verbose_name_plural = 'Masterizações de vídeo'

    def __str__(self):
        return self.name

    @property
    def duration_seconds(self):
        if not self.started_at:
            return None
        end = self.finished_at or self.update_at
        return max(0, int((end - self.started_at).total_seconds()))

    @property
    def duration_label(self):
        return format_processing_duration(self.duration_seconds)


class SpeechFillerTerm(BaseModel):
    """Reusable vocabulary used by the speech-filler removal pipeline."""

    language = models.CharField(
        max_length=10,
        choices=ExternalMediaJob.LANGUAGE_CHOICES,
        default='pt',
    )
    text = models.CharField(max_length=80, verbose_name='Termo')
    is_active = models.BooleanField(default=True, verbose_name='Disponível para templates')

    class Meta:
        ordering = ['language', 'text']
        verbose_name = 'Vocabulário de vício de fala'
        verbose_name_plural = 'Vocabulários de vícios de fala'

    def __str__(self):
        return self.text


class MediaTemplateVersion(BaseModel):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Rascunho'
        PUBLISHED = 'PUBLISHED', 'Publicado'
        ARCHIVED = 'ARCHIVED', 'Arquivado'

    class UploadProcessing(models.TextChoices):
        FULL = 'FULL', 'Preparar prévia e sugerir cortes por IA'
        PREVIEW_ONLY = 'PREVIEW_ONLY', 'Preparar prévia sem sugestões de IA'
        ON_GENERATE = 'ON_GENERATE', 'Processar ao clicar em Gerar vídeo'

    template = models.ForeignKey(MediaTemplate, on_delete=models.CASCADE, related_name='versions')
    version = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    changelog = models.TextField(blank=True)
    preset = models.ForeignKey(RenderPreset, on_delete=models.PROTECT, related_name='template_versions')
    subtitle_style = models.ForeignKey(
        SubtitleStyle, on_delete=models.PROTECT, related_name='template_versions', blank=True, null=True,
    )
    translated_subtitle_style = models.ForeignKey(
        SubtitleStyle,
        on_delete=models.PROTECT,
        related_name='translated_template_versions',
        blank=True,
        null=True,
    )
    original_language = models.CharField(
        max_length=10, choices=ExternalMediaJob.LANGUAGE_CHOICES, default='pt',
    )
    output_languages = models.JSONField(default=default_output_languages)
    interactive_preview_enabled = models.BooleanField(default=True, verbose_name='Preview interativo')
    upload_processing = models.CharField(
        max_length=16, choices=UploadProcessing.choices, default=UploadProcessing.FULL,
    )
    preview_proxy_profile = models.ForeignKey(
        ProxyProfile, on_delete=models.PROTECT, related_name='template_versions', blank=True, null=True,
    )
    preview_editable_capabilities = models.JSONField(default=default_preview_capabilities, blank=True)
    preview_confidence_thresholds = models.JSONField(default=default_preview_confidence_thresholds, blank=True)
    subtitles_enabled = models.BooleanField(default=True, verbose_name='Gerar legendas')
    translated_subtitles_enabled = models.BooleanField(default=True, verbose_name='Gerar legenda traduzida')
    default_settings = models.JSONField(default=dict, blank=True)
    allowed_overrides = models.JSONField(default=list, blank=True)
    filler_terms = models.ManyToManyField(
        'SpeechFillerTerm',
        related_name='template_versions',
        blank=True,
        verbose_name='Vícios de fala ativos',
    )
    color_lut = models.ForeignKey(
        ColorLUT,
        on_delete=models.PROTECT,
        related_name='template_versions',
        blank=True,
        null=True,
        verbose_name='LUT de cor',
    )
    intro_video = models.FileField(
        upload_to=external_media_template_path, storage=get_external_media_storage, blank=True,
    )
    intro_enabled = models.BooleanField(default=True, verbose_name='Usar vídeo de abertura')
    outro_video = models.FileField(
        upload_to=external_media_template_path, storage=get_external_media_storage, blank=True,
    )
    outro_enabled = models.BooleanField(default=True, verbose_name='Usar vídeo de encerramento')
    lut_file = models.FileField(
        upload_to=external_media_template_path, storage=get_external_media_storage, blank=True,
    )
    lut_intensity = models.PositiveSmallIntegerField(
        default=50,
        validators=[MaxValueValidator(100)],
        verbose_name='Intensidade do LUT (%)',
        help_text='Mistura o LUT com a imagem original. 50% é o padrão recomendado.',
    )
    background_music = models.ForeignKey(
        BackgroundMusicTrack,
        on_delete=models.PROTECT,
        related_name='template_versions',
        blank=True,
        null=True,
    )
    music_file = models.FileField(
        upload_to=external_media_template_path, storage=get_external_media_storage, blank=True,
    )
    music_volume = models.DecimalField(max_digits=4, decimal_places=2, default=0.15)
    fade_in_seconds = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    fade_out_seconds = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    dialogue_processing_enabled = models.BooleanField(default=False, verbose_name='Tratamento de diálogo')
    dialogue_processing_config = models.JSONField(
        default=dict, blank=True, verbose_name='Configuração avançada de tratamento de diálogo',
    )
    audio_noise_cleanup_enabled = models.BooleanField(default=False, verbose_name='Limpeza de ruído')
    audio_noise_cleanup_config = models.JSONField(
        default=dict, blank=True, verbose_name='Configuração avançada de limpeza de ruído',
    )
    audio_mixing_enabled = models.BooleanField(default=True, verbose_name='Mixagem inteligente')
    audio_ducking_enabled = models.BooleanField(default=True, verbose_name='Ducking automático')
    audio_spectral_ducking_enabled = models.BooleanField(default=False, verbose_name='Ducking espectral')
    audio_mixing_config = models.JSONField(default=dict, blank=True, verbose_name='Configuração avançada de mixagem')
    audio_mastering_enabled = models.BooleanField(default=False, verbose_name='Masterização')
    mastering_profile = models.ForeignKey(
        MasteringProfile,
        on_delete=models.PROTECT,
        related_name='template_versions',
        blank=True,
        null=True,
        verbose_name='Perfil de masterização',
    )
    published_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ['template__name', '-version']
        constraints = [
            models.UniqueConstraint(fields=['template', 'version'], name='unique_media_template_version'),
        ]
        verbose_name = 'Versão de template'
        verbose_name_plural = 'Versões de templates'

    def __str__(self):
        return self.template.name


class MediaTemplateBlock(BaseModel):
    version = models.ForeignKey(MediaTemplateVersion, on_delete=models.CASCADE, related_name='blocks')
    key = models.SlugField(max_length=80)
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    order = models.PositiveSmallIntegerField(default=0)
    is_required = models.BooleanField(default=True)
    allows_multiple = models.BooleanField(default=True)
    min_occurrences = models.PositiveSmallIntegerField(default=1)
    # Zero representa quantidade ilimitada. Mantemos o campo apenas para
    # compatibilidade com templates antigos já cadastrados.
    max_occurrences = models.PositiveSmallIntegerField(default=0)
    skip_extra_processing = models.BooleanField(default=False)
    remove_background_voice = models.BooleanField(
        default=False,
        verbose_name='Remover voz de fundo',
        help_text='Remove falas isoladas de um entrevistador/voz sem microfone. Sobreposições são preservadas.',
    )
    overlay_definitions = models.JSONField(
        default=list,
        blank=True,
        verbose_name='Overlays deste bloco',
        help_text='Definições estruturadas de textos, QR Codes e imagens preenchidas em cada projeto.',
    )
    default_video = models.FileField(
        upload_to=external_media_template_path, storage=get_external_media_storage, blank=True,
    )

    class Meta:
        ordering = ['order', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['version', 'key'], name='unique_media_template_block_key'),
        ]
        verbose_name = 'Bloco do template'
        verbose_name_plural = 'Blocos do template'

    def __str__(self):
        return f'{self.version}: {self.name}'


def template_broll_path(instance, filename):
    return f'external_media/templates/broll/{uuid.uuid4().hex}{Path(filename).suffix.lower()}'


class TemplateBrollAsset(BaseModel):
    block = models.ForeignKey(MediaTemplateBlock, on_delete=models.CASCADE, related_name='default_brolls')
    file = models.FileField(upload_to=template_broll_path, storage=get_external_media_storage, max_length=500)
    original_filename = models.CharField(max_length=255)
    description = models.CharField(max_length=500)
    position = models.PositiveSmallIntegerField(default=0)
    blend_mode = models.CharField(max_length=20, default='normal')
    opacity = models.FloatField(default=1, validators=[MinValueValidator(0), MaxValueValidator(1)])

    class Meta:
        ordering = ['position', 'pk']


class MediaTemplatePlugin(BaseModel):
    class Code(models.TextChoices):
        SILENCE_REMOVAL = 'silence_removal', 'Corte de silêncio'
        FILLER_REMOVAL = 'filler_removal', 'Remover vícios de fala'
        AUTO_TRACKING = 'auto_tracking', 'Auto Reframe inteligente'
        OFF_CONTEXT_DETECTION = 'off_context_detection', 'Detectar trechos fora de contexto'
        SUBTITLE_PT = 'subtitle_pt', 'Legenda PT'
        TRANSLATION_EN = 'translation_en', 'Tradução EN'
        LUT = 'lut', 'Aplicar LUT'
        INTRO = 'intro', 'Intro'
        OUTRO = 'outro', 'Tela final'
        MUSIC = 'music', 'Música'
        BROLL = 'broll', 'B-roll (vídeos e imagens)'

    version = models.ForeignKey(MediaTemplateVersion, on_delete=models.CASCADE, related_name='plugins')
    code = models.CharField(max_length=32, choices=Code.choices)
    order = models.PositiveSmallIntegerField(default=0)
    is_enabled = models.BooleanField(default=True)
    user_can_override = models.BooleanField(default=False)
    configuration = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['order', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['version', 'code'], name='unique_media_template_plugin'),
        ]
        verbose_name = 'Plugin do template'
        verbose_name_plural = 'Plugins do template'

    def __str__(self):
        return f'{self.version}: {self.get_code_display()}'


class ExternalMediaProject(BaseModel):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Em preparação'
        PENDING = 'PENDING', 'Na fila'
        ASSEMBLING = 'ASSEMBLING', 'Montando vídeo'
        PROCESSING = 'PROCESSING', 'Processando'
        AWAITING_REVIEW = 'AWAITING_REVIEW', 'Aguardando revisão'
        FINISHED = 'FINISHED', 'Finalizado'
        ERROR = 'ERROR', 'Erro'
        CANCELLED = 'CANCELLED', 'Cancelado'

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    name = models.CharField(max_length=180)
    # The root row is also the original edition, preserving its public URL.
    version_root = models.ForeignKey(
        'self', on_delete=models.PROTECT, related_name='editor_versions', null=True, blank=True,
    )
    version_name = models.CharField(max_length=180, blank=True)
    # Keep lineage even if the source edition is later deleted.
    version_origin = models.UUIDField(null=True, blank=True, editable=False)
    template_version = models.ForeignKey(
        MediaTemplateVersion, on_delete=models.PROTECT, related_name='projects', null=True, blank=True,
    )
    free_preset = models.ForeignKey(
        RenderPreset, on_delete=models.PROTECT, related_name='+', null=True, blank=True,
    )
    created_by = models.ForeignKey(Member, on_delete=models.PROTECT, related_name='external_media_projects')
    configuration = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.DRAFT)
    progress = models.PositiveSmallIntegerField(default=0)
    current_step = models.CharField(max_length=180, blank=True)
    error_message = models.TextField(blank=True)
    started_at = models.DateTimeField(blank=True, null=True)
    stage_started_at = models.DateTimeField(blank=True, null=True)
    finished_at = models.DateTimeField(blank=True, null=True)
    celery_task_id = models.CharField(max_length=255, blank=True)
    render_job = models.OneToOneField(
        ExternalMediaJob, on_delete=models.SET_NULL, related_name='project', blank=True, null=True,
    )
    current_timeline_revision = models.ForeignKey(
        'TimelineRevision', on_delete=models.SET_NULL, related_name='+', blank=True, null=True,
    )
    approved_timeline_revision = models.ForeignKey(
        'TimelineRevision', on_delete=models.SET_NULL, related_name='approved_projects', blank=True, null=True,
    )
    preview_dirty = models.BooleanField(default=False)
    final_render_outdated = models.BooleanField(default=False)
    # Unlike revision numbers, this also increases when history moves backwards.
    editorial_version = models.PositiveBigIntegerField(default=0)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['created_by', '-created_at']),
            models.Index(fields=['status']),
        ]
        constraints = [
            models.CheckConstraint(
                check=models.Q(template_version__isnull=False) | models.Q(free_preset__isnull=False),
                name='external_media_project_has_render_preset',
            ),
        ]
        verbose_name = 'Projeto de mídia'
        verbose_name_plural = 'Projetos de mídia'

    def __str__(self):
        return self.name

    @property
    def edition_name(self):
        return self.version_name or 'Original'

    @property
    def edition_preset(self):
        if self.render_job_id:
            return self.render_job.preset
        return self.free_preset or self.template_version.preset

    @property
    def version_group_id(self):
        return self.version_root_id or self.pk

    @property
    def is_free(self):
        return self.template_version_id is None

    @property
    def editor_settings(self):
        return project_editor_settings(self)

    @property
    def has_manual_sequence(self):
        revision = self.current_timeline_revision
        return bool(revision and revision.edit_decision_set.get('video_order'))

    @property
    def duration_seconds(self):
        if not self.started_at:
            return None
        end = self.finished_at or self.update_at
        return max(0, int((end - self.started_at).total_seconds()))

    @property
    def duration_label(self):
        return format_processing_duration(self.duration_seconds)

    @property
    def stage_duration_seconds(self):
        start = self.stage_started_at or self.started_at
        if not start:
            return None
        terminal = self.status in {self.Status.FINISHED, self.Status.ERROR, self.Status.CANCELLED, self.Status.AWAITING_REVIEW}
        end = (self.finished_at or self.update_at) if terminal else timezone.now()
        return max(0, int((end - start).total_seconds()))

    @property
    def stage_duration_label(self):
        return format_processing_duration(self.stage_duration_seconds)

    @property
    def duration_minutes(self):
        """Processing duration rounded up to a whole minute for compact lists."""
        seconds = self.duration_seconds
        if seconds is None:
            return None
        return (seconds + 59) // 60


class FreeProjectSettings:
    """Project-level editor defaults when no model supplies them."""

    blocks = MediaTemplateBlock.objects.none()
    plugins = MediaTemplatePlugin.objects.none()
    default_settings = {}
    allowed_overrides = ()
    intro_enabled = outro_enabled = False
    intro_video = outro_video = lut_file = music_file = None
    color_lut = color_lut_id = background_music = background_music_id = None
    subtitle_style = translated_subtitle_style = None
    original_language = 'pt'
    output_languages = ('pt',)
    interactive_preview_enabled = True
    translated_subtitles_enabled = False
    preview_proxy_profile = None
    preview_proxy_profile_id = None
    preview_editable_capabilities = ('CUTS', 'TRANSFORMS', 'SUBTITLES')
    preview_confidence_thresholds = {}
    dialogue_processing_enabled = audio_noise_cleanup_enabled = audio_mastering_enabled = False
    dialogue_processing_config = audio_noise_cleanup_config = audio_mixing_config = {}
    mastering_profile = None
    audio_mixing_enabled = audio_ducking_enabled = True
    audio_spectral_ducking_enabled = False
    fade_in_seconds = fade_out_seconds = 0
    lut_intensity = 50
    music_volume = .15

    def __init__(self, project):
        self.preset = project.free_preset
        configuration = project.configuration or {}
        self.subtitles_enabled = bool(configuration.get('automatic_captions'))
        self.original_language = configuration.get('source_language') or 'pt'
        target = configuration.get('caption_language') or self.original_language
        self.translated_subtitles_enabled = self.subtitles_enabled and target != self.original_language
        self.output_languages = (self.original_language, target) if self.translated_subtitles_enabled else (self.original_language,)


def project_editor_settings(project):
    version = project.template_version
    if version is None:
        return FreeProjectSettings(project)
    if getattr(project, 'free_preset_id', None):
        version = copy(version)
        version.preset = project.free_preset
    return version


class ProjectCustomBlock(BaseModel):
    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='custom_blocks')
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    position = models.PositiveSmallIntegerField(default=1)

    class Meta:
        ordering = ['position', 'pk']
        constraints = [models.UniqueConstraint(fields=['project', 'position'], name='unique_project_custom_block_position')]

    @property
    def is_required(self):
        return False

    @property
    def max_occurrences(self):
        return 0

    @property
    def default_video(self):
        return None


class ProjectBlockMedia(BaseModel):
    class MediaRole(models.TextChoices):
        CAMERA = 'CAMERA', 'Câmera'

    class CameraRole(models.TextChoices):
        PRIMARY = 'PRIMARY', 'Câmera principal'
        SECONDARY = 'SECONDARY', 'Câmera extra'

    class CameraHint(models.TextChoices):
        AUTO = 'AUTO', 'Automático'
        SPEAKER_A = 'SPEAKER_A', 'Participante 1'
        SPEAKER_B = 'SPEAKER_B', 'Participante 2'
        WIDE = 'WIDE', 'Plano geral'
        OTHER = 'OTHER', 'Outro'

    class PreviewStatus(models.TextChoices):
        PENDING = 'PENDING', 'Preparando preview'
        READY = 'READY', 'Preview pronto'
        ERROR = 'ERROR', 'Falha no preview'
        DEFERRED = 'DEFERRED', 'Prévia adiada'

    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='block_media')
    block = models.ForeignKey(MediaTemplateBlock, on_delete=models.PROTECT, related_name='project_media', null=True, blank=True)
    custom_block = models.ForeignKey(ProjectCustomBlock, on_delete=models.CASCADE, related_name='media', null=True, blank=True)
    file = models.FileField(
        upload_to=external_media_project_upload_path, storage=get_external_media_storage, max_length=255,
    )
    original_filename = models.CharField(max_length=255)
    position = models.PositiveSmallIntegerField(default=1)
    media_role = models.CharField(max_length=16, choices=MediaRole.choices, default=MediaRole.CAMERA)
    camera_role = models.CharField(max_length=16, choices=CameraRole.choices, default=CameraRole.PRIMARY)
    camera_key = models.CharField(max_length=80, default='primary', db_index=True)
    camera_order = models.PositiveSmallIntegerField(default=1)
    camera_label = models.CharField(max_length=80, blank=True)
    camera_hint = models.CharField(max_length=16, choices=CameraHint.choices, default=CameraHint.AUTO)
    duration_ms = models.PositiveBigIntegerField(blank=True, null=True)
    trim_start_ms = models.PositiveBigIntegerField(default=0)
    trim_end_ms = models.PositiveBigIntegerField(blank=True, null=True)
    trim_ranges = models.JSONField(
        default=list, blank=True,
        help_text='Trechos preservados do vídeo, em milissegundos e na ordem de reprodução.',
    )
    file_size = models.PositiveBigIntegerField(default=0)
    thumbnail = models.ImageField(
        upload_to=external_media_project_upload_path,
        storage=get_external_media_storage,
        blank=True,
        max_length=255,
    )
    preview_file = models.FileField(upload_to=external_media_project_preview_path, storage=get_external_media_storage, blank=True, max_length=255)
    preview_status = models.CharField(max_length=16, choices=PreviewStatus.choices, default=PreviewStatus.PENDING)
    preview_error = models.CharField(max_length=255, blank=True)

    take_analysis = models.ForeignKey('SourceTakeAnalysis', null=True, blank=True, on_delete=models.SET_NULL)
    take_analysis_status = models.CharField(max_length=16, default='pending')
    trim_reviewed = models.BooleanField(default=False)
    editor_only = models.BooleanField(default=False)

    @property
    def trim_ranges_json(self):
        """JSON pronto para ser usado com segurança nos atributos ``data-*``.

        A representação padrão de uma lista no template usa aspas simples,
        enquanto o editor no navegador precisa de JSON válido para restaurar
        todos os trechos previamente salvos.
        """
        return json.dumps(self.trim_ranges or [], cls=DjangoJSONEncoder, separators=(',', ':'))

    class Meta:
        ordering = ['block__order', 'position', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['project', 'block', 'position', 'camera_order'],
                name='unique_project_block_media_camera_position',
            ),
        ]
        verbose_name = 'Vídeo de bloco'
        verbose_name_plural = 'Vídeos dos blocos'

    def __str__(self):
        owner = self.block or self.custom_block
        return f'{self.project}: {owner.name if owner else "Vídeo principal"} #{self.position}'


class ProjectBrollAsset(BaseModel):
    """Reusable source media. Editorial placement lives in InternalTimeline."""

    class MediaType(models.TextChoices):
        VIDEO = 'VIDEO', 'Vídeo'
        IMAGE = 'IMAGE', 'Imagem'

    class PreviewStatus(models.TextChoices):
        PENDING = 'PENDING', 'Aguardando preview'
        READY = 'READY', 'Preview pronto'
        ERROR = 'ERROR', 'Erro no preview'

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='broll_assets')
    block = models.ForeignKey(
        MediaTemplateBlock, on_delete=models.SET_NULL, related_name='project_broll_assets',
        null=True, blank=True,
    )
    custom_block = models.ForeignKey(
        ProjectCustomBlock, on_delete=models.CASCADE, related_name='broll_assets',
        null=True, blank=True,
    )
    media_type = models.CharField(max_length=12, choices=MediaType.choices)
    file = models.FileField(
        upload_to=external_media_broll_asset_path, storage=get_external_media_storage, max_length=500,
    )
    original_filename = models.CharField(max_length=255)
    description = models.CharField(max_length=500, blank=True)
    duration_ms = models.PositiveBigIntegerField(blank=True, null=True)
    file_size = models.PositiveBigIntegerField(default=0)
    preview_file = models.FileField(
        upload_to=external_media_broll_preview_path, storage=get_external_media_storage,
        blank=True, max_length=500,
    )
    preview_status = models.CharField(
        max_length=16, choices=PreviewStatus.choices, default=PreviewStatus.PENDING,
    )
    preview_error = models.CharField(max_length=255, blank=True)
    trim_start_ms = models.PositiveBigIntegerField(default=0)
    trim_end_ms = models.PositiveBigIntegerField(blank=True, null=True)
    position = models.PositiveSmallIntegerField(default=1)
    defaults = models.JSONField(default=dict, blank=True)
    is_enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ['block__order', 'custom_block__position', 'position', 'pk']
        constraints = [
            models.CheckConstraint(
                check=(
                    models.Q(block__isnull=False, custom_block__isnull=True)
                    | models.Q(block__isnull=True, custom_block__isnull=False)
                    | models.Q(block__isnull=True, custom_block__isnull=True)
                ),
                name='broll_asset_at_most_one_block',
            ),
        ]
        verbose_name = 'Asset de B-roll'
        verbose_name_plural = 'Assets de B-roll'

    def __str__(self):
        return f'{self.project}: {self.original_filename}'


class ProjectOverlay(BaseModel):
    """Project content/overrides. The composed InternalTimeline remains the render source."""

    class Source(models.TextChoices):
        TEMPLATE = 'TEMPLATE', 'Template'
        MANUAL = 'MANUAL', 'Adicionado no preview'

    class TimingMode(models.TextChoices):
        BLOCK_START = 'BLOCK_START', 'Início do bloco'
        BLOCK_END = 'BLOCK_END', 'Final do bloco'
        MANUAL = 'MANUAL', 'Manual'
        AUTO_BEST_MOMENT = 'AUTO_BEST_MOMENT', 'Melhor momento automático'

    class Portability(models.TextChoices):
        PORTABLE = 'PORTABLE', 'Editável'
        APPROXIMATE = 'APPROXIMATE', 'Aproximado'
        PRE_RENDERED = 'PRE_RENDERED', 'Pré-renderizado'

    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='overlays')
    block = models.ForeignKey(MediaTemplateBlock, on_delete=models.SET_NULL, related_name='project_overlays', null=True, blank=True)
    overlay_id = models.CharField(max_length=160)
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.TEMPLATE)
    overlay_type = models.CharField(max_length=24, choices=OverlayPreset.Type.choices)
    purpose = models.CharField(max_length=80, blank=True)
    preset = models.ForeignKey(OverlayPreset, on_delete=models.PROTECT, related_name='project_overlays', null=True, blank=True)
    content_schema = models.JSONField(default=dict, blank=True)
    content = models.JSONField(default=dict, blank=True)
    position = models.JSONField(default=dict, blank=True)
    style = models.JSONField(default=dict, blank=True)
    animation = models.JSONField(default=dict, blank=True)
    timing_mode = models.CharField(max_length=24, choices=TimingMode.choices, default=TimingMode.BLOCK_START)
    start_ms = models.PositiveBigIntegerField(default=0)
    end_ms = models.PositiveBigIntegerField(blank=True, null=True)
    duration_ms = models.PositiveIntegerField(default=5000)
    allowed_overrides = models.JSONField(default=list, blank=True)
    portability = models.CharField(max_length=16, choices=Portability.choices, default=Portability.APPROXIMATE)
    image_file = models.FileField(upload_to=external_media_overlay_asset_path, storage=get_external_media_storage, blank=True, max_length=500)
    is_required = models.BooleanField(default=False)
    is_enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ['block__order', 'created_at', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['project', 'overlay_id'], name='unique_project_overlay_id'),
        ]

    def __str__(self):
        return f'{self.project}: {self.overlay_id}'


def shared_source_proxy_path(instance, filename):
    return f'external_media/shared-proxies/{instance.key}/{uuid.uuid4().hex}.mp4'


class SharedSourceProxy(models.Model):
    """Derived source media; project authorisation remains on the source endpoints."""
    key = models.CharField(max_length=64, unique=True)
    status = models.CharField(max_length=16, default='PENDING')
    lease_token = models.CharField(max_length=64, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True)
    source_identity = models.JSONField(default=dict)
    recipe = models.JSONField(default=dict)
    file = models.FileField(upload_to=shared_source_proxy_path, storage=get_external_media_storage,
                            max_length=500, blank=True)
    source_duration_ms = models.PositiveBigIntegerField(null=True, blank=True)
    duration_ms = models.PositiveBigIntegerField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)



class ProjectSourceProxy(BaseModel):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Preparando'
        READY = 'READY', 'Pronto'
        ERROR = 'ERROR', 'Erro'

    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='source_proxies')
    source_id = models.CharField(max_length=160)
    profile = models.ForeignKey(ProxyProfile, on_delete=models.PROTECT, related_name='source_proxies')
    source_storage_name = models.CharField(max_length=500)
    proxy_file = models.FileField(
        upload_to=external_media_source_proxy_path, storage=get_external_media_storage,
        blank=True, max_length=500,
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    duration_ms = models.PositiveBigIntegerField(blank=True, null=True)
    metadata = models.JSONField(default=dict, blank=True)
    error_message = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['source_id']
        constraints = [
            models.UniqueConstraint(
                fields=['project', 'source_id', 'profile'], name='unique_project_source_proxy_profile',
            ),
        ]


class ProjectPreviewArtifact(models.Model):
    """Disposable derived media; editorial decisions stay in timeline revisions."""
    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='preview_artifacts')
    key = models.CharField(max_length=64)
    kind = models.CharField(max_length=24)
    status = models.CharField(max_length=16, default='PENDING')
    source = models.JSONField(default=dict)
    options = models.JSONField(default=dict)
    file = models.FileField(upload_to='external_media/preview_artifacts/', storage=get_external_media_storage, max_length=500, blank=True)
    lease = models.CharField(max_length=32, blank=True)
    requested_at = models.DateTimeField()
    error = models.CharField(max_length=255, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['project', 'key'], name='unique_project_preview_artifact')]


class TimelineRevision(BaseModel):
    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='timeline_revisions')
    revision = models.PositiveIntegerField()
    parent = models.ForeignKey('self', on_delete=models.SET_NULL, related_name='children', blank=True, null=True)
    timeline = models.JSONField(default=dict)
    source_manifest = models.JSONField(default=dict)
    edit_decision_set = models.JSONField(default=dict)
    reason = models.CharField(max_length=120, blank=True)
    created_by = models.ForeignKey(Member, on_delete=models.PROTECT, related_name='timeline_revisions', blank=True, null=True)
    approved_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ['-revision']
        constraints = [
            models.UniqueConstraint(fields=['project', 'revision'], name='unique_project_timeline_revision'),
        ]

    def __str__(self):
        return f'{self.project} · r{self.revision}'


class PreviewSession(BaseModel):
    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='preview_sessions')
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name='external_media_preview_sessions')
    current_revision = models.ForeignKey(TimelineRevision, on_delete=models.SET_NULL, related_name='+', blank=True, null=True)
    position_ms = models.PositiveBigIntegerField(default=0)
    reviewed_decision_ids = models.JSONField(default=list, blank=True)
    filters = models.JSONField(default=dict, blank=True)
    ui_state = models.JSONField(default=dict, blank=True)
    undo_stack = models.JSONField(default=list, blank=True)
    redo_stack = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    last_seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['project', 'member'], name='unique_project_member_preview_session'),
        ]


class PreviewOperation(models.Model):
    """A committed HTTP operation, used to replay an uncertain save safely."""

    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='preview_operations')
    member = models.ForeignKey(Member, on_delete=models.CASCADE)
    operation_id = models.UUIDField()
    request_hash = models.CharField(max_length=64)
    response = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['project', 'operation_id'], name='unique_preview_operation')]


class TimelineMutation(BaseModel):
    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='timeline_mutations')
    session = models.ForeignKey(PreviewSession, on_delete=models.SET_NULL, related_name='mutations', blank=True, null=True)
    from_revision = models.ForeignKey(TimelineRevision, on_delete=models.PROTECT, related_name='+')
    to_revision = models.ForeignKey(TimelineRevision, on_delete=models.PROTECT, related_name='+')
    operation_type = models.CharField(max_length=40)
    payload = models.JSONField(default=dict)
    inverse_payload = models.JSONField(default=dict)
    created_by = models.ForeignKey(Member, on_delete=models.PROTECT, related_name='timeline_mutations')


class ProjectPipelineStep(BaseModel):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pendente'
        RUNNING = 'RUNNING', 'Executando'
        FINISHED = 'FINISHED', 'Concluído'
        SKIPPED = 'SKIPPED', 'Ignorado'
        ERROR = 'ERROR', 'Erro'

    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='pipeline_steps')
    code = models.CharField(max_length=48)
    label = models.CharField(max_length=120)
    order = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    progress = models.PositiveSmallIntegerField(default=0)
    started_at = models.DateTimeField(blank=True, null=True)
    finished_at = models.DateTimeField(blank=True, null=True)
    message = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['order', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['project', 'code'], name='unique_project_pipeline_step'),
        ]
        verbose_name = 'Etapa do pipeline'
        verbose_name_plural = 'Etapas do pipeline'

    def __str__(self):
        return f'{self.project}: {self.label}'

    @property
    def duration_ms(self):
        """Elapsed execution time without introducing a second persisted clock."""
        if not self.started_at:
            return None
        end = self.finished_at or timezone.now()
        return max(0, round((end - self.started_at).total_seconds() * 1000))


class ExternalMediaProjectExport(BaseModel):
    class Format(models.TextChoices):
        PREMIERE = 'PREMIERE', 'Adobe Premiere Pro'

    class Status(models.TextChoices):
        PREPARING = 'PREPARING', 'Preparando'
        BUILDING_TIMELINE = 'BUILDING_TIMELINE', 'Construindo timeline'
        CONVERTING = 'CONVERTING', 'Convertendo projeto'
        PACKAGING_ASSETS = 'PACKAGING_ASSETS', 'Organizando arquivos'
        VALIDATING = 'VALIDATING', 'Validando exportação'
        COMPRESSING = 'COMPRESSING', 'Compactando pacote'
        FINISHED = 'FINISHED', 'Finalizado'
        ERROR = 'ERROR', 'Erro'

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    timeline_revision = models.PositiveIntegerField(blank=True, null=True)
    project = models.ForeignKey(
        ExternalMediaProject, on_delete=models.CASCADE, related_name='exports',
    )
    created_by = models.ForeignKey(
        Member, on_delete=models.PROTECT, related_name='external_media_exports',
    )
    format = models.CharField(max_length=16, choices=Format.choices, default=Format.PREMIERE)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.PREPARING)
    progress = models.PositiveSmallIntegerField(default=0)
    current_step = models.CharField(max_length=180, blank=True)
    error_message = models.TextField(blank=True)
    archive = models.FileField(
        upload_to=project_export_path, storage=get_external_media_storage, max_length=255, blank=True,
    )
    timeline_json = models.FileField(
        upload_to=project_export_path, storage=get_external_media_storage, max_length=255, blank=True,
    )
    compatibility = models.JSONField(default=dict, blank=True)
    validation_report = models.JSONField(default=dict, blank=True)
    celery_task_id = models.CharField(max_length=255, blank=True)
    download_count = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField(blank=True, null=True)
    finished_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['project', '-created_at'], name='website_ext_project_a76efe_idx'),
            models.Index(fields=['status'], name='website_ext_status_985ac0_idx'),
        ]
        verbose_name = 'Exportação de projeto de mídia'
        verbose_name_plural = 'Exportações de projetos de mídia'

    def __str__(self):
        return f'{self.project.name} · {self.get_format_display()}'

    @property
    def duration_seconds(self):
        if not self.started_at:
            return None
        end = self.finished_at or self.update_at
        return max(0, int((end - self.started_at).total_seconds()))

    @property
    def duration_label(self):
        return format_processing_duration(self.duration_seconds)


def narration_upload_path(instance, filename):
    return f'external_media/projects/{instance.project.public_id}/narrations/{instance.public_id}.mp3'


class NarrationPolicy(models.Model):
    """One policy row doubles as the short database lock for credit reservations."""

    enabled = models.BooleanField(default=True, verbose_name='Geração habilitada')
    default_model = models.CharField(max_length=100, blank=True, verbose_name='ID do modelo padrão')
    max_characters = models.PositiveIntegerField(
        default=2000, validators=[MinValueValidator(1), MaxValueValidator(5000)],
        verbose_name='Caracteres por geração',
    )
    max_concurrent = models.PositiveSmallIntegerField(
        default=2, validators=[MinValueValidator(1), MaxValueValidator(8)],
        verbose_name='Gerações simultâneas na plataforma',
    )
    daily_project_credits = models.PositiveIntegerField(
        default=12000, validators=[MinValueValidator(1)], verbose_name='Créditos estimados por projeto/dia',
    )
    daily_user_credits = models.PositiveIntegerField(
        default=12000, validators=[MinValueValidator(1)], verbose_name='Créditos estimados por membro/dia',
    )
    daily_platform_credits = models.PositiveIntegerField(
        default=60000, validators=[MinValueValidator(1)], verbose_name='Créditos estimados da plataforma/dia',
    )

    class Meta:
        verbose_name = 'Configuração de narração IA'
        verbose_name_plural = 'Configuração de narração IA'

    def __str__(self):
        return 'Narração com IA'


class ProjectNarration(models.Model):
    class Status(models.TextChoices):
        PROCESSING = 'processing', 'Gerando'
        READY = 'ready', 'Disponível'
        FAILED = 'failed', 'Falhou'

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='narrations')
    created_by = models.ForeignKey(Member, on_delete=models.PROTECT, related_name='project_narrations')
    group_id = models.UUIDField(default=uuid.uuid4, editable=False)
    version = models.PositiveIntegerField(default=1)
    request_key = models.UUIDField(editable=False)
    request_hash = models.CharField(max_length=64, editable=False)
    script = models.TextField()
    voice_id = models.CharField(max_length=100)
    voice_name = models.CharField(max_length=200)
    model_id = models.CharField(max_length=100)
    voice_settings = models.JSONField(default=dict)
    audio_file = models.FileField(upload_to=narration_upload_path, storage=get_external_media_storage,
                                  max_length=255, blank=True)
    duration_ms = models.PositiveIntegerField(default=0)
    waveform = models.JSONField(default=list, blank=True)
    alignment = models.JSONField(default=dict, blank=True)
    characters = models.PositiveIntegerField()
    estimated_credits = models.PositiveIntegerField(null=True, blank=True)
    actual_credits = models.PositiveIntegerField(null=True, blank=True)
    reserved_credits = models.PositiveIntegerField(default=0)
    provider_request_id = models.CharField(max_length=160, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PROCESSING, db_index=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [
            models.UniqueConstraint(fields=['project', 'request_key'], name='unique_narration_request'),
            models.UniqueConstraint(fields=['project', 'group_id', 'version'], name='unique_narration_version'),
        ]
        indexes = [
            models.Index(fields=['created_by', 'created_at'], name='narration_member_day_idx'),
            models.Index(fields=['project', 'created_at'], name='narration_project_day_idx'),
            models.Index(fields=['created_at'], name='narration_day_idx'),
        ]
        verbose_name = 'Narração IA'
        verbose_name_plural = 'Narrações IA'

    def __str__(self):
        return f'{self.voice_name} · v{self.version}'


class NarrationVoiceFavorite(models.Model):
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name='narration_voice_favorites')
    voice_id = models.CharField(max_length=100)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['member', 'voice_id'], name='unique_narration_favorite'),
        ]


class GraphicFontFace(models.Model):
    """Immutable binary shared by the editor and Render workflows."""

    digest = models.CharField(max_length=64, primary_key=True)
    family = models.CharField(max_length=150)
    weight = models.PositiveSmallIntegerField()
    italic = models.BooleanField(default=False)
    source = models.CharField(max_length=12)
    license = models.CharField(max_length=500, blank=True)
    storage_name = models.CharField(max_length=500)
    uploaded_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['family', 'weight', 'italic', 'digest']


class GraphicPreset(models.Model):
    class Kind(models.TextChoices):
        STYLE = 'STYLE', 'Estilo'
        COMPOSITION = 'COMPOSITION', 'Composição'

    owner = models.ForeignKey(Member, on_delete=models.CASCADE, related_name='graphic_presets')
    kind = models.CharField(max_length=16, choices=Kind.choices)
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=500, blank=True)
    category = models.CharField(max_length=80, blank=True)
    favorite = models.BooleanField(default=False)
    snapshot = models.JSONField(default=dict)

    class Meta:
        ordering = ['-favorite', 'name', 'pk']


class StockBlockedTerm(models.Model):
    term = models.CharField('termo ou expressão', max_length=100, unique=True)
    enabled = models.BooleanField('ativo', default=True)

    class Meta:
        ordering = ['term']
        verbose_name = 'Termo bloqueado na busca de mídia'
        verbose_name_plural = 'Termos bloqueados na busca de mídia'

    def __str__(self):
        return self.term


class StockMedia(models.Model):
    """Shared, private storage of content explicitly imported into an edit."""
    provider = models.CharField(max_length=16)
    external_id = models.CharField(max_length=100)
    kind = models.CharField(max_length=8)
    storage_name = models.CharField(max_length=255, blank=True)
    still_video_name = models.CharField(max_length=255, blank=True)
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)
    duration_ms = models.PositiveIntegerField(default=0)
    size = models.PositiveBigIntegerField(default=0)
    still_video_size = models.PositiveBigIntegerField(default=0)
    metadata = models.JSONField(default=dict)
    imported_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['provider', 'kind', 'external_id'], name='unique_provider_stock_media')]


class StockImport(models.Model):
    class State(models.TextChoices):
        QUEUED = 'queued', 'Na fila'
        RUNNING = 'running', 'Importando'
        READY = 'ready', 'Adicionado'
        ERROR = 'error', 'Falhou'

    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='stock_imports')
    member = models.ForeignKey(Member, on_delete=models.CASCADE)
    request_id = models.UUIDField()
    attempt = models.PositiveSmallIntegerField(default=1)
    provider = models.CharField(max_length=16)
    external_id = models.CharField(max_length=100)
    kind = models.CharField(max_length=8)
    target = models.CharField(max_length=8)
    position_ms = models.PositiveBigIntegerField(default=0)
    status = models.CharField(max_length=12, choices=State.choices, default=State.QUEUED)
    stage = models.CharField(max_length=32, blank=True)
    progress = models.PositiveSmallIntegerField(default=0)
    provider_notified = models.BooleanField(default=False)
    error = models.CharField(max_length=255, blank=True)
    media = models.ForeignKey(StockMedia, on_delete=models.PROTECT, null=True, blank=True)
    video = models.ForeignKey(ProjectBlockMedia, on_delete=models.SET_NULL, null=True, blank=True)
    layer = models.ForeignKey(ProjectBrollAsset, on_delete=models.SET_NULL, null=True, blank=True)
    revision = models.ForeignKey(TimelineRevision, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['project', 'member', 'request_id'], name='unique_stock_import_request')]
        indexes = [models.Index(fields=['project', 'member', 'status'], name='stock_import_project_status')]


class YouTubeAudioImport(models.Model):
    """State persisted across editor sessions for one authorised import."""
    project = models.ForeignKey(ExternalMediaProject, on_delete=models.CASCADE, related_name='youtube_audio_imports')
    member = models.ForeignKey(Member, on_delete=models.CASCADE)
    video_id = models.CharField(max_length=11)
    status = models.CharField(max_length=24, default='queued')
    metadata = models.JSONField(default=dict)
    error = models.CharField(max_length=255, blank=True)
    track = models.ForeignKey(BackgroundMusicTrack, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['project', 'member', 'status'], name='youtube_import_status_idx')]


class AudioCatalogAuthorization(models.Model):
    """Encrypted credentials shared by the editor and its media workers."""

    provider = models.CharField(max_length=16, primary_key=True)
    credentials = models.TextField()
