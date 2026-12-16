"""Renderer-neutral B-roll decisions, automatic placement and final composition."""

from __future__ import annotations

import json
import logging
import math
import re
import tempfile
from copy import deepcopy
from pathlib import Path

from django.conf import settings
from django.urls import reverse
from django.db import transaction

from website.ai import AIServiceError, get_ai_service
from website.forms.external_media import IMAGE_EXTENSIONS
from website.models.external_media import ExternalMediaProject, MediaTemplatePlugin, ProjectBrollAsset, SubtitleCue

from .ffmpeg_runner import FFmpegRunner
from .exceptions import ExternalMediaError
from .media_input import RemoteMediaSource, media_input_factory
from .transitions import TransitionFilters
from .workspace import JobWorkspace


logger = logging.getLogger(__name__)


def copy_template_brolls(project, block):
    for source in block.default_brolls.all():
        is_image = Path(source.original_filename).suffix.lower() in IMAGE_EXTENSIONS
        asset = ProjectBrollAsset(
            project=project, block=block, original_filename=source.original_filename,
            description=source.description, position=source.position + 1,
            media_type=ProjectBrollAsset.MediaType.IMAGE if is_image else ProjectBrollAsset.MediaType.VIDEO,
            preview_status=ProjectBrollAsset.PreviewStatus.READY if is_image else ProjectBrollAsset.PreviewStatus.PENDING,
        )
        with source.file.open('rb') as content:
            asset.file_size = content.size
            asset.file.save(source.original_filename, content, save=False)
        asset.save()
        yield asset


@transaction.atomic
def import_missing_template_brolls(project):
    ExternalMediaProject.objects.select_for_update().only('pk').get(pk=project.pk)
    # Include removed assets so a rerun respects editorial removals.
    occupied = ProjectBrollAsset.all_objects.filter(project=project).values_list('block_id', flat=True)
    blocks = project.template_version.blocks.exclude(pk__in=occupied.exclude(block_id__isnull=True))
    count = 0
    for block in blocks.prefetch_related('default_brolls'):
        for asset in copy_template_brolls(project, block):
            count += 1
            if asset.media_type == ProjectBrollAsset.MediaType.VIDEO:
                from .render_workflow import enqueue_video_work

                if settings.RENDER_WORKFLOW_ENABLED:
                    enqueue_video_work('broll-preview', asset.pk)
                else:
                    enqueue_video_work('broll-preview', asset.pk)
    logger.info('template_broll_import project=%s imported=%s', project.public_id, count)


