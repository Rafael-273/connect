"""Keep stock search available during a shared cache outage."""
import logging
import time

from django.core.cache import caches
from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError

logger = logging.getLogger(__name__)


class StockCache:
    retry_seconds = 15

    def __init__(self):
        self.retry_at = 0

    def _call(self, method, *args):
        now = time.monotonic()
        if now >= self.retry_at:
            try:
                return getattr(caches['stock_media'], method)(*args)
            except (RedisConnectionError, RedisTimeoutError) as error:
                if now >= self.retry_at:
                    logger.warning('stock_media_cache_unavailable using_local_cache error=%s', type(error).__name__)
                self.retry_at = now + self.retry_seconds
        return getattr(caches['stock_media_fallback'], method)(*args)

    def get(self, key):
        value = self._call('get', key)
        if value is None and (key.startswith('stock-cursor:') or ':preview:' in key):
            # Keep results already shown to the user usable on this worker
            # after the shared cache recovers.
            return caches['stock_media_fallback'].get(key)
        return value

    def add(self, key, value, timeout):
        return self._call('add', key, value, timeout)

    def set(self, key, value, timeout):
        return self._call('set', key, value, timeout)

    def set_many(self, values, timeout):
        return self._call('set_many', values, timeout)

    def delete(self, key):
        caches['stock_media_fallback'].delete(key)
        return self._call('delete', key)

    def clear(self):
        caches['stock_media_fallback'].clear()
        return self._call('clear')


_cache = StockCache()


def stock_cache():
    return _cache
