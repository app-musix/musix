"""
Contains all the folder routes.
"""

import os
import pathlib
from pathlib import Path

from natsort import natsorted
import psutil
from flask_openapi3 import Tag
from pydantic import BaseModel, Field
from flask_openapi3 import APIBlueprint

from musix import settings
from musix.config import UserConfig
from musix.db.libdata import TrackTable
from musix.api.auth import admin_required
from musix.utils.wintools import is_windows
from musix.lib.folderslib import get_files_and_dirs, get_folders
from musix.serializers.track import serialize_track
from musix.utils.paths import is_path_within_root_dirs

tag = Tag(name="Folders", description="Get folders and tracks in a directory")
api = APIBlueprint("folder", __name__, url_prefix="/folder", abp_tags=[tag])


class FolderTree(BaseModel):
    folder: str = Field("$home", description="The folder to things from")
    sorttracksby: str = Field(
        "default",
        description="""The field to sort tracks by. Options: [
            "default",
            "album",
            "albumartists",
            "artists",
            "bitrate",
            "date",
            "disc",
            "duration",
            "last_mod",
            "lastplayed",
            "playduration",
            "playcount",
            "title",
            "filepath"
        ]""",
    )
    tracksort_reverse: bool = Field(
        False,
        description="Whether to reverse the sort order of the tracks",
    )
    sortfoldersby: str = Field(
        "lastmod",
        description="""The field to sort folders by.
        Options: [
            "default",
            "name",
            "lastmod",
            "trackcount",
        ]
        """,
    )
    foldersort_reverse: bool = Field(
        False,
        description="Whether to reverse the sort order of the folders",
    )
    start: int = Field(0, description="The start index")
    limit: int = Field(50, description="The max number of items to return")
    tracks_only: bool = Field(False, description="Whether to only get tracks")


@api.post("")
def get_folder_tree(body: FolderTree):
    """
    Get folder

    Returns a list of all the folders and tracks in the given folder.
    """
    req_dir = body.folder
    tracks_only = body.tracks_only

    config = UserConfig()
    root_dirs = config.rootDirs

    if req_dir == "$home" and "$home" in root_dirs:
        req_dir = settings.Paths().USER_HOME_DIR.as_posix()

    if req_dir == "$home":
        folders = get_folders(root_dirs)

        # if $home is a single directory, return its contents
        if len(folders) > 1:
            return {
                "folders": folders,
                "tracks": [],
            }

        if not len(folders):
            return {
                "msg": "No home directory found",
                "folders": [],
                "tracks": [],
            }, 404

        req_dir = folders[0].path

    # Resolve path to prevent directory traversal attacks
    resolved_path = pathlib.Path(req_dir).resolve()

    # Validate path is within configured root directories
    if not is_path_within_root_dirs(str(resolved_path)):
        return {
            "folders": [],
            "tracks": [],
            "error": "Path not within allowed directories",
        }, 403

    if not resolved_path.exists() or not resolved_path.is_dir():
        return {
            "folders": [],
            "tracks": [],
            "error": "Invalid directory",
        }, 400

    results = get_files_and_dirs(
        resolved_path,
        start=body.start,
        limit=body.limit,
        tracks_only=tracks_only,
        tracksortby=body.sorttracksby,
        foldersortby=body.sortfoldersby,
        tracksort_reverse=body.tracksort_reverse,
        foldersort_reverse=body.foldersort_reverse,
    )

    return results


def get_all_drives(is_win: bool = False):
    """
    Returns a list of all the drives on a Windows machine.
    """
    drives_ = psutil.disk_partitions(all=True)
    drives = [Path(d.mountpoint).as_posix() for d in drives_]

    if is_win:
        return drives
    else:
        remove = (
            "/boot",
            "/tmp",
            "/snap",
            "/var",
            "/sys",
            "/proc",
            "/etc",
            "/run",
            "/dev",
        )
        drives = [d for d in drives if not d.startswith(remove)]

    return drives


class DirBrowserBody(BaseModel):
    folder: str = Field(
        "$home",
        description="The folder to list directories from",
    )


@api.post("/dir-browser")
@admin_required()
def list_folders(body: DirBrowserBody):
    """
    List folders

    Returns a list of all the folders in the given folder.
    Used when selecting root dirs. Admin only.
    """
    req_dir = body.folder.strip()
    is_win = is_windows()

    if req_dir == "":
        req_dir = "$home"

    if req_dir == "$root":
        return {
            "folders": [{"name": d, "path": d} for d in get_all_drives(is_win=is_win)]
        }

    # Resolve path to prevent directory traversal attacks
    if req_dir == "$home":
        req_dir = settings.Paths().USER_HOME_DIR.as_posix()

    req_dir = pathlib.Path(req_dir).resolve()

    if not req_dir.exists() or not req_dir.is_dir():
        return {"folders": [], "error": "Invalid directory"}, 400

    try:
        entries = os.scandir(req_dir)
    except PermissionError:
        return {"folders": []}

    # only get dirs and remove hidden dirs
    dirs: list[dict[str, str]] = []
    for entry in entries:
        entry = pathlib.Path(entry)
        name = entry.name

        if name.startswith("$"):  # ignore windows system folder
            continue

        if name.startswith("."):  # ignore unix hidden folder
            continue

        if entry.is_dir():  # lastly, check if is dir
            dirs.append({"name": name, "path": entry.resolve().as_posix()})

    dirs = natsorted(dirs, key=lambda i: i["name"])

    # prepend the parent as ".."
    dirs.insert(0, {"name": "↑", "path": req_dir.parent.as_posix()})
    # add current dir as . at index 1
    dirs.insert(1, {"name": ". (this folder)", "path": req_dir.as_posix()})

    return {
        "folders": dirs,
    }


class GetTracksInPathQuery(BaseModel):
    path: str = Field(
        description="The path to get tracks from",
    )


@api.get("/tracks/all")
def get_tracks_in_path(query: GetTracksInPathQuery):
    """
    Get tracks in path

    Gets all (or a max of 300) tracks from the given path and its subdirectories.

    Used when adding tracks to the queue.
    """
    # Resolve path to prevent directory traversal
    resolved_path = Path(query.path).resolve()

    # Validate path is within root directories
    if not is_path_within_root_dirs(str(resolved_path)):
        return {"tracks": [], "error": "Path not within allowed directories"}, 403

    tracks = TrackTable.get_tracks_in_path(str(resolved_path))
    tracks = (serialize_track(t) for t in tracks if Path(t.filepath).exists())

    return {
        "tracks": list(tracks)[:300],
    }
