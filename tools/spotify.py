"""
JARVIS SPOTIFY INTEGRATION
Full Spotify API control — search, play, pause, skip, volume, queue.
Uses spotipy + OAuth. Token is cached in config/.spotify_cache.
"""

import os
import re
import sys
import subprocess
import time
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import log_task

try:
    import spotipy
    from spotipy.oauth2 import SpotifyOAuth
    from spotipy.cache_handler import CacheFileHandler
    SPOTIPY_AVAILABLE = True
except ImportError:
    SPOTIPY_AVAILABLE = False

CACHE_PATH = Path(__file__).parent.parent / "config" / ".spotify_cache"

SCOPES = " ".join([
    "user-read-playback-state",
    "user-modify-playback-state",
    "user-read-currently-playing",
    "user-read-playback-position",
    "user-library-read",
    "user-library-modify",
    "playlist-read-private",
    "playlist-read-collaborative",
    "playlist-modify-public",
    "playlist-modify-private",
    "user-read-recently-played",
    "user-top-read",
    "streaming",
    "app-remote-control",
])


def _run_http_callback_server(port: int, timeout: int = 120) -> str | None:
    """
    Start a temporary plain-HTTP server on 127.0.0.1:{port}.
    Waits for Spotify's OAuth callback and returns the auth code.
    http://127.0.0.1 is whitelisted by Spotify — no HTTPS needed.
    """
    import http.server, threading
    from urllib.parse import urlparse, parse_qs

    code_holder = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            params = parse_qs(urlparse(self.path).query)
            if "code" in params:
                code_holder.append(params["code"][0])
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h1>Jarvis authenticated! You can close this tab.</h1>")

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", port), _Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    deadline = time.time() + timeout
    while time.time() < deadline and not code_holder:
        time.sleep(0.3)

    server.shutdown()
    return code_holder[0] if code_holder else None


def _get_spotify() -> "spotipy.Spotify | None":
    """
    Return authenticated Spotify client using cached token only.
    Does NOT block for browser auth — run `python3 tools/spotify.py` once
    to authenticate and cache the token.
    """
    if not SPOTIPY_AVAILABLE:
        return None
    client_id     = os.getenv("SPOTIFY_CLIENT_ID", "")
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET", "")
    redirect_uri  = os.getenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback")
    if not client_id or not client_secret:
        return None

    cache = CacheFileHandler(cache_path=str(CACHE_PATH))

    if not CACHE_PATH.exists():
        print("⚠️  Spotify: no token cached — run: python3 tools/spotify.py")
        return None

    try:
        auth = SpotifyOAuth(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            scope=SCOPES,
            cache_handler=cache,
            open_browser=False,
        )
        token = auth.get_cached_token()
        if not token:
            print("⚠️  Spotify: token missing — run: python3 tools/spotify.py")
            return None
        return spotipy.Spotify(auth_manager=auth)
    except Exception as e:
        print(f"⚠️  Spotify auth error: {e}")
        return None


def _ensure_device(sp: "spotipy.Spotify") -> str | None:
    """Return active device ID, opening Spotify if no device is active."""
    try:
        devices = sp.devices()
        active = [d for d in devices["devices"] if d["is_active"]]
        if active:
            return active[0]["id"]
        available = devices["devices"]
        if available:
            return available[0]["id"]
        subprocess.run(["open", "-a", "Spotify"])
        time.sleep(3)
        devices = sp.devices()
        all_devices = devices.get("devices", [])
        return all_devices[0]["id"] if all_devices else None
    except Exception:
        return None


