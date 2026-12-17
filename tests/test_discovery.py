"""Category discovery and Ricardo client discovery paths, without network access."""

import pytest

from data_dog.db import Category, get_session
from data_dog.ricardo import CategoryNode, ChallengeError, SrpPage
from data_dog.ricardo.clearance import Clearance
from data_dog.ricardo.client import RicardoClient
from data_dog.ricardo.parser import ParseError
from data_dog.scraper import Crawler

from .test_client import CHALLENGE, FakeResponse, FakeSession, _client_with_session


def _category_page(cid, slug, *, breadcrumbs=(), children=(), counts=None):
    counts = counts or {}
    if not breadcrumbs:
        breadcrumbs = (CategoryNode(category_id=cid, name=slug, slug=slug),)
    return SrpPage(
        slug=slug,
        page=1,
        page_size=60,
        backend_page_limit=1000,
        total_articles_count=counts.get(cid, 0),
        articles=[],
        breadcrumbs=list(breadcrumbs),
        children=list(children),
        category_counts=counts,
    )


class TreeFakeClient:
    def __init__(self, pages, slugs=()):
        self.pages = pages
        self.slugs = list(slugs)
        self.fetched = []

    def fetch_sitemap_category_slugs(self):
        return list(self.slugs)

    def fetch_category_page(self, slug, page=1, **params):
        self.fetched.append(slug)
        return self.pages[slug]


def test_sync_categories_from_sitemap_registers_slugs_and_counts(tmp_db):
    root = CategoryNode(category_id=1, name="Root", slug="root-1")
    child = CategoryNode(category_id=2, name="Child", slug="child-2", parent_id=1, count=4)
    counts = {1: 10, 2: 4, 99: 7}
    page = _category_page(1, "root-1", breadcrumbs=[root], children=[child], counts=counts)
    client = TreeFakeClient(
        {"root-1": page},
        slugs=["root-1", "child-2", "leaf-99"],
    )
    progress = []
    crawler = Crawler(client=client, progress=progress.append)

    assert crawler.sync_categories_from_sitemap() == 3
    assert client.fetched == ["root-1"]
    with get_session() as s:
        root_row = s.get(Category, 1)
        child_row = s.get(Category, 2)
        leaf_row = s.get(Category, 99)
        assert (root_row.name, root_row.slug, root_row.item_count, root_row.children_known) == (
            "Root",
            "root-1",
            10,
            True,
        )
        assert (child_row.name, child_row.slug, child_row.parent_id, child_row.item_count) == (
            "Child",
            "child-2",
            1,
            4,
        )
        assert (leaf_row.slug, leaf_row.parent_id, leaf_row.item_count) == ("leaf-99", None, 7)
        assert all(row.counts_updated_at is not None for row in (root_row, child_row, leaf_row))


def test_discover_tree_skips_zero_children_and_does_not_visit_a_slug_twice(tmp_db):
    root = CategoryNode(category_id=1, name="Root", slug="root-1")
    a = CategoryNode(category_id=2, name="A", slug="a-2", parent_id=1, count=30)
    zero = CategoryNode(category_id=3, name="Zero", slug="zero-3", parent_id=1, count=0)
    b = CategoryNode(category_id=4, name="B", slug="b-4", parent_id=1, count=20)
    c = CategoryNode(category_id=5, name="C", slug="c-5", parent_id=2, count=10)
    zero_child = CategoryNode(category_id=8, name="Zero Child", slug="zero-8", parent_id=2, count=0)
    leaf = CategoryNode(category_id=6, name="Leaf", slug="leaf-6", parent_id=4, count=1)
    counts = {1: 100, 2: 30, 3: 0, 4: 20, 5: 10, 6: 1, 8: 0}

    pages = {
        "root-1": _category_page(
            1, "root-1", breadcrumbs=[root], children=[a, zero, b], counts=counts
        ),
        "a-2": _category_page(
            2, "a-2", breadcrumbs=[root, a], children=[c, b, zero_child], counts=counts
        ),
        "b-4": _category_page(4, "b-4", breadcrumbs=[root, b], children=[leaf], counts=counts),
        "c-5": _category_page(5, "c-5", breadcrumbs=[root, a, c], counts=counts),
        "leaf-6": _category_page(6, "leaf-6", breadcrumbs=[root, b, leaf], counts=counts),
    }
    client = TreeFakeClient(pages)
    progress = []
    crawler = Crawler(client=client, progress=progress.append)

    assert crawler.discover_tree("root-1") == 5
    assert client.fetched == ["root-1", "a-2", "b-4", "c-5", "leaf-6"]
    assert "zero-3" not in client.fetched and "zero-8" not in client.fetched
    assert len(progress) == 5 and any("root-1: 3 children, 100 items" in msg for msg in progress)

    with get_session() as s:
        rows = {row.id: row for row in s.query(Category).all()}
        assert set(rows) == {1, 2, 3, 4, 5, 6, 8}
        assert rows[1].children_known and rows[2].children_known and rows[4].children_known
        assert rows[5].children_known and rows[6].children_known
        assert not rows[3].children_known and not rows[8].children_known
        assert (rows[2].parent_id, rows[4].parent_id, rows[5].parent_id, rows[6].parent_id) == (1, 1, 2, 4)
        assert (rows[1].item_count, rows[2].item_count, rows[4].item_count) == (100, 30, 20)
        assert (rows[5].item_count, rows[6].item_count) == (10, 1)


