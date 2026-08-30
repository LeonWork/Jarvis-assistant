"""
JARVIS SEMANTIC INTENT ROUTER
Foundation Queue #2 — semantic-router (aurelio-labs) hybrid layer.

Sits BETWEEN the <1ms keyword tables and the Haiku intent-classifier API call:

    _keyword_classify() hit  → unchanged (keyword tables stay authoritative)
    miss → semantic_classify() (this module, ~4ms local)
    miss → classify_intent()   (Haiku API, ~500ms)
    miss → Claude conversation

Returns None on no confident match, preserving the existing safe default —
an unrecognised command still falls through to the LLM classifier and Claude.

Design notes:
  * HybridRouter = FastEmbed dense embeddings (BAAI/bge-small-en-v1.5, ONNX,
    same model Mem0 already caches locally) + BM25 sparse keywords. The sparse
    half is the bridge from the old keyword tables: exact token overlap still
    counts, so phrasings the tables handled keep routing the same way.
  * SCORE_THRESHOLD tuned empirically against real command_history traffic
    (positives = correctly-routed action commands, negatives = real convo
    turns). See tests/test_intent_router.py for the regression set.
  * Route names MUST be action_type strings _dispatch_action() understands.
    "memory" is deliberately NOT a route: _dispatch_action has no memory
    branch and would fall into the try-everything chain (imessage first).
  * Init is lazy + background: first call returns None until the model is
    warm (~2s), so server/voice startup latency is unchanged and a cold
    router degrades to exactly the old behavior.

Kill switch: JARVIS_SEMANTIC_ROUTER=0 disables the layer entirely.
"""

import os
import threading
import time

# Sentinel route name for the chitchat catch-all (leading underscore so it can
# never collide with a real action_type). A win here → semantic_classify → None.
_CONVO = "_convo"

