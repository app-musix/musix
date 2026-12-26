import hashlib
from datetime import datetime

from flask_openapi3 import Tag
from flask_openapi3 import APIBlueprint
from pydantic import BaseModel, Field

from musix.api.apischemas import GenericLimitSchema
from musix.lib.home.recentlyadded import get_recently_added_items
from musix.lib.home.get_recently_played import get_recently_played
from musix.serializers.album import serialize_for_card
from musix.store.albums import AlbumStore
from musix.store.homepage import HomepageStore
from musix.store.tracks import TrackStore
from musix.utils.auth import get_current_userid

bp_tag = Tag(name="Home", description="Homepage items")
api = APIBlueprint("home", __name__, url_prefix="/nothome", abp_tags=[bp_tag])


@api.get("/recents/added")
def get_recently_added(query: GenericLimitSchema):
    """
    Get recently added
    """
    return {"items": get_recently_added_items(query.limit)}


@api.get("/recents/played")
def get_recent_plays(query: GenericLimitSchema):
    """
    Get recently played
    """
    return {"items": get_recently_played(query.limit)}


class HomepageItem(BaseModel):
    limit: int = Field(
        default=9, description="The max number of items per group to return"
    )


@api.get("/")
def homepage_items(query: HomepageItem):
    return HomepageStore.get_homepage_items(limit=query.limit)


@api.get("/daily-album")
def get_daily_album():
    """
    Get the deterministic daily recommended album for the current user.
    """
    today_iso = datetime.now().date().isoformat()
    albums = sorted(AlbumStore.get_flat_list(), key=lambda a: a.albumhash)

    if not albums:
        return {"album": None, "date": today_iso}

    userid = get_current_userid()
    seed = hashlib.sha256(f"{today_iso}:{userid}".encode()).hexdigest()
    album = albums[int(seed, 16) % len(albums)]

    entry = AlbumStore.albummap.get(album.albumhash)
    if entry is not None and entry.trackhashes:
        tracks = TrackStore.get_tracks_by_trackhashes(entry.trackhashes)
        trackcount = len(entry.trackhashes)
        duration = sum(t.duration for t in tracks) if tracks else album.duration
    else:
        trackcount = album.trackcount
        duration = album.duration

    album_dict = serialize_for_card(album)
    album_dict["trackcount"] = trackcount
    album_dict["duration"] = duration
    album_dict["is_favorite"] = album.is_favorite
    album_dict["count"] = trackcount

    return {"album": album_dict, "date": today_iso}