from datetime import timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.db import transaction
from django.utils import dateparse, timezone

from website.models import PaidAd, PaidAdSet, PaidAudit, PaidCampaign, PaidInsight, PaidOperation

from .meta import MetaError, cents, minor_units

FIELDS = ('spend,reach,impressions,clicks,inline_link_clicks,frequency,actions,'
          'video_play_actions,video_p25_watched_actions,video_p50_watched_actions,'
          'video_p75_watched_actions,video_p95_watched_actions')
RESULT_KIND = {
    'OUTCOME_TRAFFIC': 'link_click', 'OUTCOME_ENGAGEMENT': 'post_engagement',
}


def action(values, kind):
    return sum(int(number(item.get('value'))) for item in values.get('actions', [])
               if item.get('action_type') == kind)


def number(value):
    try:
        parsed = Decimal(str(value or 0))
        return parsed if parsed.is_finite() else Decimal(0)
    except (InvalidOperation, ValueError):
        return Decimal(0)


def summarize(rows, campaign=None, coverage=None):
    return summarize_values(list(rows.values_list('values', flat=True)), campaign, coverage)


def summarize_values(values, campaign=None, coverage=None):
    spend = sum(cents(row.get('spend')) or 0 for row in values)
    impressions = sum(int(number(row.get('impressions'))) for row in values)
    clicks = sum(int(number(row.get('clicks'))) for row in values)
    reach = coverage.get('reach') if coverage else None
    result_kind = RESULT_KIND.get(campaign.objective) if campaign else None
    results = sum(action(row, result_kind) for row in values) if result_kind else (
        int(number(reach)) if campaign and campaign.objective == 'OUTCOME_AWARENESS' and reach is not None else None
    )
    watched = {}
    for field in ('video_play_actions', 'video_p25_watched_actions', 'video_p50_watched_actions',
                  'video_p75_watched_actions', 'video_p95_watched_actions'):
        watched[field] = sum(int(number(entry.get('value'))) for row in values for entry in row.get(field, []))
    return {
        'spend': spend, 'impressions': impressions, 'clicks': clicks, 'reach': reach,
        'engagement': sum(action(row, 'post_engagement') for row in values),
        'results': results, 'cost_per_result': round(spend / results) if results else None,
        'ctr': round(100 * clicks / impressions, 2) if impressions else None,
        'cpc': round(spend / clicks) if clicks else None,
        'cpm': round(1000 * spend / impressions) if impressions else None,
        'frequency': coverage.get('frequency') if coverage else None,
        'views': watched['video_play_actions'],
        'video_retention': round(100 * watched['video_p50_watched_actions'] / watched['video_play_actions'], 1)
        if watched['video_play_actions'] else None,
    }


