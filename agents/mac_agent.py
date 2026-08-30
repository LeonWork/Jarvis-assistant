"""
JARVIS MAC AGENT
Controls your Mac — apps, files, system, browser, and more.
This is what lets Jarvis open Roblox, control Spotify, manage files, etc.
"""

import subprocess
import os
import sys
import shutil
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))
from memory.memory import log_task


class MacAgent:
    def __init__(self):
        print("🖥️  Mac agent online")

    # ── App Control ──────────────────────────────────────────

    def open_app(self, app_name: str) -> str:
        """Open any Mac application by name."""
        try:
            subprocess.Popen(["open", "-a", app_name])
            log_task("app_control", f"Opened {app_name}")
            return f"Opened {app_name}."
        except Exception as e:
            return f"Couldn't open {app_name}: {str(e)}"

    def close_app(self, app_name: str) -> str:
        """Close a running application."""
        try:
            subprocess.run(["pkill", "-x", app_name], check=True)
            log_task("app_control", f"Closed {app_name}")
            return f"Closed {app_name}."
        except subprocess.CalledProcessError:
            return f"{app_name} wasn't running."
        except Exception as e:
            return f"Couldn't close {app_name}: {str(e)}"

    def open_url(self, url: str, browser: str = None) -> str:
        """Open a URL in default or specified browser."""
        if not url.startswith("http"):
            url = "https://" + url
        try:
            if browser:
                subprocess.Popen(["open", "-a", browser, url])
            else:
                subprocess.Popen(["open", url])
            return f"Opened {url}"
        except Exception as e:
            return f"Couldn't open URL: {str(e)}"

    # ── Roblox ───────────────────────────────────────────────

    def join_roblox_game(self, place_id: str) -> str:
        """Join a specific Roblox game by place ID."""
        import webbrowser
        try:
            webbrowser.open(f"roblox://experiences/start?placeId={place_id}")
            log_task("roblox", f"Joined game {place_id}")
            return f"Joining Roblox game. Loading now."
        except Exception as e:
            return f"Couldn't launch Roblox: {str(e)}"

    def open_roblox(self) -> str:
        """Open Roblox without joining a specific game."""
        return self.open_app("Roblox")

    # ── Volume & Media ───────────────────────────────────────

    def set_volume(self, level: int) -> str:
        """Set system volume 0-100."""
        level = max(0, min(100, level))
        script = f"set volume output volume {level}"
        subprocess.run(["osascript", "-e", script])
        return f"Volume set to {level}%."

    def mute(self) -> str:
        subprocess.run(["osascript", "-e", "set volume output muted true"])
        return "Muted."

    def unmute(self) -> str:
        subprocess.run(["osascript", "-e", "set volume output muted false"])
        return "Unmuted."

    def media_play_pause(self) -> str:
        """Play or pause media (works with Spotify, Apple Music, etc)."""
        script = 'tell application "System Events" to key code 49'
        subprocess.run(["osascript", "-e", script])
        return "Play/pause toggled."

    def media_next(self) -> str:
        subprocess.run(["osascript", "-e",
            'tell application "System Events" to key code 124 using command down'])
        return "Next track."

    def media_previous(self) -> str:
        subprocess.run(["osascript", "-e",
            'tell application "System Events" to key code 123 using command down'])
        return "Previous track."

    # ── File System ──────────────────────────────────────────

    def open_folder(self, path: str) -> str:
        """Open a folder in Finder."""
        expanded = os.path.expanduser(path)
        subprocess.Popen(["open", expanded])
        return f"Opened {path}"

    def open_file(self, path: str) -> str:
        """Open a file with its default application."""
        expanded = os.path.expanduser(path)
        subprocess.Popen(["open", expanded])
        return f"Opened {os.path.basename(path)}"

    def list_folder(self, path: str = "~/Desktop") -> str:
        """List contents of a folder."""
        expanded = os.path.expanduser(path)
        try:
            items = os.listdir(expanded)
            if not items:
                return f"{path} is empty."
            return f"{path} contains:\n" + "\n".join(f"  - {item}" for item in items[:20])
        except Exception as e:
            return f"Couldn't read {path}: {str(e)}"

    def move_file(self, source: str, destination: str) -> str:
        """Move a file from source to destination."""
        src = os.path.expanduser(source)
        dst = os.path.expanduser(destination)
        try:
            shutil.move(src, dst)
            log_task("file_system", f"Moved {source} to {destination}")
            return f"Moved to {destination}."
        except Exception as e:
            return f"Couldn't move file: {str(e)}"

    def find_file(self, name: str, search_path: str = "~") -> str:
        """Search for a file by name."""
        expanded = os.path.expanduser(search_path)
        try:
            result = subprocess.run(
                ["find", expanded, "-name", f"*{name}*", "-type", "f"],
                capture_output=True, text=True, timeout=10
            )
            files = result.stdout.strip().split("\n")
            files = [f for f in files if f]
            if not files:
                return f"No files found matching '{name}'"
            return f"Found {len(files)} file(s):\n" + "\n".join(f"  {f}" for f in files[:10])
        except Exception as e:
            return f"Search error: {str(e)}"

    # ── System Control ───────────────────────────────────────

    def lock_screen(self) -> str:
        subprocess.run(["osascript", "-e",
            'tell application "System Events" to keystroke "q" using {control down, command down}'])
        return "Screen locked."

    def sleep_mac(self) -> str:
        subprocess.run(["pmset", "sleepnow"])
        return "Going to sleep."

    def get_system_info(self) -> str:
        """Get basic system stats."""
        try:
            import psutil
            cpu = psutil.cpu_percent(interval=1)
            ram = psutil.virtual_memory()
            disk = psutil.disk_usage("/")
            battery = psutil.sensors_battery()

            info = [
                f"CPU: {cpu}%",
                f"RAM: {ram.percent}% used ({ram.used // (1024**3)}GB / {ram.total // (1024**3)}GB)",
                f"Disk: {disk.percent}% used ({disk.free // (1024**3)}GB free)",
            ]
            if battery:
                info.append(f"Battery: {battery.percent}% {'(charging)' if battery.power_plugged else ''}")

            return "\n".join(info)
        except ImportError:
            return "psutil not installed. Run: pip install psutil"

    # ── Apple Shortcuts ──────────────────────────────────────

    def run_shortcut(self, name: str, input_text: str = "") -> str:
        """
        Run any Apple Shortcut by name.
        Unlocks HomeKit, health data, AirDrop, iCloud, and thousands of community automations.
        """
        try:
            cmd = ["shortcuts", "run", name]
            result = subprocess.run(
                cmd, input=input_text.encode() if input_text else None,
                capture_output=True, timeout=30
            )
            if result.returncode != 0:
                err = result.stderr.decode(errors="replace").strip()
                return f"Shortcut '{name}' failed: {err or 'unknown error'}"
            out = result.stdout.decode(errors="replace").strip()
            log_task("shortcut", name, out[:200] if out else "ran ok")
            return f"Shortcut '{name}' ran." + (f" Output: {out}" if out else "")
        except FileNotFoundError:
            return "The 'shortcuts' CLI isn't available on this macOS version (requires macOS 12+)."
        except subprocess.TimeoutExpired:
            return f"Shortcut '{name}' timed out."
        except Exception as e:
            return f"Shortcut error: {e}"

    def list_shortcuts(self) -> str:
        """List all available Apple Shortcuts by name."""
        try:
            result = subprocess.run(
                ["shortcuts", "list"], capture_output=True, text=True, timeout=15
            )
            if result.returncode != 0:
                return "Couldn't list shortcuts: " + result.stderr.strip()
            names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            if not names:
                return "No shortcuts found. Create them in the Shortcuts app."
            return f"Your {len(names)} shortcuts:\n" + "\n".join(f"• {n}" for n in names)
        except Exception as e:
            return f"Couldn't list shortcuts: {e}"

    def run_command(self, command: str, confirm_first: bool = True) -> str:
        """
        Run a terminal command.
        Always requires confirmation for safety.
        """
        if confirm_first:
            return f"CONFIRM_REQUIRED: Run terminal command: '{command}'?"

        try:
            result = subprocess.run(
                command, shell=True,
                capture_output=True, text=True, timeout=30
            )
            output = result.stdout or result.stderr or "Done."
            log_task("terminal", command, output[:200])
            return output.strip()
        except subprocess.TimeoutExpired:
            return "Command timed out."
        except Exception as e:
            return f"Command error: {str(e)}"

    # ── iMessage ─────────────────────────────────────────────

    def send_imessage(self, contact: str, message: str, confirm: bool = True) -> str:
        """Send an iMessage. Always confirms before sending."""
        if confirm:
            return f"CONFIRM_REQUIRED: Send to {contact}: '{message}'"

        script = f'''
        tell application "Messages"
            set targetService to 1st service whose service type = iMessage
            set targetBuddy to buddy "{contact}" of targetService
            send "{message}" to targetBuddy
        end tell
        '''
        try:
            subprocess.run(["osascript", "-e", script], check=True)
            log_task("imessage", f"Sent message to {contact}")
            return f"Message sent to {contact}."
        except Exception as e:
            return f"Couldn't send message: {str(e)}"

    def read_imessages(self, contact: str = None, limit: int = 5) -> str:
        """Read recent iMessages from a contact."""
        contact_filter = f'where sender = "{contact}"' if contact else ""
        script = f'''
        tell application "Messages"
            set recentMessages to (messages {contact_filter} of first chat)
            set output to ""
            repeat with msg in (items 1 thru {limit} of recentMessages)
                set output to output & (sender of msg) & ": " & (content of msg) & "\n"
            end repeat
            return output
        end tell
        '''
        try:
            result = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=10
            )
            return result.stdout.strip() or "No messages found."
        except Exception as e:
            return f"Couldn't read messages: {str(e)}"

    # ── Notifications ────────────────────────────────────────

    def notify(self, title: str, message: str, subtitle: str = "") -> str:
        """Send a Mac notification."""
        script = f'''
        display notification "{message}" with title "{title}" subtitle "{subtitle}"
        '''
        subprocess.run(["osascript", "-e", script])
        return f"Notification sent: {title}"

    # ── Screenshots ──────────────────────────────────────────

    def screenshot(self, save_path: str = "~/Desktop/screenshot.png") -> str:
        """Take a screenshot."""
        expanded = os.path.expanduser(save_path)
        try:
            result = subprocess.run(
                ["/usr/sbin/screencapture", "-x", expanded],
                capture_output=True, timeout=10
            )
            if result.returncode != 0:
                return "Screenshot failed — check Screen Recording permission in System Settings → Privacy."
            return f"Screenshot saved to {save_path}"
        except Exception as e:
            return f"Screenshot error: {e}"


