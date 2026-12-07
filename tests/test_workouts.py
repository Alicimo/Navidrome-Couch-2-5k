import hashlib
import random
import shutil
import subprocess
import wave
from pathlib import Path

import httpx
import numpy as np
import pytest
from streamlit.testing.v1 import AppTest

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

    store = Store(database)
    assert store.interrupt() == [interrupted_id]
    assert store.playlists() == ("run", "walk")
    assert store.history()[0].status == "failed"
    assert store.get(run_id).completed_at
    assert store.get(run_id).workout == workout


def test_custom_editor_reopens_and_preserves_a_reordered_draft(tmp_path, monkeypatch):
    monkeypatch.setenv("COUCH25K_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COUCH25K_MEDIA_DIR", str(tmp_path / "audio"))
    monkeypatch.delenv("NAVIDROME_URL", raising=False)
    store = Store(tmp_path / "workouts.sqlite3")
    workout = Workout("Custom workout", (Section(Activity.WALK, 8), Section(Activity.RUN, 12)))
    run_id = store.create(workout, "run", "walk")
    store.update(run_id, "ready")

    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py").run()
    app.get("button_group")[0].select("History").run()
    app.button(key=f"edit-{run_id}").click().run()
    assert app.get("button_group")[0].value == "Custom workout"
    assert [field.value for field in app.text_input] == ["0:08", "0:12"]
    app.text_input[0].set_value("1:02").run()
    next(button for button in app.button if button.label == "Move down" and not button.proto.disabled).click().run()
    app.get("button_group")[0].select("NHS plan").run()
    app.get("button_group")[0].select("Custom workout").run()
    assert [field.value for field in app.text_input] == ["0:12", "1:02"]
    assert not list(app.exception)


def test_schedule_preserves_section_start_and_uses_spare_tail():
    class FixtureSources:
        def take(self, pool, target, previous):
            track = pool.take(target / audio.RATE, previous)
            return track.id, audio.PCM(Path(track.id), round(track.seconds * audio.RATE))

    workout = Workout("Custom", (Section(Activity.WALK, 4), Section(Activity.RUN, 10)))
    walking = audio.TrackPool([Track("a", 7)], random.Random(1))
    running = audio.TrackPool([Track("b", 6), Track("c", 6)], random.Random(1))
    clips = audio.schedule(workout, FixtureSources(), running, walking, lambda message: None)
    assert [clip.start / audio.RATE for clip in clips] == [0, 4, 9]
    assert [clip.end / audio.RATE for clip in clips] == [5, 10, 14]


def make_tone(path, seconds, hz):
    samples = np.arange(round(seconds * audio.RATE))
    tone = (np.sin(samples * (2 * np.pi * hz / audio.RATE)) * 12000).astype("<i2")
    with wave.open(str(path), "wb") as writer:
        writer.setparams((2, 2, audio.RATE, 0, "NONE", "not compressed"))
        writer.writeframes(np.repeat(tone[:, None], 2, axis=1).tobytes())
    return audio.PCM(path, len(tone))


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

    monkeypatch.setattr(audio, "spoken", lambda text, scratch, number: make_tone(scratch / f"cue-{number}.wav", 0.1, 880))
    which = shutil.which
    monkeypatch.setattr(audio.shutil, "which", lambda program: "fixture" if program == "espeak-ng" else which(program))
    workout = Workout("Custom", (Section(Activity.WARM_UP, 2), Section(Activity.RUN, 4), Section(Activity.COOL_DOWN, 2)))
    output = tmp_path / "workout.m4a"
    with httpx.Client(transport=httpx.MockTransport(upstream)) as client:
        navidrome = Navidrome(NavidromeConfig("http://navidrome.test", "test-user", "test-password"), client)
        assert [playlist.name for playlist in navidrome.playlists()] == ["Running", "Walking"]
        audio.render(navidrome, workout, "r", "w", output, lambda message: None, scratch_dir=tmp_path)
    assert [(endpoint, track_id) for endpoint, track_id in requests if endpoint == "stream"] == [
        ("stream", "bad"), ("stream", "walk"), ("stream", "run"),
    ]
    data = output.read_bytes()
    assert data.index(b"moov") < data.index(b"mdat")
    pcm = subprocess.check_output([
        "ffmpeg", "-v", "error", "-i", str(output), "-f", "s16le", "-ac", "1", "-",
    ])
    samples = np.frombuffer(pcm, dtype="<i2")
    assert 8.09 < len(samples) / audio.RATE < 8.14
    for time in (0, 2, 6, 8):
        # A spoken cue is represented by 880 Hz in these fixtures.
        first = round((time + 0.02) * audio.RATE)
        window = samples[first:first + audio.RATE // 25]
        peak = np.argmax(np.abs(np.fft.rfft(window))) * 25
        assert abs(peak - 880) <= 25
