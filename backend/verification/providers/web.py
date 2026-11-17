"""Web checks: the venue's own site, then search results, each read by the isolated extractor.

    own website (if known) -> search "<name>" <city> opening hours -> at most MAX_SOURCES pages
    each page -> readable text -> focus_text -> llm/extraction.extract -> Evidence (one per domain)

Search backends: Tavily (returns page text itself) or Brave (snippets only, so pages are fetched).
Page text only ever reaches the extractor, never a conversation with tools (spec rule 1).

Spend per place is kept down three ways. Reading stops once the place is settled (`settled`):
confirmed open by one solid source, or decided by the venue's own site. The search only runs if
the own site didn't settle it. A long page is cut to the parts likely to be about hours before the
model reads it (`focus_text`). Closures and changed hours still get every source, since the
reconciler needs two to act on them.

Fetching URLs found on the web from inside our network is a server-side request forgery risk: an
OSM `website` tag or a search result could point at `http://db:5432` or a cloud metadata address.
So every fetch, and every redirect hop, must be http(s) to a host that resolves only to public
addresses (`public_url`), and bodies are capped at MAX_PAGE_BYTES.
"""

import ipaddress
import re
import socket
from collections.abc import Callable, Iterable, Iterator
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
    Cancelled,
    Evidence,
    PlaceToCheck,
    ProviderUnavailable,
    SourceKind,
    domain_of,
    never,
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

    def check(
        self, place: PlaceToCheck, on: date, ledger: Ledger, cancelled: Cancelled = never
    ) -> list[Evidence]:
        own = domain_of(place.website) if place.website else None
        evidence: dict[str, Evidence] = {}
        ref = PlaceRef(place.name, place.city, place.country, place.address)
        for page in self._pages(place, cancelled):
            if cancelled() or len(evidence) >= MAX_SOURCES:
                break
            domain = domain_of(page.url)
            if domain in evidence or not page.text.strip():
                continue  # one finding per domain: corroboration needs independent sources
            try:
                result = extract(focus_text(page.text, place.name), ref, self.llm, ledger)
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
            if settled(evidence.values(), needs_hours=place.needs_hours):
                break
        return list(evidence.values())

    def _pages(self, place: PlaceToCheck, cancelled: Cancelled) -> Iterator[Page]:
        """The own site, then search results, fetched only as they're asked for: when the own
        site settles it, the search (a paid credit) never runs."""
        if place.website and (page := self._fetch(place.website)) is not None:
            yield page
        if not cancelled():
            yield from self._search(f'"{place.name}" {place.city} opening hours')

    def _search(self, query: str) -> Iterator[Page]:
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
                results = response.json().get("results") or []
                pages: list[Page] = [
                    Page(r["url"], r.get("raw_content") or r.get("content") or "")
                    for r in results
                    if r.get("url") and public_url(r["url"], self.resolver)
                ]
                urls: list[str] = []
            else:
                response = self.client.get(
                    BRAVE_URL,
                    params={"q": query, "count": MAX_SOURCES},
                    headers={"X-Subscription-Token": self.api_key, "Accept": "application/json"},
                )
                response.raise_for_status()
                pages = []
                urls = [r["url"] for r in (response.json().get("web") or {}).get("results") or []]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise ProviderUnavailable(f"{self.search} search failed: {type(exc).__name__}") from exc
        yield from pages
        for url in urls:  # Brave: each result page is fetched only when it's needed
            if (page := self._fetch(url)) is not None:
                yield page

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


def settled(evidence: Iterable[Evidence], *, needs_hours: bool = False) -> bool:
    """Nothing more to read: the venue's own site said something with high confidence (it decides
    on its own), or a solid source says open and nothing so far says otherwise. A claimed closure
    or change keeps reading, for the second source the reconciler needs before acting.

    For a place we have no hours for (`needs_hours`), "open" alone isn't enough: reading goes on
    until the venue's own site gives hours with high confidence, or two sites give hours, which is
    what the reconciler needs to keep them."""
    items = list(evidence)
    if needs_hours:
        with_hours = [e for e in items if e.finding.hours and e.finding.confidence != "low"]
        if any(e.source_kind == "own_site" and e.finding.confidence == "high" for e in with_hours):
            return True
        return len({e.source_domain for e in with_hours}) >= 2
    if any(e.source_kind == "own_site" and e.finding.confidence == "high" for e in items):
        return True
    contrary = any(e.finding.status != "open" for e in items)
    return not contrary and any(e.finding.confidence != "low" for e in items)


FOCUS_CHARS = 6000  # pages longer than this are cut down before the model reads them
HEAD_CHARS = 1500  # always kept: closure notices and banners sit at the top
WINDOW_CHARS = 300  # kept on each side of a time or a mention of the place
# Clock times in the common written forms: 10:00, 10.00, 10h00, 10h, 10 am, 10 p.m. No words, so
# no language is assumed; mentions of the place's name catch closure news without times.
TIME = re.compile(r"\d{1,2}\s?(?:[:.h]\s?\d{2}|h\b|[ap]\.?m\b)", re.IGNORECASE)


def focus_text(text: str, name: str) -> str:
    """The parts of a long page worth reading for hours: its top, and the text around clock times
    and mentions of the place, in page order, up to FOCUS_CHARS. Short pages are kept whole."""
    if len(text) <= FOCUS_CHARS:
        return text
    spans = [(0, HEAD_CHARS)]
    spans += [(m.start() - WINDOW_CHARS, m.end() + WINDOW_CHARS) for m in TIME.finditer(text)]
    folded, wanted = text.casefold(), name.casefold().strip()
    at = folded.find(wanted) if wanted else -1
    while at != -1:
        spans.append((at - WINDOW_CHARS, at + len(wanted) + WINDOW_CHARS))
        at = folded.find(wanted, at + len(wanted))
    merged: list[tuple[int, int]] = []
    for start, end in sorted((max(0, s), min(len(text), e)) for s, e in spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    parts, size = [], 0
    for start, end in merged:
        part = text[start : min(end, start + FOCUS_CHARS - size)]
        parts.append(part)
        size += len(part)
        if size >= FOCUS_CHARS:
            break
    return "\n…\n".join(parts)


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
