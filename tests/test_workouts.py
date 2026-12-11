import hashlib
import random
import shutil
import subprocess
import wave
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import numpy as np
import pytest
from litestar.testing import TestClient

from app import create_app
from couch25k import audio
from couch25k.navidrome import Navidrome, NavidromeConfig, Track
from couch25k.storage import RenderInProgress, Store
from couch25k.workouts import Activity, NHS_WEEKS, Section, Workout


def test_nhs_week_choices_and_durations():
    assert tuple(map(len, NHS_WEEKS)) == (1, 1, 1, 1, 3, 3, 1, 1, 1)
    assert [[workout.seconds for workout in week] for week in NHS_WEEKS] == [
        [1710], [1740], [1500], [1890], [1860, 1860, 1800], [2040, 1980, 2100], [2100], [2280], [2400],
    ]
    for workout in (workout for week in NHS_WEEKS for workout in week):
        assert workout.sections[0] == Section(Activity.WARM_UP, 300)
        assert workout.sections[-1] == Section(Activity.COOL_DOWN, 300)
        assert all(section.activity == (Activity.RUN if index % 2 == 0 else Activity.WALK)
                   for index, section in enumerate(workout.sections[1:-1]))


def test_track_selection_prefers_fits_before_fallback_and_reuses_tracks():
    tracks = [Track("unknown"), Track("short", 275), Track("fits", 305), Track("outside", 331)]
    pool = audio.TrackPool(tracks, random.Random(1))
    assert pool.take(300, None).id == "fits"
    assert pool.take(300, "fits").id == "short"
    fallback = pool.take(300, "short").id
    last = pool.take(300, fallback).id
    assert {fallback, last} == {"unknown", "outside"}
    assert pool.take(300, last).id == "fits"
    assert pool.take(300, "fits").id == "short"


def test_database_history_survives_restart(tmp_path):
    database = tmp_path / "workouts.sqlite3"
    store = Store(database)
    workout = Workout("Custom workout", (Section(Activity.WALK, 5), Section(Activity.RUN, 10)))
    store.save_playlists("run", "walk")
    run_id = store.create(workout, "run", "walk")
    with pytest.raises(RenderInProgress):
        store.create(workout, "run", "walk")
    store.update(run_id, "ready")
    store.complete(store.get(run_id))
    interrupted_id = store.create(workout, "run", "walk")
    store.update(interrupted_id, "preparing", "Encoding the finished workout", encoding_progress=42)

    store = Store(database)
    assert store.interrupt() == [interrupted_id]
    assert store.playlists() == ("run", "walk")
    assert store.history()[0].status == "failed"
    assert store.get(interrupted_id).encoding_progress is None
    assert store.get(run_id).completed_at
    assert store.get(run_id).workout == workout


