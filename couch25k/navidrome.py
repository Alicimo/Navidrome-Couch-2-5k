import hashlib
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx


class NavidromeError(Exception):
    pass


@dataclass(frozen=True)
class NavidromeConfig:
    url: str
    username: str
    password: str = field(repr=False)

    @classmethod
    def from_env(cls):
        url = os.getenv("NAVIDROME_URL", "").strip().rstrip("/")
        username = os.getenv("NAVIDROME_USER", "")
        password = os.getenv("NAVIDROME_PASSWORD", "")
        if not (url and username and password):
            raise NavidromeError("Set NAVIDROME_URL, NAVIDROME_USER, and NAVIDROME_PASSWORD.")
        try:
            parsed = urlsplit(url)
        except ValueError:
            raise NavidromeError("Set NAVIDROME_URL to the base HTTP or HTTPS URL for Navidrome.") from None
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.query or parsed.fragment
                or parsed.username is not None):
            raise NavidromeError("Set NAVIDROME_URL to the base HTTP or HTTPS URL for Navidrome.")
        return cls(url, username, password)


@dataclass(frozen=True)
class Playlist:
    id: str
    name: str


@dataclass(frozen=True)
class Track:
    id: str
    seconds: float | None = None


class Navidrome:
    def __init__(self, config: NavidromeConfig, http: httpx.Client):
        self.config = config
        self.http = http

    def _params(self, **params):
        salt = secrets.token_hex(8)
        token = hashlib.md5(f"{self.config.password}{salt}".encode(), usedforsecurity=False).hexdigest()
        return {"u": self.config.username, "t": token, "s": salt, "v": "1.16.1", "c": "couch25k", **params}

    def _url(self, endpoint):
        return f"{self.config.url}/rest/{endpoint}.view"

    def _json(self, endpoint, **params):
        try:
            response = self.http.get(self._url(endpoint), params=self._params(f="json", **params))
            response.raise_for_status()
            data = response.json()["subsonic-response"]
            status = data["status"]
        except httpx.HTTPStatusError as exc:
            raise NavidromeError(f"Navidrome returned HTTP {exc.response.status_code}.") from None
        except (httpx.RequestError, ValueError, KeyError, TypeError):
            raise NavidromeError("Could not read the Navidrome response. Check the server URL and connection.") from None
        if status != "ok":
            code = data.get("error", {}).get("code")
            if code in {40, 41}:
                raise NavidromeError("Navidrome rejected the credentials. Check the configured username and password.")
            if code == 70:
                raise NavidromeError("Navidrome could not find the selected playlist. Choose a different playlist.")
            raise NavidromeError("Navidrome refused the playlist request.")
        return data

    def playlists(self) -> list[Playlist]:
        entries = self._json("getPlaylists").get("playlists", {}).get("playlist", [])
        playlists = [Playlist(str(entry["id"]), entry["name"]) for entry in entries if entry.get("id")]
        return sorted(playlists, key=lambda playlist: (playlist.name.casefold(), playlist.id))

    def tracks(self, playlist_id: str) -> list[Track]:
        entries = self._json("getPlaylist", id=playlist_id).get("playlist", {}).get("entry", [])
        tracks = {}
        for entry in entries:
            if entry.get("id") and not entry.get("isVideo"):
                duration = entry.get("duration")
                seconds = float(duration) if isinstance(duration, (int, float)) and duration > 0 else None
                track_id = str(entry["id"])
                tracks[track_id] = Track(track_id, seconds)
        return list(tracks.values())

    def download(self, track: Track, destination: Path):
        params = self._params(f="json", id=track.id, format="raw")
        try:
            with self.http.stream("GET", self._url("stream"), params=params) as response:
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").lower()
                if any(kind in content_type for kind in ("json", "xml", "text/")):
                    raise NavidromeError("Navidrome did not return playable audio for a track.")
                with destination.open("wb") as audio:
                    for chunk in response.iter_bytes():
                        audio.write(chunk)
        except httpx.HTTPError:
            raise NavidromeError("Could not fetch a track from Navidrome.") from None
