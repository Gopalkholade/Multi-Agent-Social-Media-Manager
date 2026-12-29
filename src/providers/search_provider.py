"""Search provider adapters: LEAN (DuckDuckGo + RSS + HN/Reddit) vs PRO/STUDIO (Tavily/Firecrawl)."""
from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import feedparser
import httpcore
import httpx
from duckduckgo_search import DDGS


def _public_url_destination(url: str) -> tuple[str, int, list[str]] | None:
    try:
        parsed = urlparse(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
        host = parsed.hostname.lower()
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
            return None
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = sorted({info[4][0] for info in infos})
        if not addresses:
            return None
        for ip_str in addresses:
            ip = ipaddress.ip_address(ip_str)
            if not ip.is_global:
                return None
        normalized_host = host.encode("idna").decode("ascii").lower()
        return normalized_host, port, addresses
    except (OSError, UnicodeError, ValueError):
        return None


def is_safe_public_url(url: str) -> bool:
    """Block SSRF to non-public addresses and hostnames that do not resolve publicly."""
    return _public_url_destination(url) is not None


class _PinnedDNSBackend(httpcore.SyncBackend):
    def __init__(self, hostname: str, addresses: list[str]) -> None:
        self._hostname = hostname
        self._addresses = addresses

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ):
        normalized_host = host.decode("ascii").lower() if isinstance(host, bytes) else host.lower()
        if normalized_host != self._hostname:
            raise OSError("Connection host differs from the validated RSS hostname.")

        last_error: OSError | None = None
        for address in self._addresses:
            try:
                return super().connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except OSError as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise OSError("No validated public address is available.")


class _CoreResponseStream(httpx.SyncByteStream):
    def __init__(self, stream) -> None:
        self._stream = stream

    def __iter__(self):
        yield from self._stream

    def close(self) -> None:
        self._stream.close()


class _PinnedHTTPTransport(httpx.BaseTransport):
    def __init__(self, hostname: str, addresses: list[str]) -> None:
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl.create_default_context(),
            network_backend=_PinnedDNSBackend(hostname, addresses),
            retries=0,
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        response = self._pool.handle_request(core_request)
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_CoreResponseStream(response.stream),
            extensions=response.extensions,
            request=request,
        )

    def close(self) -> None:
        self._pool.close()


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str
    source_type: str = "web"


class SearchProvider(ABC):
    @abstractmethod
    async def search(
        self,
        query: str,
        *,
        max_results: int = 8,
        rss_feeds: list[str] | None = None,
    ) -> list[SearchResult]:
        raise NotImplementedError


def _ddgs_text_sync(query: str, max_results: int) -> list[SearchResult]:
    results: list[SearchResult] = []
    try:
        with DDGS() as ddgs:
            for item in ddgs.text(query, max_results=max_results):
                url = item.get("href") or item.get("url") or ""
                if url.startswith("http"):
                    results.append(
                        SearchResult(
                            title=item.get("title", ""),
                            url=url,
                            snippet=item.get("body", ""),
                            source_type="duckduckgo",
                        )
                    )
    except Exception:
        pass
    return results


def fetch_pinned_public_bytes_sync(
    url: str,
    *,
    max_bytes: int,
    timeout: float = 12.0,
    destination_fn: Any = None,
    client_factory: Any = None,
) -> tuple[bytes, str] | None:
    """Validate public target IP, disable redirects, pin DNS, and stream up to max_bytes."""
    resolve_dest = destination_fn or _public_url_destination
    destination = resolve_dest(url)
    if destination is None:
        return None
    hostname, _, addresses = destination
    try:
        client = (
            client_factory(hostname, addresses)
            if client_factory is not None
            else httpx.Client(
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
                transport=_PinnedHTTPTransport(hostname, addresses),
            )
        )
        with client:
            with client.stream("GET", url) as response:
                if response.status_code != 200:
                    return None
                content_type = response.headers.get("Content-Type", "")
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > max_bytes:
                        return None
        return bytes(content), content_type
    except Exception:
        return None