# One route per action category _dispatch_action() supports. Utterances are
# real historical commands from command_history (was_correct=1) plus phrasings
# lifted from the keyword tables — not synthetic inventions.
ROUTE_UTTERANCES: dict[str, list[str]] = {
    "imessage": [
        "send daniel a message saying bring me nuggets",
        "message daniel saying lets get the big sub",
        "send a message to mom saying hi",
        "send daniel a text saying hello",
        "text mom that i'll be late for dinner",
        "read my messages from daniel",
        "read my latest imessages",
        "read my recent texts from mom",
        "show me my texts",
        "what did daniel say",
        "show me messages from daniel",
        "what are daniels recent messages to me",
        "message daniel and apologize for being late",
        "reply to john saying sounds good",
        "message mom in 5 minutes saying on my way",
        "did she reply yet",
        "let me know when she replies",
        "cancel my scheduled message",
    ],
    "instagram": [
        "send rika an instagram dm saying hey",
        "instagram message to daniel saying yo",
        "check my instagram dms",
        "any new instagram dms",
        "dm daniel on instagram",
    ],
    "spotify": [
        "play danza kuduro on spotify",
        "play blinding lights",
        "play one dance by drake",
        "play some music to help me focus",
        "pause the music",
        "next song",
        "skip this track",
        "what song is playing",
        "turn the volume up",
        "put on some jazz",
        "shuffle my playlist",
        "turn off the music",
        "stop the music",
    ],
    "calendar": [
        "what's on my calendar today",
        "what do i have this week",
        "am i busy tomorrow",
        "next meeting",
        "my schedule today",
        "create an event called team sync tomorrow at 3pm",
        "add a meeting with daniel friday at noon",
        "morning briefing",
    ],
    "email": [
        "check my emails",
        "any emails",
        "read my emails",
        "open my inbox",
        "send an email to daniel about the project",
        "archive that newsletter",
        "mark it as read",
        "clean up my inbox",
    ],
    "web_search": [
        "what's the weather in calgary",
        "how's the weather today",
        "how much does a rtx 4090 cost in canada",
        "what's the latest in ai",
        "latest tech news",
        "search for python async tips",
        "find the best laptop for cs students",
        "do i need a jacket today",
    ],
    "mac_control": [
        "open safari",
        "open spotify on my macbook",
        "close chrome",
        "take a screenshot",
        "lock the screen",
        "what app is active",
        "describe my screen",
        "make a note called groceries with milk and eggs",
        "new note that says call the plumber",
        "add second line to my note",
        "append hello to my note",
        "what did i just copy",
        "read this page and summarize it",
    ],
    "mac_automation": [
        "start my coding setup",
        "save this as my coding layout",
        "save my current layout as the coding setup",
        "apply my coding setup",
        "put safari on the left side and vscode on the right",
        "clean my desktop",
        "organize my downloads",
        "close everything except terminal",
        "how much disk space do i have left",
    ],
    "browser": [
        "go to example.com",
        "go to youtube.com",
        "navigate to github",
        "pull up the anthropic website",
        "search for flights on friday",
        "close the browser",
        "read the page",
        "click on the first result",
        "book a table for two tomorrow night",
    ],
    "vision": [
        "do this on my screen",
        "handle this for me on screen",
        "fill this form out for me",
        "take over my screen",
        "control my screen and finish this",
    ],
    "macro": [
        "start recording a macro",
        "stop recording",
        "record my actions",
        "replay the macro",
        "what macros do i have",
        "delete my macro",
    ],
    "accessibility": [
        "what file is open in cursor",
        "what file am i editing",
        "read the editor",
        "what's selected in vscode",
        "what's in the terminal",
        "read terminal output",
        "run command palette in cursor",
    ],
    "workflow": [
        "run my morning workflow",
        "what workflows do i have",
        "run my test notify workflow",
        "schedule my morning workflow daily at 9am",
        "create a workflow that checks email then plays music",
    ],
    "mission": [
        "business command center",
        "enter mission mode",
        "daily money move",
        "operator briefing",
        "make me a mission about building a saas product",
        "what are my missions",
        "track opportunity consulting for local businesses",
        "approve proposal 1",
        "learn dropshipping",
        "study copywriting",
    ],
    "self_code": [
        "jarvis fix yourself",
        "read your logs",
        "fix yourself from the logs",
        "check your logs",
        "commit your changes",
        "restart yourself",
        "what have you built recently",
        "deep research productivity tips",
        "what do you know about dropshipping",
        "add a feature to track my water intake",
    ],
    "focus": [
        "focus timer for 25 minutes",
        "start a focus timer for 25 minutes",
        "pomodoro",
        "work for 45 minutes",
        "start a focus session",
        "cancel the focus timer",
    ],
    "commitment": [
        "what are my commitments",
        "show my goals",
        "what have i committed to",
        "remind me to call the dentist",
        "don't let me forget to submit the report",
        "mark the gym session as done",
        "snooze that commitment",
    ],
    # Catch-all chitchat/memory route. Real convo turns from command_history
    # that historically (and correctly) went to Claude. A win here means "not
    # an action" — semantic_classify maps it to None. This makes the decision
    # relative (argmax vs. sibling routes) instead of absolute-threshold,
    # which bge-small's compressed similarity range can't support alone.
    _CONVO: [
        "hello jarvis",
        "hey jarvis whats up",
        "how are you",
        "good morning",
        "thanks jarvis",
        "you're the best",
        "tell me something interesting",
        "tell me a short joke",
        "tell me a fun fact about space",
        "what's the meaning of life",
        "what is my name",
        "my name is leon",
        "how do black holes work",
        "who wrote hamlet",
        "what is the capital of france",
        "what is seven times eight",
        "i've been thinking about starting a dropshipping business",
        "i'm interested in affiliate marketing as a side hustle",
        "i keep thinking about getting into commercial real estate",
        "i have an exam coming up, help me plan my week",
        "explain how http works",
        # memory-shaped turns — deliberately unrouted ("memory" is not a
        # dispatchable action_type; the pre-routing memory check handles them)
        "remember that i prefer dark mode",
        "remember i study every sunday night",
        "what do you know about me",
        "what have you remembered about me",
    ],
}

