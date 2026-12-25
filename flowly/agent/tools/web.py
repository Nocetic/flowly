"""Web tools: web_search and web_fetch."""

import asyncio
import html
import inspect
import ipaddress
import json
import os
import re
import socket
from typing import Any
from urllib.parse import urlparse

import httpcore
import httpx
from httpx._utils import get_environment_proxies
from loguru import logger

from flowly.agent.tools.base import Tool

# Shared constants
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7_2) AppleWebKit/537.36"

# ---------------------------------------------------------------------------
# SSRF protection — block requests to private/internal networks
# ---------------------------------------------------------------------------

_BLOCKED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),          # "This host": connects to loopback
    ipaddress.ip_network("100.64.0.0/10"),      # Carrier and overlay networks (and a cloud's metadata)
    ipaddress.ip_network("224.0.0.0/4"),        # Multicast
    ipaddress.ip_network("240.0.0.0/4"),        # Reserved, broadcast
    ipaddress.ip_network("::/128"),             # IPv6 "this host"
    ipaddress.ip_network("ff00::/8"),           # IPv6 multicast
    ipaddress.ip_network("127.0.0.0/8"),       # Loopback
    ipaddress.ip_network("10.0.0.0/8"),         # Private class A
    ipaddress.ip_network("172.16.0.0/12"),      # Private class B
    ipaddress.ip_network("192.168.0.0/16"),     # Private class C
    ipaddress.ip_network("169.254.0.0/16"),     # Link-local / AWS IMDS
    ipaddress.ip_network("::1/128"),            # IPv6 loopback
    ipaddress.ip_network("fc00::/7"),           # IPv6 unique local
    ipaddress.ip_network("fe80::/10"),          # IPv6 link-local
]

_BLOCKED_HOSTS = frozenset({
    "metadata.google.internal",     # GCP metadata
    "metadata.digitalocean.com",    # DigitalOcean metadata
    "100.100.100.200",              # Alibaba Cloud metadata
})


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _blocked_network(raw: str) -> Any:
    """The private network ``raw`` is an address in; ``None`` for a public one.

    An IPv4 address also comes written inside an IPv6 one, and the system
    connects to it just the same, so it is judged as the address it is.
    """
    try:
        ip = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return None
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour
        if inner is None and ip in _NAT64:
            inner = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        ip = inner or ip
    return next((network for network in _BLOCKED_NETWORKS if ip.version == network.version and ip in network), None)