def sync_delivery(client, state):
    account = client.get(client.account, fields='currency,timezone_name,business,account_status')
    if account.get('currency') != 'BRL':
        raise MetaError('A integração requer uma conta de anúncios em BRL.')
    if settings.PAID_META_BUSINESS_ID and str((account.get('business') or {}).get('id')) != settings.PAID_META_BUSINESS_ID:
        raise MetaError('A conta de anúncios não pertence ao portfólio configurado.')
    state.currency = account['currency']
    state.timezone_name = account.get('timezone_name') or 'America/Sao_Paulo'
    fields = 'id,name,campaign_id,lifetime_budget,daily_budget,effective_status,start_time,end_time'
    remote_sets = {}
    for row in client.pages(f'{client.account}/adsets', fields=fields, limit=100):
        remote_sets.setdefault(str(row['campaign_id']), []).append(row)
    known = {}
    ignorable = {
        operation.key.hex[:12] for operation in PaidOperation.objects.filter(
            kind='publish', campaign__meta_id__isnull=True, state__in=['running', 'uncertain'],
        )
    }
    for remote in client.pages(
        f'{client.account}/campaigns', fields='id,name,objective,configured_status,effective_status,daily_budget,lifetime_budget,start_time,stop_time', limit=100,
    ):
        remote_id = str(remote['id'])
        name = remote.get('name', remote_id)
        status = remote.get('effective_status', '')
        if any(name.endswith(f' [Connect {key}-c]') for key in ignorable):
            continue
        groups = remote_sets.get(remote_id, [])
        budget = minor_units(remote.get('lifetime_budget'))
        if not budget and not minor_units(remote.get('daily_budget')):
            if groups and all(minor_units(row.get('lifetime_budget')) and not minor_units(row.get('daily_budget')) for row in groups):
                budget = sum(minor_units(row['lifetime_budget']) for row in groups)
        configured = budget or None
        with transaction.atomic():
            campaign, created = PaidCampaign.objects.select_for_update().get_or_create(meta_id=remote_id, defaults={
                'name': name, 'objective': remote.get('objective', ''), 'external': True,
                'status': PaidCampaign.Status.EXTERNAL,
            })
            before = {'status': campaign.meta_status, 'budget': campaign.configured_budget, 'name': campaign.name}
            campaign.meta_status = status
            campaign.meta_configured_status = remote.get('configured_status', '')
            campaign.meta_account_id = state.account_id
            campaign.configured_budget = configured
            if campaign.external:
                campaign.name = name
                campaign.starts_at = parse_timestamp(remote.get('start_time'))
                campaign.ends_at = parse_timestamp(remote.get('stop_time'))
                if campaign.ends_at and campaign.starts_at and campaign.ends_at <= campaign.starts_at:
                    campaign.ends_at = None
            else:
                local = dict(campaign.ad_sets.exclude(meta_id=None).values_list('meta_id', 'budget'))
                actual = {str(row['id']): minor_units(row.get('lifetime_budget')) for row in groups}
                campaign.needs_review = (
                    configured is None or configured > campaign.approved_budget or local != actual or
                    (status == 'ACTIVE' or campaign.meta_configured_status == 'ACTIVE') and campaign.status != PaidCampaign.Status.ACTIVE or
                    name.rsplit(' [Connect ', 1)[0] != campaign.name[:len(name.rsplit(' [Connect ', 1)[0])] or
                    remote.get('objective', campaign.objective) != campaign.objective
                )
            if (campaign.ends_at and campaign.ends_at <= timezone.now()
                    and (campaign.meta_configured_status in {'PAUSED', 'ARCHIVED', 'DELETED'}
                         or status not in {'ACTIVE', 'IN_PROCESS'})):
                campaign.status = PaidCampaign.Status.FINISHED
            elif (not campaign.external and campaign.status == PaidCampaign.Status.ACTIVE
                  and campaign.meta_configured_status == 'PAUSED'):
                campaign.status = PaidCampaign.Status.PAUSED
            campaign.save()
            after = {'status': status, 'budget': configured, 'name': name.rsplit(' [Connect ', 1)[0]}
            if created or before != after:
                PaidAudit.objects.create(campaign=campaign, action='import' if created else 'sync',
                                         origin='external', before=before, after=after)
            for row in groups:
                group_id = str(row['id'])
                group = campaign.ad_sets.filter(meta_id=group_id).first()
                start, end = parse_timestamp(row.get('start_time')), parse_timestamp(row.get('end_time'))
                if end and start and end <= start:
                    end = None
                values = {
                    'meta_status': row.get('effective_status', ''),
                    'remote_daily_budget': minor_units(row.get('daily_budget')) or None,
                }
                if campaign.external:
                    values.update(name=row.get('name', group_id), starts_at=start, ends_at=end,
                                  budget=minor_units(row.get('lifetime_budget')) or None)
                    group, _ = PaidAdSet.objects.update_or_create(campaign=campaign, meta_id=group_id, defaults=values)
                elif group:
                    PaidAdSet.objects.filter(pk=group.pk).update(**values)
                if group:
                    known[group_id] = group
    for row in client.pages(f'{client.account}/ads', fields='id,name,adset_id,effective_status,issues_info', limit=100):
        group = known.get(str(row['adset_id']))
        ad = PaidAd.objects.filter(meta_id=str(row['id'])).first()
        if not ad and group and group.campaign.external:
            ad = PaidAd.objects.create(ad_set=group, meta_id=str(row['id']), name=row.get('name', row['id']))
        if ad:
            status = row.get('effective_status', '')
            issue = 'Confira a reprovação no Gerenciador de Anúncios.' if status == 'DISAPPROVED' else (
                'A Meta informou um problema de veiculação.' if row.get('issues_info') else '')
            if (status, issue) != (ad.meta_status, ad.delivery_issue):
                PaidAudit.objects.create(campaign=ad.ad_set.campaign, action='ad_status', origin='external',
                                         before={'status': ad.meta_status}, after={'status': status, 'ad': ad.pk})
                ad.meta_status, ad.delivery_issue = status, issue
                ad.save(update_fields=['meta_status', 'delivery_issue'])
    state.last_operational_sync = timezone.now()
    state.error = ''
    state.save()


