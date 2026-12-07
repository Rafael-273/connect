from django import forms
from django.db.models import Q, Sum

from website.models import ContentFile, PaidAd, PaidAdSet, PaidCampaign, PaidLearning, PaidResearch
from website.services.event_media_integration import media_eligible_events
from website.services.paid_traffic.meta import MetaClient, MetaError
from website.services.paid_traffic.research import safe_url

DATE_FORMAT = '%Y-%m-%dT%H:%M'
DATE = {'type': 'datetime-local'}
CTA = [('', 'Sem chamada'), ('LEARN_MORE', 'Saiba mais'), ('SIGN_UP', 'Inscreva-se'), ('CONTACT_US', 'Fale conosco')]
ASSET_TYPES = ('image/jpeg', 'image/png', 'video/mp4')


class CampaignForm(forms.ModelForm):
    budget = forms.DecimalField(label='Valor planejado (R$)', min_value=1, max_digits=9, decimal_places=2)
    budget_basis = forms.ChoiceField(label='Como deseja planejar?', required=False,
                                     choices=[('total', 'Valor total'), ('daily', 'Valor por dia')])

    class Meta:
        model = PaidCampaign
        fields = ('name', 'objective', 'event', 'starts_at', 'ends_at', 'budget_basis', 'budget', 'regions', 'strategy')
        widgets = {'starts_at': forms.DateTimeInput(attrs=DATE, format=DATE_FORMAT), 'ends_at': forms.DateTimeInput(attrs=DATE, format=DATE_FORMAT),
                   'strategy': forms.Textarea(attrs={'rows': 4})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['event'].queryset = media_eligible_events().order_by('-event_date')
        self.fields['event'].empty_label = 'Sem evento vinculado'
        self.fields['objective'].choices = [('', 'Selecione o resultado desejado'), *PaidCampaign.Objective.choices]
        self.fields['name'].widget.attrs['placeholder'] = 'Ex.: Conferência de início de ano'
        self.fields['budget'].widget.attrs['placeholder'] = 'Ex.: 600,00'
        self.fields['strategy'].widget.attrs['placeholder'] = 'Ex.: convidar moradores da região para o evento'
        self.fields['starts_at'].required = self.fields['ends_at'].required = True
        if self.instance.pk:
            self.initial.setdefault('budget', self.instance.planned_budget / 100)

    def clean(self):
        data = super().clean()
        start, end = data.get('starts_at'), data.get('ends_at')
        if start and end and end <= start:
            self.add_error('ends_at', 'O término precisa ser posterior ao início.')
        elif start and end and data.get('budget') is not None and data.get('budget_basis') == 'daily':
            from django.utils import timezone
            from zoneinfo import ZoneInfo

            zone = ZoneInfo('America/Sao_Paulo')
            days = (timezone.localtime(end, zone).date() - timezone.localtime(start, zone).date()).days + 1
            data['budget'] *= days
            if data['budget'] > 9999999.99:
                self.add_error('budget', 'O total calculado ultrapassa o limite permitido.')
        return data

    def save(self, commit=True):
        campaign = super().save(commit=False)
        campaign.planned_budget = int(self.cleaned_data['budget'] * 100)
        if commit:
            campaign.save()
        return campaign


class GroupForm(forms.ModelForm):
    regions = forms.CharField(label='Cidades ou estados', max_length=250, required=False,
                              help_text='Separe as localidades por vírgula. Os nomes serão conferidos na Meta.')
    platforms = forms.MultipleChoiceField(label='Plataformas', widget=forms.CheckboxSelectMultiple,
                                          choices=[('facebook', 'Facebook'), ('instagram', 'Instagram')])
    placements = forms.MultipleChoiceField(
        label='Posicionamentos', required=False, widget=forms.CheckboxSelectMultiple,
        choices=[('feed', 'Feed'), ('story', 'Stories'), ('reels', 'Reels')],
        help_text='Deixe em branco para usar os posicionamentos automáticos das plataformas selecionadas.',
    )
    investment = forms.DecimalField(label='Investimento no período (R$)', required=False, min_value=1, max_digits=9, decimal_places=2)

    class Meta:
        model = PaidAdSet
        fields = ('name', 'regions', 'age_min', 'age_max', 'platforms', 'placements', 'starts_at', 'ends_at', 'investment')
        widgets = {'starts_at': forms.DateTimeInput(attrs=DATE, format=DATE_FORMAT), 'ends_at': forms.DateTimeInput(attrs=DATE, format=DATE_FORMAT)}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['starts_at'].required = self.fields['ends_at'].required = False
        if self.instance.pk:
            self.initial.setdefault('regions', ', '.join(place['name'] for place in self.instance.locations))
            if self.instance.budget is not None:
                self.initial.setdefault('investment', self.instance.budget / 100)
            self.initial.setdefault('starts_at', self.instance.starts_at)
            self.initial.setdefault('ends_at', self.instance.ends_at)
        else:
            campaign = self.instance.campaign
            allocated = campaign.ad_sets.aggregate(total=Sum('budget'))['total'] or 0
            self.initial.setdefault('regions', campaign.regions)
            self.initial.setdefault('starts_at', campaign.starts_at)
            self.initial.setdefault('ends_at', campaign.ends_at)
            if campaign.planned_budget > allocated:
                self.initial.setdefault('investment', (campaign.planned_budget - allocated) / 100)

    def clean_regions(self):
        value = self.cleaned_data['regions'] or self.initial.get('regions', '')
        names = list(dict.fromkeys(name.strip() for name in value.split(',') if name.strip()))
        if not 1 <= len(names) <= 5:
            raise forms.ValidationError('Informe de uma a cinco localidades.')
        if self.instance.pk and names == [place['name'] for place in self.instance.locations]:
            return self.instance.locations
        try:
            client = MetaClient()
            places = []
            for name in names:
                matches = [row for row in client.locations(name) if row['name'].casefold() == name.casefold()]
                if len(matches) != 1:
                    raise forms.ValidationError(f'Confirme o nome exato da localidade: {name}.')
                places.append(matches[0])
            return places
        except MetaError as exc:
            raise forms.ValidationError(str(exc)) from None

    def clean(self):
        data = super().clean()
        campaign = self.instance.campaign
        for field in ('starts_at', 'ends_at'):
            if not data.get(field):
                data[field] = self.initial.get(field) or getattr(campaign, field)
            if not data[field]:
                self.add_error(field, 'Informe este horário para o grupo.')
        if data.get('investment') is None:
            data['investment'] = self.initial.get('investment')
            if data['investment'] is None:
                self.add_error('investment', 'Informe o valor para este grupo.')
        low, high = data.get('age_min'), data.get('age_max')
        if low is not None and high is not None and not 18 <= low <= high <= 65:
            self.add_error('age_max', 'Informe uma faixa válida entre 18 e 65 anos.')
        if data.get('starts_at') and data.get('ends_at') and data['ends_at'] <= data['starts_at']:
            self.add_error('ends_at', 'O término precisa ser posterior ao início.')
        return data

    def save(self, commit=True):
        group = super().save(commit=False)
        group.locations = self.cleaned_data['regions']
        group.budget = int(self.cleaned_data['investment'] * 100)
        if commit:
            group.save()
        return group


class AdForm(forms.ModelForm):
    cta = forms.ChoiceField(label='Chamada para ação', choices=CTA, required=False)
    upload = forms.FileField(label='Ou enviar material exclusivo', required=False,
                             widget=forms.ClearableFileInput(attrs={'accept': ','.join(ASSET_TYPES)}))

    class Meta:
        model = PaidAd
        fields = ('name', 'asset', 'upload', 'body', 'headline', 'description', 'cta', 'destination')
        widgets = {'body': forms.Textarea(attrs={'rows': 4})}

    def __init__(self, *args, campaign, user, **kwargs):
        super().__init__(*args, **kwargs)
        assets = Q(created_by=user, origin='paid_traffic') | Q(pk=self.instance.asset_id)
        assets |= Q(deliveries__requirement__task__content__event_id=campaign.event_id,
                    deliveries__requirement__task__content__deleted__isnull=True, deliveries__status='approved')
        self.fields['asset'].queryset = ContentFile.objects.filter(
            assets, ready=True, mime_type__in=ASSET_TYPES,
        ).distinct().order_by('original_name')
        self.fields['asset'].label_from_instance = lambda asset: asset.original_name

    def clean_upload(self):
        return clean_asset(self.cleaned_data.get('upload'))


def clean_asset(uploaded):
    if not uploaded:
        return uploaded
    signature = uploaded.read(16)
    uploaded.seek(0)
    valid = (
        uploaded.content_type == 'image/jpeg' and signature.startswith(b'\xff\xd8\xff') or
        uploaded.content_type == 'image/png' and signature.startswith(b'\x89PNG\r\n\x1a\n') or
        uploaded.content_type == 'video/mp4' and signature[4:8] == b'ftyp'
    )
    if not valid or not 0 < uploaded.size <= 80 * 1024 * 1024:
        raise forms.ValidationError('Envie uma imagem JPG/PNG ou um vídeo MP4 de até 80 MB.')
    return uploaded


class ResearchForm(forms.Form):
    field_order = ('question', 'mode', 'brief', 'references', 'upload')

    upload = forms.FileField(label='Imagem ou vídeo de referência', required=False,
                             widget=forms.ClearableFileInput(attrs={'accept': ','.join(ASSET_TYPES)}))

    def clean_upload(self):
        return clean_asset(self.cleaned_data.get('upload'))

    question = forms.CharField(label='O que você quer pesquisar?', max_length=3000, widget=forms.Textarea(attrs={'rows': 4}))
    mode = forms.ChoiceField(label='Profundidade', choices=(('quick', 'Rápida'), ('deep', 'Aprofundada')))
    brief = forms.CharField(label='Contexto ou descrição dos materiais', required=False, max_length=2500,
                            widget=forms.Textarea(attrs={'rows': 3}))
    references = forms.CharField(label='Links de referência (um por linha)', required=False, max_length=2500,
                                 widget=forms.Textarea(attrs={'rows': 3}))

    def clean_references(self):
        urls = list(dict.fromkeys(line.strip() for line in self.cleaned_data['references'].splitlines() if line.strip()))
        if len(urls) > 5 or any(not safe_url(url) for url in urls):
            raise forms.ValidationError('Informe até cinco links HTTP ou HTTPS válidos.')
        return urls


class LearningForm(forms.ModelForm):
    class Meta:
        model = PaidLearning
        fields = ('statement', 'evidence', 'confidence', 'conclusion', 'research')
        widgets = {'statement': forms.Textarea(attrs={'rows': 2}), 'evidence': forms.Textarea(attrs={'rows': 3})}


    def __init__(self, *args, campaign, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['research'].label = 'Pesquisa de origem'
        self.fields['research'].queryset = PaidResearch.objects.filter(campaign=campaign, user=user, status='done')
        self.fields['research'].label_from_instance = lambda result: result.question[:120]

    def clean(self):
        data = super().clean()
        if data.get('conclusion') in {'supported', 'refuted'}:
            campaign = self.instance.campaign if self.instance.campaign_id else None
            if not campaign or not campaign.insights.filter(level='campaign', breakdown__in=['', 'final']).exists():
                self.add_error('conclusion', 'Registre como hipótese até haver métricas sincronizadas da campanha.')
        return data


class GuidedCampaignForm(CampaignForm):
    regions = forms.CharField(label='Onde você quer divulgar?', max_length=250, widget=forms.TextInput(attrs={'placeholder': 'Ex.: Maricá, Niterói'}))
    materials = forms.CharField(label='Materiais disponíveis para divulgação', max_length=1500, required=False,
                                widget=forms.Textarea(attrs={'rows': 3, 'placeholder': 'Ex.: vídeo de convite e arte com data e local'}))

    def steps(self):
        groups = [
            ('O que vamos divulgar?', ('name', 'event', 'strategy')),
            ('Qual resultado você quer?', ('objective',)),
            ('Quanto pretende investir?', ('budget',)),
            ('Quando vamos divulgar?', ('starts_at', 'ends_at')),
            ('Onde vamos divulgar?', ('regions',)),
            ('Quais materiais estão disponíveis?', ('materials',)),
        ]
        return [(title, [self[field] for field in fields]) for title, fields in groups]