def _validate_url(url: str) -> tuple[bool, str]:
    """Validate a URL against SSRF threats."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False, "Could not parse URL"

    if parsed.scheme not in ("http", "https"):
        return False, f"Scheme '{parsed.scheme}' not allowed (only http/https)"

    host = parsed.hostname or ""
    if not host:
        return False, "Empty hostname"

    if host in _BLOCKED_HOSTS:
        return False, f"Host '{host}' is blocked (cloud metadata endpoint)"

    if host.rstrip(".") == "localhost" or host.rstrip(".").endswith(".localhost"):
        return False, "Localhost access is blocked"

    network = _blocked_network(host)
    if network is not None:
        return False, f"IP {host} is in blocked private range {network}"

    return True, ""


_MAX_REDIRECTS = 5
_MAX_CHARS = 200_000
_MAX_PAGE_BYTES = 10 * 1024 * 1024
#: One page, redirects included. The client's own timeout is per read, so a
#: page that trickles would otherwise hold the turn for as long as it likes.
_PAGE_SECONDS = 60


class _CheckedConnections(httpcore.AsyncNetworkBackend):
    """Connects to the address that was checked, not to the name again.

    Checking a name and then letting the client look it up a second time let
    a name answer with a public address first and this computer's own after.
    """

    def __init__(self) -> None:
        self._real = httpcore.AnyIOBackend()

    async def connect_tcp(self, host: str, port: int, **options: Any) -> Any:
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(str(entry[4][0]) for entry in found))
        if not addresses:
            raise httpcore.ConnectError(f"'{host}' has no address")
        if any(_blocked_network(address) is not None for address in addresses):
            raise ValueError(f"'{host}' leads to a private address")
        for index, address in enumerate(addresses):
            try:
                return await self._real.connect_tcp(address, port, **options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                if index == len(addresses) - 1:
                    raise

    async def connect_unix_socket(self, path: str, **options: Any) -> Any:
        raise ValueError("Not a web address")

    async def sleep(self, seconds: float) -> None:
        await self._real.sleep(seconds)


def _web_client() -> httpx.AsyncClient:
    """The client pages are read with. Behind a proxy it is the proxy that
    looks names up, so there is no address here to hold it to."""
    direct = httpx.AsyncHTTPTransport()
    direct._pool._network_backend = _CheckedConnections()
    # Only what the environment sends through a proxy goes there; the other
    # scheme, and a host it excepts (``None``), stay on the checked connection.
    return httpx.AsyncClient(transport=direct, mounts={
        pattern: proxy and httpx.AsyncHTTPTransport(proxy=proxy)
        for pattern, proxy in get_environment_proxies().items()
    })


async def _validate_destination(url: str) -> tuple[bool, str]:
    """``_validate_url``, and that the name does not lead into this network.

    A public name can point at a private address; checking only how the URL is
    written let it through. A name that does not resolve here is left to the
    request itself (a proxy may be what resolves it).
    """
    allowed, reason = _validate_url(url)
    if not allowed:
        return allowed, reason
    host = urlparse(url).hostname or ""
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, None)
    except OSError:
        return True, ""
    if any(_blocked_network(str(entry[4][0])) is not None for entry in found):
        return False, f"'{host}' leads to a private address"
    return True, ""


async def _get_page(client: httpx.AsyncClient, url: str) -> httpx.Response:
    try:
        async with asyncio.timeout(_PAGE_SECONDS):
            return await _read_page(client, url)
    except TimeoutError as exc:
        raise ValueError(f"The page took longer than {_PAGE_SECONDS} seconds") from exc


async def _read_page(client: httpx.AsyncClient, url: str) -> httpx.Response:
    """GET ``url``, checking every place it is sent on to before going there.

    Following redirects blindly undid the check on the first address: any page
    could answer "go to 127.0.0.1". The body is read up to a bound, so a page
    without an end does not fill the memory.
    """
    for _hop in range(_MAX_REDIRECTS + 1):
        allowed, reason = await _validate_destination(url)
        if not allowed:
            raise ValueError(reason)
        async with client.stream(
            "GET", url, headers={"User-Agent": USER_AGENT}, follow_redirects=False, timeout=30.0,
        ) as response:
            if response.is_redirect and response.headers.get("location"):
                url = str(response.url.join(response.headers["location"]))
                continue
            response.raise_for_status()
            body = bytearray()
            cut = False
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > _MAX_PAGE_BYTES:
                    cut = True
                    break
            headers = {
                name: value for name, value in response.headers.items()
                if name.lower() not in {"content-encoding", "content-length", "transfer-encoding"}
            }
            return httpx.Response(
                response.status_code, headers=headers, content=bytes(body[:_MAX_PAGE_BYTES]),
                request=response.request, extensions={"cut": cut},
            )
    raise ValueError("Too many redirects")


def _strip_tags(text: str) -> str:
    """Remove HTML tags and decode entities."""
    text = re.sub(r'<script[\s\S]*?</script>', '', text, flags=re.I)
    text = re.sub(r'<style[\s\S]*?</style>', '', text, flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    return html.unescape(text).strip()


def _normalize(text: str) -> str:
    """Normalize whitespace."""
    text = re.sub(r'[ \t]+', ' ', text)
    return re.sub(r'\n{3,}', '\n\n', text).strip()


# ---------------------------------------------------------------------------
# Query-focused passage extraction
# ---------------------------------------------------------------------------

def _split_into_passages(text: str, min_len: int = 80) -> list[str]:
    """Split text into passages by double newlines or markdown headers."""
    # Split on double newlines, markdown headers, or long single newlines
    raw = re.split(r'\n{2,}|(?=^#{1,6}\s)', text, flags=re.MULTILINE)
    passages = []
    for chunk in raw:
        chunk = chunk.strip()
        if len(chunk) >= min_len:
            passages.append(chunk)
        elif passages:
            # Merge short chunks with previous
            passages[-1] += "\n" + chunk
    return passages or [text]


def _score_passage(passage: str, query_terms: set[str]) -> float:
    """Score a passage by keyword overlap with search query."""
    words = set(re.findall(r'\w{3,}', passage.lower()))
    if not words or not query_terms:
        return 0.0
    overlap = len(words & query_terms)
    # Boost exact phrase matches
    passage_lower = passage.lower()
    phrase_bonus = sum(1.5 for term in query_terms if term in passage_lower)
    return overlap + phrase_bonus


def _extract_relevant_passages(
    text: str,
    query: str,
    max_chars: int = 5000,
) -> str:
    """Extract the most query-relevant passages within a character budget.

    Instead of naively truncating from the start, this scores each
    paragraph/section by keyword overlap with the query and assembles
    the top-scoring passages up to the budget.
    """
    if len(text) <= max_chars:
        return text

    query_terms = set(re.findall(r'\w{3,}', query.lower()))
    passages = _split_into_passages(text)

    # Score each passage
    scored = [(p, _score_passage(p, query_terms)) for p in passages]
    # Sort by score descending, but keep positional order for ties
    scored.sort(key=lambda x: -x[1])

    # Assemble top passages within budget
    selected: list[tuple[int, str]] = []
    remaining = max_chars
    for passage, score in scored:
        if remaining <= 0:
            break
        if len(passage) <= remaining:
            # Track original position for ordering
            idx = passages.index(passage)
            selected.append((idx, passage))
            remaining -= len(passage) + 2  # +2 for separator
        elif remaining > 200:
            # Partial inclusion of high-scoring passage
            idx = passages.index(passage)
            selected.append((idx, passage[:remaining]))
            remaining = 0

    # Re-order by original position for coherent reading
    selected.sort(key=lambda x: x[0])

    result = "\n\n".join(text for _, text in selected)
    if len(result) < len(text):
        result += f"\n\n[... {len(text) - len(result)} chars of lower-relevance content omitted]"
    return result


# ---------------------------------------------------------------------------
# WebSearchTool
# ---------------------------------------------------------------------------

class WebSearchTool(Tool):
    """Search the web using Brave Search API (direct or via Flowly proxy)."""

    effect = "read"

    name = "web_search"
    description = "Search the web. Returns titles, URLs, snippets, and enriched metadata."
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query"},
            "count": {"type": "integer", "description": "Results (1-10)", "minimum": 1, "maximum": 10}
        },
        "required": ["query"]
    }

    def __init__(
        self,
        api_key: str | None = None,
        max_results: int = 5,
        proxy_url: str | None = None,
        server_id: str | None = None,
        auth_token: str | None = None,
        enabled: bool = True,
        account_key: str | None = None,
    ):
        self.api_key = api_key or os.environ.get("BRAVE_API_KEY", "")
        self.max_results = max_results
        # The Flowly account key (``flw_…``): the proxy's credential on a Mac
        # signed in through the app and on a cloud computer, which have no
        # relay creds. See ``web_providers/brave.py``.
        key = (account_key or "").strip()
        self._account_key = key if key.startswith("flw_") else ""
        self._proxy_url = proxy_url
        self._server_id = server_id
        self._auth_token = auth_token
        self._enabled = enabled

        # When the account relay creds are present (a logged-in bot) but no
        # explicit proxy URL was configured, fall back to the canonical Flowly
        # search proxy. The ``proxy_url`` config field is never auto-populated
        # by login — only the relay creds (server_id/auth_token) are — so
        # without this backfill the proxy path silently never activates even
        # though the account is registered. Mirrors the relay_url canonical
        # backfill in ``account/relay_config.py``. (A self-host who set a
        # custom proxy_url keeps it; an own BRAVE_API_KEY still wins in
        # ``execute`` since the direct path is checked first.)
        if not self._proxy_url and ((self._server_id and self._auth_token) or self._account_key):
            base = os.environ.get("FLOWLY_API_BASE", "https://useflowlyapp.com")
            self._proxy_url = base.rstrip("/") + "/api/v1/search"

    def is_available(self) -> bool:
        return bool(self._enabled)

    async def execute(self, query: str, count: int | None = None, **kwargs: Any) -> str:
        from flowly.agent.tools.web_providers import get_active_search_provider

        provider = get_active_search_provider()
        if provider is None:
            # No plugin-registered backend (e.g. the Codex tool server or a
            # subprocess agent that never booted plugin discovery). Fall back
            # to a Brave provider built from this tool's own resolved creds.
            provider = self._fallback_provider()
        if provider is None:
            return "Error: Web search not available. No API key or proxy configured."

        n = count or self.max_results
        try:
            data = await _run_provider_search(provider, query, n)
        except Exception as e:  # noqa: BLE001
            return f"Error: {e}"
        return _format_search_results(query, data)

    def _fallback_provider(self) -> Any:
        """Build a Brave provider from this tool's own resolved creds."""
        from flowly.agent.tools.web_providers.brave import BraveWebSearchProvider

        if not (
            self.api_key
            or (self._proxy_url and self._server_id and self._auth_token)
            or (self._proxy_url and self._account_key)
        ):
            return None
        return BraveWebSearchProvider(
            api_key=self.api_key,
            proxy_url=self._proxy_url,
            server_id=self._server_id,
            auth_token=self._auth_token,
            max_results=self.max_results,
            account_key=self._account_key,
        )


