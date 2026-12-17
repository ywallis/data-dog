from data_dog.ricardo import parse_article_html, parse_srp_html
from data_dog.ricardo.parser import (
    ParseError,
    extract_rsc_payload,
    iter_dehydrated_queries,
)


def test_extracts_articles_from_category_page(category_html):
    page = parse_srp_html(category_html, slug="agrar-forst-bauen-79574")
    assert page.page_size == 60
    assert page.backend_page_limit == 1000
    assert len(page.articles) == 60
    assert page.total_articles_count > 1000
    assert page.category_id == 79574
    assert page.breadcrumbs[0].slug == "buero-gewerbe-63788"
    assert page.breadcrumbs[1].parent_id == 63788
    assert len(page.children) > 10 and all(c.parent_id == 79574 for c in page.children)
    assert len(page.category_counts) > 1000
    assert page.children[0].count is not None


def test_article_fields(category_html):
    page = parse_srp_html(category_html, slug="agrar-forst-bauen-79574")
    a = page.articles[0]
    assert a.id.isdigit()
    assert a.title
    assert a.end_date is not None and a.end_date.tzinfo is not None
    assert a.has_auction or a.has_buy_now
    assert a.current_price is not None
    if a.has_auction:
        assert a.current_price == a.bid_price
    else:
        assert a.current_price == a.buy_now_price


def test_dehydrated_queries_are_all_found(category_html):
    keys = [q.get("queryKey", [None])[0] for q in iter_dehydrated_queries(extract_rsc_payload(category_html))]
    assert "srp-data" in keys


def test_parses_article_detail(article_html):
    d = parse_article_html(article_html)
    assert d.id == "1331632258"
    assert d.description_html and "Jaeger-LeCoultre Vintage" in d.description_html
    assert len(d.images) == 5
    assert d.images[0].url.endswith("t_1000x750/jaeger-lecoultre-memovox-gold")
    assert d.images[0].big_size_url.endswith("t_1800x1350/jaeger-lecoultre-memovox-gold")
    keys = {a["key"] for a in d.attributes}
    assert {"watch_brand", "watch_material", "year"} <= keys


def test_article_parse_rejects_a_challenge_page():
    import pytest

    with pytest.raises(ParseError):
        parse_article_html("<html>Just a moment...</html>")


def test_truncated_next_data_raises_parse_error():
    import pytest

    from data_dog.ricardo.parser import extract_next_data

    # a blob captured mid-load: a valid prefix cut off inside a string (the live error on
    # 2026-10-13: "Unterminated string" at char 54747). It must surface as ParseError, not a
    # raw json.JSONDecodeError, so callers record a clean failure.
    html = (
        '<script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"article":{"id":1,"description":{"html":"cut</script>'
    )
    with pytest.raises(ParseError):
        extract_next_data(html)


def test_parses_sold_article_from_rsc_page(sold_article_html):
    # the page format of December 2026: no __NEXT_DATA__, the article sits in the RSC stream
    from datetime import UTC, datetime

    d = parse_article_html(sold_article_html)
    assert d.id == "1337096716"
    assert d.description_html and "Longines Conquest" in d.description_html
    assert d.images and d.images[0].url.endswith("longines-conquest-automatique-neuve")
    assert {a["key"] for a in d.attributes} >= {"color"}
    assert (d.status, d.offer_type) == ("CLOSED", "fixed_price")
    assert (d.initial_quantity, d.remaining_quantity, d.sold_quantity) == (1, 0, 1)
    # bought on 2026-12-14, thirteen days before its planned end on 2026-12-27
    assert d.closed_at.astimezone(UTC).replace(tzinfo=None) == datetime(2026, 12, 14, 23, 0, 56, 700000)


def test_parses_deleted_article_from_rsc_page(deleted_article_html):
    d = parse_article_html(deleted_article_html)
    assert d.id == "1338208844"
    assert (d.status, d.offer_type) == ("DELETED", "auction")
    assert (d.initial_quantity, d.remaining_quantity, d.sold_quantity) == (1, 1, 0)


def test_old_article_page_still_parses_its_offer(article_html):
    d = parse_article_html(article_html)
    assert (d.status, d.offer_type, d.sold_quantity) == ("PUBLISHED", "auction", 0)