# ── Natural Language Command Router ─────────────────────────

def route_mac_command(command: str, agent: MacAgent) -> str | None:
    """
    Parse natural language and route to the right Mac action.
    Returns response string if handled, None if not a Mac command.
    """
    lower = command.lower()

    # Volume
    if "volume" in lower or "louder" in lower or "quieter" in lower:
        if "mute" in lower:
            return agent.mute()
        if "up" in lower or "louder" in lower:
            return agent.set_volume(70)
        if "down" in lower or "quieter" in lower or "lower" in lower:
            return agent.set_volume(30)

    # Media — next/previous only; pause/play are handled by route_spotify_command
    if "next song" in lower or "skip" in lower:
        return agent.media_next()
    if "previous song" in lower or "last song" in lower:
        return agent.media_previous()

    # System
    if "lock" in lower and "screen" in lower:
        return agent.lock_screen()
    if "sleep" in lower and "mac" in lower:
        return agent.sleep_mac()
    if "system" in lower and ("info" in lower or "stats" in lower or "status" in lower):
        return agent.get_system_info()
    if "screenshot" in lower:
        return agent.screenshot()

    # Roblox
    if "roblox" in lower or "join" in lower:
        print(f"DEBUG entered roblox block, lower='{lower}'")
        game_name = None
        cmd = lower.replace("in roblox", "").replace("on roblox", "").strip()

        for trigger in ["join ", "play ", "open roblox and join ", "launch roblox and join "]:
            if trigger in cmd:
                game_name = cmd.split(trigger)[-1].strip()
                for stop in [" please", " now", " roblox"]:
                    game_name = game_name.replace(stop, "")
                break

        if game_name and len(game_name) > 2:
            print(f"DEBUG game_name: '{game_name}'")
            from memory.memory import get_connection
            conn = get_connection()
            row = conn.execute(
                "SELECT value FROM long_term_memory WHERE category='roblox_games' AND key=?",
                (game_name,)
            ).fetchone()
            conn.close()

            if row:
                return agent.join_roblox_game(row["value"])
            else:
                try:
                    from core.api_client import call_model
                    from config.config import MODEL_SIMPLE
                    response = call_model(
                        messages=[{
                            "role": "user",
                            "content": f"What is the Roblox place ID for the game '{game_name}'? Reply with ONLY the numeric place ID, nothing else."
                        }],
                        system="",
                        model=MODEL_SIMPLE,
                        max_tokens=100,
                    )
                    place_id = response.content[0].text.strip()
                    if place_id.isdigit():
                        from memory.memory import remember
                        remember("roblox_games", game_name, place_id)
                        return agent.join_roblox_game(place_id)
                    else:
                        return f"Couldn't find place ID for '{game_name}'. Try telling me: 'Remember that [game name] place id is [id]'"
                except Exception as e:
                    return f"Couldn't look up {game_name}: {str(e)}"
        return agent.open_roblox()

    # Apps — only match known apps
    KNOWN_APPS = [
        "spotify", "safari", "chrome", "firefox", "vscode", "visual studio code",
        "terminal", "finder", "notes", "calendar", "messages", "facetime",
        "photos", "music", "podcasts", "mail", "maps", "weather",
        "discord", "slack", "zoom", "teams", "notion", "figma",
        "xcode", "activity monitor", "system preferences",
        "settings", "calculator", "textedit"
    ]

    if any(w in lower for w in ["open", "launch", "start"]):
        for app in KNOWN_APPS:
            if app in lower:
                app_name = " ".join(w.capitalize() for w in app.split())
                return agent.open_app(app_name)

    if any(w in lower for w in ["close", "quit"]):
        for app in KNOWN_APPS:
            if app in lower:
                app_name = " ".join(w.capitalize() for w in app.split())
                return agent.close_app(app_name)

    # Apple Shortcuts
    import re as _re
    if "list" in lower and "shortcut" in lower:
        return agent.list_shortcuts()
    if any(t in lower for t in ["run shortcut", "run my shortcut", "shortcut called",
                                  "execute shortcut", "trigger shortcut", "launch shortcut",
                                  "use shortcut"]):
        # Extract name: "run shortcut called X", "run shortcut X", "run my shortcut X"
        for pat in [
            r"shortcut (?:called|named)\s+(.+)",
            r"run (?:my )?shortcut\s+(.+)",
            r"launch shortcut\s+(.+)",
            r"execute shortcut\s+(.+)",
            r"trigger shortcut\s+(.+)",
        ]:
            m = _re.search(pat, lower)
            if m:
                shortcut_name = m.group(1).strip().strip("\"'")
                return agent.run_shortcut(shortcut_name)

    return None  # Not a Mac command
