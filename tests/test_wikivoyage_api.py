"""Reading a city's Wikivoyage pages from fake Wikidata and Wikivoyage APIs: finding the article
(by Wikidata sitelink, else by name near the city), its districts, continued answers, and
failures. No network, no database."""

import time
from typing import Any

import httpx
import pytest

from backend.pipeline import wikivoyage_api
from backend.pipeline.wikivoyage_api import WikivoyageUnavailable, find_article, pages

UA = "Waypoint/test"
LISBON = (38.7077, -9.1366)


class FakeWikivoyage:
    """Wikidata's sitelinks and Wikivoyage's query API. `items` are the pages' own Wikidata
    items; `wikidata_lagged` makes Wikidata answer maxlag. `per_answer` limits how many pages' text
    one answer carries (the rest via `continue`); `fail_from` fails every request from that one
    on (counting from 0); `status` fails them all."""

    def __init__(
        self,
        texts: dict[str, str],
        *,
        sitelinks: dict[str, str] | None = None,
        coordinates: dict[str, tuple[float, float]] | None = None,
        disambiguation: frozenset[str] = frozenset(),
        items: dict[str, str] | None = None,
        wikidata_lagged: bool = False,
        per_answer: int = 50,
        fail_from: int | None = None,
        status: int = 200,
    ):
        self.texts, self.sitelinks = texts, sitelinks or {}
        self.coordinates, self.disambiguation = coordinates or {}, disambiguation
        self.items, self.wikidata_lagged = items or {}, wikidata_lagged
        self.per_answer, self.fail_from, self.status = per_answer, fail_from, status
        self.requests: list[httpx.Request] = []

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def handles(self, request: httpx.Request) -> bool:
        return request.url.host in ("www.wikidata.org", "en.wikivoyage.org")

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["User-Agent"]  # Wikimedia's etiquette: identify the client
        params = request.url.params
        assert params["maxlag"] == "5" and params["format"] == "json"
        failing = self.fail_from is not None and len(self.requests) >= self.fail_from
        self.requests.append(request)
        if self.status != 200 or failing:
            return httpx.Response(self.status if self.status != 200 else 503)
        if request.url.host == "www.wikidata.org" and self.wikidata_lagged:
            return httpx.Response(200, json={"error": {"code": "maxlag", "info": "lagged"}})
        if request.url.host == "www.wikidata.org":
            item = params["ids"]
            links = (
                {"enwikivoyage": {"title": self.sitelinks[item]}} if item in self.sitelinks else {}
            )
            return httpx.Response(200, json={"entities": {item: {"id": item, "sitelinks": links}}})
        if params.get("list") == "allpages":
            prefix, limit = params["apprefix"], int(params["aplimit"])
            found = [{"title": t} for t in sorted(self.texts) if t.startswith(prefix)][:limit]
            return httpx.Response(200, json={"query": {"allpages": found}})
        if params.get("prop") == "revisions":
            return httpx.Response(200, json=self._revisions(params))
        title = params["titles"]  # the article by name, with its properties and coordinates
        if title not in self.texts:
            return httpx.Response(
                200, json={"query": {"pages": [{"title": title, "missing": True}]}}
            )
        page: dict[str, Any] = {"title": title, "pageprops": {}}
        if title in self.items:
            page["pageprops"]["wikibase_item"] = self.items[title]
        if title in self.disambiguation:
            page["pageprops"]["disambiguation"] = ""
        if title in self.coordinates:
            lat, lon = self.coordinates[title]
            page["coordinates"] = [{"lat": lat, "lon": lon, "primary": True}]
        return httpx.Response(200, json={"query": {"pages": [page]}})

    def _revisions(self, params: httpx.QueryParams) -> dict[str, Any]:
        titles = params["titles"].split("|")
        start = int(params.get("rvcontinue") or 0)
        with_text = set(titles[start : start + self.per_answer])
        listed = []
        for title in titles:
            page: dict[str, Any] = {"title": title}
            if title in with_text and title in self.texts:
                page["revisions"] = [{"slots": {"main": {"content": self.texts[title]}}}]
            listed.append(page)
        body: dict[str, Any] = {"query": {"pages": listed}}
        if start + self.per_answer < len(titles):
            body["continue"] = {"rvcontinue": str(start + self.per_answer), "continue": "||"}
        return body


TEXTS = {
    "Lisbon": "== See ==\n* {{see | name=Castelo | content=A castle. }}",
    "Lisbon/Alfama": "* {{drink | name=Clube de Fado | content=Fado nightly. }}",
    "Lisbon/Baixa": "#REDIRECT [[Lisbon]]",
    "Lisbon/Belém": "* {{see | name=Torre de Belém | content=A tower. }}",
}


def test_the_article_is_the_wikidata_items_sitelink() -> None:
    fake = FakeWikivoyage(TEXTS, sitelinks={"Q597": "Lisbon"})
    assert find_article("Lisboa", *LISBON, "Q597", fake.client(), UA) == "Lisbon"
    assert [r.url.host for r in fake.requests] == ["www.wikidata.org"]


