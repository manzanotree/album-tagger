"""Trim and tag a single recorded track using its Spotify link.

Spotify gives the track's ISRC and album. The ISRC finds the recording in
MusicBrainz, and the release that best matches the Spotify album supplies the
tags: titles, track number, label, original year and IDs. Genres work as in
split_album.py. Silence at both ends is trimmed. The file is written to
<Album Artist>/<Album> (<Year>)/NN - Title.ext, or into --out, with embedded
cover art, so it sits beside album tracks from split_album.py.
"""

from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import split_album as sa

MAX_CANDIDATES = 5
EDGE = sa.SNAP_PAD + 0.05
TAIL_PAD = 0.1


@dataclass
class SpotifyTrack:
    title: str
    artist: str
    isrc: str
    disc: int
    number: int
    length: float
    album_id: str
    album: str
    layout: list[int]


def spotify_track_id(text: str) -> str:
    """Track ID from an open.spotify.com URL, a spotify:track: URI or a bare ID."""
    m = re.search(r"track[/:]([A-Za-z0-9]{22})", text) or re.fullmatch(r"\s*([A-Za-z0-9]{22})\s*", text)
    if not m:
        raise sa.AppError(f"cannot parse Spotify track from {text!r}")
    return m.group(1)


def fetch_spotify_track(arg: str) -> SpotifyTrack:
    headers = {"Authorization": f"Bearer {sa.spotify_token()}"}
    t = sa.get_json(f"{sa.SPOTIFY_API}/tracks/{spotify_track_id(arg)}", None, headers)
    isrc = (t.get("external_ids") or {}).get("isrc")
    if not isrc:
        raise sa.AppError("Spotify has no ISRC for this track. Pass --mbid")
    album = t["album"]
    lengths = sa.fetch_spotify_lengths(album["id"])
    discs = sorted({d for d, _ in lengths})
    return SpotifyTrack(
        title=t["name"], artist=", ".join(a["name"] for a in t["artists"]), isrc=isrc,
        disc=t["disc_number"], number=t["track_number"], length=t["duration_ms"] / 1000,
        album_id=album["id"], album=album["name"],
        layout=[sum(1 for d, _ in lengths if d == disc) for disc in discs],
    )


def recording_ids(isrc: str) -> list[str]:
    try:
        data = sa.get_json(f"{sa.MB_API}/isrc/{isrc}", {"fmt": "json"})
    except sa.AppError:
        return []
    return [r["id"] for r in data.get("recordings", [])]


def browse_releases(recording_id: str) -> list[dict[str, Any]]:
    releases: list[dict[str, Any]] = []
    while True:
        page = sa.get_json(f"{sa.MB_API}/release", {
            "recording": recording_id, "inc": "release-groups+media",
            "limit": 100, "offset": len(releases), "fmt": "json"})
        releases += page.get("releases", [])
        if not page.get("releases") or len(releases) >= page.get("release-count", 0):
            return releases


def normalize_title(text: str) -> str:
    """Lowercase, without edition notes like "(Deluxe)" or "- Remastered 2011"."""
    text = unicodedata.normalize("NFKC", text).lower()
    text = re.sub(r"\s*[(\[][^)\]]*(edition|deluxe|remaster|expanded|version)[^)\]]*[)\]]", "", text)
    text = re.sub(r"\s+-\s+.*(edition|deluxe|remaster|expanded|version).*$", "", text)
    return re.sub(r"[’`]", "'", text).strip()


def rank_releases(releases: list[dict[str, Any]], sp: SpotifyTrack) -> list[dict[str, Any]]:
    """Best match for the Spotify album first. Earlier keys outweigh later ones."""
    album = normalize_title(sp.album)

    def key(r: dict[str, Any]) -> tuple:
        group = r.get("release-group") or {}
        media = r.get("media") or []
        return (
            r.get("status") != "Official",
            "Compilation" in (group.get("secondary-types") or []),
            normalize_title(r.get("title", "")) != album,
            [m.get("track-count") for m in media] != sp.layout,
            any(m.get("format") != "Digital Media" for m in media),
            not r.get("date"),
            r.get("date") or "",
        )
    return sorted(releases, key=key)


def find_track(release: sa.Release, sp: SpotifyTrack, recs: list[str]) -> sa.Track | None:
    tracks = [t for medium in release.media for t in medium]
    by_recording = [t for t in tracks if t.recording_id in recs]
    if by_recording:
        at_spot = [t for t in by_recording if (t.disc, t.number) == (sp.disc, sp.number)]
        return (at_spot or by_recording)[0]
    return next((t for t in tracks if (t.disc, t.number) == (sp.disc, sp.number)), None)


def pick_release(sp: SpotifyTrack, recs: list[str]) -> tuple[sa.Release, sa.Track]:
    """First ranked release with the recording at Spotify's disc and track number."""
    releases = {r["id"]: r for rec in recs for r in browse_releases(rec)}
    if not releases:
        raise sa.AppError(f"MusicBrainz has no releases for ISRC {sp.isrc}. Pass --mbid")
    ranked = rank_releases(list(releases.values()), sp)
    fallback = None
    for candidate in ranked[:MAX_CANDIDATES]:
        release = sa.fetch_release(candidate["id"])
        track = find_track(release, sp, recs)
        if track and (track.disc, track.number) == (sp.disc, sp.number):
            return release, track
        if track and fallback is None:
            fallback = (release, track)
    if fallback:
        sa.warn("no release has the track at Spotify's position. Using the best match")
        return fallback
    raise sa.AppError("could not place the track on a MusicBrainz release. Pass --mbid")


