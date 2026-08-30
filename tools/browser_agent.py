"""
JARVIS BROWSER AGENT

Natural-language browser control, now powered by the `browser-use` agent
(GPT-driven with Claude fallback, CDP-backed Chrome) instead of the old hand-rolled Playwright
automation.

Isolation
---------
browser-use pins anthropic/pydantic/google-* to versions that conflict with the
main Jarvis app, so it is NOT imported here. It lives in a dedicated virtualenv
(.venv-browseruse) and runs as a long-lived subprocess — `browser_use_daemon.py`
— that this module owns and talks to over a one-line-JSON protocol. The main app
therefore keeps its own pinned dependencies untouched.

Public interface (unchanged for callers)
-----------------------------------------
The voice assistant and web server only use:
    BrowserAgent(), .available, .current_url(), .status(), .progress_callback,
    .close(), and route_browser_command(command, agent, progress_callback=...).
All of that is preserved. The fine-grained Playwright primitives that used to
exist (click/type/scroll/…) are gone — route_browser_command now hands natural
language straight to the browser-use agent.

Safety
------
Consequential actions (purchases, payments, order/booking confirmation, form
submits) are NEVER auto-completed. The daemon instructs the agent to stop and
hand off to Leon before any such step (see browser_use_daemon._SAFETY_RULES),
matching — and tightening — the old agent's "open the site, hand off" behaviour.
"""

import json
import queue
import re
import subprocess
import sys
import threading
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection  # noqa: E402

_ROOT = Path(__file__).resolve().parent.parent
_VENV_PYTHON = _ROOT / ".venv-browseruse" / "bin" / "python"
_DAEMON = _ROOT / "tools" / "browser_use_daemon.py"
_SENTINEL = "\x01JARVIS_RPC\x01"

# Common site shortcuts for "open <site>".
_SITES = {
    "google": "https://www.google.com",
    "youtube": "https://www.youtube.com",
    "amazon": "https://www.amazon.ca",
    "gmail": "https://mail.google.com",
    "calendar": "https://calendar.google.com",
    "maps": "https://maps.google.com",
    "google maps": "https://maps.google.com",
    "twitter": "https://twitter.com",
    "x": "https://twitter.com",
    "reddit": "https://www.reddit.com",
    "github": "https://github.com",
    "wikipedia": "https://www.wikipedia.org",
    "netflix": "https://www.netflix.com",
    "linkedin": "https://www.linkedin.com",
    "facebook": "https://www.facebook.com",
    "instagram": "https://www.instagram.com",
    "chatgpt": "https://chat.openai.com",
    "claude": "https://claude.ai",
    "spotify": "https://open.spotify.com",
    "ebay": "https://www.ebay.ca",
    "best buy": "https://www.bestbuy.ca",
    "bestbuy": "https://www.bestbuy.ca",
}

# Verbs that imply an irreversible / consequential action. This is a ROUTING
# predicate only: it decides that "buy me headphones" is a browser command at
# all, since none of the fallback verbs below would match it. It is NOT a safety
# control and never was — it matches the USER's phrasing, not what the browser
# goes on to do, so "find me a flight" does not match yet still reaches a Book
# button. The only real backstop is the daemon's request_human_takeover.
_CONSEQUENTIAL = re.compile(
    r"\b(buy|purchase|order|checkout|check out|pay|payment|book|reserve|"
    r"submit|place the order|confirm (?:the )?(?:order|booking|purchase|payment))\b"
)


def _init_browser_tables():
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS browser_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action TEXT NOT NULL,
            detail TEXT,
            url TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.commit()
    conn.close()


_init_browser_tables()


def _firewall_page_content(text: str, turn=None) -> str:
    """Sanitize web-derived content on its way back into model context.

    Scope, deliberately narrow: the browser-use agent runs in a separate process
    and consumes raw page DOM and screenshots itself. Nothing here sees that. All
    this firewalls is the agent's returned text — which is usually its own
    summary, but is verbatim page text whenever the task asked it to read a page.
    So this closes the "page text reaches Jarvis's model" path and does NOT touch
    the larger exposure, which is the daemon agent deciding its own next click
    from page content it read. That needs a daemon-side gate, tracked separately.

    RECORD-ONLY today: a flagged result taints ``turn``, but no browser kind is in
    GATED_KINDS, so nothing is currently blocked on that taint. This exists to put
    real taint data behind the daemon-governance design. Fail-open by design — a
    firewall error must never break a browser task.
    """
    if not text:
        return text
    try:
        from core.output_firewall import firewall_tool_output
        return firewall_tool_output(text, source="browser", turn=turn).clean_text
    except Exception:
        return text


