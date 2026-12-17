"""Listing details and the per-category detail schemas that check them."""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

WATCH_SCHEMA = {
    "type": "object",
    "properties": {"reference": {"type": "string"}, "year": {"type": "integer"}},
    "required": ["reference"],
}


@pytest.fixture()
def api(tmp_db):
    """Root 1 > child 2 > leaf 3, and a separate root 9. Listing a is filed under 3 and was found
    by a search of 9; listing b is filed under 3 and has no search."""
    from data_dog.api import create_app
    from data_dog.db import Category, Listing, get_session

    now = datetime(2026, 11, 1)
    with get_session() as s:
        s.add_all([
            Category(id=1, slug="uhren-1"), Category(id=2, slug="armbanduhren-2", parent_id=1),
            Category(id=3, slug="herren-3", parent_id=2), Category(id=9, slug="schmuck-9"),
        ])
        for lid, source in (("a", 9), ("b", None)):
            s.add(
                Listing(
                    id=lid, title=lid, category_id=3, source_category_id=source, first_seen_at=now, last_seen_at=now
                )
            )
    return TestClient(create_app())


def test_details_without_schema_accept_any_object(api):
    r = api.post("/listings/b/details", json={"author": "agent-1", "data": {"anything": [1, 2]}})
    assert r.status_code == 201 and r.json()["schema_category_id"] is None
    api.post("/listings/b/details", json={"author": "yann", "data": {"note": "scratch on the case"}})

    rows = api.get("/listings/b/details").json()
    assert [d["author"] for d in rows] == ["agent-1", "yann"]
    assert [d["author"] for d in api.get("/listings/b/details", params={"author": "yann"}).json()] == ["yann"]

    assert api.delete(f"/listings/b/details/{rows[0]['id']}").status_code == 204
    assert len(api.get("/listings/b/details").json()) == 1
    assert api.delete(f"/listings/a/details/{rows[1]['id']}").status_code == 404  # wrong listing
    assert api.post("/listings/nope/details", json={"author": "x", "data": {}}).status_code == 404


def test_schema_is_inherited_by_the_subtree(api):
    assert api.get("/categories/3/detail-schema").json()["defined_by"] is None
    assert api.put("/categories/1/detail-schema", json=WATCH_SCHEMA).status_code == 200

    got = api.get("/categories/3/detail-schema").json()
    assert got["defined_by"] == 1 and got["detail_schema"] == WATCH_SCHEMA

    # b has no search, so its filed category 3 inherits the schema of root 1
    bad = api.post("/listings/b/details", json={"author": "agent", "data": {"year": "1960"}})
    assert bad.status_code == 422
    errors = bad.json()["detail"]["errors"]
    assert {e["path"] for e in errors} == {"", "year"}  # missing reference, wrong type for year
    ok = api.post("/listings/b/details", json={"author": "agent", "data": {"reference": "E855", "extra": True}})
    assert ok.status_code == 201 and ok.json()["schema_category_id"] == 1

    # a closer schema wins, and removing it falls back to the ancestor
    api.put("/categories/2/detail-schema", json={"type": "object", "required": ["caliber"]})
    assert api.get("/categories/3/detail-schema").json()["defined_by"] == 2
    assert api.delete("/categories/2/detail-schema").json()["defined_by"] == 1


def test_search_tree_schema_comes_before_filed_tree(api):
    api.put("/categories/1/detail-schema", json=WATCH_SCHEMA)
    api.put("/categories/9/detail-schema", json={"type": "object", "required": ["metal"]})

    # a was found by a search of 9, so 9's schema applies, not the one of its filed tree
    assert api.post("/listings/a/details", json={"author": "x", "data": {"reference": "E855"}}).status_code == 422
    r = api.post("/listings/a/details", json={"author": "x", "data": {"metal": "gold"}})
    assert r.status_code == 201 and r.json()["schema_category_id"] == 9

    # without a schema in the search tree, the filed tree's schema applies
    api.delete("/categories/9/detail-schema")
    r = api.post("/listings/a/details", json={"author": "x", "data": {"reference": "E855"}})
    assert r.json()["schema_category_id"] == 1


