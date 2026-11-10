"""Web checks: the venue's own site, then search results, each read by the isolated extractor.

    own website (if known) -> search "<name>" <city> opening hours -> at most MAX_SOURCES pages
    each page -> readable text -> llm/extraction.extract -> Evidence (one per domain)

Search backends: Tavily (returns page text itself) or Brave (snippets only, so pages are fetched).
Page text only ever reaches the extractor, never a conversation with tools (spec rule 1).

Fetching URLs found on the web from inside our network is a server-side request forgery risk: an
OSM `website` tag or a search result could point at `http://db:5432` or a cloud metadata address.
So every fetch, and every redirect hop, must be http(s) to a host that resolves only to public
addresses (`public_url`), and bodies are capped at MAX_PAGE_BYTES.
"""

import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urljoin, urlsplit

import httpx

from backend.config import get_settings
from backend.llm.extraction import PlaceRef, extract
from backend.llm.gateway import BudgetExceeded, ChatClient, Ledger, LLMUnavailable
from backend.verification.providers.base import (
    Evidence,
    PlaceToCheck,
    ProviderUnavailable,
    SourceKind,
    domain_of,
)

MAX_SOURCES = 3  # pages read per place: each is one extraction call
MAX_PAGE_BYTES = 1_000_000
MAX_REDIRECTS = 3
TAVILY_URL = "https://api.tavily.com/search"
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"

Resolver = Callable[[str], list[str]]  # host -> its IP addresses


def resolve(host: str) -> list[str]:
    return [str(info[4][0]) for info in socket.getaddrinfo(host, None)]


def public_url(url: str, resolver: Resolver = resolve) -> bool:
    """http(s), and the host resolves only to public (globally routable) addresses."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        addresses = resolver(parts.hostname)
    except OSError:
        return False
    return bool(addresses) and all(ipaddress.ip_address(a).is_global for a in addresses)


@dataclass(frozen=True)
class Page:
    url: str
    text: str


@dataclass
class WebProvider:
    llm: ChatClient
    search: Literal["tavily", "brave"]
    api_key: str
    client: httpx.Client = field(
        default_factory=lambda: httpx.Client(timeout=get_settings().verify_timeout_seconds)
    )
    resolver: Resolver = resolve
    name: str = "web"

    def check(self, place: PlaceToCheck, on: date, ledger: Ledger) -> list[Evidence]:
        own = domain_of(place.website) if place.website else None
        pages = [p for p in [self._fetch(place.website)] if p] if place.website else []
        pages += self._search(f'"{place.name}" {place.city} opening hours')
        evidence: dict[str, Evidence] = {}
        ref = PlaceRef(place.name, place.city, place.country, place.address)
        for page in pages:
            if len(evidence) >= MAX_SOURCES:
                break
            domain = domain_of(page.url)
            if domain in evidence or not page.text.strip():
                continue  # one finding per domain: corroboration needs independent sources
            try:
                result = extract(page.text, ref, self.llm, ledger)
            except LLMUnavailable as exc:
                raise ProviderUnavailable(f"the extractor's model failed: {exc}") from exc
            except BudgetExceeded:
                break
            if result.finding is None or result.finding.status == "unknown":
                continue
            kind: SourceKind = "own_site" if own and domain == own else "web"
            evidence[domain] = Evidence(
                place.place_id, result.finding, page.url, domain, kind, self.name
            )
        return list(evidence.values())

    def _search(self, query: str) -> list[Page]:
        try:
            if self.search == "tavily":
                response = self.client.post(
                    TAVILY_URL,
                    json={
                        "query": query,
                        "max_results": MAX_SOURCES,
                        "include_raw_content": "text",
                    },
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
                response.raise_for_status()
                return [
                    Page(r["url"], r.get("raw_content") or r.get("content") or "")
                    for r in response.json().get("results") or []
                    if r.get("url") and public_url(r["url"], self.resolver)
                ]
            response = self.client.get(
                BRAVE_URL,
                params={"q": query, "count": MAX_SOURCES},
                headers={"X-Subscription-Token": self.api_key, "Accept": "application/json"},
            )
            response.raise_for_status()
            urls = [r["url"] for r in (response.json().get("web") or {}).get("results") or []]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise ProviderUnavailable(f"{self.search} search failed: {type(exc).__name__}") from exc
        return [p for p in (self._fetch(u) for u in urls) if p]

    def _fetch(self, url: str) -> Page | None:
        """A page's readable text, or None if it can't be fetched safely. Never raises: one bad
        page is skipped, not a provider failure."""
        for _ in range(MAX_REDIRECTS + 1):
            if not public_url(url, self.resolver):
                return None
            try:
                with self.client.stream("GET", url, follow_redirects=False) as response:
                    if response.is_redirect:
                        url = urljoin(url, response.headers.get("location", ""))
                        continue
                    kind = response.headers.get("content-type", "")
                    if response.status_code != 200 or not kind.startswith(
                        ("text/html", "text/plain")
                    ):
                        return None
                    body = b""
                    for chunk in response.iter_bytes():
                        body += chunk
                        if len(body) > MAX_PAGE_BYTES:
                            break
            except httpx.HTTPError:
                return None
            text = body.decode(response.encoding or "utf-8", errors="replace")
            return Page(url, readable_text(text) if kind.startswith("text/html") else text)
        return None


class _Text(HTMLParser):
    SKIP = frozenset({"script", "style", "noscript", "svg", "template", "head"})
    BLOCK = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "section", "td"})

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skipping = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in self.SKIP:
            self.skipping += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self.skipping:
            self.skipping -= 1

    def handle_data(self, data: str) -> None:
        if not self.skipping:
            self.parts.append(data)


def readable_text(html: str) -> str:
    """The visible text of a page, one block per line. Comments, scripts and styles are dropped."""
    parser = _Text()
    parser.feed(html)
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)
