"""BCB PTAX reference for current display conversions."""
import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import requests
from django.utils import timezone

from website.models.processing_costs import ProcessingCurrencyQuote

logger = logging.getLogger(__name__)
URL = ('https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/'
       'CotacaoDolarPeriodo(dataInicial=@dataInicial,dataFinalCotacao=@dataFinalCotacao)')


def refresh_currency_quote(*, session=None):
    now = timezone.now()
    if ProcessingCurrencyQuote.objects.filter(currency='USD', checked_at__gte=now - timedelta(hours=6)).exists():
        return
    today = timezone.localdate(now, ZoneInfo('America/Sao_Paulo'))
    start = today - timedelta(days=14)
    try:
        response = (session or requests).get(URL, params={
            '@dataInicial': f"'{start:%m-%d-%Y}'",
            '@dataFinalCotacao': f"'{today:%m-%d-%Y}'",
            '$format': 'json',
        }, timeout=(3, 8))
        response.raise_for_status()
        entries = response.json(parse_float=Decimal)['value']
        valid = []
        for entry in entries:
            timestamp = datetime.fromisoformat(entry['dataHoraCotacao']).replace(tzinfo=ZoneInfo('America/Sao_Paulo'))
            amount = Decimal(str(entry['cotacaoVenda']))
            if amount.is_finite() and amount > 0 and timestamp <= now:
                valid.append((timestamp, amount))
        if not valid:
            raise ValueError('empty quote')
        timestamp, amount = max(valid)
        ProcessingCurrencyQuote.objects.update_or_create(currency='USD', defaults={
            'brl_per_usd': amount, 'quoted_at': timestamp, 'checked_at': now,
        })
    except (requests.RequestException, ValueError, TypeError, KeyError, InvalidOperation):
        logger.warning('processing_currency_quote_unavailable')