def test_invalid_schema_is_rejected(api):
    r = api.put("/categories/1/detail-schema", json={"type": "not-a-type"})
    assert r.status_code == 422 and r.json()["detail"]["message"] == "invalid JSON Schema"
    assert api.put("/categories/404/detail-schema", json={}).status_code == 404


def test_unresolvable_ref_is_rejected_and_never_fetched(api):
    for ref in ("#/$defs/missing", "https://example.com/schema.json"):
        r = api.put("/categories/1/detail-schema", json={"properties": {"x": {"$ref": ref}}})
        assert r.status_code == 422, ref
        assert r.json()["detail"]["errors"][0]["path"] == "properties/x"
    # a local ref works, and a "$ref" key inside data keywords is data, not a reference
    ok = {"$defs": {"ref": {"type": "string"}}, "properties": {"reference": {"$ref": "#/$defs/ref"}},
          "examples": [{"$ref": "nowhere"}]}
    assert api.put("/categories/1/detail-schema", json=ok).status_code == 200
    assert api.post("/listings/b/details", json={"author": "x", "data": {"reference": 1}}).status_code == 422


def test_schema_stored_with_a_bad_ref_fails_with_422(api):
    from data_dog.db import Category, get_session

    with get_session() as s:  # e.g. written before the PUT checked references
        s.get(Category, 1).detail_schema = {"$ref": "https://example.com/schema.json"}
    r = api.post("/listings/b/details", json={"author": "x", "data": {}})
    assert r.status_code == 422 and "does not resolve" in r.json()["detail"]["errors"][0]["message"]


def test_format_and_boolean_schemas(api):
    api.put("/categories/1/detail-schema", json={"properties": {"d": {"format": "date"}, "t": {"format": "date-time"}}})
    assert api.post("/listings/b/details", json={"author": "x", "data": {"d": "not a date"}}).status_code == 422
    assert api.post("/listings/b/details", json={"author": "x", "data": {"t": "yesterday"}}).status_code == 422
    ok = api.post("/listings/b/details", json={"author": "x", "data": {"d": "2026-11-25", "t": "2026-11-25T10:00:00Z"}})
    assert ok.status_code == 201

    assert api.put("/categories/1/detail-schema", json=False).json()["detail_schema"] is False
    assert api.post("/listings/b/details", json={"author": "x", "data": {}}).status_code == 422
    api.put("/categories/1/detail-schema", json=True)
    assert api.post("/listings/b/details", json={"author": "x", "data": {}}).status_code == 201


def test_author_is_trimmed(api):
    assert api.post("/listings/b/details", json={"author": "   ", "data": {}}).status_code == 422
    assert api.post("/listings/b/details", json={"author": " yann ", "data": {}}).json()["author"] == "yann"


def test_deleting_a_listing_deletes_its_details(api):
    from sqlalchemy import func, select

    from data_dog.db import Listing, ListingDetail, get_session

    api.post("/listings/b/details", json={"author": "x", "data": {}})
    with get_session() as s:
        s.delete(s.get(Listing, "b"))
    with get_session() as s:
        assert s.scalar(select(func.count()).select_from(ListingDetail)) == 0


def test_migration_adds_detail_schema_to_an_existing_database(tmp_path):
    from sqlalchemy import create_engine, inspect, text

    from data_dog.db import session as dbs

    path = tmp_path / "old.db"
    old = create_engine(f"sqlite:///{path}")
    with old.begin() as c:  # categories as it was before detail_schema
        c.execute(
            text(
                "CREATE TABLE categories (id INTEGER PRIMARY KEY, name VARCHAR, slug VARCHAR, parent_id INTEGER)"
            )
        )
    old.dispose()
    dbs.reset_engine()
    try:
        dbs.init_db(path)
        insp = inspect(dbs.get_engine())
        assert "detail_schema" in {c["name"] for c in insp.get_columns("categories")}
        assert insp.has_table("listing_details")
    finally:
        dbs.reset_engine()