async def _run_provider_search(provider: Any, query: str, n: int) -> dict:
    """Call a provider's ``search`` — awaiting it or offloading to a thread.

    Search implementations are sync (network I/O), so run them in a worker
    thread to keep the event loop responsive; a provider that declares an
    async ``search`` is awaited directly.
    """
    if inspect.iscoroutinefunction(provider.search):
        return await provider.search(query, n)
    return await asyncio.to_thread(provider.search, query, n)


def _format_search_results(query: str, data: dict) -> str:
    """Render a provider search envelope to the text the agent reads.

    Handles the generic ``{title, url, description, position}`` rows every
    provider returns plus Brave's enrichments (``extra_snippets``, ``age``,
    ``page_age``, ``language``, ``source``, ``meta_url.hostname``) and the
    optional top-level ``summary`` / ``news`` when present.
    """
    if not data.get("success", True):
        return str(data.get("error") or f"No results for: {query}")

    payload = data.get("data", {}) or {}
    web = payload.get("web", []) or []
    if not web:
        return f"No results for: {query}"

    lines = [f"Results for: {query}\n"]
    if summary := payload.get("summary"):
        lines.append(f"Summary: {summary}\n")

    for i, item in enumerate(web, 1):
        line = f"{i}. {item.get('title', '')}\n   {item.get('url', '')}"
        if desc := item.get("description"):
            line += f"\n   {desc}"
        for snippet in item.get("extra_snippets", []) or []:
            line += f"\n   > {snippet}"
        meta_parts = []
        if age := item.get("age"):
            meta_parts.append(age)
        if page_age := item.get("page_age"):
            meta_parts.append(f"published: {page_age}")
        if lang := item.get("language"):
            meta_parts.append(f"lang: {lang}")
        if source := item.get("source"):
            meta_parts.append(source)
        hostname = (item.get("meta_url") or {}).get("hostname", "")
        if hostname:
            meta_parts.append(hostname)
        if meta_parts:
            line += f"\n   [{' · '.join(meta_parts)}]"
        lines.append(line)

    if news := payload.get("news"):
        lines.append("\nRecent News:")
        for item in news:
            source = item.get("source", "")
            age = item.get("age", "")
            lines.append(
                f"- {item.get('title', '')} ({source}, {age})\n  {item.get('url', '')}"
            )

    return "\n".join(lines)


