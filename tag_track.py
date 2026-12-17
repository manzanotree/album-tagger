"""Trim and tag a single recorded track from its Discogs release.

Tags come from Discogs by default: titles, artists, track number, label,
catalog number, year (the master's year as the original) and cover art.
--mbid uses a MusicBrainz release instead. --track picks the track by its
position (A1, B, 2), or the script asks. Silence at both ends is trimmed and
the length is checked against Spotify (--spotify) or the tracklist. The file
goes to <Album Artist>/<Album> (<Year>)/NN - Title.ext, or into --out.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import split_album as sa

EDGE = sa.SNAP_PAD + 0.05
TAIL_PAD = 0.1

Choice = tuple[str, sa.Track]


@dataclass
class SpotifyTrack:
    title: str
    artist: str
    length: float
    album_id: str


def spotify_track_id(text: str) -> str:
    """Track ID from an open.spotify.com URL, a spotify:track: URI or a bare ID."""
    m = re.search(r"track[/:]([A-Za-z0-9]{22})", text) or re.fullmatch(r"\s*([A-Za-z0-9]{22})\s*", text)
    if not m:
        raise sa.AppError(f"cannot parse Spotify track from {text!r}")
    return m.group(1)


def fetch_spotify_track(arg: str) -> SpotifyTrack:
    headers = {"Authorization": f"Bearer {sa.spotify_token()}"}
    t = sa.get_json(f"{sa.SPOTIFY_API}/tracks/{spotify_track_id(arg)}", None, headers)
    return SpotifyTrack(t["name"], ", ".join(a["name"] for a in t["artists"]),
                        t["duration_ms"] / 1000, t["album"]["id"])


# ---------------------------------------------------------------- Discogs

def discogs_get(path: str) -> dict[str, Any]:
    if not os.environ.get("DISCOGS_TOKEN"):
        raise sa.AppError("Discogs needs DISCOGS_TOKEN in .env")
    return sa.get_json(f"{sa.DISCOGS_API}/{path}", headers=sa.discogs_headers())


def discogs_artists(artists: list[dict[str, Any]]) -> str:
    """Join Discogs credits, using name variations and dropping " (2)" suffixes."""
    out = ""
    for i, a in enumerate(artists):
        out += re.sub(r" \(\d+\)$", "", a.get("anv") or a.get("name", ""))
        join = (a.get("join") or "").strip()
        if i < len(artists) - 1:
            out += ", " if join in ("", ",") else f" {join} "
    return out


def discogs_date(text: str) -> str:
    """Drop unknown parts: 1994-00-00 becomes 1994."""
    return re.sub(r"(-00)+$", "", text or "")


def duration_seconds(text: str) -> float | None:
    parts = (text or "").split(":")
    if not text or not all(p.isdigit() for p in parts):
        return None
    seconds = 0.0
    for p in parts:
        seconds = seconds * 60 + int(p)
    return seconds


def parse_discogs(data: dict[str, Any], master_year: int | None) -> tuple[sa.Release, list[Choice]]:
    artist = discogs_artists(data.get("artists", []))
    labels = data.get("labels") or [{}]
    date = discogs_date(data.get("released") or str(data.get("year") or ""))
    choices: list[Choice] = []
    counts: dict[int, int] = {}
    for t in data.get("tracklist", []):
        if t.get("type_", "track") != "track":
            continue
        position = t.get("position", "")
        # Numbered positions keep their number, so 5a and 5b are both track 5. Vinyl sides count up.
        m = re.fullmatch(r"(?:(?:CD|DVD)?(\d+)[-.])?(\d+)[a-z]?", position, re.IGNORECASE)
        disc = int(m.group(1)) if m and m.group(1) else 1
        counts[disc] = int(m.group(2)) if m else counts.get(disc, 0) + 1
        choices.append((position, sa.Track(
            disc=disc, number=counts[disc], title=t.get("title", ""),
            artist=discogs_artists(t["artists"]) if t.get("artists") else artist,
            artist_ids=[], length=duration_seconds(t.get("duration", "")),
            recording_id="", track_id="")))
    unique: dict[tuple[int, int], sa.Track] = {}
    for _, t in choices:
        unique.setdefault((t.disc, t.number), t)
    media = [[t for (d, _), t in unique.items() if d == disc] for disc in sorted(counts)]
    release = sa.Release(
        mbid="", title=data.get("title", ""), artist=artist, artist_ids=[], date=date,
        original_date=str(master_year) if master_year else date,
        label=re.sub(r" \(\d+\)$", "", labels[0].get("name", "")), catno=labels[0].get("catno", ""),
        release_group_id="", discogs_ids=[str(data["id"])], media=media)
    return release, choices


def fetch_discogs(arg: str) -> tuple[sa.Release, list[Choice], dict[str, Any]]:
    release_id = sa.discogs_id_from(arg)
    if not release_id:
        raise sa.AppError(f"cannot parse Discogs release from {arg!r}")
    data = discogs_get(f"releases/{release_id}")
    master_year = None
    if data.get("master_id"):
        try:
            master_year = discogs_get(f"masters/{data['master_id']}").get("year") or None
        except sa.AppError as exc:
            sa.warn(f"Discogs master: {exc}")
    release, choices = parse_discogs(data, master_year)
    return release, choices, data


def discogs_cover(data: dict[str, Any]) -> bytes | None:
    images = sorted(data.get("images", []), key=lambda im: im.get("type") != "primary")
    for im in images[:2]:
        try:
            resp = sa.http_get(im["uri"], retries=sa.COVER_RETRIES, timeout=sa.COVER_TIMEOUT)
        except sa.AppError as exc:
            sa.warn(f"Discogs cover art: {exc}")
            return None
        if resp.status_code == 200 and resp.content:
            return resp.content
    return None


# ---------------------------------------------------------------- tracks

def mb_choices(release: sa.Release) -> list[Choice]:
    multi = len(release.media) > 1
    return [(f"{t.disc}-{t.number}" if multi else str(t.number), t)
            for medium in release.media for t in medium]


def select_track(choices: list[Choice], key: str | None, assume_yes: bool) -> sa.Track:
    """By position (A1, B, 2-3), else by order in the tracklist. Asks without --track."""
    if not choices:
        raise sa.AppError("release has no tracks")
    if key is None:
        if assume_yes and len(choices) > 1:
            raise sa.AppError("pass --track with --yes")
        options = [f"{pos:>4}  {t.title}  {sa.fmt_time(t.length) if t.length else ''}".rstrip()
                   for pos, t in choices]
        return choices[sa.choose("Which track?", options, assume_yes)][1]
    wanted = key.replace(" ", "").lower()
    for pos, track in choices:
        if pos.replace(" ", "").lower() == wanted:
            return track
    if key.isdigit() and 1 <= int(key) <= len(choices):
        return choices[int(key) - 1][1]
    raise sa.AppError(f"--track {key}: positions are {', '.join(p for p, _ in choices)}")


def trim_points(silences: list[tuple[float, float]], duration: float) -> tuple[float, float | None]:
    """Cut silence at the start and end. End is None when the audio runs to the end."""
    start, end = 0.0, None
    if silences and silences[0][0] <= EDGE:
        start = silences[0][1]
    if silences and silences[-1][1] >= duration - EDGE and silences[-1][0] > start:
        end = min(duration, silences[-1][0] + TAIL_PAD)
    return start, end


# ---------------------------------------------------------------- main

def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = sa.ArgsFileParser(description=__doc__.splitlines()[0], fromfile_prefix_chars="@")
    p.add_argument("input_file")
    p.add_argument("--discogs-release", help="Discogs release ID or URL (tags, genre and cover)")
    p.add_argument("--mbid", help="tag from this MusicBrainz release instead")
    p.add_argument("--track", help="track position on the release, e.g. A1, B or 2")
    p.add_argument("--spotify", metavar="TRACK", help="Spotify track URL or ID, for the length check")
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
    if not (args.discogs_release or args.mbid):
        raise sa.AppError("pass --discogs-release (or --mbid)")
    sa.check_tools()
    src = Path(args.input_file)
    if not src.is_file():
        raise sa.AppError(f"no such file: {src}")
    probe = sa.probe_audio(src)
    mode = sa.choose_mode(probe.codec, args.format)

    if not args.genres_file.exists():
        sa.warn(f"{args.genres_file} not found. Run build_genre_map.py first for consistent genres")
    cfg = sa.GenreConfig.from_raw(sa.load_genre_config(args.genres_file))

    discogs: dict[str, Any] | None = None
    if args.mbid:
        release = sa.fetch_release(args.mbid)
        choices = mb_choices(release)
    else:
        release, choices, discogs = fetch_discogs(args.discogs_release)
    track = select_track(choices, args.track, args.yes)
    sp = fetch_spotify_track(args.spotify) if args.spotify else None

    if discogs is None:
        genre, discogs, _ = sa.pick_genre(args, release, cfg)
    elif args.genre:
        genre = args.genre
    else:
        result = sa.resolve_genre(discogs.get("genres", []), discogs.get("styles", []), [], cfg,
                                  release.year, args.decade)
        for w in result.warnings:
            sa.warn(w)
        genre = sa.confirm_genre(result, cfg, args.genres_file, not (args.yes or args.dry_run))

    silences = sa.detect_silence(src, probe.duration, min_len=args.min_silence)
    start, end = trim_points(silences, probe.duration)
    length = (end if end is not None else probe.duration) - start
    expected, source = (sp.length, "Spotify") if sp else (track.length, "tracklist")
    if expected and abs(length - expected) > sa.DURATION_TOLERANCE:
        msg = f"trimmed file is {sa.fmt_time(length)}, {source} says {sa.fmt_time(expected)}"
        if not args.force:
            raise sa.AppError(f"{msg}. Wrong track? Use --force to continue")
        sa.warn(msg)

    multi_disc = len(release.media) > 1
    medium = release.media[track.disc - 1]
    out_dir = args.out.expanduser() if args.out else sa.default_out_dir(release, args.root.expanduser())
    dst = out_dir / sa.track_filename(track, len(medium), multi_disc, mode.ext)
    tags = sa.build_tags(release, track, len(medium), genre, str(discogs["id"]) if discogs else None)

    source_id = f"MusicBrainz {release.mbid}" if args.mbid else f"Discogs r{release.discogs_ids[0]}"
    print(f"Release:   {release.artist} - {release.title} ({release.year or '?'})  [{source_id}]")
    if sp:
        print(f"Spotify:   {sp.artist} - {sp.title}")
    print(f"Genre:     {genre or '-'}")
    print(f"Mode:      {mode.label}")
    print(f"Trim:      {sa.fmt_time(start)} to {sa.fmt_time(end if end is not None else probe.duration)}"
          f"  ({sa.fmt_time(length)}, {source} {sa.fmt_time(expected) if expected else '?'})")
    print(f"Output:    {dst}\n\nTags:")
    for key, value in tags.items():
        if value not in (None, "", []):
            print(f"  {key:<20} {', '.join(sa.as_list(value))}")
    if args.dry_run:
        return
    if dst.exists():
        raise sa.AppError(f"already exists: {dst}")

    if args.mbid:
        cover = sa.fetch_cover(release, sp.album_id if sp else None)
    else:
        cover = discogs_cover(discogs)
        if cover is None and sp:
            cover = sa.fetch_spotify_cover(sp.album_id)
        if cover is None:
            sa.warn("no cover art")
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
