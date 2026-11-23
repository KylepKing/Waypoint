"""A city's Wikivoyage pages from the live MediaWiki API, for cities built on demand (decision 8,
step 1). Free and keyless, like Nominatim and Overpass.

    find_article   which English Wikivoyage article is the city: the Wikivoyage sitelink of the
                   Wikidata item OSM gives the city; without one (or when Wikidata is lagged, which
                   is common), an article of the same name that is about that item or whose
                   coordinates are near the city (never a disambiguation page)
    pages          the article and its district subpages ("Lisbon/Alfama"), as wikitext, for the
                   same parser as the dump (wikivoyage.extract_listings)

Wikimedia's API etiquette: identify the client (User-Agent), make one request at a time, and back
off when the servers are lagged or rate-limit us (maxlag, 429): one more try after the pause
the server asks for (at most RETRY_CAP_SECONDS, within the deadline), then the build carries on
without Wikivoyage. A city is one article and a few districts, so a build makes a
handful of requests. Wikivoyage text is CC BY-SA 4.0: every description taken from a listing keeps
its page URL (places.description_source_url), and anything showing it must link it.
"""

import logging
import time as clock
from collections.abc import Iterator
from typing import Any

import httpx

from backend.pipeline.wikivoyage import distance_m

logger = logging.getLogger(__name__)

API_URL = "https://en.wikivoyage.org/w/api.php"
WIKIDATA_URL = "https://www.wikidata.org/w/api.php"
SITE = "enwikivoyage"
MAX_PAGES = 40  # the article and its districts; the largest cities have about 30
TITLES_PER_REQUEST = 10
NEAR_M = 30_000  # an article found by name must be about a place this close to the city
REQUEST_SECONDS = 20  # per request, and the least time left in which one is started
RETRY_CAP_SECONDS = 15  # longest pause before the one retry of a lagged or rate-limited request
_sleep = clock.sleep  # tests replace it


class WikivoyageUnavailable(RuntimeError):
    """The API failed or the build ran out of time. The city is built without Wikivoyage."""


def find_article(
    name: str,
    lat: float,
    lon: float,
    wikidata: str,
    client: httpx.Client,
    user_agent: str,
    deadline: float | None = None,
) -> str | None:
    """The title of the city's article, or None if Wikivoyage has none."""
    title = None
    if wikidata:
        try:
            title = _sitelink(wikidata, client, user_agent, deadline)
        except WikivoyageUnavailable as exc:  # Wikidata is often lagged: the name still works
            logger.info("Wikidata sitelink for %s: %s; trying the name", wikidata, exc)
            title = None
        # "Tokyo (prefecture)" is the region around the city; an article named just "Tokyo" is
        # the city's own, so look for one before settling for it.
        if title and not title.startswith(f"{name} ("):
            return title
        # OSM's item may be the municipality while Wikivoyage links the city's: try the name.
    body = _get(
        client,
        API_URL,
        {"action": "query", "titles": name, "redirects": 1, "prop": "pageprops|coordinates"},
        user_agent,
        deadline,
    )
    for page in (body.get("query") or {}).get("pages") or []:
        props = page.get("pageprops") or {}
        if page.get("missing") or "disambiguation" in props:
            continue
        if wikidata and props.get("wikibase_item") == wikidata:
            return str(page["title"])
        for point in page.get("coordinates") or []:
            if distance_m(lat, lon, float(point["lat"]), float(point["lon"])) <= NEAR_M:
                return str(page["title"])
    return title


def _sitelink(
    wikidata: str, client: httpx.Client, user_agent: str, deadline: float | None
) -> str | None:
    """The title of the Wikivoyage article Wikidata links to the item, if any. Not retried when
    busy: the name lookup is the quicker way round."""
    body = _get(
        client,
        WIKIDATA_URL,
        {"action": "wbgetentities", "ids": wikidata, "props": "sitelinks", "sitefilter": SITE},
        user_agent,
        deadline,
        retry=False,
    )
    entity = (body.get("entities") or {}).get(wikidata) or {}
    title = ((entity.get("sitelinks") or {}).get(SITE) or {}).get("title")
    return str(title) if title else None