class BrollTimelineService:
    DEFAULTS = {
        'enabled': True,
        'allow_video': True,
        'allow_image': True,
        'allow_overlay': True,
        'auto_placement': True,
        'smart_crop': False,
        'image_motion': 'AUTO',
        'default_transition': 'FADE',
    }

    @classmethod
    def configuration(cls, project):
        plugin = project.editor_settings.plugins.filter(
            code=MediaTemplatePlugin.Code.BROLL,
        ).first()
        # B-roll is always available at the project/block level. A legacy
        # template plugin can still hold presentation defaults, but it no
        # longer decides whether a member may add an image or video.
        return {
            **cls.DEFAULTS,
            **((plugin.configuration or {}) if plugin else {}),
            'enabled': True,
            'allow_video': True,
            'allow_image': True,
        }

    @classmethod
    def ensure_auto_decisions(cls, project, ai_service=None):
        config = cls.configuration(project)
        assets = list(project.broll_assets.filter(is_enabled=True).select_related('block', 'custom_block'))
        if not config.get('enabled') or not assets:
            return []
        existing = {
            str(item.get('asset_id')): item
            for item in ((project.configuration or {}).get('broll_decisions') or [])
        }
        missing = [asset for asset in assets if str(asset.public_id) not in existing]
        if missing and not getattr(project, 'current_timeline_revision_id', None):
            generated = cls._generate(project, missing, config, ai_service=ai_service, occupied=list(existing.values()))
            generated = cls._fill_block_defaults(project, missing, config, generated, list(existing.values()))
            for item in generated:
                item['time_basis'] = 'edited'
            existing.update({str(item['asset_id']): item for item in generated})
            project.configuration = {
                **(project.configuration or {}),
                'broll_decisions': list(existing.values()),
            }
            project.save(update_fields=['configuration', 'update_at'])
        return [deepcopy(existing[str(asset.public_id)]) for asset in assets if str(asset.public_id) in existing]

    @classmethod
    def _fill_block_defaults(cls, project, assets, config, generated, existing):
        ranges = cls._configured_block_ranges(project)
        groups = {}
        for asset in assets:
            key = cls._asset_block_key(asset)
            if key != 'project-main' and key in ranges:
                groups.setdefault(key, []).append(asset)
        result = list(generated)
        for key, block_assets in groups.items():
            selected = {item['asset_id'] for item in result}
            unplaced = [asset for asset in block_assets if str(asset.public_id) not in selected]
            if not unplaced:
                continue
            defaults = cls._place_block_assets(unplaced, ranges[key], config, existing + result)
            if len(defaults) < len(unplaced):
                # A semantic candidate may consume the whole scene. Try a
                # compact layout using the whole group before omitting assets.
                other = [item for item in result if item.get('block_key') != key]
                compact = cls._place_block_assets(block_assets, ranges[key], config, existing + other)
                if len(compact) > len(block_assets) - len(unplaced) + len(defaults):
                    result = other + compact
                    continue
            result.extend(defaults)
        return result

    @classmethod
    def _place_block_assets(cls, assets, limits, config, occupied):
        left, right = limits
        gaps = [(left, right)] if right > left else []
        for item in occupied:
            if not item.get('enabled', True):
                continue
            start, end = item.get('start_ms'), item.get('end_ms')
            if start is None or end is None or end <= start:
                continue
            gaps = [(a, b) for left, right in gaps
                    for a, b in ((left, min(right, start)), (max(left, end), right)) if b > a]
        result = []
        for index, asset in enumerate(assets):
            if not gaps:
                break
            slot = max(range(len(gaps)), key=lambda position: gaps[position][1] - gaps[position][0])
            start, end = gaps[slot]
            desired = 3000
            trim_start = asset.trim_start_ms or 0
            source_end = asset.trim_end_ms or asset.duration_ms
            if asset.media_type == ProjectBrollAsset.MediaType.VIDEO and source_end:
                desired = min(desired, max(0, source_end - trim_start))
            elif asset.media_type == ProjectBrollAsset.MediaType.IMAGE and asset.duration_ms:
                desired = min(6000, asset.duration_ms)
            budget = sum(b - a for a, b in gaps) // (len(assets) - index)
            duration = min(end - start, desired, max(50, budget))
            if duration < 50:
                continue
            decision = cls._decision(asset, start, start + duration, 'FULLSCREEN', 0, config)
            decision.update(source='TEMPLATE', source_out_ms=trim_start + duration)
            result.append(decision)
            gaps[slot] = (start + duration, end)
        return result

    @classmethod
    def purge_asset_references(cls, project, asset, member=None):
        """Defensive cleanup for when a B-roll asset is removed directly from
        the block media manager instead of through the interactive review's
        own remove-broll action.

        Rendering already tolerates a decision that points at a missing
        asset (it is skipped, see ``compose``/``BrollRenderService.apply``),
        but leaving the stale reference around means the project keeps
        "remembering" media that no longer exists on disk. Purge it from the
        flat decision list and, when there is an interactive timeline
        revision, drop the clip from it too so a stale ``asset_id`` never
        has to rely on the render-time fallback.
        """
        asset_id = str(asset.public_id)

        decisions = (project.configuration or {}).get('broll_decisions') or []
        remaining = [item for item in decisions if str(item.get('asset_id')) != asset_id]
        if len(remaining) != len(decisions):
            project.configuration = {**(project.configuration or {}), 'broll_decisions': remaining}
            project.save(update_fields=['configuration', 'update_at'])

        if not member:
            return
        revision = project.current_timeline_revision
        if not revision:
            return
        stale_ids = [
            item.get('id') for item in (revision.timeline.get('brolls') or [])
            if str(item.get('asset_id')) == asset_id
        ]
        if not stale_ids:
            return
        # Imported lazily: preview.py imports BrollTimelineService, so a
        # module-level import here would create a circular import.
        from .preview import TimelineRevisionService

        for broll_id in stale_ids:
            try:
                TimelineRevisionService.mutate_broll(project, member, broll_id, {}, delete=True)
            except ValueError:
                logger.warning(
                    'broll_purge_stale_reference_failed project=%s asset_id=%s broll_id=%s',
                    project.public_id, asset_id, broll_id,
                )

    @classmethod
    def compose(cls, project, clips, duration_ms, time_mapper=None):
        config = cls.configuration(project)
        if not config.get('enabled'):
            return [], []
        assets = {
            str(asset.public_id): asset
            for asset in project.broll_assets.filter(is_enabled=True).select_related('block', 'custom_block')
        }
        decisions = (project.configuration or {}).get('broll_decisions') or []
        block_ranges = cls._clip_block_ranges(clips)
        result = []
        for decision in decisions:
            asset = assets.get(str(decision.get('asset_id')))
            if not asset:
                logger.warning(
                    'broll_decision_skipped_missing_asset project=%s asset_id=%s',
                    project.public_id, decision.get('asset_id'),
                )
                continue
            block_key = cls._asset_block_key(asset)
            edited = decision.get('time_basis') == 'edited'
            if edited and block_key != 'project-main' and block_key not in block_ranges:
                continue
            block_start, block_end = block_ranges.get(block_key, (0, duration_ms))
            raw_start = int(decision['start_ms']) if decision.get('start_ms') is not None else block_start
            raw_end = int(decision['end_ms']) if decision.get('end_ms') is not None else raw_start + 5000
            mapped_start = time_mapper(raw_start) if time_mapper and not edited else raw_start
            mapped_end = time_mapper(raw_end) if time_mapper and not edited else raw_end
            start = max(block_start, min(mapped_start, block_end))
            end = min(block_end, max(start + 1, mapped_end))
            if end <= start:
                continue
            payload = cls._normalize_decision(asset, decision, start, end, config)
            result.append(payload)
        asset_payload = [
            {
                'id': f'broll-asset-{asset.public_id}',
                'asset_id': str(asset.public_id),
                'name': asset.original_filename,
                'media_type': asset.media_type,
                'duration_ms': asset.duration_ms,
                'url': reverse('external_media_project_preview_broll_asset', kwargs={
                    'public_id': project.public_id, 'asset_id': asset.public_id,
                }),
            }
            for asset in assets.values()
        ]
        return result, asset_payload

    @classmethod
    def _generate(cls, project, assets, config, ai_service=None, occupied=None):
        if not config.get('auto_placement') or not project.render_job_id:
            return []
        ranges = cls._configured_block_ranges(project)
        described = [
            (asset, cls._asset_block_key(asset)) for asset in assets
            if (asset.description or '').strip()
        ]
        described = [(asset, key) for asset, key in described if key in ranges or key == 'project-main']
        if not described:
            return []
        cues = list(SubtitleCue.objects.filter(
            track__job=project.render_job, track__is_source=True,
        ).values('start_ms', 'end_ms', 'text').order_by('start_ms'))
        cues = [cue for cue in cues if cue['text'].strip()]
        if not cues and not (project.configuration or {}).get('speech_edit_plan'):
            cues = cls._placement_cues(project, ranges, described)
        if not cues:
            logger.info('broll_placement_no_transcript project=%s described=%s', project.public_id, len(described))
            return []
        request_assets = []
        transcript_end = max(cue['end_ms'] for cue in cues)
        for asset, block_key in described:
            start, end = ranges.get(block_key, (0, transcript_end))
            if not cls._has_speech(cues, start, end):
                continue
            request_assets.append({
                'asset_id': str(asset.public_id), 'media_type': asset.media_type,
                'description': asset.description, 'block_name': getattr(asset.block, 'name', '') if asset.block_id else '',
                'duration_ms': asset.duration_ms, 'block_key': block_key,
                'allowed_range_ms': [start, end],
            })
        if not request_assets:
            return []
        prompt = json.dumps({'assets': request_assets, 'transcript': cues}, ensure_ascii=False)
        instructions = """Você é um editor de vídeo. Para cada B-roll, compare o significado da descrição com as falas no seu allowed_range_ms. Quando várias descrições compartilham um tema, priorize o detalhe que distingue cada mídia, como um lugar, um público ou uma quantidade. Reconheça números escritos por extenso e relações sem palavras em comum. Proponha até três candidatos por asset, ordenados por relevância, com timestamps reais em milissegundos dentro do intervalo permitido. Comece junto à fala específica e considere a duração da mídia e os demais B-rolls para evitar sobreposição. Omita assets sem correspondência relevante. A confiança é um indicador heurístico de 0 a 1. Escolha FULLSCREEN para imagens ilustrativas e OVERLAY para QR codes, logos e cards. Responda somente JSON: {"placements":[{"asset_id":"uuid","candidates":[{"start_ms":0,"end_ms":5000,"display_mode":"FULLSCREEN|OVERLAY","confidence":0.8}]}]}."""
        try:
            raw = (ai_service or get_ai_service()).generate_text(
                prompt, instructions=instructions,
                model=getattr(settings, 'EXTERNAL_MEDIA_BROLL_MODEL', settings.EXTERNAL_MEDIA_OFF_CONTEXT_MODEL),
                max_output_tokens=max(1000, len(request_assets) * 250),
            )
            data = cls._parse_json(raw)
            return cls._select_candidates(assets, request_assets, cues, data, ranges, config, occupied or [])
        except (AIServiceError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            logger.exception('broll_auto_placement_failed project=%s', project.public_id)
            return []

    @staticmethod
    def _has_speech(cues, start, end):
        return end > start and any(cue['start_ms'] < end and cue['end_ms'] > start for cue in cues)

    @classmethod
    def _placement_cues(cls, project, ranges, described):
        from .services import AudioExtractor, ExternalMediaPipeline, TranscriptionService
        from .take_suggestions import cached_project_transcript

        job = project.render_job
        language = ExternalMediaPipeline._transcription_language(job)
        boundaries = sorted({end for _, end in ranges.values()})

        def as_cues(words):
            return [
                {'start_ms': segment.start_ms, 'end_ms': segment.end_ms, 'text': segment.text}
                for segment in TranscriptionService.group_for_subtitles(words, boundaries)
                if segment.text.strip()
            ]

        cached = as_cues(cached_project_transcript(project, language, allow_partial=True) or [])
        if cached and all(
            key not in ranges or ranges[key][1] <= ranges[key][0] or cls._has_speech(cached, *ranges[key])
            for _, key in described
        ):
            return cached
        try:
            media_input = media_input_factory(job.original_video)
            with JobWorkspace(project.public_id, 'broll-analysis', estimated_bytes=media_input.workspace_estimate()) as workspace:
                chunks = AudioExtractor().extract(media_input.get_ffmpeg_input(), workspace.path)
                words = TranscriptionService().transcribe_detailed(chunks, language, allow_empty=True)
            assembled = as_cues(words)
            return assembled or cached
        except (ExternalMediaError, AIServiceError):
            logger.warning('broll_placement_transcript_failed project=%s', project.public_id, exc_info=True)
            return cached

    @classmethod
    def _select_candidates(cls, assets, requested, cues, data, ranges, config, occupied):
        """Validate suggestions against actual speech and allocate the strongest non-conflicting candidates."""
        if not isinstance(data, dict) or not isinstance(data.get('placements'), list):
            raise ValueError('Invalid B-roll response')
        by_id = {str(asset.public_id): asset for asset in assets}
        bounds = {item['asset_id']: item['allowed_range_ms'] for item in requested}
        candidates = []
        for placement in data['placements']:
            if not isinstance(placement, dict):
                continue
            asset_id = str(placement.get('asset_id', ''))
            if asset_id not in bounds or asset_id not in by_id:
                continue
            options = placement.get('candidates', [placement])
            if not isinstance(options, list):
                continue
            for option in options[:3]:
                if not isinstance(option, dict):
                    continue
                try:
                    start, end = int(option['start_ms']), int(option['end_ms'])
                    confidence = float(option['confidence'])
                    mode = str(option.get('display_mode', 'FULLSCREEN')).upper()
                    asset = by_id[asset_id]
                    trim_start = int(asset.trim_start_ms or 0)
                    available = (asset.trim_end_ms or asset.duration_ms or 0) - trim_start
                    if (not math.isfinite(confidence) or not .65 <= confidence <= 1 or
                        mode not in ('FULLSCREEN', 'OVERLAY') or start < bounds[asset_id][0] or
                        end > bounds[asset_id][1] or end - start < 1500 or
                        (asset.media_type == ProjectBrollAsset.MediaType.VIDEO and available and end - start > available) or
                        not any(cue['start_ms'] < end and cue['end_ms'] > start for cue in cues)):
                        continue
                    candidates.append((confidence, asset_id, start, end, mode))
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
        selected, used = [], set()
        intervals = [(int(item['start_ms']), int(item['end_ms'])) for item in occupied
                     if item.get('enabled', True) and item.get('start_ms') is not None and item.get('end_ms') is not None]
        for confidence, asset_id, start, end, mode in sorted(candidates, key=lambda item: (-item[0], item[2], item[1])):
            if asset_id in used or any(start < right and end > left for left, right in intervals):
                continue
            if mode == 'OVERLAY' and not config.get('allow_overlay'):
                mode = 'FULLSCREEN'
            decision = cls._decision(by_id[asset_id], start, end, mode, confidence, config)
            decision['source_out_ms'] = decision['source_in_ms'] + end - start
            selected.append(decision)
            used.add(asset_id)
            intervals.append((start, end))
            logger.info('broll_placement_selected asset_id=%s start_ms=%s end_ms=%s confidence=%.2f candidates=%s',
                        asset_id, start, end, confidence, sum(item[1] == asset_id for item in candidates))
        logger.info('broll_placement_summary requested=%s candidates=%s selected=%s cues=%s',
                    len(requested), len(candidates), len(selected), len(cues))
        return selected

    @classmethod
    def _decision(cls, asset, start, end, display_mode, confidence, config):
        motion = str((asset.defaults or {}).get('motion') or config.get('image_motion') or 'AUTO').upper()
        if motion == 'AUTO':
            motion = 'ZOOM_IN' if asset.media_type == ProjectBrollAsset.MediaType.IMAGE else 'NONE'
        transition = str(config.get('default_transition') or 'FADE').upper()
        source_in = int(getattr(asset, 'trim_start_ms', 0) or 0)
        source_out = int(getattr(asset, 'trim_end_ms', 0) or 0)
        if not source_out:
            source_out = source_in + max(1, int(end) - int(start))
        return {
            'id': f'broll-{asset.public_id}', 'type': 'BROLL', 'asset_id': str(asset.public_id),
            'media_type': asset.media_type, 'block_key': cls._asset_block_key(asset),
            'start_ms': int(start), 'end_ms': int(end), 'source_in_ms': source_in,
            'source_out_ms': max(source_in + 1, source_out), 'display_mode': display_mode,
            'fit': 'COVER', 'crop_mode': 'SMART' if config.get('smart_crop') else 'CENTER',
            'transform': {'x': .5, 'y': .5, 'scale': 1.0},
            'motion': {'type': motion, 'from_scale': 1.0, 'to_scale': 1.06, 'easing': 'EASE_IN_OUT'},
            'entry': {'type': transition, 'duration_ms': 300, 'easing': 'ease-out'},
            'exit': {'type': 'FADE' if transition != 'NONE' else 'NONE', 'duration_ms': 250, 'easing': 'ease-in'},
            'source': 'AI' if config.get('auto_placement') else 'TEMPLATE',
            'confidence': max(0, min(1, confidence)), 'enabled': True,
        }

    @classmethod
    def _normalize_decision(cls, asset, decision, start, end, config):
        base = cls._decision(asset, start, end, decision.get('display_mode', 'FULLSCREEN'), decision.get('confidence', 1), config)
        for key in ('source_in_ms', 'source_out_ms', 'display_mode', 'fit', 'crop_mode', 'transform', 'motion', 'entry', 'exit', 'source', 'enabled'):
            if key in decision:
                base[key] = deepcopy(decision[key])
        base['auto'] = {key: deepcopy(value) for key, value in base.items() if key != 'auto'}
        return base

    @staticmethod
    def _asset_block_key(asset):
        if asset.custom_block_id:
            return f'custom-{asset.custom_block_id}'
        return str(asset.block.key) if asset.block_id else 'project-main'

    @staticmethod
    def _configured_block_ranges(project):
        result = {}
        for item in (project.configuration or {}).get('block_ranges') or []:
            key = str(item.get('block_key') or '')
            if not key:
                continue
            current = result.setdefault(key, [int(item.get('start_ms') or 0), int(item.get('end_ms') or 0)])
            current[0] = min(current[0], int(item.get('start_ms') or 0))
            current[1] = max(current[1], int(item.get('end_ms') or 0))
        return {key: tuple(value) for key, value in result.items()}

    @staticmethod
    def _clip_block_ranges(clips):
        result = {}
        for clip in clips:
            block = clip.get('block') or {}
            key = str(block.get('key') or '')
            if not key:
                continue
            current = result.setdefault(key, [clip['timeline_in_ms'], clip['timeline_out_ms']])
            current[0] = min(current[0], clip['timeline_in_ms'])
            current[1] = max(current[1], clip['timeline_out_ms'])
        return {key: tuple(value) for key, value in result.items()}

    @staticmethod
    def _parse_json(raw):
        value = str(raw or '').strip()
        match = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', value, flags=re.DOTALL)
        return json.loads(match.group(1) if match else value)


class BrollRenderService:
    """Executes approved timeline decisions without making editorial choices."""

    # A single FFmpeg graph opens every input even if those assets are never
    # visible together. The limit is configurable because the monolithic path
    # decodes the master once and is substantially faster for typical projects.
    MAX_CHUNK_DURATION_MS = 20_000

    def __init__(self, runner=None, storage=None):
        self.runner = runner or FFmpegRunner()
        self.storage = storage

    def mix_audio(self, project, master, output, decisions, duration_ms, *, encode=None):
        """Mix only layers explicitly unmuted by the editor."""
        choices = [item for item in decisions if item.get('enabled', True) and item.get('audio_gain', 0) > 0
                   and item.get('end_ms', 0) > item.get('start_ms', 0)]
        if not choices:
            return master
        ids = {item['asset_id'] for item in choices}
        assets = {str(asset.public_id): asset for asset in project.broll_assets.filter(
            public_id__in=ids, is_enabled=True, media_type=ProjectBrollAsset.MediaType.VIDEO,
        )}
        if not assets:
            return master
        command = [settings.FFMPEG_BINARY, '-y', '-i', FFmpegRunner.input_arg(master)]
        by_layer = {}
        for key, asset in assets.items():
            value = self.storage.ffmpeg_input(asset.file) if self.storage else asset.file.path
            if self._contains_audio(value):
                by_layer[key] = len(by_layer) + 1
                command.extend(['-stream_loop', '-1', '-i', FFmpegRunner.input_arg(value)])
        inputs = [item for item in choices if item['asset_id'] in by_layer]
        if not inputs:
            return master
        duration = max(.001, duration_ms / 1000)
        filters, labels, split = [], [], {}
        for index, item in enumerate(inputs):
            stream = by_layer[item['asset_id']]
            label = f'[layer_audio_input_{index}]'
            split.setdefault(stream, []).append(label)
            name = f'[layer_audio_{index}]'
            labels.append(name)
            length = (item['end_ms'] - item['start_ms']) / 1000
            source_start = max(0, item.get('source_in_ms', 0) / 1000)
            gain = max(0, min(1, float(item['audio_gain'])))
            filters.append(
                f'{label}atrim=start={source_start}:duration={length},asetpts=PTS-STARTPTS,'
                f'aformat=sample_rates=48000:channel_layouts=stereo,volume={gain},'
                f'adelay={item["start_ms"]}:all=1{name}'
            )
        filters = [f'[{stream}:a]asplit={len(branches)}{"".join(branches)}' for stream, branches in split.items()] + filters
        if self._contains_audio(master):
            labels.insert(0, '[0:a:0]')
        filters.append(
            f'{"".join(labels)}amix=inputs={len(labels)}:duration=longest:normalize=0,'
            f'alimiter=limit=.98:level=0:latency=1,apad,atrim=duration={duration}[mix]'
        )
        command.extend(FFmpegRunner.filter_graph_args(filters, Path(output).with_suffix('.filters')))
        command.extend(['-map', '0:v:0', '-map', '[mix]', '-t', str(duration), '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', str(output)])
        if encode:
            return encode(command)
        self.runner.run(command)
        return output

    def _contains_audio(self, source):
        return bool(self.runner.run([
            settings.FFPROBE_BINARY, '-v', 'error', '-select_streams', 'a:0', '-show_entries',
            'stream=codec_type', '-of', 'csv=p=0', FFmpegRunner.input_arg(source),
        ]).strip())

    def apply(self, project, video_path, output_path, decisions, width, height, duration_ms=None):
        project_ref = getattr(project, 'public_id', None) or getattr(project, 'pk', '?')
        decisions = [item for item in decisions if item.get('enabled', True) and item.get('end_ms', 0) > item.get('start_ms', 0)]
        if not decisions:
            logger.info('broll_render_skipped_empty project=%s', project_ref)
            return video_path
        logger.info(
            'broll_render_prepare project=%s decisions=%s canvas=%sx%s',
            project_ref, len(decisions), width, height,
        )
        asset_ids = [item.get('asset_id') for item in decisions if item.get('asset_id')]
        assets = {
            str(item.public_id): item
            for item in project.broll_assets.filter(public_id__in=asset_ids, is_enabled=True)
        }
        command = [settings.FFMPEG_BINARY, '-y', '-i', FFmpegRunner.input_arg(video_path)]
        available = []
        input_indexes = {}
        # Layer 0 is the uppermost editor lane. FFmpeg paints later overlays
        # over earlier ones, therefore compose bottom lanes before top lanes.
        for item in sorted(decisions, key=lambda value: -int(value.get('layer') or 0)):
            asset = assets.get(str(item.get('asset_id')))
            if not asset:
                logger.warning(
                    'broll_render_skipped_missing_asset project=%s asset_id=%s',
                    project_ref, item.get('asset_id'),
                )
                continue
            asset_id = str(asset.public_id)
            input_index = input_indexes.get(asset_id)
            if input_index is None:
                source = self.storage.ffmpeg_input(asset.file) if self.storage else asset.file.path
                if asset.media_type == ProjectBrollAsset.MediaType.IMAGE:
                    command.extend(['-loop', '1', '-i', FFmpegRunner.input_arg(source)])
                else:
                    command.extend(['-stream_loop', '-1', '-i', FFmpegRunner.input_arg(source)])
                input_index = len(input_indexes) + 1
                input_indexes[asset_id] = input_index
            available.append((item, asset, input_index))
            logger.info(
                'broll_render_input project=%s layer=%s asset_id=%s media_type=%s '
                'display_mode=%s timeline_ms=%s-%s',
                project_ref, len(available), item.get('asset_id'), asset.media_type,
                item.get('display_mode'), item.get('start_ms'), item.get('end_ms'),
            )
        if not available:
            logger.info('broll_render_skipped_no_assets project=%s', project_ref)
            return video_path
        # The master is authoritative when its duration is known. A malformed
        # decision must not extend the rendered video beyond that master.
        timeline_duration_ms = (
            max(1, int(duration_ms))
            if duration_ms is not None
            else max(int(item['end_ms']) for item, _asset, _input_index in available)
        )
        max_monolithic_sources = max(1, int(settings.EXTERNAL_MEDIA_BROLL_MAX_MONOLITHIC_SOURCES))
        if len(input_indexes) > max_monolithic_sources:
            return self._apply_chunked(
                project_ref, video_path, output_path, available, width, height,
                timeline_duration_ms, max_monolithic_sources,
            )
        segments = self._segments(available, timeline_duration_ms)
        filters = self._timeline_filters(segments, width, height)
        command.extend(FFmpegRunner.filter_graph_args(filters, Path(output_path).with_suffix('.filters')))
        command.extend(['-map', '[broll_output]', '-map', '0:a?', '-c:v', 'libx264'])
        if settings.EXTERNAL_MEDIA_RENDER_PRESET:
            command.extend(['-preset', settings.EXTERNAL_MEDIA_RENDER_PRESET])
        command.extend(['-crf', '20', '-pix_fmt', 'yuv420p', '-c:a', 'copy', str(output_path)])
        timeout = settings.EXTERNAL_MEDIA_BROLL_RENDER_TIMEOUT
        logger.info(
            'broll_render_ffmpeg_start project=%s layers=%s sources=%s filter_segments=%s '
            'timeline_segments=%s timeout_seconds=%s preset=%s output=%s '
            '(aguardando ffmpeg; proximo log ao concluir ou estourar timeout)',
            project_ref,
            len(available),
            len(input_indexes),
            len(filters),
            len(segments),
            timeout,
            settings.EXTERNAL_MEDIA_RENDER_PRESET or 'default',
            Path(output_path).name,
        )
        self.runner.run(command, timeout=timeout)
        logger.info(
            'broll_render_ffmpeg_done project=%s layers=%s output=%s',
            project_ref, len(available), Path(output_path).name,
        )
        return output_path

    def _apply_chunked(
        self, project_ref, video_path, output_path, available, width, height, duration_ms,
        max_monolithic_sources,
    ):
        """Render temporal chunks so FFmpeg only opens sources visible in each one.

        Completed chunks are moved to S3 immediately by ``stage_temporary``.
        This bounds both resident memory (active inputs per chunk) and workflow
        disk usage (one local chunk plus the final concat output).
        """
        segments = self._chunk_segments(available, duration_ms)
        logger.info(
            'broll_render_chunked_start project=%s chunks=%s layers=%s max_sources_per_graph=%s',
            project_ref, len(segments), len(available), max_monolithic_sources,
        )
        staged_inputs, temporary_names, local_parts = [], [], []
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='broll-concat-', dir=output_path.parent) as directory:
            workdir = Path(directory)
            try:
                # A Workflow has no persistent disk, but it does have bounded
                # scratch space for this run.  Keeping a reasonably sized
                # master here is materially different from a cross-run cache:
                # it is deleted with the workspace and simply prevents every
                # temporal chunk from reopening the same S3 object.
                chunk_master = self._materialize_chunk_master(project_ref, video_path, workdir)
                for index, (start_ms, end_ms, active) in enumerate(segments):
                    part = workdir / f'part-{index:04d}.mp4'
                    self._render_chunk(
                        project_ref, chunk_master, part, active, start_ms, end_ms, width, height,
                    )
                    if self.storage:
                        staged, temporary_name = self.storage.stage_temporary(
                            part, f'project-{project_ref}-broll-chunks',
                        )
                        staged_inputs.append((staged, end_ms - start_ms))
                        temporary_names.append(temporary_name)
                    else:
                        staged_inputs.append((part, end_ms - start_ms))
                        local_parts.append(part)
                self._concat_chunks(
                    project_ref, staged_inputs, chunk_master, output_path, workdir, duration_ms,
                )
            finally:
                for name in temporary_names:
                    self.storage.delete_temporary(name)
                for part in local_parts:
                    part.unlink(missing_ok=True)
        logger.info(
            'broll_render_chunked_done project=%s chunks=%s output=%s',
            project_ref, len(segments), output_path.name,
        )
        return output_path

    def _materialize_chunk_master(self, project_ref, video_path, workdir):
        """Return a local, lossless per-run master when its size is safe.

        Chunking protects FFmpeg from opening too many B-roll sources at once,
        but otherwise makes it reopen the master for every boundary.  A
        remuxed local copy avoids that repeated S3 stream without changing a
        single encoded video or audio packet.  Oversized masters retain the
        streaming path rather than risking the workflow's scratch disk.
        """
        if not isinstance(video_path, RemoteMediaSource):
            return video_path
        size_bytes = max(0, int(getattr(video_path, 'size_bytes', 0) or 0))
        max_bytes = max(0, int(settings.EXTERNAL_MEDIA_BROLL_LOCAL_MASTER_MAX_MB)) * 1024 ** 2
        if not size_bytes or not max_bytes or size_bytes > max_bytes:
            logger.info(
                'broll_render_master_local_skipped project=%s bytes=%s max_bytes=%s',
                project_ref, size_bytes, max_bytes,
            )
            return video_path
        local_master = Path(workdir) / 'master-local.mp4'
        logger.info(
            'broll_render_master_local_start project=%s bytes=%s', project_ref, size_bytes,
        )
        self.runner.run([
            settings.FFMPEG_BINARY, '-y', '-i', FFmpegRunner.input_arg(video_path),
            '-map', '0:v:0', '-map', '0:a?', '-c', 'copy', '-movflags', '+faststart',
            '-avoid_negative_ts', 'make_zero', str(local_master),
        ], timeout=settings.EXTERNAL_MEDIA_BROLL_RENDER_TIMEOUT)
        logger.info(
            'broll_render_master_local_ready project=%s bytes=%s path=%s',
            project_ref, local_master.stat().st_size if local_master.exists() else size_bytes,
            local_master.name,
        )
        return local_master

    @classmethod
    def _chunk_segments(cls, available, duration_ms):
        chunks = []
        for start_ms, end_ms, active in cls._segments(available, duration_ms):
            for chunk_start in range(start_ms, end_ms, cls.MAX_CHUNK_DURATION_MS):
                chunk_end = min(end_ms, chunk_start + cls.MAX_CHUNK_DURATION_MS)
                chunks.append((chunk_start, chunk_end, active))
        return chunks

    def _render_chunk(self, project_ref, video_path, output_path, active, start_ms, end_ms, width, height):
        duration = max(.001, (end_ms - start_ms) / 1000)
        command = [
            settings.FFMPEG_BINARY, '-y', '-ss', f'{start_ms / 1000:.3f}',
            '-i', FFmpegRunner.input_arg(video_path),
        ]
        input_indexes, indexed_active = {}, []
        for item, asset, _old_index in active:
            asset_id = str(asset.public_id)
            input_index = input_indexes.get(asset_id)
            if input_index is None:
                source = self.storage.ffmpeg_input(asset.file) if self.storage else asset.file.path
                if asset.media_type == ProjectBrollAsset.MediaType.IMAGE:
                    command.extend(['-loop', '1', '-i', FFmpegRunner.input_arg(source)])
                else:
                    command.extend(['-stream_loop', '-1', '-i', FFmpegRunner.input_arg(source)])
                input_index = len(input_indexes) + 1
                input_indexes[asset_id] = input_index
            indexed_active.append((item, asset, input_index))
        filters = ['[0:v]setpts=PTS-STARTPTS[chunk_master]']
        previous = '[chunk_master]'
        for layer, (item, asset, input_index) in enumerate(indexed_active, start=1):
            prepared = f'[chunk_broll_{layer}]'
            filters.append(self._broll_filter(
                f'[{input_index}:v]', prepared, item, asset, start_ms, end_ms, width, height,
            ))
            composited = f'[chunk_layer_{layer}]'
            filters.append(self._overlay_filter(previous, prepared, composited, item, start_ms, end_ms))
            previous = composited
        filters.append(f'{previous}format=yuv420p[chunk_output]')
        command.extend([
            '-t', f'{duration:.3f}', *FFmpegRunner.filter_graph_args(filters, Path(output_path).with_suffix('.filters')),
            '-map', '[chunk_output]', '-c:v', 'libx264',
        ])
        if settings.EXTERNAL_MEDIA_RENDER_PRESET:
            command.extend(['-preset', settings.EXTERNAL_MEDIA_RENDER_PRESET])
        command.extend([
            '-crf', '20', '-pix_fmt', 'yuv420p',
            '-avoid_negative_ts', 'make_zero', str(output_path),
        ])
        logger.info(
            'broll_render_chunk_start project=%s range_ms=%s-%s active_layers=%s sources=%s',
            project_ref, start_ms, end_ms, len(indexed_active), len(input_indexes),
        )
        self.runner.run(command, timeout=settings.EXTERNAL_MEDIA_BROLL_RENDER_TIMEOUT)

    def _concat_chunks(self, project_ref, chunks, master_path, output_path, workdir, duration_ms):
        """Join the visual chunks and retain one continuous master audio track.

        Encoding AAC independently per chunk adds encoder delay/padding to each
        small file.  Concatenating those audio streams was the source of the
        accumulated duration drift.  The chunks are deliberately video-only;
        the already processed audio is mapped once from the master.
        """
        manifest = Path(workdir) / 'chunks.ffconcat'
        lines = ['ffconcat version 1.0']
        for chunk, chunk_duration_ms in chunks:
            value = str(chunk).replace('\\', '\\\\').replace("'", r"'\\''")
            lines.append(f"file '{value}'")
            # Pin the timeline to the planned segment length rather than to
            # container-level packet duration rounding of individual chunks.
            lines.append(f'duration {max(.001, chunk_duration_ms / 1000):.3f}')
        manifest.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        # The chunk sequence always covers the entire expected master.  Keep
        # the final mux duration bounded as an additional guard against a
        # trailing video packet at a chunk boundary.
        duration = max(.001, duration_ms / 1000)
        command = [
            settings.FFMPEG_BINARY, '-y', '-f', 'concat', '-safe', '0',
            '-protocol_whitelist', 'file,http,https,tcp,tls,crypto', '-i', str(manifest),
            '-i', FFmpegRunner.input_arg(master_path), '-t', f'{duration:.3f}',
            '-map', '0:v:0', '-map', '1:a?', '-c', 'copy', '-movflags', '+faststart',
            '-avoid_negative_ts', 'make_zero', str(output_path),
        ]
        logger.info('broll_render_concat_start project=%s chunks=%s', project_ref, len(chunks))
        self.runner.run(command, timeout=settings.EXTERNAL_MEDIA_BROLL_RENDER_TIMEOUT)

    @staticmethod
    def _segments(available, duration_ms):
        """Splits the master only at B-roll boundaries.

        The previous graph kept every overlay filter alive for the entire master.
        A long podcast with many short B-rolls therefore did work proportional to
        ``master duration * layer count``. Each resulting segment below has only
        the layers that are visibly active in that time window.
        """
        duration_ms = max(1, int(duration_ms))
        boundaries = {0, duration_ms}
        for item, _asset, _input_index in available:
            boundaries.add(max(0, min(duration_ms, int(item['start_ms']))))
            boundaries.add(max(0, min(duration_ms, int(item['end_ms']))))
        ordered = sorted(boundaries)
        return [
            (start, end, [
                (item, asset, input_index)
                for item, asset, input_index in available
                if int(item['start_ms']) < end and int(item['end_ms']) > start
            ])
            for start, end in zip(ordered, ordered[1:])
            if end > start
        ]

    def _timeline_filters(self, segments, width, height):
        """Build one transparent B-roll track, then overlay it once.

        Splitting the master into one branch per time window would still make
        FFmpeg fan every master frame out to every branch. The B-roll track is
        instead split at decision boundaries and concatenated independently;
        the master video remains a single decode/overlay path.
        """
        filters = []
        broll_labels = {}
        for _start_ms, _end_ms, active in segments:
            for _item, _asset, input_index in active:
                broll_labels.setdefault(input_index, []).append(
                    f'[broll_input{input_index}_{len(broll_labels.get(input_index, []))}]'
                )
        for input_index, labels in broll_labels.items():
            filters.append(f'[{input_index}:v]split={len(labels)}{"".join(labels)}')
        next_broll_label = {input_index: 0 for input_index in broll_labels}
        segment_outputs = []
        for segment_index, (start_ms, end_ms, active) in enumerate(segments):
            duration = max(.001, (end_ms - start_ms) / 1000)
            filters.append(
                f'color=c=black@0.0:s={width}x{height}:d={duration},'
                f'format=rgba[broll_canvas{segment_index}]'
            )
            previous = f'[broll_canvas{segment_index}]'
            for layer_index, (item, asset, input_index) in enumerate(active, start=1):
                prepared = f'[segment{segment_index}_broll{layer_index}]'
                label_index = next_broll_label[input_index]
                input_label = broll_labels[input_index][label_index]
                next_broll_label[input_index] += 1
                filters.append(self._broll_filter(
                    input_label, prepared, item, asset, start_ms, end_ms, width, height,
                ))
                output = f'[segment{segment_index}_layer{layer_index}]'
                filters.append(self._overlay_filter(previous, prepared, output, item, start_ms, end_ms))
                previous = output
            output = f'[segment{segment_index}_out]'
            filters.append(f'{previous}format=rgba{output}')
            segment_outputs.append(output)
        filters.append(
            f'{"".join(segment_outputs)}concat=n={len(segment_outputs)}:v=1:a=0,format=rgba[broll_track]'
        )
        filters.append('[0:v][broll_track]overlay=eof_action=pass:format=auto,format=yuv420p[broll_output]')
        return filters

    @staticmethod
    def _broll_filter(input_label, output_label, item, asset, segment_start_ms, segment_end_ms, width, height):
        item_start_ms = int(item['start_ms'])
        item_end_ms = int(item['end_ms'])
        segment_duration = max(.001, (segment_end_ms - segment_start_ms) / 1000)
        item_duration = max(.001, (item_end_ms - item_start_ms) / 1000)
        source_in = max(0, float(item.get('source_in_ms') or 0) / 1000)
        source_in += max(0, segment_start_ms - item_start_ms) / 1000
        mode = str(item.get('display_mode') or 'FULLSCREEN').upper()
        transform = item.get('transform') or {}
        focus_x = min(1, max(0, float(transform.get('x', .5))))
        focus_y = min(1, max(0, float(transform.get('y', .5))))
        entry, exit_ = item.get('entry') or {}, item.get('exit') or {}
        entry_type = str(entry.get('type') or 'NONE').upper()
        exit_type = str(exit_.get('type') or 'NONE').upper()
        entry_duration = min(item_duration / 2, max(.05, float(entry.get('duration_ms') or 300) / 1000))
        exit_duration = min(item_duration / 2, max(.05, float(exit_.get('duration_ms') or 250) / 1000))
        starts_here = segment_start_ms <= item_start_ms
        ends_here = segment_end_ms >= item_end_ms
        chain = []
        if mode == 'FULLSCREEN' and item.get('fit') == 'CONTAIN':
            # Match the preview's object-fit before applying zoom, keyframes
            # and transitions to the B-roll layer.
            chain.extend([
                f'scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos',
                f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black',
            ])
        is_moving_image = (
            asset.media_type == ProjectBrollAsset.MediaType.IMAGE
            and mode == 'FULLSCREEN'
            and str((item.get('motion') or {}).get('type', 'NONE')).upper() != 'NONE'
        )
        modern = 'transitions' in item
        animated = bool(item.get('transform_keyframes'))
        base_opacity = None
        expanded_framing = mode == 'FULLSCREEN' and transform.get('framing_version') == 2
        base_scale = None
        if animated:
            from .broll_keyframes import expression

            zoom = expression(item, 'scale', 't', segment_start_ms)
            base_opacity = f"clip({expression(item, 'opacity', 'T', segment_start_ms)},0,1)"
            chain.extend([f'trim=start={source_in}:duration={segment_duration}', 'setpts=PTS-STARTPTS'])
            if mode == 'FULLSCREEN':
                x = expression(item, 'x', 't', segment_start_ms)
                y = expression(item, 'y', 't', segment_start_ms)
                chain.extend([
                    f"scale=w='ceil({width}*clip({zoom},1,2)/2)*2':h='ceil({height}*clip({zoom},1,2)/2)*2':"
                    "force_original_aspect_ratio=increase:eval=frame:flags=lanczos",
                    f"crop={width}:{height}:x='(iw-ow)*clip({x},0,1)':y='(ih-oh)*clip({y},0,1)',setsar=1",
                ])
            else:
                chain.append(f'scale={width}:-2')
                # Transparency filters need constant input dimensions. Scale
                # the prepared sprite only after opacity and masks are applied.
                base_scale = f'clip({zoom},{max(.08, 80 / width)},2)'
        elif modern and mode == 'FULLSCREEN':
            zoom = min(2, max(1, float(transform.get('scale') or 1)))
            scaled_width = max(2, round(width * zoom / 2) * 2) if expanded_framing else width
            scaled_height = max(2, round(height * zoom / 2) * 2) if expanded_framing else height
            chain.extend([
                f'trim=start={source_in}:duration={segment_duration}', 'setpts=PTS-STARTPTS',
                f'scale={scaled_width}:{scaled_height}:force_original_aspect_ratio=increase:flags=lanczos',
                f"crop={width}:{height}:x='(iw-ow)*{focus_x}':y='(ih-oh)*{focus_y}',setsar=1",
            ])
            base_scale = None if expanded_framing else str(zoom)
            motion = item.get('motion') or {}
            kind = motion.get('type')
            if kind in ('ZOOM_IN', 'ZOOM_OUT'):
                progress = f'clip((t+{(segment_start_ms-item_start_ms)/1000})/{item_duration},0,1)'
                if kind == 'ZOOM_OUT':
                    progress = f'(1-{progress})'
                initial = float(motion.get('from_scale') or 1)
                final = float(motion.get('to_scale') or 1.06)
                base_scale = f'({base_scale or 1}*({initial}+({final-initial})*{progress}))'
        elif is_moving_image:
            motion = str((item.get('motion') or {}).get('type')).upper()
            frames = max(1, round(item_duration * 30))
            offset_frames = max(0, round((segment_start_ms - item_start_ms) / 1000 * 30))
            base_scale = min(2, max(1, float(transform.get('scale') or 1)))
            source_scale = base_scale if expanded_framing else 1
            if expanded_framing:
                base_scale = 1
            if motion == 'ZOOM_OUT':
                zoom = f'{base_scale}*(1.06-0.06*(on+{offset_frames})/{frames})'
            elif motion in {'PAN_LEFT', 'PAN_RIGHT'}:
                zoom = f'{base_scale}*1.04'
            else:
                zoom = f'{base_scale}*(1+0.06*(on+{offset_frames})/{frames})'
            progress = f'min(1,(on+{offset_frames})/{frames})'
            if motion == 'PAN_LEFT':
                x = f'(iw-iw/zoom)*{progress}'
            elif motion == 'PAN_RIGHT':
                x = f'(iw-iw/zoom)*(1-{progress})'
            else:
                x = '(iw-iw/zoom)/2'
            y = '(ih-ih/zoom)/2'
            # CSS applies object-fit/object-position first and then scales the
            # resulting fullscreen element around its centre.  Do the same:
            # choose the cover crop with the editor's X/Y values before
            # zoompan, then use zoompan only for the manual scale and motion.
            # Previously the first crop was always centred, so X/Y could only
            # move through the tiny (4-6%) zoom margin and appeared ignored.
            chain.append(
                f"scale={round(width * 2 * source_scale / 2) * 2}:{round(height * 2 * source_scale / 2) * 2}:force_original_aspect_ratio=increase,"
                f"crop={width * 2}:{height * 2}:"
                f"x='(iw-ow)*{focus_x}':y='(ih-oh)*{focus_y}',"
                f"zoompan=z='{zoom}':x='{x}':"
                f"y='{y}':d=1:s={width}x{height}:fps=30"
            )
            chain.extend([f'trim=duration={segment_duration}', 'setpts=PTS-STARTPTS'])
        else:
            # Limit decoded frames before scaling/cropping a looping B-roll source.
            chain.extend([f'trim=start={source_in}:duration={segment_duration}', 'setpts=PTS-STARTPTS'])
            if mode == 'FULLSCREEN':
                # FULLSCREEN is a cover operation: enlarge the source while
                # preserving its aspect ratio, then crop the excess.  The
                # editor's X/Y controls choose the crop focus and Scale is a
                # true zoom level; neither can stretch a portrait asset onto
                # a landscape canvas.
                zoom = min(2, max(1, float(transform.get('scale') or 1)))
                scaled_width = max(2, round(width * zoom / 2) * 2)
                scaled_height = max(2, round(height * zoom / 2) * 2)
                chain.append(
                    f'scale={scaled_width}:{scaled_height}:'
                    f'force_original_aspect_ratio=increase:flags=lanczos,setsar=1,'
                    f"crop={width}:{height}:x='(iw-ow)*{focus_x}':y='(ih-oh)*{focus_y}',setsar=1"
                )
            else:
                target_w = max(80, round(width * min(2, max(.08, float(transform.get('scale') or .28)))))
                chain.append(f'scale={target_w}:-2')
        if animated and mode == 'FULLSCREEN':
            motion = item.get('motion') or {}
            if motion.get('type') in ('ZOOM_IN', 'ZOOM_OUT'):
                progress = f'clip((t+{(segment_start_ms-item_start_ms)/1000})/{item_duration},0,1)'
                if motion['type'] == 'ZOOM_OUT':
                    progress = f'(1-{progress})'
                initial = float(motion.get('from_scale') or 1)
                final = float(motion.get('to_scale') or 1.06)
                base_scale = f'({initial}+({final-initial})*{progress})'
        if modern:
            transition = TransitionFilters(item, item_start_ms, item_end_ms, segment_start_ms, width / 1920,
                                           segment_end_ms=segment_end_ms, base=transform)
            if transition.effects or transition.rotation or transition.opacity != 1 or base_scale is not None or base_opacity is not None:
                return transition.prepare(input_label, output_label, chain, base_scale=base_scale, base_opacity=base_opacity)
            return f'{input_label}{",".join(chain + ["format=rgba"])}{output_label}'
        scale_factor = '1'
        if starts_here and entry_type == 'SCALE':
            scale_factor = f'if(lt(t,{entry_duration}),0.82+0.18*t/{entry_duration},1)'
        if ends_here and exit_type == 'SCALE':
            exit_start = max(0, segment_duration - exit_duration)
            scale_factor = f'if(gt(t,{exit_start}),0.82+0.18*({segment_duration}-t)/{exit_duration},{scale_factor})'
        if scale_factor != '1':
            chain.append(
                f"scale=w='trunc(iw*({scale_factor})/2)*2':"
                f"h='trunc(ih*({scale_factor})/2)*2':eval=frame"
            )
        chain.append('format=rgba')
        if starts_here and entry_type in {'FADE', 'SCALE'}:
            chain.append(f'fade=t=in:st=0:d={entry_duration}:alpha=1')
        if ends_here and exit_type in {'FADE', 'SCALE'}:
            chain.append(f'fade=t=out:st={max(0, segment_duration - exit_duration)}:d={exit_duration}:alpha=1')
        return f'{input_label}{",".join(chain)}{output_label}'

    @staticmethod
    def _overlay_filter(previous, prepared, output, item, segment_start_ms, segment_end_ms):
        mode = str(item.get('display_mode') or 'FULLSCREEN').upper()
        transform = item.get('transform') or {}
        entry, exit_ = item.get('entry') or {}, item.get('exit') or {}
        entry_type = str(entry.get('type') or 'NONE').upper()
        exit_type = str(exit_.get('type') or 'NONE').upper()
        duration = max(.001, (segment_end_ms - segment_start_ms) / 1000)
        entry_duration = min(duration / 2, max(.05, float(entry.get('duration_ms') or 300) / 1000))
        exit_duration = min(duration / 2, max(.05, float(exit_.get('duration_ms') or 250) / 1000))
        starts_here = segment_start_ms <= int(item['start_ms'])
        ends_here = segment_end_ms >= int(item['end_ms'])
        if mode == 'FULLSCREEN':
            x = '(W-w)/2' if 'SCALE' in {entry_type, exit_type} else '0'
            y = '(H-h)/2' if 'SCALE' in {entry_type, exit_type} else '0'
        else:
            x = f'{float(transform.get("x", .82))}*W-w/2'
            y = f'{float(transform.get("y", .78))}*H-h/2'
        if 'transitions' in item:
            if mode == 'OVERLAY' and item.get('transform_keyframes'):
                from .broll_keyframes import expression

                x = f"({expression(item, 'x', 't', segment_start_ms)})*W-w/2"
                y = f"({expression(item, 'y', 't', segment_start_ms)})*H-h/2"
            if mode == 'FULLSCREEN':
                x, y = '(W-w)/2', '(H-h)/2'
            motion = (item.get('motion') or {}).get('type')
            if motion in ('PAN_LEFT', 'PAN_RIGHT') and mode == 'FULLSCREEN':
                elapsed = (segment_start_ms - int(item['start_ms'])) / 1000
                length = (int(item['end_ms']) - int(item['start_ms'])) / 1000
                direction = '-' if motion == 'PAN_LEFT' else '+'
                x = f'({x}){direction}.03*W*clip((t+{elapsed})/{length},0,1)'
            transition = TransitionFilters(item, int(item['start_ms']), int(item['end_ms']), segment_start_ms,
                                           segment_end_ms=segment_end_ms)
            x, y = transition.position(x, y)
            return f"{previous}{prepared}overlay=x='{x}':y='{y}':format=auto{output}"
        if starts_here and entry_type == 'SLIDE':
            x = f'if(lt(t,{entry_duration}),({x})-W*(1-t/{entry_duration}),({x}))'
        if ends_here and exit_type == 'SLIDE':
            exit_start = max(0, duration - exit_duration)
            x = f'if(gt(t,{exit_start}),({x})+W*((t-{exit_start})/{exit_duration}),({x}))'
        return f"{previous}{prepared}overlay=x='{x}':y='{y}'{output}"