def _html_to_markdown(html_content: str) -> str:
    """Convert HTML to a lightweight markdown approximation."""
    text = re.sub(r'<a\s+[^>]*href=["\']([^"\']+)["\'][^>]*>([\s\S]*?)</a>',
                  lambda m: f'[{_strip_tags(m[2])}]({m[1]})', html_content, flags=re.I)
    text = re.sub(r'<h([1-6])[^>]*>([\s\S]*?)</h\1>',
                  lambda m: f'\n{"#" * int(m[1])} {_strip_tags(m[2])}\n', text, flags=re.I)
    text = re.sub(r'<li[^>]*>([\s\S]*?)</li>', lambda m: f'\n- {_strip_tags(m[1])}', text, flags=re.I)
    text = re.sub(r'</(p|div|section|article)>', '\n\n', text, flags=re.I)
    text = re.sub(r'<(br|hr)\s*/?>', '\n', text, flags=re.I)
    return _normalize(_strip_tags(text))


async def _fetch_readable(
    url: str,
    query: str | None = None,
    extract_mode: str = "markdown",
    max_chars: int = 50000,
) -> dict[str, Any]:
    """Fetch a URL and return readable content (HTML → markdown/text).

    Shared by ``web_fetch`` and the local extract backend. The caller is
    responsible for SSRF-validating *url* first. Returns a result dict, or
    ``{"error": ..., "url": ...}`` on failure.
    """
    from readability import Document

    try:
        async with _web_client() as client:
            r = await _get_page(client, url)

        ctype = r.headers.get("content-type", "")
        title = ""

        # A page cut at its bound is no longer whole JSON: shown as it is.
        if "application/json" in ctype and not r.extensions.get("cut"):
            text, extractor = json.dumps(r.json(), indent=2), "json"
        elif "text/html" in ctype or r.text[:256].lower().startswith(("<!doctype", "<html")):
            doc = Document(r.text)
            title = doc.title() or ""
            content = _html_to_markdown(doc.summary()) if extract_mode == "markdown" else _strip_tags(doc.summary())
            text = f"# {title}\n\n{content}" if title else content
            extractor = "readability"
        else:
            text, extractor = r.text, "raw"

        original_length = len(text)
        if query and len(text) > max_chars:
            text = _extract_relevant_passages(text, query, max_chars)
            extractor += "+relevance"
        elif len(text) > max_chars:
            text = text[:max_chars]

        return {
            "url": url,
            "finalUrl": str(r.url),
            "status": r.status_code,
            "extractor": extractor,
            "truncated": len(text) < original_length,
            "length": len(text),
            "originalLength": original_length,
            "title": title,
            "text": text,
        }
    except Exception as e:  # noqa: BLE001
        return {"error": str(e), "url": url}


