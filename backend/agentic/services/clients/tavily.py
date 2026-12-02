import asyncio
import ipaddress
import time
from collections import OrderedDict
from urllib.parse import urlparse

import httpx

from agentic.memory.cache import cache_key
from agentic.observability import annotate, observed, span

# Redis (L2) giữ kết quả web lâu hơn bộ đệm trong tiến trình (L1) và dùng chung giữa các tiến trình, qua lần reload.
SEARCH_TTL_SECONDS = 24 * 3600
EXTRACT_TTL_SECONDS = 24 * 3600


def public_url(url):
    try:
        parsed = urlparse(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            return False
        host = parsed.hostname.lower()
        if (
            host == "localhost"
            or host.endswith((".local", ".internal", ".localhost"))
            or "." not in host
        ):
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return True
    except ValueError:
        return False


class TavilyUnavailable(Exception):
    pass


class TavilyClient:
    def __init__(self, key="", transport=None, cache=None):
        self.key = key or ""
        self.shared = cache
        headers = {"Authorization": "Bearer " + self.key} if self.key else {}
        self.http = httpx.AsyncClient(
            base_url="https://api.tavily.com", timeout=12, transport=transport, headers=headers
        )
        self.cache = OrderedDict()

    def _remember(self, key, rows, seconds):
        self.cache[key] = (time.monotonic() + seconds, rows)
        self.cache.move_to_end(key)
        while len(self.cache) > 128:
            self.cache.popitem(last=False)

    async def _cached(self, key):
        """Cache-aside hai tầng: L1 trong tiến trình rồi L2 Redis; L2 hit được nạp lại vào L1."""
        cached = self.cache.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        if self.shared is not None:
            rows = await self.shared.get("tavily", cache_key(key))
            if rows is not None:
                self._remember(key, rows, 300)
                return rows
        return None

    async def _store(self, key, rows, seconds):
        self._remember(key, rows, min(seconds, 300))
        if self.shared is not None:
            await self.shared.set("tavily", cache_key(key), rows, seconds)

    async def close(self):
        await self.http.aclose()

    @observed("tavily.request", "tool", capture=("path",), output=False)
    async def _post(self, path, body, reserve=None, timeout=None):
        if not self.key:
            raise TavilyUnavailable("Tavily is not configured")
        for attempt in range(2):
            if reserve:
                if path == "/search":
                    await reserve("search")
                await reserve("web")
            try:
                with span("tavily.http_attempt", "tool", attempt=attempt + 1) as run:
                    response = await self.http.post(
                        path, json=body, **({"timeout": timeout} if timeout else {})
                    )
                    if run:
                        run.add_metadata(
                            {"http_status": response.status_code, "attempt": attempt + 1}
                        )
                        if response.is_error:
                            run.error = f"HTTP{response.status_code}"
                if response.status_code in {429, 500, 502, 503, 504} and attempt == 0:
                    await asyncio.sleep(0.2)
                    continue
                response.raise_for_status()
                return response.json()
            except (httpx.TimeoutException, httpx.TransportError):
                if attempt:
                    raise
                await asyncio.sleep(0.2)

    @observed("tavily.search", "tool", capture=("query", "depth", "domains"), output=True)
    async def search(self, query, *, reserve=None, depth="advanced", domains=None):
        key = ("search", " ".join(query.casefold().split()), depth, tuple(domains or []))
        cached = await self._cached(key)
        if cached is not None:
            annotate(cache_hit=True, result_count=len(cached))
            return [dict(r) for r in cached]
        annotate(cache_hit=False)
        body = {
            "query": query,
            "max_results": 6,
            "search_depth": depth,
            "include_raw_content": False,
        }
        if domains:
            body["include_domains"] = domains
        data = await self._post("/search", body, reserve)
        rows = [
            {
                "url": r["url"],
                "title": str(r.get("title", ""))[:500],
                "content": str(r.get("content", ""))[:18000],
            }
            for r in data.get("results", [])
            if public_url(r.get("url", ""))
        ][:6]
        await self._store(key, rows, SEARCH_TTL_SECONDS)
        annotate(result_count=len(rows))
        return [dict(r) for r in rows]

    @observed("tavily.search_images", "tool", capture=("query",), output=False)
    async def search_images(self, query, *, reserve=None, limit=4):
        """Ảnh minh hoạ cho tên thực phẩm/bài tập công khai; là ứng viên hiển thị, không bao giờ là bằng chứng."""
        key = ("images", " ".join(query.casefold().split()))
        cached = await self._cached(key)
        if cached is not None:
            annotate(cache_hit=True, result_count=len(cached))
            return [dict(r) for r in cached]
        annotate(cache_hit=False)
        body = {
            "query": query,
            "max_results": 1,
            "search_depth": "basic",
            "include_images": True,
            "include_image_descriptions": True,
        }
        # Tìm ảnh có mô tả chậm hơn tìm văn bản.
        data = await self._post("/search", body, reserve, timeout=25)
        rows = []
        for image in data.get("images", []):
            url, description = (
                (image.get("url"), image.get("description"))
                if isinstance(image, dict)
                else (image, None)
            )
            if (
                isinstance(url, str)
                and url.startswith("https://")
                and public_url(url)
                and len(url) <= 2048
            ):
                rows.append({"url": url, "description": str(description or "")[:300]})
        rows = list({r["url"]: r for r in rows}.values())[:limit]
        # Câu trả lời rỗng ở phía nguồn hay chập chờn: thử lại sớm thay vì ghim chúng một giờ.
        await self._store(key, rows, 3600 if rows else 60)
        annotate(result_count=len(rows))
        return [dict(r) for r in rows]

    @observed("tavily.extract", "tool", capture=("urls",), output=True)
    async def extract(self, urls, *, reserve=None):
        urls = list(dict.fromkeys(u for u in urls if public_url(u)))[:3]
        if not urls:
            return []
        # Cache theo từng URL: chỉ gọi (và chỉ trừ ngân sách web) cho các trang chưa có trong Redis.
        keys = [cache_key(("extract", url)) for url in urls]
        cached = await self.shared.get_many("tavily", keys) if self.shared is not None else [None] * len(urls)
        found = {url: row for url, row in zip(urls, cached) if row is not None}
        missing = [url for url in urls if url not in found]
        if missing:
            data = await self._post(
                "/extract", {"urls": missing, "extract_depth": "advanced", "format": "text"}, reserve
            )
            # failed_results không phải bằng chứng, kể cả khi toàn bộ lời gọi HTTP trả 200.
            for r in data.get("results", []):
                if r.get("url") in missing:
                    found[r["url"]] = {"url": r["url"], "raw_content": str(r.get("raw_content", ""))[:18000]}
                    if self.shared is not None:
                        await self.shared.set(
                            "tavily", cache_key(("extract", r["url"])), found[r["url"]], EXTRACT_TTL_SECONDS
                        )
        return [found[url] for url in urls if url in found]
