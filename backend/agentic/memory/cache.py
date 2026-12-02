"""Cache-aside trên Redis cho kết quả công khai đắt: bằng chứng research và lời gọi Tavily.

Bên gọi đọc cache trước; khi miss thì tự gọi nguồn thật rồi ghi lại. Chỉ cache dữ liệu không thuộc người dùng nào
(truy vấn đã qua public_queries, tài liệu công khai), nên các người dùng dùng chung được. Mọi lệnh bị giới hạn bởi
REDIS_TIMEOUT_MS và không bao giờ ném lỗi: Redis lỗi hay chậm thì lượt chạy đi đường thường như chưa có cache.
"""

import asyncio
import json
import logging
from hashlib import sha256
from time import monotonic

from redis.asyncio import Redis

from agentic.configs.settings import AgentSettings
from agentic.observability import annotate
from agentic.observability import metrics as ops

logger = logging.getLogger(__name__)

BREAKER_SECONDS = 5


def cache_key(parts):
    # Băm toàn bộ thành phần: khoá Redis không chứa văn bản truy vấn.
    return sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


class AgentCache:
    def __init__(self, redis, settings: AgentSettings):
        self.redis = redis
        self.prefix = settings.REDIS_KEY_PREFIX + ":cache:v1"
        self.timeout = settings.REDIS_TIMEOUT_MS / 1000
        self._down_until = 0.0

    @classmethod
    def connect(cls, settings: AgentSettings):
        redis = Redis.from_url(
            settings.REDIS_URL.get_secret_value(),
            decode_responses=True,
            socket_timeout=2,
            socket_connect_timeout=1,
            health_check_interval=30,
            max_connections=50,
        )
        return cls(redis, settings)

    async def _guard(self, layer, call):
        if monotonic() < self._down_until:
            return None, "error"
        try:
            async with asyncio.timeout(self.timeout):
                return await call(), None
        except Exception as exc:
            self._down_until = monotonic() + BREAKER_SECONDS
            # Nội dung exception có thể lặp lại khoá hoặc payload; chỉ ghi tên lớp.
            logger.warning("agent_cache_failed layer=%s error_type=%s", layer, type(exc).__name__)
            return None, "error"

    def _name(self, layer, key):
        return f"{self.prefix}:{layer}:{key}"

    async def get_many(self, layer, keys):
        """Giá trị đã giải mã theo thứ tự khoá; None ở khoá miss (hoặc mọi khoá khi Redis lỗi)."""
        if not keys:
            return []
        raw, error = await self._guard(layer, lambda: self.redis.mget([self._name(layer, k) for k in keys]))
        values = [json.loads(v) if v else None for v in (raw or [None] * len(keys))]
        for value in values:
            ops.incr("agent_cache_requests_total", layer=layer, result=error or ("hit" if value is not None else "miss"))
        annotate(cache_layer=layer, cache_hit=all(v is not None for v in values))
        return values

    async def get(self, layer, key):
        return (await self.get_many(layer, [key]))[0]

    async def set(self, layer, key, value, ttl):
        try:
            payload = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return False  # giá trị không tuần tự hoá được thì chỉ là không cache
        _, error = await self._guard(layer, lambda: self.redis.set(self._name(layer, key), payload, ex=int(ttl)))
        return error is None

    async def health(self):
        ok, _ = await self._guard("ping", self.redis.ping)
        return {"status": "ok" if ok else "unavailable"}

    async def close(self):
        await self.redis.aclose()
