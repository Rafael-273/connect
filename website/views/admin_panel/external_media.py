import copy
import json

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.db.models.deletion import ProtectedError
from django.utils.text import slugify
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.views import View

from ...forms.admin_external_media import (
    AdminBackgroundMusicForm,
    AdminColorLUTForm,
    AdminMasteringProfileForm,
    AdminOverlayPresetForm,
    AdminMediaTemplateBlockFormSet,
    AdminMediaTemplateForm,
    AdminMediaTemplateVersionForm,
    AdminRenderPresetForm,
    AdminSpeechFillerTermForm,
    AdminSubtitleStyleForm,
)
from ...forms.external_media import GlossaryTermForm
from ...models.external_media import (
    BackgroundMusicTrack,
    ColorLUT,
    ExternalMediaJob,
    ExternalMediaProject,
    GlossaryTerm,
    MasteringProfile,
    MediaTemplate,
    MediaTemplateVersion,
    OverlayPreset,
    RenderPreset,
    SpeechFillerTerm,
    SubtitleStyle,
)
from safedelete.models import HARD_DELETE
from ..mixins import AdminRequiredMixin


class AdminExternalMediaTemplateListView(LoginRequiredMixin, AdminRequiredMixin, View):
    def get(self, request):
        search = request.GET.get('search', '').strip()
        status = request.GET.get('status', '').strip()

        templates = MediaTemplate.objects.all()
        if search:
            templates = templates.filter(Q(name__icontains=search) | Q(description__icontains=search))
        if status == 'active':
            templates = templates.filter(is_active=True)
        elif status == 'inactive':
            templates = templates.filter(is_active=False)

        templates = list(templates.order_by('name'))
        for template in templates:
            current_version = template.current_version
            template.blocks_count = current_version.blocks.count() if current_version else 0
            template.projects_count = current_version.projects.count() if current_version else 0

        return render(request, 'admin_panel/external_media/templates.html', {
            'templates': templates,
            'search': search,
            'status': status,
        })


class AdminExternalMediaGlossaryView(LoginRequiredMixin, AdminRequiredMixin, View):
    template_name = 'admin_panel/external_media/glossary.html'

    def get(self, request):
        return self._render(request, GlossaryTermForm())

    def post(self, request):
        form = GlossaryTermForm(request.POST)
        if form.is_valid():
            # Allow a term deleted by an earlier version of the app to be recreated.
            GlossaryTerm.all_objects.filter(
                source_language=form.cleaned_data['source_language'],
                target_language=form.cleaned_data['target_language'],
                source_text=form.cleaned_data['source_text'],
                deleted__isnull=False,
            ).delete(force_policy=HARD_DELETE)
            try:
                form.save()
            except IntegrityError:
                form.add_error(
                    'source_text',
                    'Este termo já existe para este par de idiomas. Edite ou remova o termo existente.',
                )
            else:
                messages.success(request, 'Termo adicionado ao glossário.')
                return redirect('admin_external_media_glossary')
        return self._render(request, form)

    def _render(self, request, form, editing_term=None):
        return render(request, self.template_name, {
            'form': form,
            'editing_term': editing_term,
            'terms': GlossaryTerm.objects.filter(is_active=True).order_by(
                'source_language', 'target_language', 'source_text',
            ),
        })


class AdminExternalMediaGlossaryUpdateView(LoginRequiredMixin, AdminRequiredMixin, View):
    def post(self, request, term_id):
        term = get_object_or_404(GlossaryTerm, pk=term_id)
        form = GlossaryTermForm(request.POST, instance=term)
        if form.is_valid():
            form.save()
            messages.success(request, 'Termo do glossário atualizado.')
            return redirect('admin_external_media_glossary')
        return AdminExternalMediaGlossaryView()._render(request, form, editing_term=term)


class AdminExternalMediaGlossaryDeleteView(LoginRequiredMixin, AdminRequiredMixin, View):
    def post(self, request, term_id):
        term = get_object_or_404(GlossaryTerm, pk=term_id)
        term.delete(force_policy=HARD_DELETE)
        messages.success(request, 'Termo removido do glossário.')
        return redirect('admin_external_media_glossary')


