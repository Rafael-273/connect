from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import PositiveBigIntegerField, Q, Sum, Value
from django.db.models.functions import Coalesce, Greatest
from django.utils import dateparse, timezone

from website.models import PaidAccountState, PaidAd, PaidAudit, PaidCampaign, PaidOperation, PaidRecommendation

from .access import allowed
from .meta import MetaClient, MetaError, minor_units

PERMISSIONS = {
    'budget': 'change_paid_budget', 'pause_ad': 'pause_paid_campaign', 'publish': 'publish_paid_campaign', 'activate': 'publish_paid_campaign', 'pause': 'pause_paid_campaign',
}
OPTIMIZATION = {
    'OUTCOME_AWARENESS': 'REACH', 'OUTCOME_TRAFFIC': 'LINK_CLICKS', 'OUTCOME_ENGAGEMENT': 'POST_ENGAGEMENT',
}
OBJECT_MARKER = ' [Connect '
INACTIVE_REMOTE = ('PAUSED', 'ARCHIVED', 'DELETED', 'COMPLETED')
PLACEMENTS = {
    'facebook': {'feed': 'feed', 'story': 'story', 'reels': 'facebook_reels'},
    'instagram': {'feed': 'stream', 'story': 'story', 'reels': 'reels'},
}


def snapshot(campaign):
    return {'name': campaign.name, 'objective': campaign.objective, 'status': campaign.status,
            'revision': campaign.revision, 'planned': campaign.planned_budget,
            'approved': campaign.approved_budget, 'configured': campaign.configured_budget}


def audit(campaign, user, action, *, before=None, after=None, result=None, origin='manual', recommendation=None):
    return PaidAudit.objects.create(campaign=campaign, user=user, action=action, before=before or {},
                                     after=after or {}, result=result or {}, origin=origin, recommendation=recommendation)


def lock_campaign(pk):
    campaign = PaidCampaign.objects.select_for_update().get(pk=pk)
    if campaign.operations.filter(state__in=['queued', 'running', 'uncertain'],
                                  kind__in=list(PERMISSIONS)).exists():
        raise ValidationError('Aguarde a conclusão ou a reconciliação da operação existente.')
    return campaign


def editable(campaign):
    if campaign.external or campaign.meta_id:
        raise ValidationError('A edição do plano requer um rascunho local.')


def change_revision(campaign):
    campaign.revision += 1
    campaign.approved_budget = 0
    campaign.approved_revision = None
    campaign.save()


def account_lock():
    account_id = settings.PAID_META_ACCOUNT_ID
    if not account_id:
        raise ValidationError('Configure a conta de anúncios antes de aprovar investimentos.')
    account, _ = PaidAccountState.objects.select_for_update().get_or_create(account_id=account_id)
    return account


def validate_plan(campaign):
    if not campaign.starts_at or not campaign.ends_at or campaign.ends_at <= timezone.now():
        raise ValidationError('Informe um período futuro para a campanha.')
    if campaign.objective not in OPTIMIZATION:
        raise ValidationError('Objetivo indisponível para publicação.')
    groups = list(campaign.ad_sets.prefetch_related('ads__asset'))
    if not groups or sum(group.budget or 0 for group in groups) != campaign.planned_budget:
        raise ValidationError('O orçamento dos grupos deve corresponder ao orçamento planejado.')
    for group in groups:
        if not group.budget or not group.starts_at or not group.ends_at or group.starts_at < campaign.starts_at or group.ends_at > campaign.ends_at:
            raise ValidationError('O período do grupo deve caber no período da campanha.')
        if group.ends_at <= timezone.now():
            raise ValidationError('Um dos períodos de divulgação já terminou.')
        if 'instagram' in group.platforms and not settings.PAID_META_INSTAGRAM_ID.isdecimal():
            raise ValidationError('Configure o Instagram profissional para esse posicionamento.')
        if not group.locations or not group.platforms or not group.ads.exists():
            raise ValidationError('Cada grupo precisa de regiões, plataformas e anúncios.')
        for ad in group.ads.all():
            if not ad.asset or not ad.asset.ready or not ad.body or not ad.asset.mime_type.startswith(('image/', 'video/')):
                raise ValidationError('Cada anúncio precisa de texto e de uma imagem ou vídeo pronto.')
            if campaign.objective == 'OUTCOME_TRAFFIC' and not ad.destination:
                raise ValidationError('Anúncios de visitas ao site precisam de uma URL de destino.')


