from types import SimpleNamespace

import pytest
from flask_openapi3 import OpenAPI

from musix.api import getall as getall_api
from musix.models.album import Album
from musix.store.albums import AlbumStore
from musix.store.albumtypes import AlbumTypeStore

ARTISTHASH = "a" * 16


def make_album(title: str, albumhash: str, created_date: int = 0) -> Album:
    return Album(
        albumartists=[{"name": "Composer", "artisthash": ARTISTHASH}],
        albumhash=albumhash,
        artisthashes=[ARTISTHASH],
        base_title=title,
        color="",
        blurhash="",
        created_date=created_date,
        date=0,
        duration=0,
        genres=[],
        genrehashes=[],
        og_title=title,
        title=title,
        trackcount=1,
        lastplayed=0,
        playcount=0,
        playduration=0,
        extra={},
    )


@pytest.fixture(autouse=True)
def clean_album_types(database):
    AlbumTypeStore.overrides = {}
    yield
    AlbumTypeStore.overrides = {}


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setattr(
        getall_api,
        "UserConfig",
        lambda: SimpleNamespace(
            artistArticleAwareSorting=False,
            artistSortingArticles=set(),
        ),
    )

    app = OpenAPI(__name__)
    app.register_api(getall_api.api)
    return app.test_client()


def test_getall_albums_filters_by_kind_before_total_and_pagination(http, monkeypatch):
    regular = make_album("Regular Album", "1" * 16, created_date=1_700_000_300)
    ost_one = make_album("Movie OST 1", "2" * 16, created_date=1_700_000_200)
    ost_two = make_album("Movie OST 2", "3" * 16, created_date=1_700_000_100)
    ep = make_album("Short EP", "4" * 16, created_date=1_700_000_400)

    AlbumTypeStore.set(ost_one.albumhash, "soundtrack")
    AlbumTypeStore.set(ost_two.albumhash, "soundtrack")
    AlbumTypeStore.set(ep.albumhash, "ep")

    monkeypatch.setattr(
        AlbumStore,
        "albummap",
        {
            a.albumhash: SimpleNamespace(album=a, trackhashes={a.albumhash + "1"})
            for a in (regular, ost_one, ost_two, ep)
        },
    )

    res = http.get(
        "/getall/albums",
        query_string={"kind": "soundtrack", "sortby": "created_date", "reverse": "1", "start": 0, "limit": 1},
    )
    data = res.get_json()

    assert res.status_code == 200
    assert data["total"] == 2
    assert len(data["items"]) == 1
    assert data["items"][0]["albumhash"] == ost_one.albumhash
    assert data["items"][0]["album_type"] == "soundtrack"

    res_page2 = http.get(
        "/getall/albums",
        query_string={"kind": "soundtrack", "sortby": "created_date", "reverse": "1", "start": 1, "limit": 1},
    )
    data_page2 = res_page2.get_json()

    assert res_page2.status_code == 200
    assert data_page2["total"] == 2
    assert [i["albumhash"] for i in data_page2["items"]] == [ost_two.albumhash]


def test_getall_albums_without_kind_returns_all(http, monkeypatch):
    regular = make_album("Regular Album", "1" * 16, created_date=1_700_000_100)
    ost = make_album("Movie OST", "2" * 16, created_date=1_700_000_200)
    AlbumTypeStore.set(ost.albumhash, "soundtrack")

    monkeypatch.setattr(
        AlbumStore,
        "albummap",
        {
            a.albumhash: SimpleNamespace(album=a, trackhashes={a.albumhash + "1"})
            for a in (regular, ost)
        },
    )

    res = http.get("/getall/albums")
    data = res.get_json()

    assert res.status_code == 200
    assert data["total"] == 2
    assert {i["albumhash"] for i in data["items"]} == {regular.albumhash, ost.albumhash}