def test_custom_workout_and_media_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("COUCH25K_DATA_DIR", str(tmp_path))
    media = tmp_path / "audio"
    media.mkdir()
    monkeypatch.setenv("COUCH25K_MEDIA_DIR", str(media))
    monkeypatch.delenv("NAVIDROME_URL", raising=False)
    store = Store(tmp_path / "workouts.sqlite3")
    workout = Workout("Custom workout", (Section(Activity.WALK, 8), Section(Activity.RUN, 12)))
    run_id = store.create(workout, "run", "walk")
    store.update(run_id, "ready")
    (media / f"{run_id}.m4a").write_bytes(b"mock-audio")

    with TestClient(create_app()) as client:
        nhs = client.get("/")
        assert '<ol class="intervals">' in nhs.text
        assert '<span>Run</span><time datetime="PT60S">1:00</time>' in nhs.text
        assert 'Each workout starts and ends with a 5-minute walk.' in nhs.text
        assert '<span>Warm-up walk</span>' not in nhs.text
        history = client.get("/?view=history")
        assert f"from_run={run_id}" in history.text
        custom = client.get(f"/?view=custom&from_run={run_id}")
        assert custom.text.index('value="0:08"') < custom.text.index('value="0:12"')
        invalid = urlencode([("activity", "Walk"), ("duration", "0:00"), ("activity", "Run"), ("duration", "0:12")])
        error = client.post("/runs", content=invalid, follow_redirects=False,
                            headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert error.status_code == 303
        assert "above+zero" in error.headers["location"]

        player = client.get(f"/runs/{run_id}")
        url = f"/app/static/{run_id}/Custom%20workout.m4a"
        assert f'<audio controls preload="metadata" src="{url}"' in player.text
        vlc_url = player.text.split('href="vlc-x-callback:', 1)[1].split('"', 1)[0]
        vlc_link = urlsplit(f"vlc-x-callback:{vlc_url}")
        assert (vlc_link.netloc, vlc_link.path) == ("x-callback-url", "/stream")
        assert parse_qs(vlc_link.query) == {"url": [f"http://testserver.local{url}"]}
        response = client.get(url, headers={"Range": "bytes=0-1"})
        assert response.status_code == 206
        assert response.headers["content-type"] == "audio/mp4"
        assert response.headers["content-range"] == "bytes 0-1/10"
        assert response.headers["content-disposition"] == "inline; filename*=utf-8''Custom%20workout.m4a"
        assert response.content == b"mo"
        assert client.head(url).headers["content-length"] == "10"
        assert client.get(url, headers={"Range": "bytes=100-"}).status_code == 416
        assert client.get(f"/app/static/{run_id}.m4a").content == b"mock-audio"
        assert client.get(f"/app/static/{run_id}/Other.m4a").status_code == 404
        assert client.post(f"/runs/{run_id}/complete", follow_redirects=False).status_code == 303
        assert store.get(run_id).completed_at

        preparing_id = store.create(workout, "run", "walk")
        status_url = f"/runs/{preparing_id}/status"
        assert client.get(status_url).json() == {
            "status": "preparing", "message": "Getting music and cues ready", "encoding_progress": None,
        }
        assert "data-encoding-progress hidden" in client.get(f"/runs/{preparing_id}").text

        store.update(preparing_id, "preparing", "Encoding the finished workout", encoding_progress=42)
        assert client.get(status_url).json() == {
            "status": "preparing", "message": "Encoding the finished workout", "encoding_progress": 42,
        }
        encoding_page = client.get(f"/runs/{preparing_id}").text
        assert 'max="100" value="42"' in encoding_page
        assert 'aria-hidden="true">42%</span>' in encoding_page
        assert "Open in VLC" not in encoding_page

        store.update(preparing_id, "ready")
        assert client.get(status_url).json() == {"status": "ready", "message": "", "encoding_progress": None}


def test_schedule_preserves_section_start_and_uses_spare_tail():
    class FixtureSources:
        def take(self, pool, target, previous):
            track = pool.take(target / audio.RATE, previous)
            return track.id, audio.PCM(Path(track.id), round(track.seconds * audio.RATE))

    workout = Workout("Custom", (Section(Activity.WALK, 4), Section(Activity.RUN, 10)))
    walking = audio.TrackPool([Track("a", 7)], random.Random(1))
    running = audio.TrackPool([Track("b", 6), Track("c", 6)], random.Random(1))
    clips = audio.schedule(workout, FixtureSources(), running, walking, lambda message: None)
    assert [clip.start / audio.RATE for clip in clips] == [0, 4, 8]
    assert [clip.end / audio.RATE for clip in clips] == [6, 10, 14]


def make_tone(path, seconds, hz, *, channels=2):
    samples = np.arange(round(seconds * audio.RATE))
    tone = (np.sin(samples * (2 * np.pi * hz / audio.RATE)) * 12000).astype("<i2")
    with wave.open(str(path), "wb") as writer:
        writer.setparams((channels, 2, audio.RATE, 0, "NONE", "not compressed"))
        writer.writeframes(np.repeat(tone[:, None], channels, axis=1).tobytes())
    return audio.PCM(path, len(tone))


def test_cue_schedule_warns_for_long_sections_and_counts_down_to_boundaries():
    workout = Workout("Custom", (
        Section(Activity.WARM_UP, 300),
        Section(Activity.RUN, 90),
        Section(Activity.WALK, 5),
        Section(Activity.RUN, 180),
    ))
    assert [(start // audio.RATE, name) for start, name in audio.cue_schedule(workout)] == [
        (0, "direct/warm-up.wav"),
        (240, "warning-60/run.wav"),
        (298, "countdown/run.wav"),
        (388, "countdown/walk.wav"),
        (395, "direct/run.wav"),
        (545, "warning-30/finish.wav"),
        (573, "countdown/finish.wav"),
    ]
    short_workout = Workout("Short", (Section(Activity.WALK, 1),))
    assert audio.cue_schedule(short_workout)[-1] == (audio.RATE, "direct/finish.wav")


def test_bundled_cues_fit_mix_headroom():
    for group in ("direct", "countdown", "warning-30", "warning-60"):
        for target in (*audio.CUE_TARGETS.values(), "finish"):
            cue = audio.load_cue(f"{group}/{target}.wav")
            with wave.open(str(cue.path), "rb") as reader:
                voice = audio.read_pcm(reader, cue.frames).astype(np.int32)
            assert voice.shape == (cue.frames, 1)
            peak = np.max(np.abs(voice))
            assert 0 < peak < 32767 * (1 - 0.8 * audio.DUCK_GAIN)


def test_cue_ducks_music_gradually_on_both_sides(tmp_path):
    silent_cue = make_tone(tmp_path / "cue.wav", 0.2, 0)
    start = audio.RATE
    end = start + silent_cue.frames
    music = np.full((2 * audio.RATE, audio.CHANNELS), 10000, dtype=audio.SAMPLE)

    audio.mix_cues(music, [(start, silent_cue)])

    padding = audio.RATE // 2
    assert music[start - padding - 1, 0] == 10000
    assert 6200 < music[start - padding // 2, 0] < 6400
    assert music[start, 0] == music[end - 1, 0] == 2600
    assert 6200 < music[end + padding // 2, 0] < 6400
    assert music[end + padding, 0] == 10000


def test_music_stays_ducked_through_countdown_and_transition(tmp_path):
    silent_cue = make_tone(tmp_path / "cue.wav", 3.2, 0, channels=1)
    music = np.full((6 * audio.RATE, audio.CHANNELS), 10000, dtype=audio.SAMPLE)

    audio.mix_cues(music, [(audio.RATE, silent_cue)])

    end = audio.RATE + silent_cue.frames
    assert np.all(music[audio.RATE:end] == 2600)
    assert music[audio.RATE - audio.CUE_PADDING - 1, 0] == 10000
    assert music[end + audio.CUE_PADDING, 0] == 10000


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for the render test")
def test_render_and_navidrome_protocol(tmp_path, monkeypatch):
    walk = make_tone(tmp_path / "walk.wav", 5, 220).path.read_bytes()
    run = make_tone(tmp_path / "run.wav", 3, 440).path.read_bytes()
    requests = []

    def upstream(request):
        endpoint = request.url.path.removesuffix(".view").split("/")[-1]
        params = request.url.params
        assert params["t"] == hashlib.md5(f"test-password{params['s']}".encode()).hexdigest()
        assert params["u"] == "test-user"
        requests.append((endpoint, params.get("id")))
        body = {"status": "ok"}
        if endpoint == "getPlaylists":
            body["playlists"] = {"playlist": [{"id": "w", "name": "Walking"}, {"id": "r", "name": "Running"}]}
        elif endpoint == "getPlaylist":
            entries = [{"id": "bad", "duration": 2}, {"id": "walk", "duration": 5}] if params["id"] == "w" else [
                {"id": "run", "duration": 3}
            ]
            body["playlist"] = {"entry": entries}
        elif endpoint == "stream":
            assert params["format"] == "raw"
            payload = {"walk": walk, "run": run, "bad": b"unplayable"}[params["id"]]
            return httpx.Response(200, content=payload)
        return httpx.Response(200, json={"subsonic-response": body})

    def load_fixture_cue(name):
        seconds = 3.2 if name.startswith("countdown/") else 0.1
        return make_tone(tmp_path / name.replace("/", "-"), seconds, 880, channels=1)

    monkeypatch.setattr(audio, "load_cue", load_fixture_cue)
    workout = Workout("Custom", (Section(Activity.WARM_UP, 2), Section(Activity.RUN, 6), Section(Activity.COOL_DOWN, 6)))
    output = tmp_path / "workout.m4a"
    encoding_progress = []
    with httpx.Client(transport=httpx.MockTransport(upstream)) as client:
        navidrome = Navidrome(NavidromeConfig("http://navidrome.test", "test-user", "test-password"), client)
        assert [playlist.name for playlist in navidrome.playlists()] == ["Running", "Walking"]
        audio.render(navidrome, workout, "r", "w", output, lambda message: None, scratch_dir=tmp_path,
                     report_encoding=lambda message, percent: encoding_progress.append(percent))
    assert encoding_progress == sorted(set(encoding_progress))
    assert encoding_progress[0] == 0
    assert 0 < encoding_progress[1] < 100
    assert encoding_progress[-1] == 100
    assert [(endpoint, track_id) for endpoint, track_id in requests if endpoint == "stream"] == [
        ("stream", "bad"), ("stream", "walk"), ("stream", "run"),
    ]
    data = output.read_bytes()
    assert data.index(b"moov") < data.index(b"mdat")
    pcm = subprocess.check_output([
        "ffmpeg", "-v", "error", "-i", str(output), "-f", "s16le", "-ac", "1", "-",
    ])
    samples = np.frombuffer(pcm, dtype="<i2")
    assert 15.19 < len(samples) / audio.RATE < 15.24
    for time in (0, 2, 6, 8, 12, 14, 15):
        # A spoken cue is represented by 880 Hz in these fixtures.
        first = round((time + 0.02) * audio.RATE)
        window = samples[first:first + audio.RATE // 25]
        peak = np.argmax(np.abs(np.fft.rfft(window))) * 25
        assert abs(peak - 880) <= 25