@transaction.atomic
def approve(pk, user):
    if not allowed(user, 'approve_paid_budget'):
        raise PermissionDenied
    account_lock()
    campaign = lock_campaign(pk)
    editable(campaign)
    validate_plan(campaign)
    check_account_limit(campaign)
    before = snapshot(campaign)
    campaign.approved_budget = campaign.planned_budget
    campaign.approved_revision = campaign.revision
    campaign.save()
    audit(campaign, user, 'approve', before=before, after=snapshot(campaign))


def check_account_limit(campaign):
    contenders = PaidCampaign.objects.exclude(pk=campaign.pk).filter(
        meta_account_id__in=['', settings.PAID_META_ACCOUNT_ID],
    )
    local = contenders.filter(external=False).exclude(
        Q(status=PaidCampaign.Status.FINISHED) & Q(meta_configured_status__in=INACTIVE_REMOTE),
    )
    configured = Coalesce('configured_budget', Value(0), output_field=PositiveBigIntegerField())
    approved = local.aggregate(total=Sum(Greatest('approved_budget', configured)))['total'] or 0
    external_live = contenders.filter(external=True).exclude(
        Q(meta_configured_status__in=INACTIVE_REMOTE)
        | Q(meta_configured_status='', meta_status__in=INACTIVE_REMOTE),
    )
    external = external_live.aggregate(total=Sum('configured_budget'))['total'] or 0
    limit = settings.PAID_ACCOUNT_LIMIT_CENTS
    if external_live.filter(configured_budget__isnull=True).exists():
        raise ValidationError('Há campanhas externas que podem veicular sem orçamento total verificável.')
    if not limit or approved + external + campaign.planned_budget > limit:
        raise ValidationError('O investimento excede o limite configurado para a conta.')


def requeue_publication(operation):
    operation.state = 'queued'
    operation.attempts = 0
    operation.error = ''
    operation.claimed_at = operation.finished_at = None
    operation.next_attempt = timezone.now()
    operation.save(update_fields=['payload', 'user', 'state', 'attempts', 'error', 'claimed_at', 'finished_at', 'next_attempt'])


@transaction.atomic
def queue_campaign_operation(pk, user, kind):
    if kind not in {'publish', 'activate', 'pause'} or not allowed(user, PERMISSIONS[kind]):
        raise PermissionDenied
    if not settings.PAID_META_WRITES_ENABLED:
        raise ValidationError('Escrita na Meta desabilitada neste ambiente.')
    account = account_lock()
    if kind == 'pause':
        campaign = PaidCampaign.objects.select_for_update().get(pk=pk)
        if campaign.operations.filter(state__in=['queued', 'running'], kind__in=PERMISSIONS).exists():
            raise ValidationError('Aguarde a operação atual antes de solicitar a pausa.')
    else:
        campaign = lock_campaign(pk)
    if kind == 'activate' and campaign.status != PaidCampaign.Status.PAUSED:
        raise ValidationError('Finalize o envio pausado antes de ativar a campanha.')
    if campaign.external:
        raise ValidationError('Campanhas importadas ficam disponíveis para acompanhamento.')
    if campaign.meta_account_id and campaign.meta_account_id != account.account_id:
        raise ValidationError('Esta campanha pertence a outra conta da Meta.')
    if campaign.meta_id and kind == 'publish':
        previous = campaign.operations.filter(kind='publish').order_by('-pk').first()
        if not previous or previous.state != 'failed' or previous.payload.get('revision') != campaign.revision:
            raise ValidationError('O envio anterior precisa ser conferido antes de continuar.')
        if previous.payload.get('account_id', account.account_id) != account.account_id:
            raise ValidationError('O envio anterior pertence a outra conta da Meta.')
        if campaign.approved_revision != campaign.revision:
            raise ValidationError('A campanha precisa de aprovação financeira para esta revisão.')
        validate_plan(campaign)
        check_account_limit(campaign)
        previous.payload['account_id'] = account.account_id
        previous.user = user
        requeue_publication(previous)
        audit(campaign, user, 'request_publish', result={'operation': str(previous.key), 'resumed': True})
        return previous
    if kind in {'publish', 'activate'}:
        if campaign.needs_review or campaign.approved_revision != campaign.revision:
            raise ValidationError('A campanha precisa de aprovação financeira para esta revisão.')
        validate_plan(campaign)
        check_account_limit(campaign)
    if kind != 'publish' and not campaign.meta_id:
        raise ValidationError('Publique a campanha antes desta operação.')
    operation = PaidOperation.objects.create(
        campaign=campaign, user=user, kind=kind, next_attempt=timezone.now(),
        payload={'revision': campaign.revision, 'approved_budget': campaign.approved_budget, 'account_id': account.account_id},
    )
    audit(campaign, user, f'request_{kind}', after=snapshot(campaign), result={'operation': str(operation.key)})
    return operation


