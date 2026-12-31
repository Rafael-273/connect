import hashlib
import io
import json
from copy import deepcopy

from django.conf import settings
from django.http import HttpResponse, HttpResponseNotModified, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views import View

from ..external_media.text_composition import GROUP, descendants, reparent, upgrade
from ..external_media.text_library import (
    BUNDLED_FACES, MAX_FONT_BYTES, describe_face, font_bytes, google_catalog, import_face, import_google_font,
)
from ..external_media.text_raster import GraphicFrames, raster_key, text_png
from ..models.external_media import ExternalMediaProject, GraphicFontFace, GraphicPreset
from .mixins import ExternalMediaRequiredMixin


def graphic_payload(request):
    try:
        payload = json.loads(request.body or '{}')
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError('Dados da biblioteca inválidos.') from error
    if not isinstance(payload, dict):
        raise ValueError('Dados da biblioteca inválidos.')
    return payload


def cached_response(request, key, content_type, get_content, *, immutable=False):
    etag = f'"{hashlib.sha256(key.encode()).hexdigest()}"'
    if request.headers.get('If-None-Match') == etag:
        response = HttpResponseNotModified()
    else:
        response = HttpResponse(get_content(), content_type=content_type)
    response['ETag'] = etag
    response['Cache-Control'] = 'private, max-age=31536000, immutable' if immutable else 'private, no-cache'
    return response


class GraphicFontsView(ExternalMediaRequiredMixin, View):
    def get(self, request):
        search = request.GET.get('q', '').strip()[:150].casefold()
        face_id = request.GET.get('face')
        if face_id:
            if request.GET.get('caption') == '1':
                from ..external_media.caption_design import caption_font_face
                try:
                    return JsonResponse({'font': caption_font_face(face_id)})
                except ValueError as error:
                    return JsonResponse({'error': str(error)}, status=400)
            face = get_object_or_404(GraphicFontFace, pk=face_id)
            return JsonResponse({'font': {**describe_face(face), 'url': reverse('external_media_graphic_font', args=[face.pk])}})
        if request.GET.get('source') == 'google':
            try:
                result = [{'family': item['family'], 'variants': item['variants']}
                          for item in google_catalog() if search in item['family'].casefold()]
            except ValueError as error:
                return JsonResponse({'error': str(error)}, status=503)
            return JsonResponse({'families': result[:100], 'configured': bool(settings.GOOGLE_FONTS_API_KEY)})
        fonts = GraphicFontFace.objects.filter(is_active=True)
        if search:
            fonts = fonts.filter(family__icontains=search)
        result = [
            {**face, 'url': reverse('external_media_graphic_font', args=[face['id']])}
            for face in BUNDLED_FACES.values() if search in face['family'].casefold()
        ]
        result.extend({**describe_face(font), 'url': reverse('external_media_graphic_font', args=[font.pk]),
                       'removable': font.uploaded_by_id == self.member.pk or request.user.is_staff}
                      for font in fonts)
        return JsonResponse({'fonts': result, 'member': self.member.pk})

    def post(self, request):
        try:
            if request.FILES:
                file = request.FILES.get('font')
                if not file or file.size > MAX_FONT_BYTES or request.POST.get('license') != 'confirmed':
                    raise ValueError('Selecione uma fonte de até 12 MB e confirme a licença de uso.')
                face = import_face(file.read(), self.member, source='upload',
                                   license_text=str(request.POST.get('license_details', '')).strip())
            else:
                payload = graphic_payload(request)
                if payload.get('action') == 'remove':
                    fonts = GraphicFontFace.objects.filter(pk=payload.get('id'))
                    if not request.user.is_staff:
                        fonts = fonts.filter(uploaded_by=self.member)
                    get_object_or_404(fonts)
                    # Revisions and presets pin immutable face IDs, including
                    # undo history and previously approved Render jobs.
                    fonts.update(is_active=False)
                    return JsonResponse({'removed': True})
                face = import_google_font(payload.get('family'), payload.get('variant'), self.member)
        except (ValueError, TypeError) as error:
            return JsonResponse({'error': str(error)}, status=400)
        return JsonResponse({'font': {**describe_face(face), 'url': reverse('external_media_graphic_font', args=[face.pk])}})


class GraphicFontAssetView(ExternalMediaRequiredMixin, View):
    def get(self, request, face_id):
        if face_id in BUNDLED_FACES:
            data = font_bytes(face_id)
            return cached_response(request, hashlib.sha256(data).hexdigest(), 'font/ttf', lambda: data)
        face = get_object_or_404(GraphicFontFace, pk=face_id)
        content_type = 'font/otf' if face.storage_name.endswith('.otf') else 'font/ttf'
        return cached_response(request, face_id, content_type, lambda: font_bytes(face_id), immutable=True)


