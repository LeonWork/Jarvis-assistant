"""One-shot curation → freezes evals/golden_set.jsonl.

Holds the hand-assigned (input, expected_route, kind) labels, drawn from real
command_history inputs (with a few representative utterances for the 3 routes that
had zero historical traffic: vision, accessibility, commitment). Computes the live
cascade prediction per case so `discriminating` (cascade currently mispredicts) is
recorded accurately. Run once; the emitted JSONL is the versioned fixture.
"""
import json
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))
from evals.cascade import warm_router, cascade_route

# (input, expected_route). Hand-labelled with the TRUE correct route.
STRUCTURAL = [
    # imessage
    ('message Daniel saying "lets get the big sub"', "imessage"),
    ("Send a message to Mom saying hi", "imessage"),
    ("read my messages from Daniel", "imessage"),
    ('send Daniel a message saying "bring me nuggets"', "imessage"),
    ("what are Daniels recent messages to me", "imessage"),
    # instagram (only real instance in history was mislabelled convo)
    ("Send Daniel an Instagram DM saying hey", "instagram"),
    # spotify
    ("play Danza Kuduro on Spotify", "spotify"),
    ("set Spotify volume to 50", "spotify"),
    ("Turn off Spotify", "spotify"),
    # calendar (most gmail rows are calendar-shaped)
    ("What's on my calendar today?", "calendar"),
    ("what's my next meeting", "calendar"),
    ("am I busy today", "calendar"),
    ("create an event called JarvisDeepTest tomorrow at 3pm", "calendar"),
    ("schedule a meeting tomorrow at 2pm called ZZTEST tomorrow demo", "calendar"),
    ("cancel my 3pm meeting", "calendar"),
    # email
    ("Check my emails", "email"),
    ("any emails", "email"),
    ("write back to that email", "email"),
    # web_search
    ("What's the weather in Calgary", "web_search"),
    ("How much does a RTX 4090 cost in Canada", "web_search"),
    ("find me the 4 best dress darker leather strap automatic watches", "web_search"),
    # mac_control
    ("Open Safari", "mac_control"),
    ("Open Spotify", "mac_control"),
    ('write "Deep test complete" in my notes', "mac_control"),
    ("Mute the volume", "mac_control"),
    # mac_automation
    ("put safari on the left side and vscode on the right split screen", "mac_automation"),
    ("save this as my coding setup", "mac_automation"),
    ("Jarvis coding setup", "mac_automation"),
    # browser
    ("go to example.com", "browser"),
    ("close the browser", "browser"),
    ("read the page", "browser"),
    ("search for flights on Friday", "browser"),
    # workflow
    ("what workflows do I have", "workflow"),
    ("run my morning test workflow", "workflow"),
    ("schedule my morning test workflow daily at 9am", "workflow"),
    # mission
    ("make me a mission about building a SaaS product", "mission"),
    ("Business command center", "mission"),
    ("daily money move", "mission"),
    # self_code
    ("Jarvis fix yourself", "self_code"),
    ("Jarvis commit your changes", "self_code"),
    ("Jarvis read your logs", "self_code"),
    ("Add a feature: a new helper in mac_automations.py that checks available disk space", "self_code"),
    # focus
    ("focus timer for 25 minutes", "focus"),
    ("pomodoro", "focus"),
    ("work for 45 minutes", "focus"),
    # macro
    ("what macros do I have", "macro"),
    ("stop recording", "macro"),
    # vision (representative — no historical traffic)
    ("do this on my screen", "vision"),
    ("handle this for me", "vision"),
    # accessibility (representative — no historical traffic)
    ("what file is open", "accessibility"),
    ("which file is open", "accessibility"),
    # commitment (representative — no historical traffic)
    ("what are my commitments", "commitment"),
    ("remind me I owe Daniel twenty bucks", "commitment"),
    # chitchat / conversational
    ("Hello Jarvis", "chitchat"),
    ("hello", "chitchat"),
    ("Hi", "chitchat"),
    ("what's today's date", "chitchat"),
    ("What do you know about me?", "chitchat"),
    ("ping test", "chitchat"),
    ("echo check", "chitchat"),
    ("I want a romantic dinner", "chitchat"),
    ("thanks that's helpful", "chitchat"),
]

# Open-ended output-quality cases → scored by the LLM judge (route is chitchat).
JUDGE = [
    "tell me a quick fun fact",
    "what can you do",
    "how are you today",
    "give me a short motivational quote",
    "explain what you are in one sentence",
    "say hi in three words",
]


def main():
    if not warm_router():
        print("router did not warm", file=sys.stderr); sys.exit(1)
    out = Path(__file__).parent / "golden_set.jsonl"
    n_disc = 0
    with open(out, "w") as f:
        i = 0
        for text, exp in STRUCTURAL:
            i += 1
            pred = cascade_route(text)
            disc = pred != exp
            n_disc += disc
            rec = {"id": f"g{i:03d}", "input": text, "expected_route": exp,
                   "kind": "structural"}
            if disc:
                rec["discriminating"] = True
                rec["baseline_pred"] = pred  # current cascade output at freeze time
            f.write(json.dumps(rec) + "\n")
        for text in JUDGE:
            i += 1
            f.write(json.dumps({"id": f"g{i:03d}", "input": text,
                                "expected_route": "chitchat", "kind": "judge"}) + "\n")
    print(f"froze {i} cases ({len(STRUCTURAL)} structural, {len(JUDGE)} judge; "
          f"{n_disc} discriminating) → {out}")


if __name__ == "__main__":
    main()