class JarvisSpotify:
    def __init__(self):
        self.sp = _get_spotify()
        if self.sp:
            print("🎵 Spotify API connected")
        else:
            print("⚠️  Spotify API unavailable — run: python3 tools/spotify.py")

    @property
    def connected(self) -> bool:
        return self.sp is not None

    # ── Playback ─────────────────────────────────────────────

    def search_and_play(self, query: str) -> str:
        """Search for a track and play the best match."""
        if not self.sp:
            return "Spotify not connected. Run: python3 tools/spotify.py"
        try:
            results = self.sp.search(q=query, type="track", limit=5)
            tracks = results["tracks"]["items"]
            if not tracks:
                return f"No tracks found for '{query}'."
            track  = tracks[0]
            uri    = track["uri"]
            name   = track["name"]
            artist = track["artists"][0]["name"]
            device_id = _ensure_device(self.sp)
            self.sp.start_playback(device_id=device_id, uris=[uri])
            log_task("spotify", f"Playing: {name} by {artist}")
            return f"Playing {name} by {artist}."
        except spotipy.SpotifyException as e:
            if "NO_ACTIVE_DEVICE" in str(e):
                return "No active Spotify device. Open Spotify and try again."
            return f"Spotify error: {e}"
        except Exception as e:
            return f"Playback failed: {e}"

    def play_song(self, song_name: str) -> str:
        """Search for a specific song and play it."""
        return self.search_and_play(song_name)

    def play_artist(self, artist_name: str) -> str:
        """Play an artist's top track."""
        if not self.sp:
            return "Spotify not connected."
        try:
            results = self.sp.search(q=f"artist:{artist_name}", type="track", limit=5)
            tracks = results["tracks"]["items"]
            if not tracks:
                return f"No tracks found for artist '{artist_name}'."
            track  = tracks[0]
            name   = track["name"]
            artist = track["artists"][0]["name"]
            device_id = _ensure_device(self.sp)
            self.sp.start_playback(device_id=device_id, uris=[track["uri"]])
            log_task("spotify", f"Playing artist: {artist}")
            return f"Playing {name} by {artist}."
        except Exception as e:
            return f"Artist playback failed: {e}"

    def play_playlist(self, name: str) -> str:
        """Search for a playlist and play it."""
        if not self.sp:
            return "Spotify not connected."
        try:
            results = self.sp.search(q=name, type="playlist", limit=5)
            playlists = results["playlists"]["items"]
            if not playlists:
                return f"No playlist found for '{name}'."
            playlist = playlists[0]
            uri      = playlist["uri"]
            pname    = playlist["name"]
            device_id = _ensure_device(self.sp)
            self.sp.start_playback(device_id=device_id, context_uri=uri)
            log_task("spotify", f"Playing playlist: {pname}")
            return f"Playing playlist: {pname}."
        except Exception as e:
            return f"Playlist playback failed: {e}"

    def play(self) -> str:
        """Resume playback."""
        if not self.sp:
            return "Spotify not connected."
        try:
            device_id = _ensure_device(self.sp)
            self.sp.start_playback(device_id=device_id)
            return "Spotify playing."
        except Exception as e:
            return f"Play failed: {e}"

    def resume(self) -> str:
        """Resume playback (alias for play)."""
        return self.play()

    def pause(self) -> str:
        if not self.sp:
            return "Spotify not connected."
        try:
            self.sp.pause_playback()
            return "Spotify paused."
        except Exception as e:
            return f"Pause failed: {e}"

    def next_track(self) -> str:
        if not self.sp:
            return "Spotify not connected."
        try:
            self.sp.next_track()
            return "Next track."
        except Exception as e:
            return f"Skip failed: {e}"

    def previous_track(self) -> str:
        if not self.sp:
            return "Spotify not connected."
        try:
            self.sp.previous_track()
            return "Previous track."
        except Exception as e:
            return f"Previous track failed: {e}"

    def set_volume(self, percent: int) -> str:
        if not self.sp:
            return "Spotify not connected."
        try:
            self.sp.volume(max(0, min(100, percent)))
            return f"Spotify volume set to {percent}%."
        except Exception as e:
            return f"Volume failed: {e}"

    def get_current_track(self) -> str:
        """Return what's currently playing."""
        return self.now_playing()

    def now_playing(self) -> str:
        if not self.sp:
            return "Spotify not connected."
        try:
            current = self.sp.current_playback()
            if not current or not current.get("item"):
                return "Nothing is playing."
            track  = current["item"]
            name   = track["name"]
            artist = track["artists"][0]["name"]
            album  = track["album"]["name"]
            prog   = current["progress_ms"] // 1000
            dur    = track["duration_ms"] // 1000
            return f"{name} by {artist} — {album} ({prog//60}:{prog%60:02d}/{dur//60}:{dur%60:02d})"
        except Exception as e:
            return f"Couldn't get current track: {e}"

    def queue(self, query: str) -> str:
        if not self.sp:
            return "Spotify not connected."
        try:
            results = self.sp.search(q=query, type="track", limit=1)
            tracks = results["tracks"]["items"]
            if not tracks:
                return f"No track found for '{query}'."
            uri  = tracks[0]["uri"]
            name = tracks[0]["name"]
            self.sp.add_to_queue(uri)
            return f"Added {name} to queue."
        except Exception as e:
            return f"Queue failed: {e}"

    def quit(self) -> str:
        self.pause()
        subprocess.run(["osascript", "-e", 'tell application "Spotify" to quit'])
        return "Spotify closed."


