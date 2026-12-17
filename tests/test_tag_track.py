import math
import struct
import wave
from pathlib import Path

import pytest
from mutagen.flac import FLAC

import split_album as sa
import tag_track as tt

RATE = 44100
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
TRACK_ID = "4uLU6hMCjMI75M1A2tKUQC"
ALBUM_ID = "6dVIqQ8qmQ5GBnJ9shOYGE"
MBID = "22222222-2222-2222-2222-222222222222"
IMAGE = "https://i.discogs.com/cover.jpg"


def discogs_release(tracklist):
    return {
        "id": 4242, "title": "Test Tones", "released": "1994-00-00", "master_id": 99,
        "artists": [{"name": "Sine Wave (2)", "anv": "", "join": "&"},
                    {"name": "Square", "anv": "Sq.", "join": ""}],
        "labels": [{"name": "Test Label (3)", "catno": "TONE 001"}],
        "genres": ["Electronic"], "styles": ["House"],
        "images": [{"type": "secondary", "uri": "https://i.discogs.com/back.jpg"},
                   {"type": "primary", "uri": IMAGE}],
        "tracklist": tracklist,
    }


VINYL = [
    {"position": "", "type_": "heading", "title": "Side A"},
    {"position": "A1", "type_": "track", "title": "Tone A", "duration": "0:04"},
    {"position": "A2", "type_": "track", "title": "Tone B", "duration": "",
     "artists": [{"name": "Guest", "anv": "", "join": ""}]},
    {"position": "B", "type_": "track", "title": "Tone C", "duration": "7:39"},
]


class TestSpotifyTrackId:
    @pytest.mark.parametrize("text", [
        f"https://open.spotify.com/track/{TRACK_ID}?si=abc",
        f"spotify:track:{TRACK_ID}",
        TRACK_ID,
    ])
    def test_forms(self, text):
        assert tt.spotify_track_id(text) == TRACK_ID

    def test_album_link_rejected(self):
        with pytest.raises(sa.AppError):
            tt.spotify_track_id(f"https://open.spotify.com/album/{ALBUM_ID}")


@pytest.mark.parametrize("raw, expected", [
    ("1994-00-00", "1994"), ("1996-09-00", "1996-09"), ("1996-09-30", "1996-09-30"), ("", ""),
])
def test_discogs_date(raw, expected):
    assert tt.discogs_date(raw) == expected


@pytest.mark.parametrize("raw, expected", [("7:39", 459.0), ("1:02:03", 3723.0), ("", None), ("?", None)])
def test_duration_seconds(raw, expected):
    assert tt.duration_seconds(raw) == expected


class TestParseDiscogs:
    def test_vinyl(self):
        release, choices = tt.parse_discogs(discogs_release(VINYL), 1993)
        assert release.artist == "Sine Wave & Sq."
        assert release.label == "Test Label"
        assert release.catno == "TONE 001"
        assert (release.date, release.original_date, release.year) == ("1994", "1993", 1993)
        assert [(p, t.number, t.title) for p, t in choices] == [
            ("A1", 1, "Tone A"), ("A2", 2, "Tone B"), ("B", 3, "Tone C")]
        assert choices[1][1].artist == "Guest"
        assert choices[0][1].length == 4.0
        assert len(release.media) == 1 and len(release.media[0]) == 3

    def test_sub_tracks_share_a_number(self):
        tracks = [{"position": p, "type_": "track", "title": p} for p in ("1", "2a", "2b", "3")]
        release, choices = tt.parse_discogs(discogs_release(tracks), None)
        assert [t.number for _, t in choices] == [1, 2, 2, 3]
        assert len(release.media[0]) == 3
        assert release.original_date == "1994"

    def test_multi_disc(self):
        tracks = [{"position": p, "type_": "track", "title": p} for p in ("1-1", "1-2", "2-1")]
        release, choices = tt.parse_discogs(discogs_release(tracks), None)
        assert [(t.disc, t.number) for _, t in choices] == [(1, 1), (1, 2), (2, 1)]
        assert [len(m) for m in release.media] == [2, 1]