def _log_browser(action: str, detail: str = "", url: str = ""):
    try:
        conn = get_connection()
        conn.execute(
            "INSERT INTO browser_history (action, detail, url) VALUES (?, ?, ?)",
            (action, detail[:300], url[:500]),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


class BrowserAgent:
    """Blocking, thread-safe facade over the browser-use daemon subprocess."""

    def __init__(self, headless: bool = False):
        self.available = _VENV_PYTHON.exists() and _DAEMON.exists()
        self.headless = headless
        self.progress_callback = None
        self._proc: subprocess.Popen | None = None
        self._resp_q: "queue.Queue[dict]" = queue.Queue()
        self._reader: threading.Thread | None = None
        self._lock = threading.Lock()

    # ── infra ────────────────────────────────────────────────────
    def _emit(self, msg: str):
        if self.progress_callback:
            try:
                self.progress_callback(msg)
            except Exception:
                pass

    def _spawn(self) -> bool:
        """Start the daemon subprocess (lazy, once)."""
        if self._proc is not None and self._proc.poll() is None:
            return True
        import os
        env = dict(os.environ)
        env.setdefault("ANONYMIZED_TELEMETRY", "false")
        env["JARVIS_BU_HEADLESS"] = "1" if self.headless else "0"
        try:
            self._proc = subprocess.Popen(
                [str(_VENV_PYTHON), str(_DAEMON)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1, env=env,
            )
        except Exception as e:
            print(f"[DBG BROWSER] daemon spawn failed: {e}")
            self._proc = None
            return False
        self._reader = threading.Thread(target=self._read_loop, daemon=True,
                                        name="browser_use_reader")
        self._reader.start()
        return True

    def _read_loop(self):
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for line in proc.stdout:
            idx = line.find(_SENTINEL)
            if idx == -1:
                continue  # stray stdout — ignore
            payload = line[idx + len(_SENTINEL):].strip()
            try:
                self._resp_q.put(json.loads(payload))
            except Exception:
                pass

    def _rpc(self, obj: dict, timeout: float = 300) -> dict:
        """Send one command, block for its single response. Serialized by lock."""
        if not self.available:
            return {"ok": False, "error": "unavailable"}
        with self._lock:
            if not self._spawn():
                return {"ok": False, "error": "spawn failed"}
            # Drain any stale responses before issuing a fresh command.
            while not self._resp_q.empty():
                try:
                    self._resp_q.get_nowait()
                except queue.Empty:
                    break
            try:
                self._proc.stdin.write(json.dumps(obj) + "\n")
                self._proc.stdin.flush()
            except Exception as e:
                return {"ok": False, "error": f"write failed: {e}"}
            try:
                return self._resp_q.get(timeout=timeout)
            except queue.Empty:
                return {"ok": False, "error": "timeout"}

    @property
    def _hint(self) -> str:
        return (
            "Browser control needs the browser-use environment. Run: "
            "python3 -m venv .venv-browseruse && .venv-browseruse/bin/pip install "
            "browser-use, then restart me."
        )

    # ── public interface ─────────────────────────────────────────
    def navigate(self, url: str) -> str:
        if not self.available:
            return self._hint
        url = self._normalize_url(url)
        resp = self._rpc({"cmd": "navigate", "url": url}, timeout=90)
        if not resp.get("ok"):
            return f"Couldn't load {url}: {resp.get('error', 'unknown error')}"
        landed = resp.get("url") or url
        _log_browser("navigate", landed, landed)
        self._emit(f"🌐 Opened {landed}")
        return f"Opened {landed}."

    def run_task(self, task: str, turn=None) -> str:
        """Hand a natural-language task to the browser-use agent.

        ``turn``: the caller's per-utterance TurnTaint. This is the ONLY point at
        which web-derived content crosses back into the main process, so it is
        the only place browser content can be firewalled. Passing None keeps the
        pre-wiring behaviour (neutralize + log, no taint), matching every other
        firewall call site."""
        if not self.available:
            return self._hint
        self._emit(f"🤖 Working on: {task[:60]}")
        resp = self._rpc({"cmd": "task", "task": task}, timeout=320)
        if not resp.get("ok"):
            return f"I couldn't finish that in the browser: {resp.get('error', 'unknown error')}"
        _log_browser("task", task, resp.get("url", ""))
        result = _firewall_page_content((resp.get("result") or "").strip(), turn=turn)
        if resp.get("handoff"):
            self._emit("✋ Handing off before a consequential step")
            return (
                f"I've set everything up to the point of the final step, but I "
                f"won't complete it for you. {result} "
                f"Take it from here, or tell me exactly what to do next."
            )
        self._emit("✅ Done")
        return result or "Done."

    def current_url(self) -> str:
        if not self.available or self._proc is None:
            return ""
        resp = self._rpc({"cmd": "url"}, timeout=25)
        return resp.get("url", "") if resp.get("ok") else ""

    def status(self) -> dict:
        active = bool(self._proc is not None and self._proc.poll() is None)
        return {
            "available": self.available,
            "active": active,
            "url": self.current_url() if active else "",
        }

    def close(self) -> str:
        if self._proc is None or self._proc.poll() is not None:
            return "No browser session is open."
        self._rpc({"cmd": "close", "exit": True}, timeout=40)
        try:
            self._proc.wait(timeout=8)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        self._proc = None
        return "Closed the browser."

    # ── parsing helpers ──────────────────────────────────────────
    @staticmethod
    def _normalize_url(url: str) -> str:
        u = url.strip()
        low = u.lower()
        if low in _SITES:
            return _SITES[low]
        if re.match(r"^https?://", low):
            return u
        if re.match(r"^[\w-]+(\.[\w-]+)+(/.*)?$", low):
            return "https://" + u
        return "https://www.google.com/search?q=" + re.sub(r"\s+", "+", u)


# ── Voice/web command router ─────────────────────────────────────

def route_browser_command(command: str, agent: "BrowserAgent",
                          progress_callback=None, turn=None) -> str | None:
    """Map a natural-language browser command to a BrowserAgent action.

    ``turn``: the caller's per-utterance TurnTaint, threaded to run_task so that
    web content flagged by the output firewall marks this turn untrusted."""
    if agent is None:
        return None
    if progress_callback:
        agent.progress_callback = progress_callback
    lower = command.lower().strip()

    if not agent.available:
        if any(p in lower for p in ["open ", "go to", "browse", "search for", "in the browser"]):
            return agent._hint
        return None

    # ── Close ────────────────────────────────────────────────────
    if any(p in lower for p in ["close the browser", "close browser", "quit the browser"]):
        return agent.close()

    # ── Search for X on Y ────────────────────────────────────────
    m = re.search(r"search (?:for )?(.+?) on ([\w .]+)$", lower)
    if m:
        query, site = m.group(1).strip(), m.group(2).strip().rstrip(".")
        return agent.run_task(
            f"Go to {site} and search for '{query}', then show the results.", turn=turn)

    # ── Open / go to a site ──────────────────────────────────────
    m = re.search(r"\b(?:open|go to|browse to|navigate to|pull up|bring up)\s+(.+)$", lower)
    if m:
        target = m.group(1).strip()
        target = re.sub(r"^(the )?(website|site|web ?page|page|url) (for |of )?", "", target)
        target = re.sub(r"\s+(in|on) (the )?(browser|chrome|safari)$", "", target).strip()
        return agent.navigate(target)

    # ── Read / extract the current page ──────────────────────────
    if any(p in lower for p in ["read the page", "what's on the page", "whats on the page",
                                "extract the text", "read this page in the browser",
                                "what does the page say"]):
        return agent.run_task(
            "Read the current page and give me its main text content.", turn=turn)

    # ── Consequential (buy / order / book / submit) → route to the agent ──
    # The daemon applies the same safety rules to every task, so this branch only
    # ensures these phrasings reach the browser at all (the verb list below would
    # not match them). It carries no extra safety of its own.
    if _CONSEQUENTIAL.search(lower):
        return agent.run_task(command, turn=turn)

    # ── Any other browser action (click / type / scroll / fill / find …) ──
    if any(v in lower for v in ["click", "type ", "enter ", "input ", "scroll", "fill",
                                "find ", "select", "log in", "sign in", "download",
                                "add to cart", "in the browser", "on the page"]):
        return agent.run_task(command, turn=turn)

    return None
