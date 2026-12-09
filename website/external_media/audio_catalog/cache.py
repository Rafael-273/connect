"""Best-effort cache for catalog searches when the shared Redis is unavailable."""
import logging

from django.core.cache import caches
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)


class CatalogCache:
    def __init__(self):
        self.shared = caches['stock_media']
        self.local = caches['default']

    def get(self, key):
        try:
            value = self.shared.get(key)
        except (RedisError, OSError):
            logger.warning('Cache compartilhado do catálogo indisponível.', exc_info=True)
            value = None
        return self.local.get(key) if value is None else value

    def set(self, key, value, timeout):
        self.local.set(key, value, timeout)
        try:
            self.shared.set(key, value, timeout)
        except (RedisError, OSError):
            logger.warning('Cache compartilhado do catálogo indisponível.', exc_info=True)

    def add(self, key, value, timeout):
        try:
            return self.shared.add(key, value, timeout)
        except (RedisError, OSError):
            logger.warning('Cache compartilhado do catálogo indisponível.', exc_info=True)
            return self.local.add(key, value, timeout)

    def delete(self, key):
        self.local.delete(key)
        try:
            self.shared.delete(key)
        except (RedisError, OSError):
            logger.warning('Cache compartilhado do catálogo indisponível.', exc_info=True)