def test_without_a_sitelink_an_article_of_that_name_must_be_near_the_city() -> None:
    near = FakeWikivoyage(TEXTS, coordinates={"Lisbon": (38.7071, -9.1353)})
    assert find_article("Lisbon", *LISBON, "Q597", near.client(), UA) == "Lisbon"
    assert len(near.requests) == 2  # Wikidata had no sitelink, so the name was tried

    ohio = FakeWikivoyage(TEXTS, coordinates={"Lisbon": (40.77, -80.77)})
    assert find_article("Lisbon", *LISBON, "", ohio.client(), UA) is None
    nowhere = FakeWikivoyage(TEXTS)  # an article with no coordinates can't be checked
    assert find_article("Lisbon", *LISBON, "", nowhere.client(), UA) is None
    assert find_article("Atlantis", *LISBON, "", nowhere.client(), UA) is None


def test_a_lagged_wikidata_falls_back_to_the_article_about_the_same_item() -> None:
    fake = FakeWikivoyage(TEXTS, items={"Lisbon": "Q597"}, wikidata_lagged=True)
    assert find_article("Lisbon", *LISBON, "Q597", fake.client(), UA) == "Lisbon"
    assert [r.url.host for r in fake.requests] == ["www.wikidata.org", "en.wikivoyage.org"]


def test_a_disambiguation_page_is_never_the_article() -> None:
    fake = FakeWikivoyage(
        {"Portland": "..."},
        coordinates={"Portland": (45.52, -122.67)},
        disambiguation=frozenset({"Portland"}),
    )
    assert find_article("Portland", 45.52, -122.67, "", fake.client(), UA) is None


def test_pages_are_the_article_then_its_districts_without_redirects() -> None:
    fake = FakeWikivoyage(TEXTS, per_answer=1)  # one page's text per answer, then `continue`
    read = list(pages("Lisbon", fake.client(), UA))
    assert [title for title, _ in read] == ["Lisbon", "Lisbon/Alfama", "Lisbon/Belém"]
    assert read[1][1] == TEXTS["Lisbon/Alfama"]


def test_a_city_with_many_districts_reads_at_most_max_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wikivoyage_api, "MAX_PAGES", 2)
    read = list(pages("Lisbon", FakeWikivoyage(TEXTS).client(), UA))
    assert [title for title, _ in read] == ["Lisbon", "Lisbon/Alfama"]


def test_a_failure_partway_keeps_the_pages_already_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wikivoyage_api, "TITLES_PER_REQUEST", 1)
    fake = FakeWikivoyage(TEXTS, fail_from=2)  # the district list, the article, then down
    read: list[str] = []
    with pytest.raises(WikivoyageUnavailable, match=r"en.wikivoyage.org: HTTPStatusError"):
        for title, _ in pages("Lisbon", fake.client(), UA):
            read.append(title)
    assert read == ["Lisbon"]


@pytest.fixture(autouse=True)
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Retry pauses, recorded instead of taken, in every test."""
    taken: list[float] = []
    monkeypatch.setattr(wikivoyage_api, "_sleep", taken.append)
    return taken


def test_a_rate_limited_request_is_tried_once_more_after_the_pause_asked_for(
    pauses: list[float],
) -> None:
    fake = FakeWikivoyage(TEXTS, coordinates={"Lisbon": (38.7071, -9.1353)})
    answers = iter([httpx.Response(429, headers={"Retry-After": "3"})])

    def handler(request: httpx.Request) -> httpx.Response:
        return next(answers, None) or fake.handle(request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert find_article("Lisbon", *LISBON, "", client, UA) == "Lisbon"
    assert pauses == [3.0]


def test_a_server_still_lagged_after_one_retry_is_unavailable(pauses: list[float]) -> None:
    def lagged(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"error": {"code": "maxlag"}}, headers={"Retry-After": "600"}
        )

    client = httpx.Client(transport=httpx.MockTransport(lagged))
    with pytest.raises(WikivoyageUnavailable, match="maxlag"):
        find_article("Lisbon", *LISBON, "", client, UA)
    assert pauses == [wikivoyage_api.RETRY_CAP_SECONDS]  # never the server's ten minutes


def test_no_time_left_starts_no_request() -> None:
    fake = FakeWikivoyage(TEXTS, sitelinks={"Q597": "Lisbon"})
    with pytest.raises(WikivoyageUnavailable, match="out of time"):
        find_article("Lisbon", *LISBON, "Q597", fake.client(), UA, deadline=time.monotonic() + 5)
    assert fake.requests == []  # nothing started with under REQUEST_SECONDS left


def test_the_citys_own_article_beats_a_qualified_one_for_the_region() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.wikidata.org":
            link = {"enwikivoyage": {"title": "Tokyo (prefecture)"}}
            return httpx.Response(200, json={"entities": {"Q1490": {"sitelinks": link}}})
        page = {"title": "Tokyo", "coordinates": [{"lat": 35.68, "lon": 139.76}]}
        return httpx.Response(200, json={"query": {"pages": [page]}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert find_article("Tokyo", 35.6769, 139.7639, "Q1490", client, "test") == "Tokyo"