class AdminExternalMediaTemplateDeleteView(LoginRequiredMixin, AdminRequiredMixin, View):
    def post(self, request, template_id):
        template = get_object_or_404(MediaTemplate, id=template_id)
        name = template.name
        projects_count = ExternalMediaProject.objects.filter(
            template_version__template=template,
        ).count()
        if projects_count:
            projeto = 'projeto' if projects_count == 1 else 'projetos'
            vinculado = 'vinculado' if projects_count == 1 else 'vinculados'
            messages.error(
                request,
                f'Template "{name}" não pode ser excluído porque possui '
                f'{projects_count} {projeto} {vinculado}.',
            )
            return redirect('admin_external_media_templates')
        try:
            with transaction.atomic():
                # Templates sem projetos não precisam permanecer arquivados. Além
                # de remover versões e blocos sem uso, isso libera name/slug para
                # uma nova configuração com o mesmo nome.
                template.delete(force_policy=HARD_DELETE)
            messages.success(request, f'Template "{name}" excluído.')
        except ProtectedError:
            messages.error(request, f'Template "{name}" não pode ser excluído porque está em uso.')
        return redirect('admin_external_media_templates')


def get_or_create_current_media_version(template):
    current = template.current_version
    if current:
        return current
    preset = RenderPreset.objects.filter(is_active=True).order_by('name').first() or RenderPreset.objects.order_by('name').first()
    if not preset:
        return None
    style = SubtitleStyle.objects.filter(is_active=True).order_by('name').first()
    return MediaTemplateVersion.objects.create(
        template=template,
        version=1,
        status=MediaTemplateVersion.Status.PUBLISHED,
        published_at=timezone.now(),
        preset=preset,
        subtitle_style=style,
        translated_subtitle_style=style,
        original_language='pt',
        output_languages=['pt'],
        default_settings={'language_mode': 'single', 'spoken_languages': ['pt'], 'translated_language': ''},
    )


def delete_subtitle_style(style):
    replacement = (
        SubtitleStyle.objects.filter(is_active=True)
        .exclude(pk=style.pk)
        .order_by('name')
        .first()
    )
    jobs_using_style = ExternalMediaJob.objects.filter(subtitle_style=style).exists()
    if jobs_using_style and not replacement:
        return False, (
            f'Estilo "{style.name}" não pode ser removido porque é o único disponível '
            'e ainda está vinculado a processamentos antigos.'
        )

    with transaction.atomic():
        MediaTemplateVersion.objects.filter(translated_subtitle_style=style).update(
            translated_subtitle_style=None,
        )
        MediaTemplateVersion.objects.filter(subtitle_style=style).update(
            subtitle_style=replacement,
        )
        ExternalMediaJob.objects.filter(translated_subtitle_style=style).update(
            translated_subtitle_style=None,
        )
        if replacement:
            ExternalMediaJob.objects.filter(subtitle_style=style).update(
                subtitle_style=replacement,
            )
        style.delete()
    return True, replacement


class AdminExternalMediaTemplateEditView(LoginRequiredMixin, AdminRequiredMixin, View):
    def get(self, request, template_id):
        template = get_object_or_404(MediaTemplate, id=template_id)
        version = get_or_create_current_media_version(template)
        if version is None:
            messages.warning(request, 'Cadastre um preset de renderização antes de editar templates de mídia.')
            return redirect('admin_external_media_template_detail', template_id=template.id)
        return redirect('admin_external_media_version_edit', version_id=version.id)

    def post(self, request, template_id):
        return self.get(request, template_id)


class AdminExternalMediaTemplateDetailView(LoginRequiredMixin, AdminRequiredMixin, View):
    def get(self, request, template_id):
        template = get_object_or_404(MediaTemplate, id=template_id)
        current_version = get_or_create_current_media_version(template)
        if current_version is None:
            messages.warning(request, 'Cadastre um preset de renderização para configurar este template.')
        if current_version:
            current_version = (
                MediaTemplateVersion.objects.select_related('preset', 'subtitle_style', 'translated_subtitle_style')
                .annotate(
                    blocks_count=Count('blocks', distinct=True),
                    plugins_count=Count('plugins', distinct=True),
                    projects_count=Count('projects', distinct=True),
                )
                .get(pk=current_version.pk)
            )
        return render(request, 'admin_panel/external_media/template_detail.html', {
            'template': template,
            'current_version': current_version,
        })


