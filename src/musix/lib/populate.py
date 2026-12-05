import functools
import os
import multiprocessing as mp
from pathlib import Path
from requests import ReadTimeout
from requests import ConnectionError as RequestConnectionError
import logging

from musix import settings
from musix.lib.artistlib import CheckArtistImages
from musix.lib.coverart import album_art_needs_refresh, refresh_album_art
from musix.models import Album, Artist
from musix.models.track import Track
from musix.store.albums import AlbumStore
from musix.store.artists import ArtistStore
from musix.utils.network import has_connection
from musix.utils.progressbar import tqdm
from musix.lib.colorlib import ProcessAlbumColors, ProcessArtistColors

log = logging.getLogger(__name__)


class CordinateMedia:
    """
    Cordinates the extracting of thumbnails
    """

    def __init__(self, instance_key: str, overwrite_track_thumbnails: bool = False):
        ProcessTrackThumbnails(overwrite_track_thumbnails=overwrite_track_thumbnails)
        ProcessAlbumColors()
        ProcessArtistColors()

        tried_to_download_new_images = False

        if has_connection():
            tried_to_download_new_images = True
            try:
                CheckArtistImages()
            except (RequestConnectionError, ReadTimeout) as e:
                log.error(
                    "Internet connection lost. Downloading artist images suspended."
                )
                log.error(e)  # REVIEW More informations = good
        else:
            log.warning("No internet connection. Downloading artist images suspended!")

        # Re-process the new artist images.
        if tried_to_download_new_images:
            ProcessArtistColors()


def get_image(tracks: list[Track], paths=None, overwrite_track_thumbnails: bool = False):
    """
    Refresh album art for a group of tracks from a folder cover or embedded tags.
    """
    if not tracks:
        return

    if paths is None:
        paths = settings.Paths()

    refresh_album_art(
        tracks[0].albumhash,
        Path(tracks[0].folder),
        [track.filepath for track in tracks],
        paths,
        overwrite=overwrite_track_thumbnails,
    )


class ProcessTrackThumbnails:
    """
    Extracts the album art from all albums in album store.
    """

    def extract(self, albums: list[Album], overwrite_track_thumbnails: bool):
        """
        Extracts the album art with platform-specific logic.
        """

        cpus = max(1, os.cpu_count() // 2)

        albumsMap = ( AlbumStore.get_album_tracks(album.albumhash) for album in albums )

        # Create process pool with worker function
        with mp.Pool(processes=cpus) as pool:
            worker = functools.partial(
                get_image,
                paths=settings.Paths(),
                overwrite_track_thumbnails=overwrite_track_thumbnails,
            )
            # Process files and track progress

            results = list(
                tqdm(
                    pool.imap_unordered(worker, albumsMap),
                    total=len(albums),
                    desc="Extracting track images",
                )
            )

            list(results)

    def __init__(self, overwrite_track_thumbnails: bool) -> None:
        """
        Extracts thumbs for albums that have no cache, a stale folder
        cover, or when a full overwrite was requested.
        """
        paths = settings.Paths()
        albums = []

        for album in AlbumStore.get_flat_list():
            tracks = AlbumStore.get_album_tracks(album.albumhash)
            if not tracks:
                continue

            folder = Path(tracks[0].folder)
            if album_art_needs_refresh(
                album.albumhash,
                folder,
                paths,
                overwrite=overwrite_track_thumbnails,
            ):
                albums.append(album)

        self.extract(albums, overwrite_track_thumbnails=overwrite_track_thumbnails)
