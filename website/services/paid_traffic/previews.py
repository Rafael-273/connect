from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlsplit

from django.conf import settings

from .meta import MetaError, minor_units


class PreviewFrame(HTMLParser):
    def __init__(self):
        super().__init__()
        self.source = None

    def handle_starttag(self, tag, attrs):
        if tag != 'iframe' or self.source is not None:
            return
        value = dict(attrs).get('src') or ''
        try:
            url = urlsplit(value)
            if (url.scheme == 'https' and url.netloc == 'www.facebook.com'
                    and url.path == '/ads/api/preview_iframe.php'
                    and not {'access_token', 'appsecret_proof'}.intersection(
                        key.casefold() for key, _ in parse_qsl(url.query))
                    and not (settings.PAID_META_TOKEN and settings.PAID_META_TOKEN in value)):
                self.source = value
        except ValueError:
            return


def preview_url(client, ad_id, instagram=False):
    format_name = 'INSTAGRAM_STANDARD' if instagram else 'MOBILE_FEED_STANDARD'
    rows = client.get(f'{ad_id}/previews', ad_format=format_name).get('data', [])
    for row in rows:
        parser = PreviewFrame()
        parser.feed(row.get('body', ''))
        if parser.source:
            return parser.source
    raise MetaError('A Meta não disponibilizou uma prévia para este anúncio.')


def audience_estimate(client, group_id):
    rows = client.get(f'{group_id}/delivery_estimate',
                      fields='estimate_ready,estimate_mau_lower_bound,estimate_mau_upper_bound').get('data', [])
    for row in rows:
        lower = minor_units(row.get('estimate_mau_lower_bound'))
        upper = minor_units(row.get('estimate_mau_upper_bound'))
        if row.get('estimate_ready') is True and 0 < lower <= upper:
            return lower, upper
    return None
