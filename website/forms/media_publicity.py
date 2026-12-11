from django import forms

from website.models import Event, MediaPublication, User
from website.models.media_content import CONTENT_TYPE_CHOICES, STATUS_CHOICES
from website.services.content_deliveries import FORMATS
from website.services.media_publicity import PLANNING, STATUS, local_input, parse_local
from website.services.ministry_organization import media_ministry, ministry_members


def choices(items):
    return [('', 'Todos'), *items]


def responsible_users():
    ministry = media_ministry()
    return User.objects.filter(is_active=True, member__in=ministry_members(ministry)) if ministry else User.objects.none()


def responsible_choices():
    return list(responsible_users().order_by('member__name').values_list('pk', 'member__name'))


class PublicityFilters(forms.Form):
    event = forms.ModelChoiceField(queryset=Event.objects.filter(media_contents__deleted__isnull=True, media_contents__isnull=False).distinct().order_by('-event_date', 'title'), required=False, label='Evento')
    event.widget.attrs['aria-label'] = 'Evento'


class PublicityPlanningFilters(PublicityFilters):
    published = forms.ChoiceField(required=False, choices=[('', 'Pendentes'), ('all', 'Todas'), ('yes', 'Publicadas')], label='Publicação')
    q = forms.CharField(required=False, max_length=200, label='Pesquisar por nome',
                        widget=forms.TextInput(attrs={'type': 'search', 'placeholder': 'Buscar demanda...', 'aria-label': 'Buscar demanda'}))
    content_type = forms.ChoiceField(required=False, choices=choices(CONTENT_TYPE_CHOICES), label='Tipo de conteúdo')
    production = forms.ChoiceField(required=False, choices=choices(STATUS_CHOICES), label='Status da produção')
    planning = forms.ChoiceField(required=False, choices=choices(PLANNING.items()), label='Status do planejamento')
    period_from = forms.DateField(required=False, label='De', widget=forms.DateInput(attrs={'type': 'date'}))
    period_to = forms.DateField(required=False, label='Até', widget=forms.DateInput(attrs={'type': 'date'}))

    def clean(self):
        data = super().clean()
        if data.get('period_from') and data.get('period_to') and data['period_from'] > data['period_to']:
            self.add_error('period_to', 'A data final deve ser igual ou posterior à inicial.')
        return data


class PublicityCalendarFilters(PublicityFilters):
    channel = forms.ChoiceField(required=False, choices=choices(MediaPublication.CHANNELS), label='Canal')
    format = forms.ChoiceField(required=False, choices=choices(FORMATS), label='Formato')
    responsible = forms.IntegerField(required=False, min_value=1, label='Responsável', widget=forms.Select)
    status = forms.ChoiceField(required=False, choices=choices(STATUS.items()), label='Status')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['responsible'].widget.choices = choices(responsible_choices())


class PublicationForm(forms.Form):
    channel = forms.ChoiceField(choices=MediaPublication.CHANNELS, label='Canal')
    scheduled_at = forms.CharField(max_length=16, label='Data e horário', widget=forms.DateTimeInput(attrs={'type': 'datetime-local'}))
    responsible_id = forms.IntegerField(min_value=1, label='Responsável', widget=forms.Select)
    caption = forms.CharField(required=False, max_length=10000, label='Legenda', widget=forms.Textarea(attrs={'rows': 3}))
    notes = forms.CharField(required=False, max_length=4000, label='Observações', widget=forms.Textarea(attrs={'rows': 2}))

    def __init__(self, *args, publication=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.publication = publication
        people = responsible_choices()
        if publication:
            selected = publication.responsible_id
            if all(str(pk) != str(selected) for pk, _ in people):
                people.append((selected, str(publication.responsible)))
            self.initial = {name: getattr(publication, name) for name in self.fields}
            self.initial['scheduled_at'] = local_input(publication.scheduled_at)
        self.fields['responsible_id'].widget.choices = [('', 'Selecione'), *people]

    def clean_scheduled_at(self):
        return parse_local(self.cleaned_data['scheduled_at'])

    def clean_responsible_id(self):
        selected = self.cleaned_data['responsible_id']
        if not self.publication or selected != self.publication.responsible_id:
            if not responsible_users().filter(pk=selected).exists():
                raise forms.ValidationError('Selecione um membro ativo do ministério de Mídia.')
        return selected


class AdditionalFormatForm(forms.Form):
    format = forms.ChoiceField(choices=FORMATS, label='Formato')
    other = forms.CharField(max_length=100, required=False, label='Nome do formato (se Outro)')
    notes = forms.CharField(max_length=4000, required=False, label='Observações',
                            widget=forms.Textarea(attrs={'rows': 2}))

    def clean(self):
        data = super().clean()
        code = data.get('format')
        if code == 'other' and not data.get('other'):
            self.add_error('other', 'Informe o nome do formato.')
        elif code:
            data['label'] = data['other'] if code == 'other' else dict(FORMATS)[code]
        return data