def parse_timestamp(value):
    return dateparse.parse_datetime(value) if value else None


def sync_insights(client, state, days=30):
    try:
        today = timezone.localdate(timezone=ZoneInfo(state.timezone_name or 'America/Sao_Paulo'))
    except ZoneInfoNotFoundError:
        raise MetaError('Fuso da conta Meta inválido.') from None
    campaign_ids = dict(PaidCampaign.objects.exclude(meta_id=None).values_list('meta_id', 'pk'))
    since = today - timedelta(days=days - 1)
    for level in ('campaign', 'ad'):
        query_insights(client, campaign_ids, level, since, today, increment=1)
    for size in sorted({7, 30, 90, days}):
        start = today - timedelta(days=size - 1)
        for level in ('account', 'campaign'):
            query_insights(client, campaign_ids, level, start, today)
    sync_final_reports(client, today)
    state.last_sync = timezone.now()
    state.error = ''
    state.save(update_fields=['last_sync', 'error'])


def sync_final_reports(client, today):
    recently_finished = PaidCampaign.objects.filter(
        status='finished', meta_id__isnull=False, starts_at__isnull=False,
        ends_at__gte=timezone.now() - timedelta(days=14),
    ).order_by('-ends_at')[:20]
    for campaign in recently_finished:
        zone = ZoneInfo('America/Sao_Paulo')
        since = campaign.starts_at.astimezone(zone).date()
        until = min(today, campaign.ends_at.astimezone(zone).date())
        if since > until:
            continue
        for dimension in ('', 'region', 'publisher_platform'):
            options = {'breakdowns': dimension} if dimension else {}
            fields = 'spend,reach,impressions,clicks,actions,frequency' if not dimension else 'spend,impressions,clicks'
            try:
                for row in client.pages(f'{campaign.meta_id}/insights', fields=fields, **options,
                                        time_range={'since': since.isoformat(), 'until': until.isoformat()},
                                        action_report_time='impression', use_unified_attribution_setting=True):
                    save_insight('campaign', campaign.meta_id, campaign.pk, row,
                                 breakdown=dimension or 'final', segment=str(row.get(dimension, '')))
            except MetaError as error:
                if not dimension or error.retryable:
                    raise


def query_insights(client, campaign_ids, level, since, until, increment='all_days'):
    id_field = f'{level}_id'
    params = {'fields': f'{id_field},campaign_id,{FIELDS}' if level == 'ad' else f'{id_field},{FIELDS}',
              'time_range': {'since': since.isoformat(), 'until': until.isoformat()},
              'action_report_time': 'impression', 'use_unified_attribution_setting': True, 'limit': 100}
    for row in client.pages(f'{client.account}/insights', level=level, time_increment=increment, **params):
        entity = str(row.get(id_field, settings.PAID_META_ACCOUNT_ID))
        owner = entity if level == 'campaign' else str(row.get('campaign_id'))
        save_insight(level, entity, campaign_ids.get(owner), row, breakdown='period' if increment == 'all_days' else '')


def save_insight(level, entity, campaign, row, breakdown='', segment=''):
    PaidInsight.objects.update_or_create(
        level=level, entity=entity, since=row['date_start'], until=row['date_stop'],
        breakdown=breakdown, segment=segment, defaults={'campaign_id': campaign, 'values': row},
    )
