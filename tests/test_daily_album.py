import hashlib
from datetime import datetime
from types import SimpleNamespace

import pytest
from flask_openapi3 import OpenAPI

from musix.api import home as home_api
from musix.models.album import Album
from musix.store.albums import AlbumStore
from musix.store.albumtypes import AlbumTypeStore
from musix.store.tracks import TrackStore

ARTISTHASH = "a" * 16


def make_album(
    title: str,
    albumhash: str,
    trackcount: int = 3,
    duration: int = 600,
    fav_userids: list[int] | None = None,
) -> Album:
    return Album(
        albumartists=[{"name": "Artist", "artisthash": ARTISTHASH}],
        albumhash=albumhash,
        artisthashes=[ARTISTHASH],
        base_title=title,
        color="",
        blurhash="",
        created_date=0,
        date=0,
        duration=duration,
        genres=[],
        genrehashes=[],
        og_title=title,
        title=title,
        trackcount=trackcount,
        lastplayed=0,
        playcount=0,
        playduration=0,
        extra={},
        fav_userids=list(fav_userids or []),
    )


@pytest.fixture(autouse=True)
def clean_album_types(database):
    AlbumTypeStore.overrides = {}
    yield
    AlbumTypeStore.overrides = {}


@pytest.fixture
def http():
    app = OpenAPI(__name__)
    app.register_api(home_api.api)
    return app.test_client()


def test_daily_album_empty_library(http, monkeypatch):
    monkeypatch.setattr(AlbumStore, "albummap", {})

    res = http.get("/nothome/daily-album")
    data = res.get_json()

    assert res.status_code == 200
    assert data["album"] is None
    assert data["date"] == datetime.now().date().isoformat()


def test_daily_album_is_deterministic_and_enriched(http, monkeypatch):
    userid = 7
    monkeypatch.setattr(home_api, "get_current_userid", lambda: userid)
    monkeypatch.setattr("musix.models.album.get_current_userid", lambda: userid)

    albums = [
        make_album("Album C", "c" * 16, trackcount=1, duration=100, fav_userids=[userid]),
        make_album("Album A", "a" * 16, trackcount=1, duration=100, fav_userids=[userid]),
        make_album("Album B", "b" * 16, trackcount=1, duration=100, fav_userids=[userid]),
    ]
    sorted_albums = sorted(albums, key=lambda a: a.albumhash)
    today_iso = datetime.now().date().isoformat()
    seed = hashlib.sha256(f"{today_iso}:{userid}".encode()).hexdigest()
    expected = sorted_albums[int(seed, 16) % len(sorted_albums)]

    trackhashes = {f"{expected.albumhash}-1", f"{expected.albumhash}-2"}
    monkeypatch.setattr(
        AlbumStore,
        "albummap",
        {
            a.albumhash: SimpleNamespace(
                album=a,
                trackhashes=trackhashes if a.albumhash == expected.albumhash else set(),
            )
            for a in albums
        },
    )
    monkeypatch.setattr(
        TrackStore,
        "get_tracks_by_trackhashes",
        classmethod(
            lambda cls, hashes: [
                SimpleNamespace(duration=180),
                SimpleNamespace(duration=240),
            ]
            if set(hashes) == trackhashes
            else []
        ),
    )

    first = http.get("/nothome/daily-album")
    second = http.get("/nothome/daily-album")

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.get_json() == second.get_json()

    data = first.get_json()
    assert data["date"] == today_iso
    assert data["album"]["albumhash"] == expected.albumhash
    assert data["album"]["type"] == "album"
    assert data["album"]["trackcount"] == 2
    assert data["album"]["count"] == 2
    assert data["album"]["duration"] == 420
    assert data["album"]["is_favorite"] is True


def test_daily_album_fallback_fields_when_tracks_missing(http, monkeypatch):
    monkeypatch.setattr(home_api, "get_current_userid", lambda: 1)
    monkeypatch.setattr("musix.models.album.get_current_userid", lambda: 1)

    album = make_album("Fallback Album", "f" * 16, trackcount=5, duration=1234, fav_userids=[])
    monkeypatch.setattr(
        AlbumStore,
        "albummap",
        {album.albumhash: SimpleNamespace(album=album, trackhashes=set())},
    )
    monkeypatch.setattr(
        TrackStore,
        "get_tracks_by_trackhashes",
        classmethod(lambda cls, hashes: []),
    )

    res = http.get("/nothome/daily-album")
    data = res.get_json()

    assert res.status_code == 200
    assert data["album"]["albumhash"] == album.albumhash
    assert data["album"]["trackcount"] == 5
    assert data["album"]["count"] == 5
    assert data["album"]["duration"] == 1234
    assert data["album"]["is_favorite"] is False
