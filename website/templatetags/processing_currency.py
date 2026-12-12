from decimal import Decimal, ROUND_HALF_UP

from django import template

register = template.Library()


@register.filter
def brl_reference(amount, quote):
    if amount is None or quote is None:
        return None
    value = amount * quote.brl_per_usd
    precision = Decimal('0.0001') if 0 < abs(value) < Decimal('0.01') else Decimal('0.01')
    return value.quantize(precision, rounding=ROUND_HALF_UP)
