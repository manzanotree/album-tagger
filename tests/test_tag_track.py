import math
import struct
import wave
from pathlib import Path

import pytest
from mutagen.flac import FLAC

import split_album as sa
import tag_track as tt

RATE = 44100
MBID = "22222222-2222-2222-2222-222222222222"
OTHER = "33333333-3333-3333-3333-333333333333"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
TRACK_ID = "4uLU6hMCjMI75M1A2tKUQC"
ALBUM_ID = "6dVIqQ8qmQ5GBnJ9shOYGE"


def sp_track(**overrides):
    base = dict(title="Tone B", artist="Sine Wave", isrc="USX", disc=1, number=2, length=4.0,
                album_id=ALBUM_ID, album="Test Tones (Deluxe Edition)", layout=[3])
    base.update(overrides)
    return tt.SpotifyTrack(**base)


def browse_entry(mbid, title="Test Tones", status="Official", layout=(3,), fmt="Digital Media",
                 date="1999-05-01", secondary=()):
    return {"id": mbid, "title": title, "status": status, "date": date,
            "release-group": {"secondary-types": list(secondary)},
            "media": [{"track-count": n, "format": fmt} for n in layout]}


def mb_release(mbid, recordings):
    credit = [{"name": "Sine Wave", "joinphrase": "", "artist": {"id": "artist-1"}}]
    tracks = [{"id": f"track-{i}", "position": i, "title": f"Tone {chr(64 + i)}", "length": 4000,
               "artist-credit": credit, "recording": {"id": rec, "title": f"Tone {chr(64 + i)}"}}
              for i, rec in enumerate(recordings, 1)]
    return {"id": mbid, "title": "Test Tones", "date": "1999-05-01", "artist-credit": credit,
            "release-group": {"id": "rg-1", "first-release-date": "1987-03-02"},
            "label-info": [{"catalog-number": "TONE001", "label": {"name": "Test Label"}}],
            "media": [{"position": 1, "tracks": tracks}]}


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
    ("Test Tones (Deluxe Edition)", "test tones"),
    ("Test Tones [Expanded Edition]", "test tones"),
    ("Test Tones - Remastered 2011", "test tones"),
    ("Don’t Stop (Live)", "don't stop (live)"),
])
def test_normalize_title(raw, expected):
    assert tt.normalize_title(raw) == expected


class TestRankReleases:
    def test_prefers_official_matching_layout_digital(self):
        releases = [
            browse_entry("bootleg", status="Bootleg"),
            browse_entry("comp", title="Hits", secondary=["Compilation"]),
            browse_entry("cd", fmt="CD"),
            browse_entry("short", layout=(2,)),
            browse_entry("best"),
        ]
        assert [r["id"] for r in tt.rank_releases(releases, sp_track())][0] == "best"

    def test_earliest_date_breaks_ties(self):
        releases = [browse_entry("late", date="2005"), browse_entry("undated", date=""),
                    browse_entry("early", date="1999")]
        assert [r["id"] for r in tt.rank_releases(releases, sp_track())] == ["early", "late", "undated"]


class TestFindTrack:
    def test_by_recording(self):
        release = sa.parse_release(mb_release(MBID, ["rec-a", "rec-b", "rec-c"]))
        assert tt.find_track(release, sp_track(), ["rec-b"]).number == 2

    def test_by_position_without_recording(self):
        release = sa.parse_release(mb_release(MBID, ["rec-a", "rec-b", "rec-c"]))
        assert tt.find_track(release, sp_track(number=3), []).number == 3

    def test_missing(self):
        release = sa.parse_release(mb_release(MBID, ["rec-a"]))
        assert tt.find_track(release, sp_track(number=5), []) is None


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