def trim_points(silences: list[tuple[float, float]], duration: float) -> tuple[float, float | None]:
    """Cut silence at the start and end. End is None when the audio runs to the end."""
    start, end = 0.0, None
    if silences and silences[0][0] <= EDGE:
        start = silences[0][1]
    if silences and silences[-1][1] >= duration - EDGE and silences[-1][0] > start:
        end = min(duration, silences[-1][0] + TAIL_PAD)
    return start, end


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = sa.ArgsFileParser(description=__doc__.splitlines()[0], fromfile_prefix_chars="@")
    p.add_argument("input_file")
    p.add_argument("--spotify", required=True, metavar="TRACK", help="Spotify track URL or ID")
    p.add_argument("--mbid", help="MusicBrainz release ID (found from the ISRC if omitted)")
    p.add_argument("--discogs-release", help="Discogs release ID or URL")
    p.add_argument("--genre", help="override genre")
    p.add_argument("--decade", action="store_true", help="prefix decade for decade_genres (e.g. 80s/Rock)")
    p.add_argument("--min-silence", type=float, default=sa.MIN_SILENCE,
                   help=f"shortest gap in seconds that counts as silence (default {sa.MIN_SILENCE:g})")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--root", type=Path, default=Path.cwd(),
                       help="folder that gets Artist/Album (Year)/ (default: current folder)")
    where.add_argument("--out", type=Path, help="exact album folder, e.g. to match one on the server")
    p.add_argument("--format", choices=["flac", "mp3", "m4a", "same"], default="same")
    p.add_argument("--genres-file", type=Path, default=sa.DEFAULT_GENRES_FILE)
    p.add_argument("--dry-run", action="store_true", help="print the plan and write nothing")
    p.add_argument("--yes", action="store_true", help="non-interactive. Take best guesses")
    p.add_argument("--force", action="store_true", help="proceed despite a length mismatch")
    return p.parse_args(argv)


def run(args: argparse.Namespace) -> None:
    sa.check_tools()
    src = Path(args.input_file)
    if not src.is_file():
        raise sa.AppError(f"no such file: {src}")
    probe = sa.probe_audio(src)
    mode = sa.choose_mode(probe.codec, args.format)

    if not args.genres_file.exists():
        sa.warn(f"{args.genres_file} not found. Run build_genre_map.py first for consistent genres")
    cfg = sa.GenreConfig.from_raw(sa.load_genre_config(args.genres_file))

    sp = fetch_spotify_track(args.spotify)
    recs = recording_ids(sp.isrc)
    if args.mbid:
        release = sa.fetch_release(args.mbid)
        track = find_track(release, sp, recs)
        if track is None:
            raise sa.AppError(f"release {args.mbid} has no track {sp.disc}-{sp.number}")
    elif recs:
        release, track = pick_release(sp, recs)
    else:
        raise sa.AppError(f"MusicBrainz has no recording with ISRC {sp.isrc}. Pass --mbid")

    genre, discogs, _ = sa.pick_genre(args, release, cfg)

    silences = sa.detect_silence(src, probe.duration, min_len=args.min_silence)
    start, end = trim_points(silences, probe.duration)
    length = (end if end is not None else probe.duration) - start
    if abs(length - sp.length) > sa.DURATION_TOLERANCE:
        msg = f"trimmed file is {sa.fmt_time(length)}, Spotify is {sa.fmt_time(sp.length)}"
        if not args.force:
            raise sa.AppError(f"{msg}. Wrong track? Use --force to continue")
        sa.warn(msg)

    multi_disc = len(release.media) > 1
    medium = release.media[track.disc - 1]
    out_dir = args.out.expanduser() if args.out else sa.default_out_dir(release, args.root.expanduser())
    dst = out_dir / sa.track_filename(track, len(medium), multi_disc, mode.ext)
    tags = sa.build_tags(release, track, len(medium), genre, str(discogs["id"]) if discogs else None)

    print(f"Spotify:   {sp.artist} - {sp.title}  [{sp.album}, {sp.disc}-{sp.number}, ISRC {sp.isrc}]")
    print(f"Release:   {release.artist} - {release.title} ({release.year or '?'})  [{release.mbid}]")
    print(f"Genre:     {genre or '-'}")
    print(f"Mode:      {mode.label}")
    print(f"Trim:      {sa.fmt_time(start)} to {sa.fmt_time(end if end is not None else probe.duration)}"
          f"  ({sa.fmt_time(length)}, Spotify {sa.fmt_time(sp.length)})")
    print(f"Output:    {dst}\n\nTags:")
    for key, value in tags.items():
        if value not in (None, "", []):
            print(f"  {key:<20} {', '.join(sa.as_list(value))}")
    if args.dry_run:
        return
    if dst.exists():
        raise sa.AppError(f"already exists: {dst}")

    cover = sa.fetch_cover(release, sp.album_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    sa.ffmpeg_cut(src, dst, start, end, mode, probe.sample_rate)
    sa.write_tags(dst, tags, cover)
    sa.info(f"wrote {dst}")


def main(argv: list[str] | None = None) -> int:
    sa.load_dotenv(Path(__file__).with_name(".env"))
    args = parse_args(argv)
    try:
        run(args)
    except sa.AppError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