def save_remote_id(instance, field, value):
    if not value:
        raise MetaError('A Meta retornou uma criação sem identificador.', uncertain=True)
    setattr(instance, field, str(value))
    instance.save(update_fields=[field])


def clear_creation_step(operation):
    operation.payload.pop('creation_step', None)
    operation.save(update_fields=['payload'])


def create_remote(client, operation, path, instance, field, suffix, params=None, files=None):
    operation.payload['tracks_creation'] = True
    operation.payload['creation_step'] = {'suffix': suffix, 'pk': instance.pk, 'field': field}
    operation.save(update_fields=['payload'])
    try:
        result = client.post(path, params, **({'files': files} if files else {}))
    except MetaError as exc:
        if not exc.uncertain:
            clear_creation_step(operation)
        raise
    value = result.get('id')
    if path.endswith('/adimages'):
        value = next((image['hash'] for image in result.get('images', {}).values() if image.get('hash')), None)
    save_remote_id(instance, field, value)
    clear_creation_step(operation)


def marker(operation, suffix):
    return f'{OBJECT_MARKER}{operation.key.hex[:12]}-{suffix}]'


def tagged_name(name, operation, suffix):
    tag = marker(operation, suffix)
    return f'{name[:200 - len(tag)]}{tag}'


def verify_operation_account(operation):
    account_id = settings.PAID_META_ACCOUNT_ID
    if operation.payload.get('account_id', account_id) != account_id or (
        operation.campaign.meta_account_id and operation.campaign.meta_account_id != account_id
    ):
        raise ValidationError('A conta da Meta mudou desde a solicitação.')
    if not operation.payload.get('account_id') and not operation.campaign.meta_id:
        raise ValidationError('A operação antiga não confirma a conta da Meta. Confira a operação antes de reenviar.')


def verify_remote_account(state):
    if str(state.get('account_id', '')) != settings.PAID_META_ACCOUNT_ID:
        raise ValidationError('A Meta não confirmou que a campanha pertence à conta configurada.')


def campaign_remote_state(client, campaign):
    state = client.get(campaign.meta_id, fields='id,account_id,configured_status,objective,daily_budget,lifetime_budget')
    verify_remote_account(state)
    return state


def deliver_campaign(operation):
    campaign = operation.campaign
    if not allowed(operation.user, PERMISSIONS[operation.kind]):
        raise ValidationError('O responsável perdeu a permissão para a operação.')
    verify_operation_account(operation)
    client = MetaClient()
    if campaign.meta_id and operation.kind in {'pause', 'pause_ad'}:
        campaign_remote_state(client, campaign)
    if operation.kind == 'pause_ad':
        ad = get_recommended_ad(campaign, operation.payload['ad'])
        if campaign.revision != operation.payload['revision'] or not allowed(operation.user, 'apply_paid_recommendation'):
            raise ValidationError('A recomendação precisa ser revisada novamente.')
        before = {'status': ad.meta_status}
        client.update(ad.meta_id, {'status': 'PAUSED'})
        finalize_ad_pause(operation, ad, before)
        return
    if operation.kind == 'budget':
        return deliver_budget(client, campaign, operation)
    if operation.kind in {'publish', 'activate'}:
        validate_plan(campaign)
        from .metrics import sync_delivery
        account = PaidAccountState.objects.get(account_id=settings.PAID_META_ACCOUNT_ID)
        sync_delivery(client, account)
        campaign.refresh_from_db()
        if operation.kind == 'activate' and campaign.needs_review:
            raise ValidationError('Foram detectadas alterações externas na campanha.')
        if (campaign.revision != operation.payload['revision'] or campaign.approved_revision != campaign.revision
                or campaign.approved_budget != operation.payload['approved_budget']
                or campaign.approved_budget < campaign.planned_budget):
            raise ValidationError('A revisão aprovada mudou.')
        check_account_limit(campaign)
    before = snapshot(campaign)
    if operation.kind == 'publish':
        publish_paused(client, campaign, operation)
        finish_publication(client, campaign, operation)
    else:
        if operation.kind == 'activate':
            published = campaign.operations.filter(kind='publish', state='done').order_by('-pk').first()
            if not published:
                raise ValidationError('Finalize o envio pausado antes de ativar a campanha.')
            delivery = verify_delivery(client, campaign)
            if published.payload.get('delivery') and published.payload['delivery'] != delivery:
                raise ValidationError('A configuração remota mudou desde o envio. Revise antes de ativar.')
        remote_status = 'ACTIVE' if operation.kind == 'activate' else 'PAUSED'
        client.update(campaign.meta_id, {'status': remote_status})
        campaign.meta_configured_status = remote_status
        campaign.status = PaidCampaign.Status.ACTIVE if remote_status == 'ACTIVE' else PaidCampaign.Status.PAUSED
    campaign.save()
    audit(campaign, operation.user, operation.kind, before=before, after=snapshot(campaign),
          result={'meta_id': campaign.meta_id, 'operation': str(operation.key)})