# Tuned on real command_history traffic (33 held-out action commands, 21 real
# convo turns): 0.90 is the lowest zero-false-positive threshold (29/33 recall;
# at 0.80 "say hi in three words" routes to imessage — unacceptable). A miss
# here just falls through to the Haiku classifier (today's behavior), so
# recall costs nothing while a false positive could fire a wrong action.
# Hybrid scores are alpha-blended dense+sparse — NOT cosine 0..1.
SCORE_THRESHOLD = 0.90
ALPHA = 0.3  # semantic-router default: 0.3 sparse / 0.7 dense blend

_router = None
_router_lock = threading.Lock()
_init_started = False
_init_error: str | None = None


def _build_router():
    """Construct the HybridRouter. Heavy (~2s): loads the ONNX embedding model."""
    from semantic_router import Route
    from semantic_router.encoders import BM25Encoder, FastEmbedEncoder
    from semantic_router.routers import HybridRouter

    routes = [
        Route(name=name, utterances=utts, score_threshold=SCORE_THRESHOLD)
        for name, utts in ROUTE_UTTERANCES.items()
    ]
    return HybridRouter(
        encoder=FastEmbedEncoder(name="BAAI/bge-small-en-v1.5"),
        sparse_encoder=BM25Encoder(),
        routes=routes,
        alpha=ALPHA,
        auto_sync="local",
    )


def _init_worker():
    global _router, _init_error
    try:
        t0 = time.time()
        router = _build_router()
        with _router_lock:
            _router = router
        print(f"[ROUTER] Semantic intent router ready in {time.time()-t0:.1f}s "
              f"({len(ROUTE_UTTERANCES)} routes)")
    except Exception as e:
        _init_error = str(e)
        print(f"[ROUTER] init failed — semantic layer disabled: {e}")


def init_router_background() -> None:
    """Start warming the router off-thread. Idempotent, returns immediately."""
    global _init_started
    if os.getenv("JARVIS_SEMANTIC_ROUTER", "1") == "0":
        return
    with _router_lock:
        if _init_started:
            return
        _init_started = True
    threading.Thread(target=_init_worker, daemon=True,
                     name="semantic-router-init").start()


def router_ready() -> bool:
    return _router is not None


def semantic_classify(command: str) -> str | None:
    """
    Return an action_type string if the hybrid router confidently matches
    `command`, else None (caller falls through to the LLM classifier — the
    pre-existing safe default).

    Never raises; never blocks on model load (cold router → None).
    """
    if os.getenv("JARVIS_SEMANTIC_ROUTER", "1") == "0":
        return None
    if _router is None:
        init_router_background()  # warm for next time
        return None
    try:
        t0 = time.perf_counter()
        result = _router(command)
        name = getattr(result, "name", None)
        score = getattr(result, "similarity_score", None)
        ms = (time.perf_counter() - t0) * 1000
        if name == _CONVO:
            print(f"[ROUTER] convo catch-all → None ({ms:.1f}ms)")
            return None
        if name:
            print(f"[ROUTER] semantic match → {name} "
                  f"(score={score:.3f}, {ms:.1f}ms)" if score is not None
                  else f"[ROUTER] semantic match → {name} ({ms:.1f}ms)")
        else:
            print(f"[ROUTER] no semantic match ({ms:.1f}ms)")
        return name or None
    except Exception as e:
        print(f"[ROUTER] classify error (falling through): {e}")
        return None


def shadow_compare(command: str, keyword_type: str) -> None:
    """
    A/B telemetry: when the keyword tables matched, also log what the semantic
    router would have said. Observability only — never changes routing.
    """
    if _router is None:
        return
    try:
        result = _router(command)
        sem = getattr(result, "name", None)
        if sem == _CONVO:
            sem = None
        marker = "AGREE" if sem == keyword_type else "DIFFER"
        print(f"[ROUTER-SHADOW] keyword={keyword_type} semantic={sem} → {marker}")
    except Exception:
        pass