@pytest.fixture
def mocked(monkeypatch, tmp_path):
    releases = {MBID: mb_release(MBID, ["rec-a", "rec-b", "rec-c"]),
                OTHER: mb_release(OTHER, ["rec-b", "rec-a", "rec-c"])}
    browse = [browse_entry(MBID), browse_entry(OTHER, date="1990")]

    def fake_get(url, params=None, headers=None, retries=5, timeout=30):
        if url == f"{sa.SPOTIFY_API}/tracks/{TRACK_ID}":
            return FakeResponse(payload={
                "name": "Tone B", "artists": [{"name": "Sine Wave"}], "external_ids": {"isrc": "USX"},
                "disc_number": 1, "track_number": 2, "duration_ms": 4000,
                "album": {"id": ALBUM_ID, "name": "Test Tones (Deluxe Edition)"}})
        if url == f"{sa.SPOTIFY_API}/albums/{ALBUM_ID}/tracks":
            return FakeResponse(payload={"items": [
                {"disc_number": 1, "track_number": n, "duration_ms": 4000} for n in (1, 2, 3)]})
        if url == f"{sa.MB_API}/isrc/USX":
            return FakeResponse(payload={"recordings": [{"id": "rec-b"}]})
        if url == f"{sa.MB_API}/release" and params["recording"] == "rec-b":
            return FakeResponse(payload={"releases": browse, "release-count": len(browse)})
        for mbid, data in releases.items():
            if url == f"{sa.MB_API}/release/{mbid}":
                return FakeResponse(payload=data)
        if url.startswith(sa.CAA):
            return FakeResponse(content=JPEG)
        raise AssertionError(f"unexpected GET {url}")

    monkeypatch.setattr(sa, "http_get", fake_get)
    monkeypatch.setattr(sa, "spotify_token", lambda: "tok")
    src = tmp_path / "capture.wav"
    write_tone_wav(src, lead=1.5, tone=4.0, tail=2.0)
    return src


def run_tool(src, tmp_path, *extra):
    return tt.main([str(src), "--spotify", f"https://open.spotify.com/track/{TRACK_ID}",
                    "--root", str(tmp_path / "out"), "--genre", "Test Genre",
                    "--genres-file", str(tmp_path / "none.yaml"), "--yes", *extra])


def test_trims_and_tags(mocked, tmp_path):
    assert run_tool(mocked, tmp_path) == 0
    dst = tmp_path / "out" / "Sine Wave" / "Test Tones (1987)" / "02 - Tone B.flac"
    audio = FLAC(dst)
    assert audio.info.length == pytest.approx(4.0, abs=0.25)
    assert audio["title"] == ["Tone B"]
    assert audio["tracknumber"] == ["2"]
    assert audio["tracktotal"] == ["3"]
    assert audio["musicbrainz_albumid"] == [MBID]
    assert audio["label"] == ["Test Label"]
    assert audio["genre"] == ["Test Genre"]
    assert audio.pictures[0].data == JPEG
    assert not list(dst.parent.glob("cover.*"))


def test_dry_run_writes_nothing(mocked, tmp_path, capsys):
    assert run_tool(mocked, tmp_path, "--dry-run") == 0
    assert not (tmp_path / "out").exists()
    assert "02 - Tone B.flac" in capsys.readouterr().out


def test_refuses_to_overwrite(mocked, tmp_path, capsys):
    assert run_tool(mocked, tmp_path) == 0
    assert run_tool(mocked, tmp_path) == 1
    assert "already exists" in capsys.readouterr().err


def test_length_mismatch_aborts(mocked, tmp_path, capsys):
    write_tone_wav(mocked, lead=0.0, tone=12.0, tail=0.0)
    assert run_tool(mocked, tmp_path) == 1
    assert "Wrong track?" in capsys.readouterr().err
    assert run_tool(mocked, tmp_path, "--force") == 0


def test_out_sets_exact_folder(mocked, tmp_path):
    out = tmp_path / "Sine Wave" / "Test Tones"
    assert tt.main([str(mocked), "--spotify", TRACK_ID, "--out", str(out), "--genre", "Test Genre",
                    "--genres-file", str(tmp_path / "none.yaml"), "--yes"]) == 0
    assert (out / "02 - Tone B.flac").is_file()


def test_out_and_root_conflict(mocked, tmp_path):
    with pytest.raises(SystemExit):
        tt.main([str(mocked), "--spotify", TRACK_ID, "--out", str(tmp_path / "a"),
                 "--root", str(tmp_path / "b")])


def test_mbid_override(mocked, tmp_path):
    assert run_tool(mocked, tmp_path, "--mbid", OTHER) == 0
    dst = tmp_path / "out" / "Sine Wave" / "Test Tones (1987)" / "01 - Tone A.flac"
    assert FLAC(dst)["musicbrainz_albumid"] == [OTHER]