class GraphicPresetsView(ExternalMediaRequiredMixin, View):
    @staticmethod
    def describe(preset):
        return {
            'id': preset.pk, 'kind': preset.kind, 'name': preset.name,
            'description': preset.description, 'category': preset.category, 'favorite': preset.favorite,
            'thumbnail': reverse('external_media_graphic_preset_thumbnail', args=[preset.pk]),
        }

    @staticmethod
    def snapshot(payload, kind):
        project = get_object_or_404(ExternalMediaProject, public_id=payload.get('project'))
        revision = project.current_timeline_revision
        if not revision:
            raise ValueError('Salve a edição antes de criar o preset.')
        timeline = revision.timeline
        overlays = deepcopy(timeline.get('overlays', []))
        item = next((layer for layer in overlays if layer['id'] == payload.get('overlay_id')), None)
        if item is None or item['type'] not in ('TEXT', GROUP) or item.get('source') not in ('MANUAL', 'USER'):
            raise ValueError('Selecione um texto livre ou grupo.')
        sequence = {key: timeline['sequence'][key] for key in ('width', 'height')}
        if kind == GraphicPreset.Kind.STYLE:
            if item['type'] != 'TEXT':
                raise ValueError('Selecione uma camada para salvar o estilo.')
            upgrade(item, sequence)
            return {'style': item['style']}
        if item['type'] == 'TEXT':
            upgrade(item, sequence)
            parent = next((layer for layer in overlays if layer['id'] == item.get('parent_id')), None)
            if parent:
                reparent(item, parent, sequence)
        item.pop('parent_id', None)
        return {'items': [item, *descendants(overlays, item)], 'sequence': sequence}

    def get(self, request):
        presets = GraphicPreset.objects.filter(owner=self.member)
        return JsonResponse({'presets': [self.describe(preset) for preset in presets]})

    def post(self, request):
        try:
            payload = graphic_payload(request)
            action = payload.get('action', 'create')
            presets = GraphicPreset.objects.filter(owner=self.member)
            preset = get_object_or_404(presets, pk=payload.get('id')) if action != 'create' else None
            if action == 'delete':
                preset.delete()
                return JsonResponse({'removed': True})
            if action == 'duplicate':
                duplicate = presets.create(owner=self.member, kind=preset.kind, name=(preset.name[:112] + ' (cópia)'),
                                           description=preset.description, category=preset.category, snapshot=preset.snapshot)
                return JsonResponse({'preset': self.describe(duplicate)})
            if action == 'favorite':
                preset.favorite = not preset.favorite
                preset.save(update_fields=['favorite'])
                return JsonResponse({'preset': self.describe(preset)})
            if action not in ('create', 'edit', 'replace'):
                raise ValueError('Ação de preset inválida.')
            kind = preset.kind if preset else payload.get('kind')
            if kind not in GraphicPreset.Kind.values:
                raise ValueError('Tipo de preset inválido.')
            changes = {}
            if action in ('create', 'edit'):
                changes = {key: str(payload.get(key, '')).strip()[:limit]
                           for key, limit in (('name', 120), ('description', 500), ('category', 80))}
                if not changes['name']:
                    raise ValueError('Informe o nome do preset.')
            if action in ('create', 'replace'):
                changes['snapshot'] = self.snapshot(payload, kind)
            if preset:
                for key, value in changes.items():
                    setattr(preset, key, value)
                preset.save(update_fields=list(changes))
            else:
                preset = presets.create(owner=self.member, kind=kind, **changes)
            return JsonResponse({'preset': self.describe(preset)})
        except (ValueError, TypeError, KeyError) as error:
            return JsonResponse({'error': str(error)}, status=400)


class GraphicPresetThumbnailView(ExternalMediaRequiredMixin, View):
    def get(self, request, preset_id):
        preset = get_object_or_404(GraphicPreset, owner=self.member, pk=preset_id)
        snapshot = preset.snapshot

        def render():
            if preset.kind == GraphicPreset.Kind.STYLE:
                sample = {'content': {'text': 'Aa • Filadélfia'}, 'style': snapshot['style'],
                          'position': {'box_width': 1000}}
                return text_png(raster_key(sample), 320)
            root, *children = snapshot['items']
            sequence = snapshot['sequence']
            ratio = 320 / max(sequence['width'], sequence['height'])
            compositor = GraphicFrames(snapshot['items'], max(1, round(sequence['width'] * ratio)),
                                       max(1, round(sequence['height'] * ratio)), sequence)
            candidates = [(layer['start_ms'] + layer['end_ms']) / 2 for layer in (children or [root])]
            time = max(candidates, key=lambda at: sum(child['start_ms'] <= at < child['end_ms'] for child in children))
            output = io.BytesIO()
            compositor.frame(root, time).save(output, 'PNG')
            return output.getvalue()

        return cached_response(request, json.dumps(snapshot, sort_keys=True), 'image/png', render)
