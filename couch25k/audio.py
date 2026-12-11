import random
import shutil
import subprocess
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import numpy as np

from couch25k.navidrome import Navidrome, NavidromeError, Track
from couch25k.workouts import Activity, Workout

RATE = 44_100
CHANNELS = 2
CROSSFADE = RATE * 2
MUSIC_EDGE_FADE = RATE // 2
CUE_PADDING = RATE // 2
CUE_EDGE_FADE = RATE // 20
DUCK_GAIN = 0.26
SAMPLE = np.dtype("<i2")
BLOCK = RATE * 4
COMMAND_TIMEOUT = 600
CUES = {
    Activity.WARM_UP: "Start your warm-up walk.",
    Activity.RUN: "Start running.",
    Activity.WALK: "Start walking.",
    Activity.COOL_DOWN: "Start your cool-down walk.",
}
FINISH = "Workout complete."
COUNTDOWN = ("Three.", "Two.", "One.")
MIN_COUNTDOWN_SECTION = 6


class AudioError(Exception):
    pass


class TrackPool:
    def __init__(self, tracks: list[Track], rng: random.Random):
        self.tracks = {track.id: track for track in tracks}
        self.unused = dict(self.tracks)
        self.rng = rng

    def take(self, seconds: float, previous: str | None) -> Track:
        if not self.tracks:
            raise AudioError("A selected playlist has no usable tracks. Check the playlist in Navidrome.")
        if not self.unused:
            self.unused = dict(self.tracks)
        choices = [track for track in self.unused.values() if track.id != previous]
        choices = choices or list(self.unused.values())
        tolerance = min(seconds * 0.1, 30)
        covering = []
        shorter = []
        for track in choices:
            duration = track.seconds
            if duration is not None and abs(duration - seconds) <= tolerance:
                (covering if duration >= seconds else shorter).append(track)
        track = self.rng.choice(covering or shorter or choices)
        self.unused.pop(track.id)
        return track

    def discard(self, track_id: str):
        self.tracks.pop(track_id, None)
        self.unused.pop(track_id, None)


@dataclass(frozen=True)
class PCM:
    path: Path
    frames: int


@dataclass
class Clip:
    audio: PCM
    start: int
    frames: int
    track_id: str

    @property
    def end(self) -> int:
        return self.start + self.frames


def command(args: list[str], failure: str):
    try:
        subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=COMMAND_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        raise AudioError(failure) from None


def decode(source: Path, destination: Path) -> PCM:
    command(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-y", "-i", str(source), "-map", "0:a:0",
         "-ar", str(RATE), "-ac", str(CHANNELS), "-c:a", "pcm_s16le", str(destination)],
        "FFmpeg could not decode the audio.",
    )
    try:
        with wave.open(str(destination), "rb") as audio:
            frames = audio.getnframes()
    except (wave.Error, EOFError):
        raise AudioError("FFmpeg did not produce usable audio.") from None
    if frames < 1:
        raise AudioError("The audio is empty.")
    return PCM(destination, frames)


class Sources:
    def __init__(self, navidrome: Navidrome, scratch: Path):
        self.navidrome = navidrome
        self.scratch = scratch
        self.cache: dict[str, PCM | None] = {}

    def take(self, pool: TrackPool, target: int, previous: str | None) -> tuple[str, PCM]:
        while True:
            track = pool.take(target / RATE, previous)
            if track.id not in self.cache:
                raw = self.scratch / "download"
                wav = self.scratch / f"track-{len(self.cache)}.wav"
                try:
                    self.navidrome.download(track, raw)
                    self.cache[track.id] = decode(raw, wav)
                except (NavidromeError, AudioError):
                    self.cache[track.id] = None
                    wav.unlink(missing_ok=True)
                finally:
                    raw.unlink(missing_ok=True)
            if (audio := self.cache[track.id]) is not None:
                return track.id, audio
            pool.discard(track.id)


