# Couch to 5K

Make an audio workout from your Navidrome playlists. Pick an NHS workout or build a custom one. The app prepares a single audio file with music and spoken cues, then opens the player. Afterward, use **Mark complete** to log the session.

You’ll hear “three, two, one” before the next section or the end of the workout. Sections of five minutes or more get a one-minute warning, and sections from three minutes up to five get a 30-second warning. Custom sections under six seconds go straight to the next cue.

The app mixes bundled cues generated with Kyutai’s Pocket TTS 4.0.1 and Alba MacKenna’s voice. The countdown is spoken as one phrase, and the music changes at the scheduled section boundary. Cue playback uses local audio files. [Pocket TTS model card](https://huggingface.co/kyutai/pocket-tts) · [Alba MacKenna voice credits and license](https://huggingface.co/kyutai/tts-voices#alba-mackenna)

## Run locally

Install Python 3.11 or later, [uv](https://docs.astral.sh/uv/), and FFmpeg. On Debian or Ubuntu, install the `ffmpeg` package. On a Nix-equipped host, use `nix shell nixpkgs#ffmpeg`.

Copy `.env.example` to `.env` and set your Navidrome base URL, username, and password. Include any base path in the URL if Navidrome is installed under one. The account needs access to both playlists and permission to stream their tracks.

```sh
uv sync --locked
uv run --env-file .env uvicorn app:create_app --factory --host 127.0.0.1 --port 8501
```

Open the displayed URL. Under **Music playlists**, choose and save one playlist for running and one for walking. Warm-up and cool-down use the walking playlist. **Prepare workout** fetches and mixes a fresh selection. Leave the page open or return later and choose **Open latest workout**. In **History**, **Edit intervals** reopens a custom workout with its saved sections.

## Test on an iPhone over Tailscale

With Tailscale connected on both devices, bind the app to the host's tailnet IP.

```sh
uv run --env-file .env uvicorn app:create_app --factory --host "$(tailscale ip -4)" --port 8501
```

Open `http://TAILNET_IP:8501` in Safari. Prepare a workout, tap Play, then lock the phone and listen for several music changes and spoken cues. With the phone still locked, pause and resume from your headphones. Try once after a short pause and again after a minute. Repeat using the lock-screen controls and check that seeking works.

With VLC for iOS installed, tap **Open in VLC** on the prepared workout page and confirm the handoff if iOS prompts. VLC streams the file from the same server. Repeat the locked playback checks in VLC, then return to the workout page to mark it complete.

## Deploy on NixOS

Add the flake as an input to your NixOS configuration.

```nix
inputs.navidrome-couch-2-5k.url = "github:Alicimo/Navidrome-Couch-2-5k";
```

Import the module and enable the service in your host configuration.

```nix
imports = [ inputs.navidrome-couch-2-5k.nixosModules.default ];

services.navidrome-couch-2-5k = {
  enable = true;
  environmentFile = "/run/secrets/navidrome-couch-2-5k.env";
};
```

Create the environment file outside the Nix store using [`.env.example`](.env.example) as the template. Use a root-readable file with mode `0600`, or have your secret manager provide it at runtime. Restart `navidrome-couch-2-5k.service` after changing the file.

The service defaults to `127.0.0.1:8501` for the nginx setup below. Set `listenAddress` or `port` if your proxy uses a different address or port. systemd keeps the database at `/var/lib/navidrome-couch-2-5k/workouts.sqlite3` and the generated audio under its `app/static/` subdirectory.

Use `nix develop` to enter a shell with Python, uv, and FFmpeg. `nix build` builds the packaged launcher with the Python dependencies from `uv.lock`.

## Deploy behind nginx

Include [the nginx location](deploy/nginx.conf) in the HTTPS server block for the domain you assign. Change the upstream address if nginx is on another machine and bind the app to an address the proxy can reach. Run one app process on the host. Configure access at nginx or the network boundary because the app has no login.

Litestar serves prepared workouts as `audio/mp4` at `/app/static/<id>/<workout name>.m4a` and supports byte-range requests for seeking. The shorter `/app/static/<id>.m4a` URL also works.

After preparing a file, check for `206 Partial Content` with a request through your domain:

```sh
curl -sS -D - -o /dev/null -H 'Range: bytes=0-1' \
  'https://workouts.example.net/app/static/WORKOUT_ID.m4a'
```

On the target iPhone, repeat the locked playback checks above using the deployed HTTPS URL.

## Storage

`data/workouts.sqlite3` stores playlist settings, preparation status, and history. Back up `data/` to preserve history. The `static/` directory holds finished files, which the app removes after seven days on use or startup. The database keeps the intervals after the audio expires. Interrupted renders can be retried. Temporary audio uses `data/scratch/` and is cleaned up after rendering.

For deployment, set `COUCH25K_DATA_DIR` to move the database and scratch files and `COUCH25K_MEDIA_DIR` to move the generated audio. The app needs write access to both directories. A full workout needs temporary disk space for decoded tracks and the uncompressed mix.

## Checks

```sh
uv run pytest -q
```

## Regenerate spoken cues

Run the cue generator with FFmpeg available. The first run downloads the Pocket TTS model and voice assets.

```sh
uv run --python 3.12 --script scripts/generate_cues.py /tmp/couch25k-cues
```

Review the WAVs before putting them in `couch25k/cues/`. The generator copies the approved running countdown from that directory. Use `--regenerate-running-countdown` to synthesize a fresh take.

The bundled workouts follow the [NHS Couch to 5K schedule](https://www.nhs.uk/better-health/get-active/get-running-with-couch-to-5k/couch-to-5k-running-plan/).