class AdminExternalMediaVersionFormView(LoginRequiredMixin, AdminRequiredMixin, View):
    template_name = 'admin_panel/external_media/version_form.html'

    def get(self, request, template_id=None, version_id=None):
        template, version, is_create = self._resolve_objects(template_id, version_id)
        if is_create and template is None:
            messages.warning(request, 'Cadastre um preset de renderização antes de criar templates de mídia.')
            return redirect('admin_external_media_templates')
        return render(request, self.template_name, self._context(template, version, is_create=is_create))

    def post(self, request, template_id=None, version_id=None):
        template, version, is_create = self._resolve_objects(template_id, version_id)
        if is_create and template is None:
            messages.warning(request, 'Cadastre um preset de renderização antes de criar templates de mídia.')
            return redirect('admin_external_media_templates')

        if is_create:
            self._purge_deleted_template_conflicts(request.POST.get('name', ''))

        template_form = AdminMediaTemplateForm(
            request.POST,
            request.FILES,
            instance=template if template.pk else None,
        )
        form = AdminMediaTemplateVersionForm(request.POST, request.FILES, instance=version)
        block_formset = AdminMediaTemplateBlockFormSet(
            request.POST, request.FILES, instance=version, prefix='blocks',
        )

        # Validate every component so the response can show all problems at once.
        template_valid = template_form.is_valid()
        version_valid = form.is_valid()
        blocks_valid = block_formset.is_valid()
        if template_valid and version_valid and blocks_valid:
            try:
                with transaction.atomic():
                    saved_template = template_form.save()
                    saved_version = form.save(commit=False)
                    saved_version.template = saved_template
                    fork_version = bool(version.pk and any(
                        item.cleaned_data.get('DELETE') and item.instance.pk
                        for item in block_formset.forms
                        if hasattr(item, 'cleaned_data')
                    ))
                    original_version_id = version.pk
                    if fork_version:
                        # Serialize version number allocation and keep the old version
                        # and its block IDs intact for all existing projects.
                        MediaTemplate.objects.select_for_update().get(pk=saved_template.pk)
                        latest = MediaTemplateVersion.all_objects.filter(template=saved_template).order_by('-version').first()
                        saved_version.pk = None
                        saved_version.version = (latest.version if latest else 0) + 1
                        saved_version.published_at = None
                    else:
                        saved_version.version = version.version or 1
                    saved_version.status = MediaTemplateVersion.Status.PUBLISHED
                    saved_version.published_at = saved_version.published_at or timezone.now()
                    saved_version.save()
                    if fork_version:
                        self._save_new_version_blocks(block_formset, saved_version)
                        old_version = MediaTemplateVersion.objects.get(pk=original_version_id)
                        for plugin in old_version.plugins.all():
                            plugin.pk = None
                            plugin.version = saved_version
                            plugin.save()
                    else:
                        block_formset.instance = saved_version
                        block_formset.save()
                        for block_form in block_formset.forms:
                            if block_form.instance.pk and not block_form.cleaned_data.get('DELETE') and block_form.cleaned_data.get('name'):
                                block_form.save_brolls()
                    form.sync_advanced_plugins(saved_version)
            except ProtectedError:
                messages.error(
                    request,
                    'Um dos blocos não pôde ser removido porque já existem vídeos de projetos '
                    'vinculados a ele. Recarregue a página e tente novamente.',
                )
                return render(
                    request,
                    self.template_name,
                    self._context(template, version, form, block_formset, template_form, is_create=is_create),
                )
            action = 'criado' if is_create else 'atualizado'
            messages.success(request, f'Template "{saved_template.name}" {action}.')
            return redirect('admin_external_media_template_detail', template_id=saved_template.id)

        messages.error(request, 'Revise o template e os blocos.')
        return render(
            request,
            self.template_name,
            self._context(template, version, form, block_formset, template_form, is_create=is_create),
        )

    @staticmethod
    def _save_new_version_blocks(block_formset, version):
        for block_form in block_formset.forms:
            data = getattr(block_form, 'cleaned_data', {})
            if not data or data.get('DELETE') or not (data.get('name') or '').strip():
                continue
            original = block_form.instance
            brolls = list(original.default_brolls.all()) if original.pk else []
            block_form.instance = copy.copy(original)
            block_form.instance.pk = None
            block_form.instance.version = version
            block_form.save()
            ids = {}
            for broll in brolls:
                old_id = str(broll.pk)
                broll.pk = None
                broll.block = block_form.instance
                broll.save()
                ids[old_id] = broll.pk
            for entry in data.get('_brolls', []):
                if entry.get('id'):
                    entry['id'] = ids[str(entry['id'])]
            block_form.save_brolls()

    @staticmethod
    def _purge_deleted_template_conflicts(name):
        """Release names held by legacy soft-deleted templates without projects."""
        candidate = str(name or '').strip()
        candidate_slug = slugify(candidate)
        if not candidate or not candidate_slug:
            return
        archived = MediaTemplate.all_objects.filter(deleted__isnull=False).filter(
            Q(name__iexact=candidate) | Q(slug=candidate_slug),
        )
        for template in archived:
            if ExternalMediaProject.objects.filter(template_version__template=template).exists():
                continue
            template.delete(force_policy=HARD_DELETE)

    @staticmethod
    def _default_preset_and_style():
        preset = (
            RenderPreset.objects.filter(is_active=True).order_by('name').first()
            or RenderPreset.objects.order_by('name').first()
        )
        style = SubtitleStyle.objects.filter(is_active=True).order_by('name').first()
        return preset, style

    @staticmethod
    def _new_template_and_version():
        preset, style = AdminExternalMediaVersionFormView._default_preset_and_style()
        if not preset:
            return None, None
        template = MediaTemplate()
        version = MediaTemplateVersion(
            preset=preset,
            subtitle_style=style,
            translated_subtitle_style=style,
            original_language='pt',
            output_languages=['pt'],
            default_settings={
                'language_mode': 'translated',
                'spoken_languages': ['pt'],
                'translated_language': '',
            },
            version=1,
            status=MediaTemplateVersion.Status.PUBLISHED,
        )
        return template, version

    @staticmethod
    def _resolve_objects(template_id=None, version_id=None):
        if version_id:
            version = get_object_or_404(MediaTemplateVersion.objects.select_related('template'), id=version_id)
            return version.template, version, False
        if template_id:
            template = get_object_or_404(MediaTemplate, id=template_id)
            version = get_or_create_current_media_version(template)
            if version is None:
                raise Http404('Cadastre um preset de renderização antes de configurar templates de mídia.')
            return template, version, False
        template, version = AdminExternalMediaVersionFormView._new_template_and_version()
        if template is None:
            return None, None, True
        return template, version, True

    def _context(
        self,
        template,
        version,
        form=None,
        block_formset=None,
        template_form=None,
        is_create=False,
    ):
        if template_form is None:
            template_form = AdminMediaTemplateForm(instance=template if template.pk else None)
        if form is None:
            form = AdminMediaTemplateVersionForm(instance=version)
        if block_formset is None:
            block_formset = AdminMediaTemplateBlockFormSet(instance=version, prefix='blocks')
        render_presets = list(RenderPreset.objects.order_by('name'))
        subtitle_styles = list(SubtitleStyle.objects.order_by('name'))
        speech_filler_terms = list(SpeechFillerTerm.objects.order_by('language', 'text'))
        background_musics = list(BackgroundMusicTrack.objects.order_by('category', 'name'))
        color_luts = list(ColorLUT.objects.order_by('name'))
        mastering_profiles = list(MasteringProfile.objects.order_by('name'))
        overlay_presets = list(OverlayPreset.objects.filter(is_active=True).order_by('name'))
        if is_create:
            title = 'Novo Template de Mídia'
        elif template.pk:
            title = f'Editar Template: {template.name}'
        else:
            title = 'Novo Template de Mídia'
        return {
            'template': template,
            'version': version,
            'template_form': template_form,
            'form': form,
            'block_formset': block_formset,
            'is_create': is_create,
            'render_presets': render_presets,
            'render_preset_rows': [
                {'preset': preset, 'extra_args_json': json.dumps(preset.extra_ffmpeg_args or [])}
                for preset in render_presets
            ],
            'subtitle_styles': subtitle_styles,
            'speech_filler_terms': speech_filler_terms,
            'background_music_rows': background_musics,
            'color_lut_rows': color_luts,
            'color_lut_defaults_json': json.dumps({str(lut.pk): lut.default_intensity for lut in color_luts}),
            'mastering_profile_rows': mastering_profiles,
            'overlay_presets': overlay_presets,
            'overlay_preset_rows': [
                {
                    'code': item.code,
                    'name': item.name,
                    'overlay_type': item.overlay_type,
                    'position': item.position,
                    'animation': item.animation,
                }
                for item in overlay_presets
            ],
            'preset_form': AdminRenderPresetForm(prefix='preset'),
            'style_form': AdminSubtitleStyleForm(prefix='style'),
            'filler_term_form': AdminSpeechFillerTermForm(prefix='fillerterm'),
            'music_form': AdminBackgroundMusicForm(prefix='bgmusic'),
            'color_lut_form': AdminColorLUTForm(prefix='colorlut'),
            'mastering_profile_form': AdminMasteringProfileForm(prefix='masterprofile'),
            'title': title,
        }