# ---------------------------------------------------------------------------
# WebFetchTool
# ---------------------------------------------------------------------------

class WebFetchTool(Tool):
    """Fetch and extract content from a URL using Readability + query-focused extraction."""

    effect = "read"

    name = "web_fetch"
    description = (
        "Read ONE web page (a single URL) → readable content (markdown/text) "
        "via Readability. Optionally pass a 'query' for relevance-focused "
        "passages. Use this ONLY for a single URL. If you have 2 or more URLs, "
        "do NOT call this repeatedly — use `web_extract` once (it batches them "
        "and uses the configured extract backend, which is better for "
        "JS-heavy / anti-bot pages)."
    )
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "URL to fetch"},
            "query": {"type": "string", "description": "Search query for relevance-based extraction (recommended)"},
            "extractMode": {"type": "string", "enum": ["markdown", "text"], "default": "markdown"},
            "maxChars": {"type": "integer", "minimum": 100}
        },
        "required": ["url"]
    }

    def __init__(self, max_chars: int = 50000):
        self.max_chars = max_chars

    async def execute(self, url: str, query: str | None = None, extractMode: str = "markdown", maxChars: int | None = None, **kwargs: Any) -> str:
        # SSRF protection
        allowed, reason = _validate_url(url)
        if not allowed:
            return json.dumps({"error": reason, "url": url})

        logger.info("web_fetch: {}", url)
        result = await _fetch_readable(
            url, query=query, extract_mode=extractMode, max_chars=min(maxChars or self.max_chars, _MAX_CHARS),
        )
        return json.dumps(result)


