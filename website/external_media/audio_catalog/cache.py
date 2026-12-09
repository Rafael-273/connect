"""Cache de buscas do catálogo com contingência para falhas no Redis."""
import logging
import threading
import time

from django.core.cache import caches
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)
_retry_at = 0.0
_retry_lock = threading.Lock()
_RETRY_SECONDS = 30


class CatalogCache:
    def __init__(self):
        self.shared = caches['stock_media']
        self.local = caches['default']

    def _shared_call(self, operation, *args):
        global _retry_at
        if time.monotonic() < _retry_at:
            return False, None
        try:
            result = getattr(self.shared, operation)(*args)
        except (RedisError, OSError) as error:
            with _retry_lock:
                if time.monotonic() >= _retry_at:
                    _retry_at = time.monotonic() + _RETRY_SECONDS
                    logger.warning(
                        'Cache compartilhado do catálogo indisponível; usando cache local por %s segundos (%s).',
                        _RETRY_SECONDS, type(error).__name__,
                    )
            return False, None
        return True, result

    def get(self, key):
        available, value = self._shared_call('get', key)
        return self.local.get(key) if not available or value is None else value

    def set(self, key, value, timeout):
        self.local.set(key, value, timeout)
        self._shared_call('set', key, value, timeout)

    def add(self, key, value, timeout):
        available, result = self._shared_call('add', key, value, timeout)
        return result if available else self.local.add(key, value, timeout)

    def delete(self, key):
        self.local.delete(key)
        self._shared_call('delete', key)