class TestSelectTrack:
    choices = tt.parse_discogs(discogs_release(VINYL), None)[1]

    @pytest.mark.parametrize("key, title", [("A2", "Tone B"), ("b", "Tone C"), ("3", "Tone C")])
    def test_keys(self, key, title):
        assert tt.select_track(self.choices, key, True).title == title

    def test_unknown(self):
        with pytest.raises(sa.AppError, match="positions are A1, A2, B"):
            tt.select_track(self.choices, "C1", True)

    def test_yes_needs_track(self):
        with pytest.raises(sa.AppError):
            tt.select_track(self.choices, None, True)

    def test_prompt(self, monkeypatch):
        monkeypatch.setattr("builtins.input", lambda _: "2")
        assert tt.select_track(self.choices, None, False).title == "Tone B"


class TestTrimPoints:
    def test_both_ends(self):
        assert tt.trim_points([(0.0, 1.9), (6.0, 8.0)], 8.0) == (1.9, pytest.approx(6.1))

    def test_no_silence(self):
        assert tt.trim_points([], 8.0) == (0.0, None)

    def test_middle_gap_kept(self):
        assert tt.trim_points([(3.0, 4.0)], 8.0) == (0.0, None)


def write_tone_wav(path: Path, lead: float, tone: float, tail: float) -> None:
    frames = b"\x00\x00" * int(lead * RATE)
    frames += b"".join(struct.pack("<h", int(12000 * math.sin(2 * math.pi * 440 * n / RATE)))
                       for n in range(int(tone * RATE)))
    frames += b"\x00\x00" * int(tail * RATE)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(frames)


class FakeResponse:
    def __init__(self, status=200, payload=None, content=b""):
        self.status_code = status
        self._payload = payload
        self.content = content
        self.text = ""
        self.headers = {}

    def json(self):
        return self._payload


def mb_release():
    credit = [{"name": "Sine Wave", "joinphrase": "", "artist": {"id": "artist-1"}}]
    tracks = [{"id": f"track-{i}", "position": i, "title": f"Tone {chr(64 + i)}", "length": 4000,
               "artist-credit": credit, "recording": {"id": f"rec-{i}"}} for i in (1, 2)]
    return {"id": MBID, "title": "Test Tones", "date": "1999-05-01", "artist-credit": credit,
            "release-group": {"id": "rg-1", "first-release-date": "1987-03-02"},
            "label-info": [{"catalog-number": "TONE001", "label": {"name": "Test Label"}}],
            "media": [{"position": 1, "tracks": tracks}]}


@pytest.fixture
def mocked(monkeypatch, tmp_path):
    def fake_get(url, params=None, headers=None, retries=5, timeout=30):
        if url == f"{sa.DISCOGS_API}/releases/4242":
            return FakeResponse(payload=discogs_release(VINYL))
        if url == f"{sa.DISCOGS_API}/masters/99":
            return FakeResponse(payload={"year": 1993})
        if url == IMAGE:
            return FakeResponse(content=JPEG)
        if url == f"{sa.SPOTIFY_API}/tracks/{TRACK_ID}":
            return FakeResponse(payload={"name": "Tone A", "artists": [{"name": "Sine Wave"}],
                                         "duration_ms": 4000, "album": {"id": ALBUM_ID}})
        if url == f"{sa.MB_API}/release/{MBID}":
            return FakeResponse(payload=mb_release())
        if url.startswith(sa.CAA):
            return FakeResponse(content=JPEG)
        raise AssertionError(f"unexpected GET {url}")

    monkeypatch.setattr(sa, "http_get", fake_get)
    monkeypatch.setattr(sa, "spotify_token", lambda: "tok")
    monkeypatch.setenv("DISCOGS_TOKEN", "test-token")
    src = tmp_path / "capture.wav"
    write_tone_wav(src, lead=1.5, tone=4.0, tail=2.0)
    return src