def verify_budget(client, campaign, *, state=None, group_fields=''):
    if state is None:
        state = campaign_remote_state(client, campaign)
    remote = {str(item['id']): item for item in client.pages(
        f'{campaign.meta_id}/adsets', fields='id,lifetime_budget,daily_budget' + group_fields, limit=100,
    )}
    groups = list(campaign.ad_sets.all())
    if (minor_units(state.get('daily_budget')) or minor_units(state.get('lifetime_budget'))
            or set(remote) != {group.meta_id for group in groups}
            or any(minor_units(remote[group.meta_id].get('daily_budget')) or
                   minor_units(remote[group.meta_id].get('lifetime_budget')) != group.budget for group in groups)):
        raise ValidationError('O orçamento ou os grupos da Meta mudaram. Revise antes de continuar.')
    return remote


def group_targeting(group):
    places = {}
    for place in group.locations:
        kind = 'cities' if place['type'] == 'city' else 'regions'
        places.setdefault(kind, []).append({'key': place['key']})
    targeting = {'geo_locations': places, 'age_min': group.age_min, 'age_max': group.age_max,
                 'publisher_platforms': group.platforms}
    if group.placements:
        for platform in group.platforms:
            targeting[f'{platform}_positions'] = [PLACEMENTS[platform][item] for item in group.placements]
    return targeting


def targeting_matches(group, targeting):
    expected = group_targeting(group)
    geography = targeting.get('geo_locations') or {}
    keys = {kind: {str(item['key']) for item in geography.get(kind, [])}
            for kind in ('cities', 'regions')}
    expected_keys = {kind: {str(item['key']) for item in expected['geo_locations'].get(kind, [])}
                     for kind in keys}
    return (
        keys == expected_keys
        and not any(geography.get(kind) for kind in geography.keys() - {'cities', 'regions', 'location_types'})
        and not targeting.get('excluded_geo_locations')
        and targeting.get('age_min') == group.age_min
        and targeting.get('age_max') == group.age_max
        and set(targeting.get('publisher_platforms') or []) == set(group.platforms)
        and all(set(targeting.get(field) or []) == set(expected[field])
                for field in expected if field.endswith('_positions'))
    )


def verify_delivery(client, campaign):
    state = campaign_remote_state(client, campaign)
    if state.get('configured_status') != 'PAUSED' or state.get('objective') != campaign.objective:
        raise ValidationError('A campanha precisa estar pausada na Meta e com o objetivo aprovado.')
    fields = ('start_time', 'end_time', 'targeting', 'optimization_goal', 'destination_type',
              'promoted_object', 'billing_event', 'bid_strategy')
    remote = verify_budget(client, campaign, state=state, group_fields=',configured_status,' + ','.join(fields))
    delivery = {}
    for group in campaign.ad_sets.prefetch_related('ads'):
        actual = remote[group.meta_id]
        start = dateparse.parse_datetime(actual.get('start_time') or '')
        end = dateparse.parse_datetime(actual.get('end_time') or '')
        latest_start = max(group.starts_at, timezone.now()) + timedelta(minutes=1)
        if (actual.get('configured_status') not in {'ACTIVE', 'PAUSED'}
                or not start or timezone.is_naive(start) or not group.starts_at <= start < group.ends_at
                or start > latest_start
                or end != group.ends_at
                or actual.get('optimization_goal') != OPTIMIZATION[campaign.objective]
                or not targeting_matches(group, actual.get('targeting') or {})):
            raise ValidationError('O período, o público ou a configuração do grupo mudou na Meta.')
        expected_ads = {ad.meta_id: ad.meta_creative_id for ad in group.ads.all()}
        ads = list(client.pages(f'{group.meta_id}/ads', fields='id,configured_status,creative{id}', limit=100))
        actual_ads = {str(ad['id']): str((ad.get('creative') or {}).get('id', '')) for ad in ads}
        if (None in expected_ads or not all(expected_ads.values()) or actual_ads != expected_ads
                or any(ad.get('configured_status') not in {'ACTIVE', 'PAUSED'} for ad in ads)):
            raise ValidationError('Os anúncios ou criativos da Meta não correspondem à configuração aprovada.')
        delivery[group.meta_id] = {field: actual.get(field) for field in fields}
    return delivery


