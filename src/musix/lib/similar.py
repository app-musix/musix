"""
Similar artists, worked out from the genres of the music in the library.
"""

from musix.store.artists import ArtistStore


def _genres(artist) -> set[str]:
    hashes = artist.genrehashes or []

    if isinstance(hashes, str):
        hashes = hashes.split()

    return set(hashes)


def similar_artists(artisthash: str, limit: int = 0):
    """
    Artists that share genres with the given one, most alike first. The score
    is the share of genres in common (Jaccard). An artist without genres, or
    an unknown one, has no similar artists.
    """
    artist = ArtistStore.get_artist_by_hash(artisthash)

    if artist is None:
        return []

    genres = _genres(artist)

    if not genres:
        return []

    scored = []

    for other in ArtistStore.get_flat_list():
        if other.artisthash == artisthash:
            continue

        other_genres = _genres(other)
        common = len(genres & other_genres)

        if common:
            scored.append((common / len(genres | other_genres), other))

    scored.sort(key=lambda item: (-item[0], item[1].name.lower()))
    result = [other for _, other in scored]

    return result[:limit] if limit else result
