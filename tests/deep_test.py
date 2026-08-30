import asyncio
import websockets
import json
import time
from datetime import datetime

RESULTS = []
WS_URL = 'ws://localhost:8000/ws'

async def send_test(ws, command, keywords=None, max_sec=30):
    start = time.time()
    await ws.send(json.dumps({"message": command}))

    response = ""
    model = ""

    while True:
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=max_sec)
            data = json.loads(raw)
            if data.get("type") == "message" and data.get("role") == "jarvis":
                response = data.get("content", "")
                model = data.get("model", "unknown")
                break
            elif data.get("type") in ["typing", "searching"]:
                continue
        except asyncio.TimeoutError:
            response = "TIMEOUT"
            break

    elapsed = round(time.time() - start, 2)
    passed = True
    if keywords and response != "TIMEOUT":
        passed = any(k.lower() in response.lower() for k in keywords)
    elif response == "TIMEOUT":
        passed = False

    RESULTS.append({
        "cmd": command, "response": response[:100],
        "model": model, "time": elapsed, "passed": passed
    })

    icon = "✓" if passed else "✗"
    slow = " ⚠SLOW" if elapsed > 15 else ""
    print(f"{icon}[{elapsed}s]{slow} {command[:45]}")
    print(f"   [{model}] {response[:70]}")
    return passed


async def run_section(commands):
    """Run a list of (command, keywords, max_sec) tuples with a fresh WS connection."""
    async with websockets.connect(WS_URL, ping_interval=60, ping_timeout=120) as ws:
        await ws.recv()  # skip welcome
        for cmd, kw, secs in commands:
            try:
                await send_test(ws, cmd, kw, secs)
            except Exception as e:
                print(f"✗ ERROR on '{cmd}': {e}")
                RESULTS.append({"cmd": cmd, "response": str(e), "model": "error",
                                 "time": 0, "passed": False})


async def main():
    now = datetime.now()

    print("\n=== INSTANT COMMANDS ===")
    await run_section([
        ("what time is it",      [now.strftime("%I"), "am", "pm"], 5),
        ("what day is it",       ["monday","tuesday","wednesday","thursday",
                                   "friday","saturday","sunday"], 5),
        ("what's today's date",  [str(now.year)], 5),
    ])

    print("\n=== MAC CONTROL ===")
    await run_section([
        ("system info",          ["cpu","ram","disk","gb","%"], 8),
        ("what app is active",   ["active","app","terminal","finder",
                                   "safari","chrome","code","cursor"], 8),
        ("take a screenshot",    ["screenshot","saved","done","captured"], 8),
    ])

    print("\n=== KNOWLEDGE (no web search) ===")
    await run_section([
        ("what is Python",       ["programming","language","code"], 10),
        ("tell me a joke",       [], 10),
        ("how does rain form",   ["water","cloud","vapor","drops"], 10),
    ])

    print("\n=== WEB RESEARCH ===")
    await run_section([
        ("what's the weather in Calgary",
         ["calgary","celsius","temperature","degrees","rain","snow","cloud","sun"], 35),
        ("latest AI news",
         ["ai","model","openai","google","anthropic","meta","artificial"], 35),
        ("how much is a RTX 4090 in Canada",
         ["$","cad","rtx","4090","nvidia","price"], 35),
    ])

    print("\n=== GMAIL + CALENDAR ===")
    await run_section([
        ("check my emails",
         ["email","inbox","from","subject","unread","clear","message"], 30),
        ("what's on my calendar today",
         ["today","event","meeting","schedule","nothing","calendar"], 30),
        ("morning briefing",
         ["email","calendar","briefing","morning","inbox","today"], 45),
    ])

    print("\n=== MEMORY + LEARNING ===")
    await run_section([
        ("remember I study every Sunday night",
         ["remember","noted","sunday","study","stored","saved","already","books"], 8),
        ("I love sushi", [], 8),
        ("what do you know about me",
         ["calgary","leon","sunday","sushi","study","remember","university"], 12),
    ])

    print("\n=== SPOTIFY ===")
    await run_section([
        ("pause Spotify",        ["pause","paused","done","stopped"], 8),
        ("play Blinding Lights on Spotify",
         ["spotify","playing","blinding","lights","weeknd","done","searching"], 12),
        ("what song is playing",
         ["playing","track","song","spotify","nothing","paused","blinding"], 12),
        ("turn off Spotify",     ["closed","quit","done","spotify"], 8),
    ])

    print("\n=== WORKSPACES ===")
    await run_section([
        ("what workspaces do I have",
         ["work","study","gaming","workspace"], 8),
        ("open my study workspace",
         ["study","opening","workspace","done","vscode","d2l"], 12),
    ])

    print("\n=== ROBLOX ===")
    await run_section([
        ("open Roblox", ["roblox","opening","done","launched"], 8),
    ])

    print("\n=== PERSONALITY ===")
    await run_section([
        ("you're amazing", [], 8),
        ("I'm bored",      [], 8),
        ("thanks Jarvis",  [], 8),
    ])

    print("\n=== NOTES ===")
    await run_section([
        ('write "Deep test complete" in my notes',
         ["note","written","done","created"], 12),
    ])

    print("\n=== SCREEN VISION ===")
    await run_section([
        ("what's on my screen",
         ["screen","see","showing","app","window","open","display"], 20),
    ])

    # ── Summary ────────────────────────────────────────────────
    passed_n = sum(1 for r in RESULTS if r["passed"])
    slow_n   = sum(1 for r in RESULTS if r["time"] > 15 and r["passed"])
    total    = len(RESULTS)

    print(f"\n{'='*55}")
    print(f"FINAL SCORE: {passed_n}/{total}")
    print(f"Slow (>15s): {slow_n}")
    print(f"Failed: {total - passed_n}")

    if total - passed_n > 0:
        print("\nFAILED:")
        for r in RESULTS:
            if not r["passed"]:
                print(f"  ✗ '{r['cmd']}'")
                print(f"     Got: {r['response'][:80]}")

    if slow_n > 0:
        print("\nSLOW (>15s):")
        for r in RESULTS:
            if r["time"] > 15 and r["passed"]:
                print(f"  ⚠  '{r['cmd']}' = {r['time']}s")

asyncio.run(main())