def finish_publication(client, campaign, operation):
    operation.payload['delivery'] = verify_delivery(client, campaign)
    operation.save(update_fields=['payload'])
    campaign.status = PaidCampaign.Status.PAUSED
    campaign.meta_account_id = settings.PAID_META_ACCOUNT_ID
    campaign.meta_status = 'PAUSED'
    campaign.meta_configured_status = 'PAUSED'
    campaign.configured_budget = campaign.planned_budget
    campaign.needs_review = False


def publish_paused(client, campaign, operation):
    page = settings.PAID_META_PAGE_ID
    if not page.isdecimal():
        raise ValidationError('Configure a Página oficial da igreja.')
    account = client.get(client.account, fields='currency,business')
    if account.get('currency') != 'BRL' or (
        settings.PAID_META_BUSINESS_ID and str((account.get('business') or {}).get('id')) != settings.PAID_META_BUSINESS_ID
    ):
        raise ValidationError('Confira a moeda e o portfólio da conta de anúncios.')
    if campaign.meta_id:
        if campaign_remote_state(client, campaign).get('configured_status') != 'PAUSED':
            raise ValidationError('Pause a campanha na Meta antes de retomar o envio.')
    else:
        create_remote(client, operation, f'{client.account}/campaigns', campaign, 'meta_id', 'c', {
            'name': tagged_name(campaign.name, operation, 'c'), 'objective': campaign.objective,
            'status': 'PAUSED', 'buying_type': 'AUCTION', 'special_ad_categories': [],
            'is_adset_budget_sharing_enabled': False,
        })
        campaign.meta_account_id = settings.PAID_META_ACCOUNT_ID
        campaign.save(update_fields=['meta_account_id'])
    for group in campaign.ad_sets.prefetch_related('ads__asset'):
        if not group.meta_id:
            payload = {'campaign_id': campaign.meta_id, 'name': tagged_name(group.name, operation, f'g{group.pk}'),
                       'lifetime_budget': group.budget, 'start_time': max(group.starts_at, timezone.now()).isoformat(),
                       'end_time': group.ends_at.isoformat(), 'billing_event': 'IMPRESSIONS',
                       'bid_strategy': 'LOWEST_COST_WITHOUT_CAP', 'status': 'ACTIVE',
                       'optimization_goal': OPTIMIZATION[campaign.objective], 'targeting': group_targeting(group)}
            if campaign.objective == 'OUTCOME_TRAFFIC':
                payload['destination_type'] = 'WEBSITE'
            else:
                payload['promoted_object'] = {'page_id': page}
                if campaign.objective == 'OUTCOME_ENGAGEMENT':
                    payload['destination_type'] = 'ON_POST'
            create_remote(client, operation, f'{client.account}/adsets', group, 'meta_id', f'g{group.pk}', payload)
        for ad in group.ads.all():
            publish_ad(client, ad, page, operation)