def _parse_rss_sync(feed_url: str) -> list[SearchResult]:
    results: list[SearchResult] = []
    fetched = fetch_pinned_public_bytes_sync(
        feed_url,
        max_bytes=2 * 1024 * 1024,
        timeout=10.0,
    )
    if fetched is None:
        return results
    raw_bytes, _content_type = fetched
    try:
        parsed = feedparser.parse(raw_bytes)
        for entry in parsed.entries[:3]:
            link = getattr(entry, "link", "")
            if link.startswith("http"):
                results.append(
                    SearchResult(
                        title=getattr(entry, "title", ""),
                        url=link,
                        snippet=getattr(entry, "summary", "")[:500],
                        source_type="rss",
                    )
                )
    except Exception:
        pass
    return results


async def _fetch_hn_results(query: str) -> list[SearchResult]:
    results: list[SearchResult] = []
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                "https://hn.algolia.com/api/v1/search",
                params={"query": query, "tags": "story", "hitsPerPage": 3},
            )
            if resp.status_code == 200:
                for hit in resp.json().get("hits", []):
                    url = hit.get("url") or (
                        f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
                        if hit.get("objectID")
                        else ""
                    )
                    if url.startswith("http"):
                        results.append(
                            SearchResult(
                                title=hit.get("title", ""),
                                url=url,
                                snippet=hit.get("story_text") or hit.get("title", ""),
                                source_type="hackernews",
                            )
                        )
    except Exception:
        pass
    return results


class DuckDuckGoAdapter(SearchProvider):
    """LEAN tier zero-cost search via DuckDuckGo, RSS feeds, and HackerNews JSON API."""

    async def search(
        self,
        query: str,
        *,
        max_results: int = 8,
        rss_feeds: list[str] | None = None,
    ) -> list[SearchResult]:
        tasks: list[Any] = [
            asyncio.to_thread(_ddgs_text_sync, query, max_results),
            _fetch_hn_results(query),
        ]
        for feed_url in rss_feeds or []:
            tasks.append(asyncio.to_thread(_parse_rss_sync, feed_url))

        batches = await asyncio.gather(*tasks)
        results: list[SearchResult] = []
        for batch in batches:
            results.extend(batch)
        return results[:max_results]


class TavilySearchAdapter(SearchProvider):
    """PRO tier deep search with clean LLM-ready citations via Tavily."""

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    async def search(
        self,
        query: str,
        *,
        max_results: int = 8,
        rss_feeds: list[str] | None = None,
    ) -> list[SearchResult]:
        if not self.api_key:
            return await DuckDuckGoAdapter().search(query, max_results=max_results, rss_feeds=rss_feeds)

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": self.api_key,
                    "query": query,
                    "search_depth": "advanced",
                    "max_results": max_results,
                },
            )
            resp.raise_for_status()
            data = resp.json()

        results: list[SearchResult] = []
        for item in data.get("results", []):
            url = item.get("url", "")
            if url.startswith("http"):
                results.append(
                    SearchResult(
                        title=item.get("title", ""),
                        url=url,
                        snippet=item.get("content", ""),
                        source_type="tavily",
                    )
                )
        return results


class FirecrawlAdapter(SearchProvider):
    """STUDIO tier search + deep page extraction via Firecrawl (falling back to Tavily)."""

    def __init__(self, firecrawl_api_key: str, tavily_api_key: str = "") -> None:
        self.firecrawl_api_key = firecrawl_api_key
        self.tavily = TavilySearchAdapter(tavily_api_key)

    async def search(
        self,
        query: str,
        *,
        max_results: int = 8,
        rss_feeds: list[str] | None = None,
    ) -> list[SearchResult]:
        if not self.firecrawl_api_key:
            return await self.tavily.search(query, max_results=max_results, rss_feeds=rss_feeds)

        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                "https://api.firecrawl.dev/v1/search",
                headers={"Authorization": f"Bearer {self.firecrawl_api_key}"},
                json={"query": query, "limit": max_results},
            )
            resp.raise_for_status()
            payload: dict[str, Any] = resp.json()

        results: list[SearchResult] = []
        for item in payload.get("data", []):
            url = item.get("url", "")
            if url.startswith("http"):
                results.append(
                    SearchResult(
                        title=item.get("title", ""),
                        url=url,
                        snippet=item.get("markdown", item.get("description", ""))[:1000],
                        source_type="firecrawl",
                    )
                )
        return results or await self.tavily.search(query, max_results=max_results, rss_feeds=rss_feeds)