class AdminExternalMediaVersionPublishView(LoginRequiredMixin, AdminRequiredMixin, View):
    def post(self, request, version_id):
        version = get_object_or_404(MediaTemplateVersion.objects.select_related('template'), id=version_id)
        version.status = MediaTemplateVersion.Status.PUBLISHED
        version.published_at = version.published_at or timezone.now()
        version.save(update_fields=['status', 'published_at', 'update_at'])
        messages.success(request, f'Template "{version.template.name}" atualizado.')
        return redirect('admin_external_media_template_detail', template_id=version.template_id)


class AdminExternalMediaVersionDuplicateView(LoginRequiredMixin, AdminRequiredMixin, View):
    def post(self, request, version_id):
        version = get_object_or_404(MediaTemplateVersion.objects.select_related('template'), id=version_id)
        messages.info(request, 'A criação de versões foi removida. Edite o template atual diretamente.')
        return redirect('admin_external_media_version_edit', version_id=version.id)


class AdminExternalMediaAssetRedirectMixin:
    @staticmethod
    def _redirect_back(request):
        target = request.POST.get('next') or request.META.get('HTTP_REFERER') or ''
        if target and url_has_allowed_host_and_scheme(
            target,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return redirect(target)
        return redirect('admin_external_media_templates')


class AdminExternalMediaOverlayPresetListView(LoginRequiredMixin, AdminRequiredMixin, View):
    template_name = 'admin_panel/external_media/overlay_presets.html'

    def get(self, request, preset_id=None):
        instance = get_object_or_404(OverlayPreset, pk=preset_id) if preset_id else None
        return render(request, self.template_name, {
            'presets': OverlayPreset.objects.order_by('name'),
            'form': AdminOverlayPresetForm(instance=instance),
            'editing': instance,
        })

    def post(self, request, preset_id=None):
        instance = get_object_or_404(OverlayPreset, pk=preset_id) if preset_id else None
        form = AdminOverlayPresetForm(request.POST, instance=instance)
        if form.is_valid():
            preset = form.save()
            messages.success(request, f'Preset visual "{preset.name}" salvo.')
            return redirect('admin_external_media_overlay_presets')
        return render(request, self.template_name, {
            'presets': OverlayPreset.objects.order_by('name'), 'form': form, 'editing': instance,
        })


class AdminExternalMediaOverlayPresetDeleteView(LoginRequiredMixin, AdminRequiredMixin, View):
    def post(self, request, preset_id):
        preset = get_object_or_404(OverlayPreset, pk=preset_id)
        try:
            preset.delete()
            messages.success(request, 'Preset visual removido.')
        except ProtectedError:
            preset.is_active = False
            preset.save(update_fields=['is_active', 'update_at'])
            messages.warning(request, 'O preset está em uso e foi apenas desativado.')
        return redirect('admin_external_media_overlay_presets')


class AdminExternalMediaPresetSaveView(LoginRequiredMixin, AdminRequiredMixin, AdminExternalMediaAssetRedirectMixin, View):
    def post(self, request):
        preset_id = request.POST.get('preset_id')
        instance = RenderPreset.objects.filter(id=preset_id).first() if preset_id else None
        form = AdminRenderPresetForm(request.POST, instance=instance, prefix='preset')
        if form.is_valid():
            preset = form.save()
            action = 'atualizado' if instance else 'criado'
            messages.success(request, f'Preset "{preset.name}" {action}.')
        else:
            messages.error(request, self._errors_to_text(form))
        return self._redirect_back(request)

    @staticmethod
    def _errors_to_text(form):
        errors = []
        for field, field_errors in form.errors.items():
            label = form.fields[field].label if field in form.fields else field
            errors.append(f'{label}: {field_errors[0]}')
        return 'Revise o preset. ' + ' '.join(errors)


class AdminExternalMediaPresetDeleteView(LoginRequiredMixin, AdminRequiredMixin, AdminExternalMediaAssetRedirectMixin, View):
    def post(self, request, preset_id):
        preset = get_object_or_404(RenderPreset, id=preset_id)
        name = preset.name
        try:
            preset.delete()
            messages.success(request, f'Preset "{name}" removido.')
        except ProtectedError:
            preset.is_active = False
            preset.save(update_fields=['is_active', 'update_at'])
            messages.warning(request, f'Preset "{name}" está em uso e foi desativado.')
        return self._redirect_back(request)


class AdminExternalMediaSubtitleStyleSaveView(LoginRequiredMixin, AdminRequiredMixin, AdminExternalMediaAssetRedirectMixin, View):
    def post(self, request):
        style_id = request.POST.get('style_id')
        instance = SubtitleStyle.objects.filter(id=style_id).first() if style_id else None
        form = AdminSubtitleStyleForm(request.POST, instance=instance, prefix='style')
        if form.is_valid():
            style = form.save()
            action = 'atualizado' if instance else 'criado'
            messages.success(request, f'Estilo "{style.name}" {action}.')
        else:
            messages.error(request, self._errors_to_text(form))
        return self._redirect_back(request)

    @staticmethod
    def _errors_to_text(form):
        errors = []
        for field, field_errors in form.errors.items():
            label = form.fields[field].label if field in form.fields else field
            errors.append(f'{label}: {field_errors[0]}')
        return 'Revise o estilo. ' + ' '.join(errors)


class AdminExternalMediaSubtitleStyleDeleteView(LoginRequiredMixin, AdminRequiredMixin, AdminExternalMediaAssetRedirectMixin, View):
    def post(self, request, style_id):
        style = get_object_or_404(SubtitleStyle, id=style_id)
        name = style.name
        deleted, result = delete_subtitle_style(style)
        if deleted:
            if result:
                messages.success(
                    request,
                    f'Estilo "{name}" removido. Templates e processamentos antigos passaram a usar "{result.name}".',
                )
            else:
                messages.success(request, f'Estilo "{name}" removido.')
        else:
            messages.error(request, result)
        return self._redirect_back(request)


class AdminExternalMediaSpeechFillerTermSaveView(LoginRequiredMixin, AdminRequiredMixin, AdminExternalMediaAssetRedirectMixin, View):
    def post(self, request):
        term_id = request.POST.get('fillerterm_id')
        instance = SpeechFillerTerm.objects.filter(id=term_id).first() if term_id else None
        form = AdminSpeechFillerTermForm(request.POST, instance=instance, prefix='fillerterm')
        if form.is_valid():
            term = form.save()
            action = 'atualizado' if instance else 'criado'
            messages.success(request, f'Vício de fala "{term.text}" {action}.')
        else:
            messages.error(request, self._errors_to_text(form))
        return self._redirect_back(request)

    @staticmethod
    def _errors_to_text(form):
        errors = []
        for field, field_errors in form.errors.items():
            label = form.fields[field].label if field in form.fields else field
            errors.append(f'{label}: {field_errors[0]}')
        return 'Revise o vício de fala. ' + ' '.join(errors)


class AdminExternalMediaSpeechFillerTermDeleteView(LoginRequiredMixin, AdminRequiredMixin, AdminExternalMediaAssetRedirectMixin, View):
    def post(self, request, term_id):
        term = get_object_or_404(SpeechFillerTerm, id=term_id)
        name = term.text
        versions = list(term.template_versions.all())
        with transaction.atomic():
            for version in versions:
                version.filler_terms.remove(term)
                plugin = version.plugins.filter(code='filler_removal').first()
                if plugin:
                    plugin.configuration = {
                        **(plugin.configuration or {}),
                        'filler_words': list(version.filler_terms.values_list('text', flat=True)),
                    }
                    plugin.save(update_fields=['configuration', 'update_at'])
            term.delete()
        messages.success(request, f'Vício de fala "{name}" removido.')
        return self._redirect_back(request)


class AdminExternalMediaBackgroundMusicSaveView(LoginRequiredMixin, AdminRequiredMixin, AdminExternalMediaAssetRedirectMixin, View):
    def post(self, request):
        music_id = request.POST.get('bgmusic_id')
        instance = BackgroundMusicTrack.objects.filter(id=music_id).first() if music_id else None
        form = AdminBackgroundMusicForm(request.POST, request.FILES, instance=instance, prefix='bgmusic')
        if form.is_valid():
            music = form.save()
            action = 'atualizada' if instance else 'cadastrada'
            messages.success(request, f'Trilha "{music.name}" {action}.')
        else:
            messages.error(request, self._errors_to_text(form))
        return self._redirect_back(request)

    @staticmethod
    def _errors_to_text(form):
        errors = []
        for field, field_errors in form.errors.items():
            label = form.fields[field].label if field in form.fields else field
            errors.append(f'{label}: {field_errors[0]}')
        return 'Revise a trilha. ' + ' '.join(errors)


class AdminExternalMediaBackgroundMusicDeleteView(LoginRequiredMixin, AdminRequiredMixin, AdminExternalMediaAssetRedirectMixin, View):
    def post(self, request, music_id):
        music = get_object_or_404(BackgroundMusicTrack, id=music_id)
        name = music.name
        if music.template_versions.exists():
            messages.warning(request, f'A trilha "{name}" está em uso em um template e não pode ser removida.')
            return self._redirect_back(request)
        music.delete()
        messages.success(request, f'Trilha "{name}" removida.')
        return self._redirect_back(request)


class AdminExternalMediaColorLUTSaveView(LoginRequiredMixin, AdminRequiredMixin, AdminExternalMediaAssetRedirectMixin, View):
    def post(self, request):
        lut_id = request.POST.get('colorlut_id')
        instance = ColorLUT.objects.filter(id=lut_id).first() if lut_id else None
        form = AdminColorLUTForm(request.POST, request.FILES, instance=instance, prefix='colorlut')
        if form.is_valid():
            lut = form.save()
            messages.success(request, f'LUT "{lut.name}" {"atualizado" if instance else "cadastrado"}.')
        else:
            messages.error(request, 'Revise o LUT. ' + ' '.join(
                f'{form.fields[name].label}: {errors[0]}' for name, errors in form.errors.items() if name in form.fields
            ))
        return self._redirect_back(request)


class AdminExternalMediaColorLUTDeleteView(LoginRequiredMixin, AdminRequiredMixin, AdminExternalMediaAssetRedirectMixin, View):
    def post(self, request, lut_id):
        lut = get_object_or_404(ColorLUT, id=lut_id)
        if lut.template_versions.exists():
            messages.warning(request, f'O LUT "{lut.name}" está em uso em um template e não pode ser removido.')
        else:
            lut.delete()
            messages.success(request, f'LUT "{lut.name}" removido.')
        return self._redirect_back(request)


class AdminExternalMediaMasteringProfileSaveView(LoginRequiredMixin, AdminRequiredMixin, AdminExternalMediaAssetRedirectMixin, View):
    def post(self, request):
        profile_id = request.POST.get('masterprofile_id')
        instance = MasteringProfile.objects.filter(id=profile_id).first() if profile_id else None
        form = AdminMasteringProfileForm(request.POST, instance=instance, prefix='masterprofile')
        if form.is_valid():
            profile = form.save()
            action = 'atualizado' if instance else 'criado'
            messages.success(request, f'Perfil de masterização "{profile.name}" {action}.')
        else:
            messages.error(request, self._errors_to_text(form))
        return self._redirect_back(request)

    @staticmethod
    def _errors_to_text(form):
        errors = []
        for field, field_errors in form.errors.items():
            label = form.fields[field].label if field in form.fields else field
            errors.append(f'{label}: {field_errors[0]}')
        return 'Revise o perfil. ' + ' '.join(errors)


class AdminExternalMediaMasteringProfileDeleteView(LoginRequiredMixin, AdminRequiredMixin, AdminExternalMediaAssetRedirectMixin, View):
    def post(self, request, profile_id):
        profile = get_object_or_404(MasteringProfile, id=profile_id)
        name = profile.name
        if profile.template_versions.exists() or profile.video_jobs.exists():
            messages.warning(request, f'O perfil "{name}" está em uso e não pode ser removido.')
            return self._redirect_back(request)
        profile.delete()
        messages.success(request, f'Perfil "{name}" removido.')
        return self._redirect_back(request)