def publish_ad(client, ad, page, operation):
    story = {'page_id': page}
    if 'instagram' in ad.ad_set.platforms:
        instagram = settings.PAID_META_INSTAGRAM_ID
        if not instagram.isdecimal():
            raise ValidationError('Configure o Instagram profissional para esse posicionamento.')
        story['instagram_user_id'] = instagram
    asset = ad.asset
    video = asset.mime_type.startswith('video/')
    if not ad.meta_media_id:
        with asset.storage.open(asset.file.name, 'rb') as stream:
            field = 'source' if video else 'filename'
            create_remote(client, operation, f'{client.account}/{"advideos" if video else "adimages"}',
                          ad, 'meta_media_id', '', files={field: (asset.original_name, stream, asset.mime_type)})
    if not ad.meta_creative_id:
        data = {'message': ad.body}
        if ad.cta and ad.destination:
            data['call_to_action'] = {'type': ad.cta, 'value': {'link': ad.destination}}
        if video:
            preview = client.get(ad.meta_media_id, fields='picture,status')
            if not preview.get('picture'):
                raise MetaError('O vídeo está aguardando processamento na Meta.', retryable=True)
            data.update(video_id=ad.meta_media_id, image_url=preview['picture'], title=ad.headline)
            story['video_data'] = data
        elif ad.destination:
            data.update(image_hash=ad.meta_media_id, link=ad.destination, name=ad.headline, description=ad.description)
            story['link_data'] = data
        else:
            story['photo_data'] = {'image_hash': ad.meta_media_id, 'caption': ad.body}
        create_remote(client, operation, f'{client.account}/adcreatives', ad, 'meta_creative_id', f'x{ad.pk}', {
            'name': tagged_name(ad.name, operation, f'x{ad.pk}'), 'object_story_spec': story,
        })
    if not ad.meta_id:
        create_remote(client, operation, f'{client.account}/ads', ad, 'meta_id', f'a{ad.pk}', {
            'name': tagged_name(ad.name, operation, f'a{ad.pk}'), 'adset_id': ad.ad_set.meta_id,
            'creative': {'creative_id': ad.meta_creative_id}, 'status': 'ACTIVE',
        })


@transaction.atomic
def queue_budget_change(pk, group_id, user, amount, approve_increase=False):
    if not allowed(user, 'change_paid_budget'):
        raise PermissionDenied
    if not settings.PAID_META_WRITES_ENABLED:
        raise ValidationError('Escrita na Meta desabilitada neste ambiente.')
    account = account_lock()
    campaign = lock_campaign(pk)
    if campaign.external or not campaign.meta_id or campaign.needs_review or campaign.status == 'finished':
        raise ValidationError('Revise a situação da campanha antes de alterar o orçamento.')
    if campaign.meta_account_id and campaign.meta_account_id != account.account_id:
        raise ValidationError('Esta campanha pertence a outra conta da Meta.')
    group = campaign.ad_sets.get(pk=group_id)
    if not group.meta_id or not group.budget or not group.ends_at or group.ends_at <= timezone.now():
        raise ValidationError('O grupo precisa estar publicado e dentro do período de execução.')
    if type(amount) is not int or amount <= 0:
        raise ValidationError('Informe um orçamento positivo em centavos.')
    new_total = campaign.planned_budget - group.budget + amount
    before = snapshot(campaign)
    if new_total > campaign.approved_budget:
        if not approve_increase or not allowed(user, 'approve_paid_budget'):
            raise ValidationError('O aumento do investimento exige aprovação explícita.')
        campaign.planned_budget = new_total
        check_account_limit(campaign)
        campaign.planned_budget = before['planned']
        campaign.approved_budget = new_total
        campaign.save(update_fields=['approved_budget', 'updated_at'])
    operation = PaidOperation.objects.create(
        kind='budget', campaign=campaign, user=user, next_attempt=timezone.now(),
        payload={'group': group.pk, 'amount': amount, 'total': new_total, 'revision': campaign.revision,
                 'account_id': account.account_id, 'previous_approval': before['approved']},
    )
    audit(campaign, user, 'request_budget', before=before, after=snapshot(campaign),
          result={'operation': str(operation.key), 'amount': amount, 'total': new_total})


def deliver_budget(client, campaign, operation):
    data = operation.payload
    if campaign.revision != data['revision'] or data['total'] > campaign.approved_budget:
        raise ValidationError('O orçamento aprovado mudou desde a solicitação.')
    if data['total'] > campaign.planned_budget:
        if data['total'] > data.get('previous_approval', 0) and not allowed(operation.user, 'approve_paid_budget'):
            raise ValidationError('O responsável perdeu a permissão para aprovar o aumento.')
        from .metrics import sync_delivery
        account = PaidAccountState.objects.get(account_id=settings.PAID_META_ACCOUNT_ID)
        sync_delivery(client, account)
        campaign.refresh_from_db()
        before_total = campaign.planned_budget
        campaign.planned_budget = data['total']
        check_account_limit(campaign)
        campaign.planned_budget = before_total
    verify_budget(client, campaign)
    group = campaign.ad_sets.get(pk=data['group'])
    before = snapshot(campaign)
    client.update(group.meta_id, {'lifetime_budget': data['amount']})
    with transaction.atomic():
        group.budget = data['amount']
        group.save(update_fields=['budget'])
        campaign.planned_budget = campaign.configured_budget = data['total']
        campaign.revision += 1
        campaign.approved_revision = campaign.revision
        campaign.save()
        audit(campaign, operation.user, 'budget', before=before, after=snapshot(campaign),
              result={'operation': str(operation.key), 'group': group.pk, 'meta_id': group.meta_id})