def run_tool(src, tmp_path, *extra):
    return tt.main([str(src), "--root", str(tmp_path / "out"),
                    "--genres-file", str(tmp_path / "none.yaml"), "--yes", *extra])


DISCOGS = ("--discogs-release", "https://www.discogs.com/release/4242-Test-Tones", "--track", "A1")
DST = Path("out", "Sine Wave & Sq", "Test Tones (1993)", "01 - Tone A.flac")


def test_discogs_trims_and_tags(mocked, tmp_path):
    assert run_tool(mocked, tmp_path, *DISCOGS) == 0
    audio = FLAC(tmp_path / DST)
    assert audio.info.length == pytest.approx(4.0, abs=0.25)
    assert audio["title"] == ["Tone A"]
    assert audio["albumartist"] == ["Sine Wave & Sq."]
    assert audio["tracknumber"] == ["1"]
    assert audio["tracktotal"] == ["3"]
    assert audio["date"] == ["1994"]
    assert audio["originaldate"] == ["1993"]
    assert audio["label"] == ["Test Label"]
    assert audio["genre"] == ["Electronic/House"]
    assert audio["discogs_release_id"] == ["4242"]
    assert "musicbrainz_albumid" not in audio
    assert audio.pictures[0].data == JPEG
    assert not list((tmp_path / DST).parent.glob("cover.*"))


def test_genre_override(mocked, tmp_path):
    assert run_tool(mocked, tmp_path, *DISCOGS, "--genre", "House") == 0
    assert FLAC(tmp_path / DST)["genre"] == ["House"]


def test_needs_a_release(mocked, tmp_path, capsys):
    assert run_tool(mocked, tmp_path) == 1
    assert "--discogs-release" in capsys.readouterr().err


def test_dry_run_writes_nothing(mocked, tmp_path, capsys):
    assert run_tool(mocked, tmp_path, *DISCOGS, "--dry-run") == 0
    assert not (tmp_path / "out").exists()
    assert "01 - Tone A.flac" in capsys.readouterr().out


def test_refuses_to_overwrite(mocked, tmp_path, capsys):
    assert run_tool(mocked, tmp_path, *DISCOGS) == 0
    assert run_tool(mocked, tmp_path, *DISCOGS) == 1
    assert "already exists" in capsys.readouterr().err


def test_tracklist_length_mismatch_aborts(mocked, tmp_path, capsys):
    assert run_tool(mocked, tmp_path, "--discogs-release", "4242", "--track", "B") == 1
    assert "tracklist says 7:39.000" in capsys.readouterr().err
    assert run_tool(mocked, tmp_path, "--discogs-release", "4242", "--track", "B", "--force") == 0


def test_spotify_length_check(mocked, tmp_path):
    write_tone_wav(mocked, lead=0.0, tone=12.0, tail=0.0)
    assert run_tool(mocked, tmp_path, *DISCOGS, "--spotify", TRACK_ID) == 1


def test_out_sets_exact_folder(mocked, tmp_path):
    out = tmp_path / "Sine Wave" / "Test Tones"
    assert tt.main([str(mocked), *DISCOGS, "--out", str(out), "--genre", "Test Genre",
                    "--genres-file", str(tmp_path / "none.yaml"), "--yes"]) == 0
    assert (out / "01 - Tone A.flac").is_file()


def test_out_and_root_conflict(mocked, tmp_path):
    with pytest.raises(SystemExit):
        tt.main([str(mocked), *DISCOGS, "--out", str(tmp_path / "a"), "--root", str(tmp_path / "b")])


def test_mbid(mocked, tmp_path):
    assert run_tool(mocked, tmp_path, "--mbid", MBID, "--track", "2", "--genre", "Test Genre") == 0
    audio = FLAC(tmp_path / "out" / "Sine Wave" / "Test Tones (1987)" / "02 - Tone B.flac")
    assert audio["musicbrainz_albumid"] == [MBID]
    assert audio["tracktotal"] == ["2"]
