"""
JARVIS RESEARCH MODULE — Phase 3b
Now with intelligent caching.
Repeated queries return instantly from cache.
Cache durations:
  - Weather: 30 minutes
  - News: 1 hour
  - Restaurants/local: 24 hours
  - Products: 7 days
  - General search: 6 hours
"""

import os
import sys
import json
import hashlib
import time
from pathlib import Path
from datetime import datetime
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

import urllib.request

from core.api_client import call_model, call_web_search
from config.config import (
    MODEL_SIMPLE,
    SEARCH_BACKEND,
    SEARCH_MAX_RESULTS,
    SEARCH_TIMEOUT,
)
from core.brain_logging import get_brain_logger
from memory.memory import log_task, recall, get_connection

# ── Search outcome sentinels ─────────────────────────────────
# Both are DATA, not instructions: the anti-fabrication grounding line already
# lives in _to_openai_messages, and duplicating it here would put model
# instructions inside a tool result. These just have to state plainly that
# nothing was retrieved, so a grounded model declines instead of inventing.
#
# SEARCH_FAILED deliberately contains "unavailable" — ResearchCache's write
# guard keys off that word, and caching a transient network failure for 12
# hours would turn one blip into a day of dead searches.
SEARCH_FAILED = "Search unavailable"
SEARCH_EMPTY = "No search results found"

# ── Clear any stale weather entries on startup ───────────────
try:
    _conn = get_connection()
    _conn.execute("DELETE FROM research_cache WHERE cache_type = 'weather'")
    _conn.commit()
    _conn.close()
    print("[DBG WEATHER] Cleared stale weather cache on startup")
except Exception:
    pass

# ── Shared live weather cache ────────────────────────────────
# Written by tools/research.py's own Open-Meteo fetch AND by
# web/server.py's /api/stats fetch so both the voice answer and
# the UI widget always agree without a duplicate network call.
_live_weather: dict = {"temp": None, "feels_like": None, "desc": None, "wind": None, "t": 0.0}

_WEATHER_CODES: dict = {
    0: "Clear skies",      1: "Mainly clear",    2: "Partly cloudy",   3: "Overcast",
    45: "Foggy",           48: "Foggy",
    51: "Light drizzle",   53: "Drizzle",        55: "Heavy drizzle",
    61: "Light rain",      63: "Rain",           65: "Heavy rain",
    71: "Light snow",      73: "Snow",           75: "Heavy snow",
    80: "Rain showers",    81: "Rain showers",   82: "Heavy showers",
    95: "Thunderstorm",
}

# ── Cache durations in seconds ───────────────────────────────
CACHE_DURATIONS = {
    "weather":   10 * 60,           # 10 minutes — must stay fresh
    "news":      6 * 60 * 60,       # 6 hours (was 1h)
    "local":     24 * 60 * 60,      # 24 hours
    "product":   14 * 24 * 60 * 60, # 14 days (was 7d)
    "person":    48 * 60 * 60,      # 48 hours (was 24h)
    "general":   12 * 60 * 60,      # 12 hours (was 6h)
}


