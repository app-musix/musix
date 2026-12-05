from types import SimpleNamespace

import pytest
from flask import Flask
from flask_jwt_extended import JWTManager

from musix.api import settings as settings_api
from musix.lib.similar import similar_artists
from musix.store.artists import ArtistMapEntry, ArtistStore


def artist(name, genres):
    return SimpleNamespace(artisthash=name, name=name, genrehashes=genres)


@pytest.fixture
def store(monkeypatch):
    artists = [
        artist("rock1", ["rock", "indie"]),
        artist("rock2", ["rock", "indie"]),
        artist("rock3", ["rock", "pop", "metal"]),
        artist("jazz", ["jazz"]),
        artist("none", []),
        artist("texto", "rock indie"),
    ]
    monkeypatch.setattr(
        ArtistStore,
        "artistmap",
        {a.artisthash: ArtistMapEntry(a, set(), set()) for a in artists},
    )


def names(items):
    return [a.name for a in items]


def test_the_closest_genres_come_first(store):
    assert names(similar_artists("rock1")) == ["rock2", "texto", "rock3"]


def test_the_artist_is_not_similar_to_itself(store):
    assert "rock1" not in names(similar_artists("rock1"))


def test_no_genre_in_common_is_not_similar(store):
    assert "jazz" not in names(similar_artists("rock1"))


def test_artist_without_genres_or_unknown_has_none(store):
    assert similar_artists("none") == []
    assert similar_artists("ninguem") == []


def test_limit(store):
    assert len(similar_artists("rock1", limit=1)) == 1


@pytest.fixture
def http(monkeypatch):
    app = Flask(__name__)
    app.config["JWT_SECRET_KEY"] = "test"
    JWTManager(app)
    app.register_blueprint(settings_api.api)
    monkeypatch.setattr(settings_api.PluginTable, "get_all", classmethod(lambda cls: []))
    return app.test_client()


def ask(http, monkeypatch, roles):
    monkeypatch.setattr(settings_api, "current_user", {"roles": roles})
    return http.get("/notsettings").get_json()


def test_users_do_not_see_server_id_or_folders(http, monkeypatch):
    config = ask(http, monkeypatch, [])

    for key in ("serverId", "rootDirs", "excludeDirs", "lastfmApiKey", "lastfmApiSecret"):
        assert key not in config


def test_admins_see_server_id_and_folders(http, monkeypatch):
    config = ask(http, monkeypatch, ["admin"])

    for key in ("serverId", "rootDirs", "excludeDirs"):
        assert key in config

    assert "lastfmApiSecret" not in config
