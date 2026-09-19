from data_dog.ricardo import parse_srp_html
from data_dog.ricardo.parser import extract_rsc_payload, iter_dehydrated_queries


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