# ---------------------------------------------------------------------------
# WebExtractTool
# ---------------------------------------------------------------------------


async def _run_provider_extract(provider: Any, urls: list[str], **kwargs: Any) -> list[dict]:
    """Call a provider's ``extract`` — awaiting it or offloading to a thread.

    Providers may declare ``extract`` sync (SDK calls) or async (httpx); both
    are supported. Sync ones run in a worker thread to keep the loop responsive.
    """
    if inspect.iscoroutinefunction(provider.extract):
        return await provider.extract(urls, **kwargs)
    return await asyncio.to_thread(lambda: provider.extract(urls, **kwargs))


class WebExtractTool(Tool):
    """Extract readable content from one or more URLs via the active backend."""

    effect = "read"

    name = "web_extract"
    description = (
        "Read TWO OR MORE web pages in ONE call — pass a list of URLs. Returns "
        "clean readable content per URL via the configured extract backend "
        "(Exa / Firecrawl / Tavily / Parallel; local readability as fallback). "
        "ALWAYS prefer this over calling web_fetch repeatedly when you have "
        "multiple URLs. Also better than web_fetch for JS-heavy / anti-bot pages. "
        "(For a single simple page, web_fetch is lighter.)"
    )
    parameters = {
        "type": "object",
        "properties": {
            "urls": {
                "type": "array",
                "items": {"type": "string"},
                "description": "One or more URLs to extract content from",
            },
            "query": {"type": "string", "description": "Optional query for relevance-focused extraction"},
            "format": {"type": "string", "enum": ["markdown", "html"], "description": "Preferred content format"},
            "maxChars": {"type": "integer", "minimum": 100, "description": "Per-URL content character cap"},
        },
        "required": ["urls"],
    }

    def __init__(self, max_chars: int = 50000):
        self.max_chars = max_chars

    async def execute(
        self,
        urls: Any,
        query: str | None = None,
        format: str | None = None,
        maxChars: int | None = None,
        **kwargs: Any,
    ) -> str:
        if isinstance(urls, str):
            urls = [urls]
        if not isinstance(urls, list) or not urls:
            return json.dumps({"success": False, "error": "Provide a non-empty list of URLs."})

        cap = maxChars or self.max_chars

        # SSRF-validate every URL up front; blocked ones become per-URL errors.
        valid: list[str] = []
        results: list[dict] = []
        for u in urls:
            ok, reason = _validate_url(str(u))
            if ok:
                valid.append(str(u))
            else:
                results.append({"url": u, "title": "", "content": "", "error": reason})
        if not valid:
            return json.dumps({"success": False, "results": results})

        from flowly.agent.tools.web_providers import get_active_extract_provider

        provider = get_active_extract_provider()
        if provider is None:
            from flowly.agent.tools.web_providers.local import LocalExtractProvider

            provider = LocalExtractProvider()

        logger.info("web_extract: {} URL(s) via backend '{}'", len(valid), provider.name)

        try:
            extracted = await _run_provider_extract(
                provider, valid, format=format, query=query, max_chars=cap,
            )
        except Exception as e:  # noqa: BLE001
            return json.dumps({"success": False, "error": str(e), "backend": provider.name})

        for item in extracted or []:
            content = item.get("content") or ""
            truncated = len(content) > cap
            entry: dict[str, Any] = {
                "url": item.get("url", ""),
                "title": item.get("title", ""),
                "content": content[:cap] if truncated else content,
            }
            if truncated:
                entry["truncated"] = True
            if item.get("error"):
                entry["error"] = item["error"]
            results.append(entry)

        return json.dumps({"success": True, "backend": provider.name, "results": results})
