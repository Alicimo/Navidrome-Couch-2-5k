# /// script
# requires-python = ">=3.12"
# dependencies = ["numpy==2.5.5", "pocket-tts==4.0.1", "torch==2.15.0"]
# ///

import argparse
import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np
import torch
from pocket_tts import TTSModel

RATE = 44_100
SEED = 20261211
APPROVED_CUES = Path(__file__).resolve().parents[1] / "couch25k" / "cues"
RUNNING_COUNTDOWN = Path("countdown/run.wav")
DIRECT_CUES = {
    "warm-up": "Start your warm-up walk.",
    "run": "Start running.",
    "walk": "Start walking.",
    "cool-down": "Start your cool-down walk.",
    "finish": "Workout complete.",
}


def warning_cues(duration: str) -> dict[str, str]:
    return {
        target: f"{duration.capitalize()} left." if target == "finish" else f"In {duration}, {cue.lower()}"
        for target, cue in DIRECT_CUES.items()
    }


def resample(samples: np.ndarray, source_rate: int) -> np.ndarray:
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "f32le", "-ac", "1", "-ar", str(source_rate),
         "-i", "-", "-f", "f32le", "-ar", str(RATE), "-"],
        input=samples.astype("<f4").tobytes(), stdout=subprocess.PIPE, check=True,
    )
    return np.frombuffer(result.stdout, dtype="<f4")


def prepare_clip(samples: np.ndarray) -> np.ndarray:
    # Measure 10 ms windows so we can trim the ends without shortening pauses in the speech.
    window = RATE // 100
    frames = samples[: len(samples) // window * window].reshape(-1, window)
    if not len(frames) or not np.all(np.isfinite(samples)):
        raise ValueError("Pocket TTS produced unusable audio.")
    rms = np.sqrt(np.mean(frames ** 2, axis=1))
    audible = np.flatnonzero(rms > rms.max() * 0.035)
    if len(audible) < 30:
        raise ValueError("Pocket TTS produced too little audible speech.")

    start = max(0, (audible[0] - 4) * window)
    stop = min(len(samples), (audible[-1] + 8) * window)
    gain = min(0.09 / np.sqrt(np.mean(rms[audible] ** 2)), 0.9 / np.max(np.abs(samples)))
    cue = samples[start:stop] * gain
    fade = np.linspace(0, 1, RATE // 200)
    cue[:len(fade)] *= fade
    cue[-len(fade):] *= fade[::-1]
    padded = np.pad(cue, (round(0.18 * RATE), round(0.26 * RATE)))
    return np.rint(padded * 32767).astype("<i2")


def main():
    parser = argparse.ArgumentParser(description="Generate the bundled Couch to 5K cues with Pocket TTS and Alba.")
    parser.add_argument("output", type=Path, help="directory to write the WAV files into")
    parser.add_argument("--regenerate-running-countdown", action="store_true", help="make a new running countdown take")
    args = parser.parse_args()
    if not shutil.which("ffmpeg"):
        parser.error("FFmpeg is required to generate the cues.")

    groups = {
        "countdown": {target: f"Three, two, one… {cue.lower()}" for target, cue in DIRECT_CUES.items()},
        "direct": DIRECT_CUES,
        "warning-30": warning_cues("thirty seconds"),
        "warning-60": warning_cues("one minute"),
    }
    approved_take = APPROVED_CUES / RUNNING_COUNTDOWN
    preserve_take = approved_take.is_file() and not args.regenerate_running_countdown
    model = TTSModel.load_model(language="english")
    voice = model.get_state_for_audio_prompt("alba")

    for group_number, (group, cues) in enumerate(groups.items(), 1):
        for cue_number, (target, phrase) in enumerate(cues.items(), 1):
            name = Path(group) / f"{target}.wav"
            destination = args.output / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if name == RUNNING_COUNTDOWN and preserve_take:
                if destination.resolve() != approved_take:
                    shutil.copyfile(approved_take, destination)
                print(f"Kept approved take for {name}")
                continue

            torch.manual_seed(SEED + group_number * 100 + cue_number)
            samples = model.generate_audio(voice, phrase).detach().cpu().numpy().reshape(-1)
            clip = prepare_clip(resample(samples, model.sample_rate))
            with wave.open(str(destination), "wb") as writer:
                writer.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
                writer.writeframes(clip.tobytes())
            print(f"Wrote {name}")


if __name__ == "__main__":
    main()