def schedule(workout: Workout, sources: Sources, running: TrackPool | None, walking: TrackPool | None,
             report: Callable[[str], None]) -> list[Clip]:
    clips: list[Clip] = []
    boundary = 0
    for index, section in enumerate(workout.sections, 1):
        report(f"Selecting and fetching tracks · section {index} of {len(workout.sections)}")
        pool = running if section.activity == Activity.RUN else walking
        assert pool is not None
        cursor = boundary
        boundary += section.seconds * RATE
        first = True
        while cursor < boundary:
            last = clips[-1] if clips else None
            remaining = boundary - cursor
            target = remaining if first else remaining + min(CROSSFADE, last.frames // 2)
            track_id, audio = sources.take(pool, target, last.track_id if last else None)
            overlap = 0
            if last:
                prior_end = clips[-2].end if len(clips) > 1 else last.start
                unblended = last.end - max(last.start, prior_end)
                overlap = min(CROSSFADE, unblended // 2, audio.frames // 2)
                if first:
                    # The incoming track starts on the cue. Blend the spare tail of the outgoing track.
                    last.frames += min(overlap, last.audio.frames - last.frames, remaining // 2)
                    overlap = 0
            start = cursor - overlap
            frames = min(audio.frames, boundary - start)
            clips.append(Clip(audio, start, frames, track_id))
            cursor = start + frames
            first = False
    return clips


def read_pcm(reader: wave.Wave_read, frames: int) -> np.ndarray:
    return np.frombuffer(reader.readframes(frames), dtype=SAMPLE).reshape(-1, CHANNELS)


def ramp(frames: int) -> np.ndarray:
    return np.linspace(0, 1, frames, dtype=np.float32)[:, None]


def mix_music(output: np.memmap, clips: list[Clip]):
    previous_end = 0
    for index, clip in enumerate(clips):
        overlap = previous_end - clip.start
        next_start = clips[index + 1].start if index + 1 < len(clips) else clip.end
        fade_in = min(MUSIC_EDGE_FADE, clip.frames // 2) if overlap == 0 else 0
        fade_out = min(MUSIC_EDGE_FADE, (clip.frames - overlap) // 2) if next_start == clip.end else 0
        with wave.open(str(clip.audio.path), "rb") as reader:
            pos = clip.start
            if overlap:
                weights = ramp(overlap)
                incoming = read_pcm(reader, overlap) * (0.8 * weights)
                output[pos:pos + overlap] = output[pos:pos + overlap] * (1 - weights) + incoming
                pos += overlap
            if fade_in:
                output[pos:pos + fade_in] = read_pcm(reader, fade_in) * (0.8 * ramp(fade_in))
                pos += fade_in
            while pos < clip.end - fade_out:
                size = min(BLOCK, clip.end - fade_out - pos)
                output[pos:pos + size] = read_pcm(reader, size) * 0.8
                pos += size
            if fade_out:
                output[pos:clip.end] = read_pcm(reader, fade_out) * (0.8 * ramp(fade_out)[::-1])
        previous_end = clip.end


def spoken(text: str, scratch: Path, number: int) -> PCM:
    raw = scratch / f"speech-{number}.wav"
    command(["espeak-ng", "-v", "en", "-w", str(raw), text], "Could not generate spoken cues on the server.")
    return decode(raw, scratch / f"cue-{number}.wav")


def cue_schedule(workout: Workout) -> list[tuple[int, str]]:
    transitions = [CUES[section.activity] for section in workout.sections] + [FINISH]
    position = 0
    timeline = [(position, transitions[0])]
    for section, transition in zip(workout.sections, transitions[1:]):
        position += section.seconds * RATE
        if section.seconds >= 300:
            warning_seconds, warning_time = 60, "one minute"
        elif section.seconds >= 180:
            warning_seconds, warning_time = 30, "thirty seconds"
        else:
            warning_seconds, warning_time = 0, ""
        if warning_seconds:
            warning = (f"{warning_time.capitalize()} left." if transition == FINISH
                       else f"In {warning_time}, {transition.lower()}")
            timeline.append((position - warning_seconds * RATE, warning))
        # Leave room for the previous section's start cue before counting down.
        if section.seconds >= MIN_COUNTDOWN_SECTION:
            for seconds, number in zip(range(len(COUNTDOWN), 0, -1), COUNTDOWN):
                timeline.append((position - seconds * RATE, number))
        timeline.append((position, transition))
    return timeline


def mix_cues(output: np.memmap, cues: list[tuple[int, PCM]]):
    previous_end = 0
    for index, (start, audio) in enumerate(cues):
        has_next = index + 1 < len(cues)
        next_start = cues[index + 1][0] if has_next else len(output)
        end = min(start + audio.frames, next_start)
        # Keep the music ducked between one-second countdown beats and through the transition.
        hold_before = index > 0 and start - cues[index - 1][0] <= RATE
        hold_after = has_next and next_start - start <= RATE
        # Split short gaps between adjacent cues so their music fades never overlap.
        attack = 0 if hold_before else min(CUE_PADDING, (start - previous_end) // (2 if index else 1))
        release = 0 if hold_after else min(CUE_PADDING, (next_start - end) // (2 if has_next else 1))
        if attack:
            gain = DUCK_GAIN + (1 - DUCK_GAIN) * ramp(attack)[::-1]
            output[start - attack:start] = output[start - attack:start] * gain
        if release:
            gain = DUCK_GAIN + (1 - DUCK_GAIN) * ramp(release)
            output[end:end + release] = output[end:end + release] * gain
        with wave.open(str(audio.path), "rb") as reader:
            voice = read_pcm(reader, end - start).astype(np.float32)
        fade = min(CUE_EDGE_FADE, len(voice) // 2)
        if fade:
            voice[:fade] *= ramp(fade)
            voice[-fade:] *= ramp(fade)[::-1]
        output[start:end] = output[start:end] * DUCK_GAIN + voice * 0.75
        if hold_after:
            output[end:next_start] = output[end:next_start] * DUCK_GAIN
        previous_end = end


def encode(source: Path, output: Path, frames: int, report: Callable[[int], None] | None):
    args = [
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "s16le", "-ar", str(RATE), "-ac", str(CHANNELS),
        "-i", str(source), "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        "-f", "ipod", str(output),
    ]
    failure = "FFmpeg could not encode the workout."
    if report is None:
        command(args, failure)
        return

    args[1:1] = ["-progress", "pipe:1"]
    progress_path = source.with_suffix(".progress")
    report(0)
    last_percent = 0
    pending = b""
    try:
        with (
            progress_path.open("wb") as writer,
            progress_path.open("rb") as reader,
            subprocess.Popen(args, stdout=writer, stderr=subprocess.DEVNULL) as process,
        ):
            deadline = monotonic() + COMMAND_TIMEOUT
            try:
                while process.returncode is None:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise AudioError(failure)
                    try:
                        process.wait(timeout=min(0.5, remaining))
                    except subprocess.TimeoutExpired:
                        pass
                    # Keep any partial line for the next read while FFmpeg is still writing.
                    *lines, pending = (pending + reader.read()).split(b"\n")
                    for line in lines:
                        key, _, value = line.partition(b"=")
                        if key == b"out_time_us" and value.isdigit():
                            percent = min(99, int(value) * RATE * 100 // (frames * 1_000_000))
                            if percent > last_percent:
                                report(percent)
                                last_percent = percent
            finally:
                if process.returncode is None:
                    process.kill()
            if process.returncode != 0:
                raise AudioError(failure)
    except OSError:
        raise AudioError(failure) from None
    report(100)


def render(navidrome: Navidrome, workout: Workout, running_id: str, walking_id: str,
           output: Path, report: Callable[[str], None], *, scratch_dir: Path,
           report_encoding: Callable[[str, int], None] | None = None):
    if not shutil.which("ffmpeg"):
        raise AudioError("Install FFmpeg on the server to render workout audio.")
    if not shutil.which("espeak-ng"):
        raise AudioError("Install eSpeak NG on the server to generate spoken cues.")
    rng = random.Random()
    with TemporaryDirectory(prefix="render-", dir=scratch_dir) as temporary:
        scratch = Path(temporary)
        sources = Sources(navidrome, scratch)
        by_activity = {section.activity == Activity.RUN for section in workout.sections}
        pools = {}
        for playlist_id in dict.fromkeys(running_id if running else walking_id for running in by_activity):
            pools[playlist_id] = TrackPool(navidrome.tracks(playlist_id), rng)
        clips = schedule(workout, sources, pools.get(running_id), pools.get(walking_id), report)
        report("Mixing music and spoken cues")
        timeline = cue_schedule(workout)
        phrases = dict.fromkeys(text for _, text in timeline)
        cues = {text: spoken(text, scratch, number) for number, text in enumerate(phrases)}
        audio_file = scratch / "mix.pcm"
        workout_frames = workout.seconds * RATE
        finish = cues[FINISH]
        total_frames = workout_frames + finish.frames
        mix = np.memmap(audio_file, mode="w+", dtype=SAMPLE, shape=(total_frames, CHANNELS))
        mix_music(mix, clips)
        mix_cues(mix, [(start, cues[text]) for start, text in timeline])
        mix.flush()
        del mix
        message = "Encoding the finished workout"
        if report_encoding is None:
            report(message)
            encode(audio_file, output, total_frames, None)
        else:
            encode(audio_file, output, total_frames, lambda percent: report_encoding(message, percent))
