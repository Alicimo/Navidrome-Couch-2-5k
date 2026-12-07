# Couch to 5K

Make an audio workout from your Navidrome playlists. Pick an NHS workout or build a custom one. The app prepares a single audio file with music and spoken cues, then opens the player. Afterward, use **Mark complete** to log the session.

## Run locally

Install Python 3.11 or later, [uv](https://docs.astral.sh/uv/), FFmpeg, and eSpeak NG. On Debian or Ubuntu, the audio tools are available as `ffmpeg` and `espeak-ng`. The same package names work with Nix. On a Nix-equipped host, use `nix shell nixpkgs#ffmpeg nixpkgs#espeak-ng` to make both commands available.

Copy `.env.example` to `.env` and set your Navidrome base URL, username, and password. Include any base path in the URL if Navidrome is installed under one. The account needs access to both playlists and permission to stream their tracks.

```sh
mkdir -p static
uv sync --locked
uv run --env-file .env streamlit run app.py --server.address=127.0.0.1
```

Open the displayed URL. Under **Music playlists**, choose and save one playlist for running and one for walking. Warm-up and cool-down use the walking playlist. **Prepare workout** fetches and mixes a fresh selection. Leave the page open or return later and choose **Open latest workout**. In **History**, **Edit intervals** reopens a custom workout with its saved sections.

## Deploy behind nginx

Include [the nginx locations](deploy/nginx.conf) in the HTTPS server block for the domain you assign. Change the upstream address if nginx is on another machine and bind Streamlit to an address the proxy can reach. Run one app process on the host. Configure access at nginx or the network boundary because the app has no login.

Streamlit serves prepared workouts at `/app/static/<id>.m4a`. nginx forwards byte-range requests and gives audio responses the `audio/mp4` content type. If you prefer to serve files directly, or need audio larger than Streamlit’s 200 MiB static file limit, replace the sample audio location with a static `alias` to the app’s `static/` directory on storage that nginx can read. Keep the public path and `audio/mp4` type the same.

After preparing a file, check for `206 Partial Content` with a request through your domain:

```sh
curl -sS -D - -o /dev/null -H 'Range: bytes=0-1' \
  'https://workouts.example.net/app/static/WORKOUT_ID.m4a'
```

On the target iPhone, play the workout in Safari, lock the screen, and check that several cues and music changes play. Check pause, resume, and seeking too.

## Storage

`data/workouts.sqlite3` stores playlist settings, preparation status, and history. Back up `data/` to preserve history. The `static/` directory holds finished files, which the app removes after seven days on use or startup. The database keeps the intervals after the audio expires. Interrupted renders can be retried. Temporary audio uses `data/scratch/` and is cleaned up after rendering.

For deployment, set `COUCH25K_DATA_DIR` to move the database and scratch files. If nginx serves the generated files directly, set `COUCH25K_MEDIA_DIR` to the directory used by its `alias`. The app needs write access to the data and audio directories. A full workout needs temporary disk space for decoded tracks and the uncompressed mix.

## Checks

```sh
uv run pytest -q
```

The bundled workouts follow the [NHS Couch to 5K schedule](https://www.nhs.uk/better-health/get-active/get-running-with-couch-to-5k/couch-to-5k-running-plan/).
