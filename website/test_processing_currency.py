from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock

import requests
from django.test import TestCase
from django.utils import timezone

from website.models.processing_costs import ProcessingCurrencyQuote
from website.processing_costs.currency import refresh_currency_quote
from website.templatetags.processing_currency import brl_reference


class CurrencyQuoteTests(TestCase):
    def test_ptax_updates_quote_and_preserves_decimal_precision(self):
        now = timezone.localtime(timezone.now())
        entries = [
            {'dataHoraCotacao': (now - timedelta(days=2)).replace(tzinfo=None).isoformat(), 'cotacaoVenda': Decimal('5.1234')},
            {'dataHoraCotacao': (now - timedelta(days=1)).replace(tzinfo=None).isoformat(), 'cotacaoVenda': Decimal('5.4321')},
        ]
        response = Mock()
        response.json.return_value = {'value': entries}
        session = Mock()
        session.get.return_value = response
        refresh_currency_quote(session=session)
        quote = ProcessingCurrencyQuote.objects.get(currency='USD')
        self.assertEqual(quote.brl_per_usd, Decimal('5.4321'))
        self.assertEqual(brl_reference(Decimal('0.0001'), quote), Decimal('0.0005'))
        self.assertIsNone(brl_reference(None, quote))
        refresh_currency_quote(session=session)
        session.get.assert_called_once()

    def test_failure_keeps_previous_quote(self):
        old = timezone.now() - timedelta(days=2)
        quote = ProcessingCurrencyQuote.objects.create(currency='USD', brl_per_usd=Decimal('5.2'),
                                                        quoted_at=old, checked_at=old)
        session = Mock()
        session.get.side_effect = requests.Timeout()
        refresh_currency_quote(session=session)
        quote.refresh_from_db()
        self.assertEqual(quote.brl_per_usd, Decimal('5.2'))
        self.assertEqual(quote.checked_at, old)