def release_failed_budget_reservation(operation):
    previous = operation.payload.get('previous_approval')
    if previous is None or previous >= operation.payload['total']:
        return
    PaidCampaign.objects.filter(
        pk=operation.campaign_id, revision=operation.payload['revision'],
        approved_budget=operation.payload['total'],
    ).update(approved_budget=previous, updated_at=timezone.now())


def preventive_pause(client, campaign, spend):
    threshold = settings.PAID_PREVENTIVE_PAUSE_PERCENT
    if not (settings.PAID_META_WRITES_ENABLED and threshold and campaign.approved_budget):
        return
    if not campaign.needs_review and spend * 100 < campaign.approved_budget * threshold:
        return
    campaign_remote_state(client, campaign)
    client.update(campaign.meta_id, {'status': 'PAUSED'})
    before = snapshot(campaign)
    campaign.status = PaidCampaign.Status.PAUSED
    campaign.meta_configured_status = 'PAUSED'
    campaign.save(update_fields=['status', 'meta_configured_status', 'updated_at'])
    audit(campaign, None, 'preventive_pause', before=before, after=snapshot(campaign),
          origin='automation', result={'spent': spend, 'threshold': threshold, 'meta_id': campaign.meta_id})


def reconcile_operation(operation):
    """Confirm a remote result by reading only, leaving ambiguity visible."""
    campaign = operation.campaign
    verify_operation_account(operation)
    client = MetaClient()
    if operation.kind == 'publish':
        if reconcile_publication(client, operation, campaign):
            return
    elif operation.kind in {'activate', 'pause'}:
        expected = 'ACTIVE' if operation.kind == 'activate' else 'PAUSED'
        remote = campaign_remote_state(client, campaign)
        if remote.get('configured_status') != expected:
            raise ValidationError('O estado remoto não confirma o resultado da operação.')
        campaign.status = PaidCampaign.Status.ACTIVE if expected == 'ACTIVE' else PaidCampaign.Status.PAUSED
        campaign.meta_configured_status = expected
        campaign.save()
    elif operation.kind == 'pause_ad':
        campaign_remote_state(client, campaign)
        ad = get_recommended_ad(campaign, operation.payload['ad'])
        remote = client.get(ad.meta_id, fields='id,status')
        if remote.get('status') != 'PAUSED':
            raise ValidationError('A Meta não confirmou a pausa do anúncio.')
        finalize_ad_pause(operation, ad, {'status': ad.meta_status})
    elif operation.kind == 'budget':
        campaign_remote_state(client, campaign)
        group = campaign.ad_sets.get(pk=operation.payload['group'])
        remote = client.get(group.meta_id, fields='id,lifetime_budget,daily_budget')
        if (minor_units(remote.get('daily_budget')) or
                minor_units(remote.get('lifetime_budget')) != operation.payload['amount']):
            raise ValidationError('O orçamento remoto não confirma o resultado da operação.')
        with transaction.atomic():
            group.budget = operation.payload['amount']
            group.save(update_fields=['budget'])
            campaign.planned_budget = campaign.configured_budget = operation.payload['total']
            campaign.revision += 1
            campaign.approved_revision = campaign.revision
            campaign.save()
    else:
        raise ValidationError('A operação não pode ser reconciliada por este caminho.')
    operation.state = 'done'
    operation.finished_at = timezone.now()
    operation.error = ''
    operation.save(update_fields=['state', 'finished_at', 'error'])
    audit(campaign, operation.user, 'reconcile', origin='worker', after=snapshot(campaign),
          result={'operation': str(operation.key), 'meta_id': campaign.meta_id})


def find_remote_id(client, path, operation, suffix):
    tag = marker(operation, suffix)
    matches = [row for row in client.pages(path, fields='id,name', limit=100)
               if row.get('name', '').endswith(tag)]
    if len(matches) != 1:
        raise ValidationError(f'A Meta ainda não confirmou exatamente um objeto com a referência {tag.strip()}.')
    return matches[0]['id']


