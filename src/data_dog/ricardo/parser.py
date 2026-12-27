"""Extract the search result data that ricardo.ch's Next.js app embeds in category pages.

ricardo.ch renders category pages with the Next.js app router. The server streams the React
Server Component payload into the HTML as a series of ``self.__next_f.push([1, "..."])`` calls.
Inside that payload sits a dehydrated react-query cache; the entry with query key ``srp-data``
is the complete search response: 60 articles per page, total count, filter facets and item
counts for every category. Category crawls never need the individual listing pages. When one is
fetched anyway (``parse_article_html``), the article is a plain ``{"article": {...}}`` object in
the same RSC stream (since December 2026), or a Pages Router ``__NEXT_DATA__`` blob (before).
"""

from __future__ import annotations

import json
import re
from typing import Any

from .models import Article, ArticleDetail, ArticleImage, CategoryNode, SrpPage

_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')
_QUERIES_RE = re.compile(r'"queries":\[')
_RSC_ARTICLE_RE = re.compile(r'\{"article":\{"id":')
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.DOTALL)


class ParseError(RuntimeError):
    pass


def extract_rsc_payload(html: str) -> str:
    """Join the JS-string chunks of the RSC stream back into one text blob."""
    parts = _PUSH_RE.findall(html)
    if not parts:
        raise ParseError("no __next_f payload found (challenge page or layout change?)")
    return "".join(json.loads(f'"{p}"') for p in parts)


def _object_at(text: str, start: int) -> str:
    """Return the balanced ``{...}`` JSON object starting at ``start``."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise ParseError("unbalanced JSON object in payload")


def iter_dehydrated_queries(payload: str):
    """Yield every react-query cache entry (``{"state": ..., "queryKey": [...]}``) in the payload."""
    for m in _QUERIES_RE.finditer(payload):
        k = m.end()
        while k < len(payload) and payload[k] == "{":
            obj = _object_at(payload, k)
            k += len(obj)
            if k < len(payload) and payload[k] == ",":
                k += 1
            try:
                yield json.loads(obj)
            except json.JSONDecodeError:
                continue


def find_srp_data(payload: str) -> dict[str, Any]:
    for q in iter_dehydrated_queries(payload):
        key = q.get("queryKey") or []
        if key and key[0] == "srp-data":
            data = (q.get("state") or {}).get("data")
            if isinstance(data, dict) and "articles" in data:
                return data
    raise ParseError("srp-data query not found in payload")


def parse_srp_data(data: dict[str, Any], slug: str, page: int) -> SrpPage:
    config = data.get("config") or {}
    crumbs_raw = data.get("categoryBreadcrumbs") or []
    breadcrumbs: list[CategoryNode] = []
    parent: int | None = None
    for c in crumbs_raw:
        node = CategoryNode(categoryId=c["categoryId"], name=c["name"], slug=c["slug"], parent_id=parent)
        breadcrumbs.append(node)
        parent = node.category_id
    children: list[CategoryNode] = []
    if crumbs_raw:
        me = crumbs_raw[-1]
        children = [
            CategoryNode(categoryId=ch["categoryId"], name=ch["name"], slug=ch["slug"], parent_id=me["categoryId"])
            for ch in me.get("children") or []
        ]
    counts = {int(c["id"]): int(c["count"]) for c in data.get("categoryCounts") or [] if c.get("id") is not None}
    for node in breadcrumbs + children:
        node.count = counts.get(node.category_id)
    return SrpPage(
        slug=slug,
        page=page,
        page_size=int(config.get("pageSize") or 60),
        backend_page_limit=int(config.get("backendPageLimit") or 1000),
        total_articles_count=int(data.get("totalArticlesCount") or 0),
        articles=[Article.model_validate(a) for a in data.get("articles") or []],
        breadcrumbs=breadcrumbs,
        children=children,
        category_counts=counts,
    )


def parse_srp_html(html: str, slug: str, page: int = 1) -> SrpPage:
    return parse_srp_data(find_srp_data(extract_rsc_payload(html)), slug, page)


def extract_next_data(html: str) -> dict[str, Any]:
    """The article page is Next.js Pages Router, so its state is one ``__NEXT_DATA__`` JSON blob
    rather than the ``__next_f`` RSC stream the category pages use."""
    m = _NEXT_DATA_RE.search(html)
    if not m:
        raise ParseError("no __NEXT_DATA__ payload found (challenge page or layout change?)")
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError as e:
        raise ParseError(f"__NEXT_DATA__ is not valid JSON (page captured mid-load?): {e}") from e


def find_rsc_article(payload: str) -> dict[str, Any]:
    """The article object an article page renders, from its RSC stream."""
    m = _RSC_ARTICLE_RE.search(payload)
    if not m:
        raise ParseError("article not found in the RSC payload (challenge page or layout change?)")
    try:
        return json.loads(_object_at(payload, m.start()))["article"]
    except json.JSONDecodeError as e:
        raise ParseError(f"article object in the RSC payload is not valid JSON: {e}") from e


def _page_article(html: str) -> dict[str, Any]:
    if _NEXT_DATA_RE.search(html):
        return (extract_next_data(html).get("props", {}).get("pageProps", {}) or {}).get("article")
    try:
        payload = extract_rsc_payload(html)
    except ParseError:
        raise ParseError("neither __NEXT_DATA__ nor an RSC payload found (challenge page or layout change?)") from None
    return find_rsc_article(payload)


def _int_or_none(x: Any) -> int | None:
    return x if isinstance(x, int) and not isinstance(x, bool) else None


def _chf_from_rappen(x: Any) -> float | None:
    """The offer of an article page gives auction amounts in Rappen (``start_price: 350000`` is
    3500 CHF), and 0 where there is none."""
    n = _int_or_none(x)
    return n / 100 if n else None


def parse_article_html(html: str) -> ArticleDetail:
    """Pull the persistable parts of an article page out of its article object."""
    article = _page_article(html)
    if not isinstance(article, dict) or article.get("id") is None:
        raise ParseError("article not found in the page (challenge page or layout change?)")
    description = article.get("description") or {}
    offer = article.get("offer") if isinstance(article.get("offer"), dict) else {}
    status = article.get("status")
    return ArticleDetail(
        id=str(article["id"]),
        description_html=description.get("html") if isinstance(description, dict) else None,
        images=[ArticleImage.model_validate(im) for im in article.get("images") or []],
        attributes=article.get("attributes") or [],
        status=status if isinstance(status, str) else None,
        offer_type=offer.get("offer_type") if isinstance(offer.get("offer_type"), str) else None,
        initial_quantity=_int_or_none(offer.get("initial_quantity")),
        remaining_quantity=_int_or_none(offer.get("remaining_quantity")),
        closed_at=offer.get("end_date") if isinstance(offer.get("end_date"), str) else None,
        bids_count=_int_or_none(offer.get("bids_count")),
        last_bid=_chf_from_rappen(offer.get("last_bid")),
    )
