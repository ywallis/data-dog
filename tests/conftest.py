import gzip
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def category_html() -> str:
    with gzip.open(FIXTURES / "agrar-forst-bauen-79574.page1.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


@pytest.fixture(scope="session")
def article_html() -> str:
    with gzip.open(FIXTURES / "jaeger-lecoultre-memovox-gold.article.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    from data_dog import config
    from data_dog.db import session as dbs

    path = tmp_path / "test.db"
    monkeypatch.setattr(config.settings, "db_path", path)
    monkeypatch.setattr(config.settings, "database_url", None)  # never touch a real server
    dbs.reset_engine()
    dbs.init_db(path)
    yield path
    dbs.reset_engine()