def reconcile_publication(client, operation, campaign):
    if operation.payload.get('tracks_creation'):
        return reconcile_tracked_publication(client, operation, campaign)
    if not campaign.meta_id:
        save_remote_id(campaign, 'meta_id', find_remote_id(client, f'{client.account}/campaigns', operation, 'c'))
    if campaign_remote_state(client, campaign).get('configured_status') != 'PAUSED':
        raise ValidationError('A campanha precisa estar pausada para concluir a reconciliação.')
    for group in campaign.ad_sets.prefetch_related('ads'):
        if not group.meta_id:
            save_remote_id(group, 'meta_id', find_remote_id(client, f'{campaign.meta_id}/adsets', operation, f'g{group.pk}'))
        for ad in group.ads.all():
            if not ad.meta_id:
                save_remote_id(ad, 'meta_id', find_remote_id(client, f'{group.meta_id}/ads', operation, f'a{ad.pk}'))
    finish_publication(client, campaign, operation)
    campaign.save()


def reconcile_tracked_publication(client, operation, campaign):
    step = operation.payload.get('creation_step')
    if step:
        suffix, field = step['suffix'], step['field']
        if field == 'meta_media_id':
            ad = PaidAd.objects.get(pk=step['pk'], ad_set__campaign=campaign)
            if not ad.meta_media_id:
                raise ValidationError('A Meta não confirmou o upload do material. Confira-o manualmente antes de continuar.')
        else:
            if suffix == 'c':
                item, path = campaign, f'{client.account}/campaigns'
            elif suffix.startswith('g'):
                item = campaign.ad_sets.get(pk=step['pk'])
                path = f'{campaign.meta_id}/adsets'
            else:
                item = PaidAd.objects.select_related('ad_set').get(pk=step['pk'], ad_set__campaign=campaign)
                path = f'{client.account}/adcreatives' if field == 'meta_creative_id' else f'{item.ad_set.meta_id}/ads'
            if not getattr(item, field):
                save_remote_id(item, field, find_remote_id(client, path, operation, suffix))
        clear_creation_step(operation)
    if campaign.meta_id and campaign_remote_state(client, campaign).get('configured_status') != 'PAUSED':
        raise ValidationError('A campanha precisa estar pausada para continuar a reconciliação.')
    requeue_publication(operation)
    audit(campaign, operation.user, 'reconcile', origin='worker',
          result={'operation': str(operation.key), 'resumed': True})
    return True


def get_recommended_ad(campaign, ad_id):
    ad = PaidAd.objects.filter(pk=ad_id, ad_set__campaign=campaign).exclude(meta_id=None).first()
    if not ad or campaign.external:
        raise ValidationError('O anúncio recomendado não está disponível para esta operação.')
    return ad


def queue_recommended_pause(campaign, recommendation, user):
    if not allowed(user, 'apply_paid_recommendation') or not allowed(user, 'pause_paid_campaign'):
        raise PermissionDenied
    if not settings.PAID_META_WRITES_ENABLED:
        raise ValidationError('Escrita na Meta desabilitada neste ambiente.')
    proposal = recommendation.proposal
    if proposal.get('action_type') != 'pause_ad':
        raise ValidationError('A análise não propôs pausar um anúncio.')
    ad = get_recommended_ad(campaign, proposal.get('ad_id'))
    if ad.meta_status != 'ACTIVE':
        raise ValidationError('O anúncio não consta como ativo na última sincronização.')
    operation = PaidOperation.objects.create(
        kind='pause_ad', campaign=campaign, user=user, next_attempt=timezone.now(),
        payload={'ad': ad.pk, 'recommendation': recommendation.pk, 'revision': campaign.revision,
                 'account_id': settings.PAID_META_ACCOUNT_ID},
    )
    audit(campaign, user, 'request_pause_ad', origin='recommendation', recommendation=recommendation,
          result={'operation': str(operation.key), 'ad': ad.pk})


@transaction.atomic
def finalize_ad_pause(operation, ad, before):
    ad.meta_status = 'PAUSED'
    ad.save(update_fields=['meta_status'])
    recommendation = PaidRecommendation.objects.filter(pk=operation.payload['recommendation']).first()
    if recommendation:
        recommendation.status = 'applied'
        recommendation.save(update_fields=['status'])
    audit(operation.campaign, operation.user, 'pause_ad', origin='recommendation', recommendation=recommendation,
          before=before, after={'status': ad.meta_status},
          result={'operation': str(operation.key), 'meta_id': ad.meta_id})