def pages(
    title: str, client: httpx.Client, user_agent: str, deadline: float | None = None
) -> Iterator[tuple[str, str]]:
    """(title, wikitext) for the article, then each district subpage, skipping redirects. Raises
    WikivoyageUnavailable when a request fails; pages already yielded are good to keep."""
    body = _get(
        client,
        API_URL,
        {
            "action": "query",
            "list": "allpages",
            "apprefix": title + "/",
            "apnamespace": 0,
            "apfilterredir": "nonredirects",
            "aplimit": MAX_PAGES,
        },
        user_agent,
        deadline,
    )
    districts = [p["title"] for p in (body.get("query") or {}).get("allpages") or []]
    titles = [title, *districts][:MAX_PAGES]
    seen: set[str] = set()
    for start in range(0, len(titles), TITLES_PER_REQUEST):
        chunk = titles[start : start + TITLES_PER_REQUEST]
        for page_title, text in _contents(chunk, client, user_agent, deadline):
            if page_title not in seen and not text.lstrip().lower().startswith("#redirect"):
                seen.add(page_title)
                yield page_title, text


def _contents(
    titles: list[str], client: httpx.Client, user_agent: str, deadline: float | None
) -> Iterator[tuple[str, str]]:
    """The current wikitext of each title. The API may spread several pages' text over more than
    one answer, so this follows its `continue` until the set is complete."""
    params: dict[str, Any] = {
        "action": "query",
        "titles": "|".join(titles),
        "prop": "revisions",
        "rvprop": "content",
        "rvslots": "main",
    }
    resume: dict[str, Any] = {}
    while True:
        body = _get(client, API_URL, {**params, **resume}, user_agent, deadline)
        for page in (body.get("query") or {}).get("pages") or []:
            revisions = page.get("revisions") or []
            if revisions:
                yield str(page["title"]), str(revisions[0]["slots"]["main"]["content"])
        resume = body.get("continue") or {}
        if not resume:
            return


def _get(
    client: httpx.Client,
    url: str,
    params: dict[str, Any],
    user_agent: str,
    deadline: float | None,
    *,
    retry: bool = True,
) -> dict[str, Any]:
    """The API's answer. A lagged or rate-limited one is tried once more after a pause."""
    try:
        return _get_once(client, url, params, user_agent, deadline)
    except _Busy as busy:
        pause = min(busy.retry_after, RETRY_CAP_SECONDS)
        if not retry or (
            deadline is not None and deadline - clock.monotonic() < pause + REQUEST_SECONDS
        ):
            raise WikivoyageUnavailable(str(busy)) from busy
        _sleep(pause)
        try:
            return _get_once(client, url, params, user_agent, deadline)
        except _Busy as again:
            raise WikivoyageUnavailable(str(again)) from again


class _Busy(Exception):
    def __init__(self, problem: str, retry_after: float):
        super().__init__(problem)
        self.retry_after = retry_after


def _get_once(
    client: httpx.Client,
    url: str,
    params: dict[str, Any],
    user_agent: str,
    deadline: float | None,
) -> dict[str, Any]:
    host = httpx.URL(url).host
    if deadline is not None and deadline - clock.monotonic() < REQUEST_SECONDS:
        raise WikivoyageUnavailable("out of time")
    try:
        response = client.get(
            url,
            params={**params, "format": "json", "formatversion": 2, "maxlag": 5},
            headers={"User-Agent": user_agent},
            timeout=REQUEST_SECONDS,
        )
        if response.status_code == 429:
            raise _Busy(f"{host}: 429", _retry_after(response))
        response.raise_for_status()
        body: dict[str, Any] = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise WikivoyageUnavailable(f"{host}: {type(exc).__name__}") from exc
    if "error" in body:
        code = (body["error"] or {}).get("code", "error")
        if code == "maxlag":  # the servers are behind: they say when to come back
            raise _Busy(f"{host}: maxlag", _retry_after(response))
        raise WikivoyageUnavailable(f"{host}: {code}")
    return body


def _retry_after(response: httpx.Response) -> float:
    try:
        return max(0.0, float(response.headers.get("Retry-After", 5)))
    except ValueError:  # an HTTP date: not worth parsing for a pause this short
        return 5.0