class ResearchCache:
    """SQLite-backed research cache. Lives in jarvis.db."""

    def __init__(self):
        self._ensure_table()

    def _ensure_table(self):
        conn = get_connection()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS research_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cache_key TEXT UNIQUE NOT NULL,
                query TEXT NOT NULL,
                result TEXT NOT NULL,
                cache_type TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            )
        """)
        conn.commit()
        conn.close()

    def _make_key(self, query: str) -> str:
        return hashlib.md5(query.lower().strip().encode()).hexdigest()

    def get(self, query: str) -> str | None:
        """Return cached result if still valid, else None."""
        key = self._make_key(query)
        now = time.time()
        conn = get_connection()
        row = conn.execute(
            "SELECT result, cache_type, created_at, expires_at FROM research_cache WHERE cache_key = ?",
            (key,)
        ).fetchone()
        conn.close()

        if row and now < row["expires_at"]:
            age_mins = int((now - row["created_at"]) / 60)
            print(f"📦 Cache hit (age: {age_mins}m): {query[:50]}")
            return row["result"]
        return None

    def set(self, query: str, result: str, cache_type: str = "general"):
        """Store result in cache."""
        key = self._make_key(query)
        now = time.time()
        duration = CACHE_DURATIONS.get(cache_type, CACHE_DURATIONS["general"])
        expires = now + duration

        conn = get_connection()
        conn.execute("""
            INSERT INTO research_cache (cache_key, query, result, cache_type, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                result = excluded.result,
                cache_type = excluded.cache_type,
                created_at = excluded.created_at,
                expires_at = excluded.expires_at
        """, (key, query, result, cache_type, now, expires))
        conn.commit()
        conn.close()
        print(f"💾 Cached ({cache_type}, {duration//60}m): {query[:50]}")

    def clear(self, cache_type: str = None):
        """Clear all cache or just one type."""
        conn = get_connection()
        if cache_type:
            conn.execute("DELETE FROM research_cache WHERE cache_type = ?", (cache_type,))
        else:
            conn.execute("DELETE FROM research_cache")
        conn.commit()
        conn.close()

    def clear_expired(self):
        """Remove expired entries."""
        conn = get_connection()
        conn.execute("DELETE FROM research_cache WHERE expires_at < ?", (time.time(),))
        conn.commit()
        conn.close()

    def stats(self) -> str:
        """Return cache statistics."""
        conn = get_connection()
        rows = conn.execute("""
            SELECT cache_type, COUNT(*) as count,
            SUM(CASE WHEN expires_at > ? THEN 1 ELSE 0 END) as valid
            FROM research_cache GROUP BY cache_type
        """, (time.time(),)).fetchall()
        conn.close()

        if not rows:
            return "Cache is empty."

        lines = ["Research cache:"]
        for row in rows:
            lines.append(f"  {row['cache_type']}: {row['valid']}/{row['count']} valid entries")
        return "\n".join(lines)


class JarvisResearch:
    def __init__(self):
        self.user_name = os.getenv("USER_NAME", "Leon")
        self.location = "Calgary, Alberta, Canada"
        self.currency = "CAD"
        self.cache = ResearchCache()
        self.cache.clear_expired()
        print("🔍 Research module online (with caching)")

    def search(self, query: str, cache_type: str = "general", bypass_cache: bool = False) -> str:
        """Core search with caching."""
        if not bypass_cache:
            cached = self.cache.get(query)
            if cached:
                return cached + "\n\n*(cached)*"

        result = self._do_search(query)

        # Never cache a non-answer. "unavailable" covers backend failures (see
        # SEARCH_FAILED); the empty-result case is new with the ddgs backend —
        # the Claude backend always returned prose, so it could not arise before.
        if (result
                and "unavailable" not in result.lower()
                and not result.startswith(SEARCH_EMPTY)):
            self.cache.set(query, result, cache_type)

        return result

    def _do_search(self, query: str) -> str:
        """Reach the live web via the configured backend (config.SEARCH_BACKEND)."""
        if SEARCH_BACKEND == "claude":
            return self._search_claude(query)
        return self._search_ddgs(query)

    def _search_ddgs(self, query: str) -> str:
        """DuckDuckGo search — no API key, no billing, no Anthropic dependency.

        Returns the raw title/snippet/url list rather than a summary: the caller
        (the local convo tier, or Claude) does its own reading. That keeps the
        whole path free of a second LLM hop, which is what made the old Claude-
        mediated search unusable at $0 credits.
        """
        try:
            from ddgs import DDGS
        except ImportError:
            get_brain_logger().exception("ddgs not installed; web search disabled")
            return f"{SEARCH_FAILED}: the search backend is not installed."

        try:
            results = DDGS(timeout=SEARCH_TIMEOUT).text(
                query, max_results=SEARCH_MAX_RESULTS
            )
        except Exception as e:
            # Rate limits are the expected failure here (ddgs is an unofficial
            # client). Say so honestly rather than falling back to a model
            # answering from training data.
            # .error, not .warning: get_brain_logger() is pinned to ERROR level,
            # so a warning here would be silently dropped.
            get_brain_logger().error(
                "ddgs search failed for %r: %s", query[:80], e
            )
            return f"{SEARCH_FAILED}: could not reach the search service ({type(e).__name__})."

        if not results:
            return f"{SEARCH_EMPTY} for that query."

        lines = [f"Web search results for: {query}", ""]
        for i, r in enumerate(results, 1):
            title = (r.get("title") or "").strip()
            body = (r.get("body") or "").strip()
            href = (r.get("href") or "").strip()
            lines.append(f"{i}. {title}\n   {body}\n   Source: {href}")
        log_task("research", query[:100], f"ddgs search: {len(results)} results")
        return "\n".join(lines)

    def _search_claude(self, query: str) -> str:
        """Previous backend: Anthropic's server-side web_search tool.

        Reachable only with Anthropic credits — kept behind
        JARVIS_SEARCH_BACKEND=claude as a kill-switch, not as a ddgs fallback.
        """
        try:
            response = call_web_search(
                messages=[{"role": "user", "content": query}],
                system=(
                    f"You are Jarvis, a personal AI assistant for {self.user_name} based in {self.location}.\n"
                    f"Search the web and give a concise, useful answer.\n"
                    f"Use {self.currency} for prices.\n"
                    "Be direct — no filler phrases, just the answer.\n"
                    "Format clearly but conversationally."
                ),
                model=MODEL_SIMPLE,
                max_tokens=1024,
            )

            result = "".join(b.text for b in response.content if hasattr(b, "text"))
            log_task("research", query[:100], "web search completed")
            return result.strip() if result else "Couldn't find anything useful on that."

        except Exception:
            return self._fallback_search(query)

    def _fallback_search(self, query: str) -> str:
        """Use the GPT-primary model seam if live web search fails."""
        try:
            response = call_model(
                messages=[{"role": "user", "content": query}],
                system="You are Jarvis. Answer from your knowledge. Note if info might be outdated. Be direct.",
                model=MODEL_SIMPLE,
                max_tokens=1024,
            )
            return response.content[0].text
        except Exception:
            return "Research unavailable right now. Try again in a moment."

    # ── Specific research methods ─────────────────────────────

    def get_weather(self, bypass_cache: bool = False) -> str:
        import requests as _req
        print("[DBG WEATHER] get_weather() called")

        if not bypass_cache:
            cached = self.cache.get("calgary_weather_openmeteo")
            if cached:
                print(f"[DBG WEATHER] Returning cached: {cached[:60]}")
                return cached

        try:
            url = (
                "https://api.open-meteo.com/v1/forecast"
                "?latitude=51.0447&longitude=-114.0719"
                "&current=temperature_2m,apparent_temperature,weathercode,windspeed_10m"
                "&temperature_unit=celsius&windspeed_unit=kmh"
                "&timezone=America%2FEdmonton"
            )
            resp = _req.get(url, timeout=5)
            data = resp.json()
            current = data["current"]
            temp  = round(current["temperature_2m"])
            feels = round(current["apparent_temperature"])
            wind  = round(current["windspeed_10m"])
            code  = current["weathercode"]
            CODE_MAP = {
                0: "Clear",        1: "Mainly clear",  2: "Partly cloudy", 3: "Overcast",
                45: "Foggy",       48: "Foggy",
                51: "Light drizzle", 53: "Drizzle",    55: "Heavy drizzle",
                61: "Light rain",  63: "Rain",         65: "Heavy rain",
                71: "Light snow",  73: "Snow",         75: "Heavy snow",
                80: "Rain showers", 81: "Rain showers", 82: "Heavy showers",
                95: "Thunderstorm",
            }
            desc   = CODE_MAP.get(code, "Clear")
            result = f"Calgary is {temp}°C (feels like {feels}°C). {desc}. Wind {wind} km/h."
            print(f"[DBG WEATHER] Fresh from Open-Meteo: {result}")
            self.cache.set("calgary_weather_openmeteo", result, cache_type="weather")
            return result
        except Exception as e:
            print(f"[DBG WEATHER] Open-Meteo failed: {e} — falling back to web search")
            query = "Current weather Calgary Alberta Canada temperature right now"
            return self._do_search(query)

    def get_news_briefing(self, topics: list = None) -> str:
        if not topics:
            topics = ["technology", "Canada", "world"]
        topics_str = ", ".join(topics)
        query = f"Top news stories today about {topics_str}. Give 3-5 key stories with brief summaries."
        return self.search(query, cache_type="news")

    def recommend_product(self, query: str) -> str:
        enhanced = (
            f"{query}. I'm in Calgary, Canada. Use CAD prices. "
            f"Top 2-3 options, current prices, and a clear verdict on best value. "
            f"Check Canadian availability."
        )
        return self.search(enhanced, cache_type="product")

    def research_person(self, name: str, context: str = "") -> str:
        query = (
            f"Research {name} for a meeting. "
            f"{'Context: ' + context if context else ''} "
            f"Background, current role, recent news, 2-3 conversation starters."
        )
        return self.search(query, cache_type="person")

    def check_price(self, item: str) -> str:
        query = f"Current price of {item} in Canada CAD. Best deals and where to buy."
        return self.search(query, cache_type="product")

    def get_local_recommendations(self, query: str) -> str:
        query = f"{query} in Calgary Alberta Canada. Current recommendations with ratings."
        return self.search(query, cache_type="local")

    def get_date_ideas(self, preferences: str = "") -> str:
        weather = self.get_weather()
        query = (
            f"Date ideas in Calgary Alberta this weekend. "
            f"Weather: {weather[:100]}. "
            f"{'Preferences: ' + preferences if preferences else ''} "
            f"3 specific options with details."
        )
        return self.search(query, cache_type="local")

    def morning_briefing(self) -> str:
        day = datetime.now().strftime("%A, %B %d")
        weather = self.get_weather()
        news = self.get_news_briefing()
        return f"MORNING BRIEFING — {day}\n\n🌤 WEATHER:\n{weather}\n\n📰 NEWS:\n{news}"

    def refresh_cache(self, cache_type: str = None) -> str:
        self.cache.clear(cache_type)
        return f"Cache cleared{' for ' + cache_type if cache_type else ''}. Next query will fetch fresh data."

    def cache_stats(self) -> str:
        return self.cache.stats()


# ── Natural Language Router ──────────────────────────────────

def route_research_command(command: str, research: JarvisResearch) -> str | None:
    lower = command.lower()

    # ── Instant responses — never hit the web ────────────────
    INSTANT = {
        "what time":        lambda: f"It's {datetime.now().strftime('%I:%M %p')}.",
        "what's the time":  lambda: f"It's {datetime.now().strftime('%I:%M %p')}.",
        "what is the time": lambda: f"It's {datetime.now().strftime('%I:%M %p')}.",
        "current time":     lambda: f"It's {datetime.now().strftime('%I:%M %p')}.",
        "time is it":       lambda: f"It's {datetime.now().strftime('%I:%M %p')}.",
        "tell me the time": lambda: f"It's {datetime.now().strftime('%I:%M %p')}.",
        "what day":         lambda: f"{datetime.now().strftime('%A, %B %d')}.",
        "what's today":     lambda: f"{datetime.now().strftime('%A, %B %d')}.",
        "what date":        lambda: f"{datetime.now().strftime('%B %d, %Y')}.",
        "today's date":     lambda: f"{datetime.now().strftime('%B %d, %Y')}.",
        "what year":        lambda: f"{datetime.now().year}.",
    }
    for phrase, fn in INSTANT.items():
        if phrase in lower:
            return fn()

    # ── Skip web search — Claude knows these cold ────────────
    NO_SEARCH = [
        "how do i", "how to ", "how does", "explain ",
        "what is the difference", "what does ", "what are the",
        "what causes", "why is ", "why does", "who was ",
        "how many", "tell me about", "help me write",
        "what should i", "give me ideas", "suggest",
        "what is a ", "what is an ", "what is ",
        "tell me a joke", "joke", "funny",
    ]
    # Only skip if no current-data keywords present
    NEEDS_CURRENT = ["weather", "news", "price", "score", "stock", "today", "current", "right now", "latest", "recent"]
    if not any(kw in lower for kw in NEEDS_CURRENT):
        for phrase in NO_SEARCH:
            if phrase in lower:
                return None  # Let Claude answer from training data

    # ── Cache management
    if "refresh" in lower and any(w in lower for w in ["cache", "weather", "news"]):
        if "weather" in lower:
            return research.refresh_cache("weather")
        if "news" in lower:
            return research.refresh_cache("news")
        return research.refresh_cache()

    if "cache stats" in lower or "cache status" in lower:
        return research.cache_stats()

    # Weather
    if any(w in lower for w in ["weather", "temperature", "forecast", "raining", "snowing", "cold outside", "warm outside"]):
        print(f"[DBG RESEARCH] route_research_command weather branch hit: {command!r}")
        bypass = "refresh" in lower or "right now" in lower
        return research.get_weather(bypass_cache=bypass)

    # News
    if any(w in lower for w in ["news", "what's happening", "whats happening", "current events"]):
        topics = []
        for topic in ["tech", "technology", "sports", "business", "canada", "world", "crypto", "ai", "stocks", "finance"]:
            if topic in lower:
                topics.append(topic)
        return research.get_news_briefing(topics if topics else None)

    # Product recommendation
    if any(phrase in lower for phrase in ["best ", "recommend", "should i buy", "find me a", "find me the", "looking for a", "what's a good"]):
        if any(w in lower for w in ["buy", "purchase", "price", "cheap", "budget", "under $", "keyboard", "monitor", "gpu", "laptop", "phone", "headphone", "chair", "desk", "mouse", "webcam", "microphone"]):
            return research.recommend_product(command)

    # Price check
    if any(phrase in lower for phrase in ["how much", "price of", "cost of", "how much is", "how much does"]):
        return research.check_price(command)

    # Research person
    if any(phrase in lower for phrase in ["research ", "who is ", "tell me about "]):
        if any(w in lower for w in ["meeting", "interview", "person"]):
            for trigger in ["research ", "tell me about ", "who is "]:
                if trigger in lower:
                    name = lower.split(trigger)[-1].strip()
                    return research.research_person(name)

    # Date ideas
    if any(phrase in lower for phrase in ["date idea", "date night", "things to do", "what to do this weekend"]):
        prefs = command.replace("date ideas", "").replace("date night", "").strip()
        return research.get_date_ideas(prefs)

    # Local — expanded to catch "romantic dinner", "nice lunch", "I want to eat", etc.
    if any(phrase in lower for phrase in ["restaurant", "food", "eat", "coffee", "cafe", "bar", "gym",
                                           "near me", "in calgary", "dinner", "lunch", "brunch",
                                           "romantic", "i want a", "i want to go", "somewhere to",
                                           "place to", "spot for", "where should", "where can"]):
        return research.get_local_recommendations(command)

    # Morning briefing with news
    if "morning briefing" in lower:
        return research.morning_briefing()

    # General search
    if any(phrase in lower for phrase in ["search for", "look up", "find out", "what is ", "what are ", "how do", "why does", "when did", "who invented", "latest ", "recent "]):
        return research.search(command)

    return None


if __name__ == "__main__":
    research = JarvisResearch()
    print("\n--- WEATHER (first fetch) ---")
    print(research.get_weather())
    print("\n--- WEATHER (cached) ---")
    print(research.get_weather())
    print("\n--- CACHE STATS ---")
    print(research.cache_stats())