def route_spotify_command(command: str, spotify: JarvisSpotify) -> str | None:
    """Route natural language to Spotify API actions."""
    lower = command.lower()

    # Never intercept memory, roblox, or general sentences that happen to say "play"
    if any(w in lower for w in ["remember", "roblox", "join roblox", "open roblox",
                                  "i play", "we play", "you play", "he play", "she play"]):
        return None

    # Single control verbs are matched on word boundaries so a bare "pause" /
    # "play" / "skip" is caught (the old trailing-space patterns like "pause "
    # silently failed on one-word commands, sending them to the Mac media key
    # instead — which doesn't control the Spotify Web API session).
    _verbs = ["play", "pause", "skip", "resume", "next", "previous",
              "queue", "volume"]
    _phrases = ["next song", "next track", "previous song", "previous track",
                "go back", "last song", "last track", "back a song",
                "back a track", "what's playing", "whats playing",
                "now playing", "what song", "current song"]
    is_media = (
        "spotify" in lower
        or any(re.search(rf"\b{v}\b", lower) for v in _verbs)
        or any(p in lower for p in _phrases)
    )
    if not is_media:
        return None

    # Quit
    if any(w in lower for w in ["close spotify", "quit spotify",
                                  "turn off spotify", "exit spotify"]):
        return spotify.quit()

    # Now playing
    if any(p in lower for p in ["what's playing", "whats playing", "now playing",
                                  "what song", "current song"]):
        return spotify.now_playing()

    # Volume
    if "volume" in lower or "louder" in lower or "quieter" in lower:
        m = re.search(r'(\d+)', lower)
        if m:
            return spotify.set_volume(int(m.group(1)))
        # Relative volume — only steer Spotify when it has an active device,
        # otherwise fall through so the Mac controls system volume.
        try:
            cur = spotify.sp.current_playback() if spotify.sp else None
        except Exception:
            cur = None
        if cur and cur.get("device"):
            curvol = cur["device"].get("volume_percent", 50)
            if any(w in lower for w in ["up", "louder", "raise", "increase"]):
                return spotify.set_volume(min(100, curvol + 20))
            if any(w in lower for w in ["down", "lower", "quieter", "decrease"]):
                return spotify.set_volume(max(0, curvol - 20))

    # Skip / next
    if any(p in lower for p in ["next song", "skip", "next track"]):
        return spotify.next_track()

    # Previous
    if any(p in lower for p in ["previous song", "previous track", "last song",
                                  "last track", "go back", "back a song", "back a track"]):
        return spotify.previous_track()

    # Pause / stop
    if "pause" in lower or ("stop" in lower and "spotify" in lower):
        return spotify.pause()

    # Resume (explicit only — "play X music" is handled below as a search)
    if "resume" in lower or "unpause" in lower or "continue playing" in lower:
        return spotify.resume()

    # Queue
    if lower.startswith("queue ") or "add to queue" in lower:
        m = re.search(r'"([^"]+)"', command)
        query = m.group(1) if m else re.sub(r'add to queue|queue', '', lower).strip()
        return spotify.queue(query)

    # Play specific song/artist/playlist
    if any(p in lower for p in ["play ", "put on ", "turn on spotify and play",
                                  "open spotify and play"]):
        query = lower
        for trigger in ["turn on spotify and play ", "open spotify and play ",
                        "play ", "put on "]:
            if trigger in query:
                query = query.split(trigger)[-1]
                break
        query = query.replace("on spotify", "").replace("in spotify", "").strip()
        for prefix in ["some ", "a bit of ", "a little "]:
            if query.startswith(prefix):
                query = query[len(prefix):]
        # Generic "play music" with no real target → just resume/start playback
        if query in {"", "music", "something", "some music", "a song", "songs",
                     "tunes", "my music"}:
            return spotify.resume()
        if query:
            return spotify.search_and_play(query)

    # Plain "open spotify"
    if "open spotify" in lower or lower.strip() == "play spotify":
        return spotify.play()

    return None


if __name__ == "__main__":
    """
    Run once to authenticate Spotify and cache the token.
    Usage: python3 tools/spotify.py
    """
    import webbrowser
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent.parent / ".env")

    if not SPOTIPY_AVAILABLE:
        print("Run: pip install spotipy")
        sys.exit(1)

    client_id     = os.getenv("SPOTIFY_CLIENT_ID", "")
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET", "")
    redirect_uri  = os.getenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback")

    if not client_id or not client_secret:
        print("❌ Missing SPOTIFY_CLIENT_ID or SPOTIFY_CLIENT_SECRET in .env")
        sys.exit(1)

    print(f"🎵 Authenticating Spotify...")
    print(f"   Client ID : {client_id[:8]}...")
    print(f"   Redirect  : {redirect_uri}")

    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    cache = CacheFileHandler(cache_path=str(CACHE_PATH))
    auth = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scope=SCOPES,
        cache_handler=cache,
        open_browser=False,
    )

    port = int(redirect_uri.split(":")[-1].split("/")[0])

    print(f"\n✅ Opening browser for Spotify login...")
    auth_url = auth.get_authorize_url()
    webbrowser.open(auth_url)
    print("   Approve access in the browser, then come back here.")

    code = _run_http_callback_server(port, timeout=180)
    if not code:
        print("❌ Auth timed out. Try again.")
        sys.exit(1)

    token_info = auth.get_access_token(code, check_cache=False)
    if token_info:
        print(f"\n✅ Spotify authenticated! Token saved to:")
        print(f"   {CACHE_PATH}")
        print("\nYou can now start the server — Spotify will work automatically.")
        sp = spotipy.Spotify(auth_manager=auth)
        user = sp.me()
        print(f"   Logged in as: {user['display_name']} ({user.get('email', user['id'])})")
    else:
        print("❌ Failed to get token.")
        sys.exit(1)