def test_sitemap_category_slugs_are_parsed_from_both_sitemaps(monkeypatch):
    base = "https://www.ricardo.ch/de"
    first = (
        "<urlset>"
        f"<url><loc>{base}/c/agrar-forst-bauen-79574/</loc></url>"
        f"<url><loc>{base}/c/uhren-81990/</loc></url>"
        "<url><loc>https://www.ricardo.ch/fr/c/ignored-1/</loc></url>"
        f"<url><loc>{base}/c/too/deep-2/</loc></url>"
        "</urlset>"
    )
    second = f"<urlset><url><loc>{base}/c/taschen-456/</loc></url></urlset>"
    xmls = {
        f"{base}/sitemap-category.xml": first,
        f"{base}/sitemap-subcategory.xml": second,
    }
    requested = []
    client = RicardoClient(min_interval=0)
    monkeypatch.setattr(client, "get", lambda url, **kw: requested.append(url) or xmls[url])

    assert client.fetch_sitemap_category_slugs() == [
        "agrar-forst-bauen-79574",
        "uhren-81990",
        "taschen-456",
    ]
    assert requested == [f"{base}/sitemap-category.xml", f"{base}/sitemap-subcategory.xml"]


def test_category_page_raises_challenge_error_for_challenge_html(monkeypatch):
    session = FakeSession([FakeResponse(200, "<title>Just a moment...</title>")])
    client = _client_with_session(monkeypatch, session)

    with pytest.raises(ChallengeError) as exc:
        client.fetch_category_page("agrar-forst-bauen-79574")

    assert str(exc.value) == "https://www.ricardo.ch/de/c/agrar-forst-bauen-79574/"
    assert isinstance(exc.value.__cause__, ParseError)


def test_category_page_reraises_parse_error_for_unchallenged_html(monkeypatch):
    session = FakeSession([FakeResponse(200, "<html>not a category page</html>")] * 3)
    client = _client_with_session(monkeypatch, session)

    with pytest.raises(ParseError, match=r"no __next_f payload.*3 attempts"):
        client.fetch_category_page("agrar-forst-bauen-79574")
    assert session.calls == 3  # fetched again twice before giving up


def test_category_page_without_search_data_is_fetched_again(monkeypatch, category_html):
    """A 200 page without the search data is a passing fault of ricardo, not a layout change."""
    session = FakeSession([FakeResponse(200, "<html>not a category page</html>"), FakeResponse(200, category_html)])
    client = _client_with_session(monkeypatch, session)

    page = client.fetch_category_page("agrar-forst-bauen-79574")
    assert len(page.articles) == 60 and session.calls == 2


def test_article_page_drops_stored_clearance_after_challenge_error(monkeypatch):
    session = FakeSession([CHALLENGE, CHALLENGE])
    client = _client_with_session(monkeypatch, session)
    client._clearance = Clearance(cookie="old-cookie", user_agent="UA/old")
    monkeypatch.setattr(client, "_new_session", lambda: session)
    monkeypatch.setattr(
        "data_dog.ricardo.client.solve_clearance",
        lambda url, **kw: Clearance(cookie="cf-cookie", user_agent="UA/1.0"),
    )

    with pytest.raises(ChallengeError):
        client.fetch_article_page("42")

    assert client._clearance is None


def test_a_parent_run_gets_the_heartbeat_of_its_child_crawls(tmp_db):
    """A category above the backend limit is crawled child by child. The parent run stores no
    page of its own, so without the children's heartbeat it would look stale after 20 minutes."""
    from sqlalchemy import select

    from data_dog.db import ScrapeRun

    root = CategoryNode(category_id=1, name="Root", slug="root-1")
    a = CategoryNode(category_id=2, name="A", slug="a-2", parent_id=1, count=5)
    b = CategoryNode(category_id=3, name="B", slug="b-3", parent_id=1, count=5)
    counts = {1: 100_000, 2: 5, 3: 5}  # 100'000 items: more than 1000 pages of 60
    client = TreeFakeClient({
        "root-1": _category_page(1, "root-1", breadcrumbs=[root], children=[a, b], counts=counts),
        "a-2": _category_page(2, "a-2", breadcrumbs=[root, a], counts=counts),
        "b-3": _category_page(3, "b-3", breadcrumbs=[root, b], counts=counts),
    })
    crawler = Crawler(client=client, progress=lambda m: None)
    root_run = crawler.crawl_category("root-1")
    with get_session() as s:
        runs = {r.slug: r for r in s.scalars(select(ScrapeRun))}
        assert set(runs) == {"root-1", "a-2", "b-3"} and all(r.status == "done" for r in runs.values())
        assert runs["root-1"].id == root_run and runs["root-1"].pages_fetched == 0
        assert runs["root-1"].updated_at == runs["b-3"].updated_at  # the last page a child stored
    assert crawler._waiting_runs == []
