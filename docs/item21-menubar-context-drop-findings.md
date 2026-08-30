# Item 21 — menu-bar context drop: findings

**Findings only. No code.** 2026-08-27.

## Three premise corrections up front

The brief frames this as greenfield. It is not.

| brief says | actually |
|---|---|
| "first Swift component" | There is already a **running native menu-bar app** — `Jarvis Mac Bridge.app`, pid 1501, launchd job `com.jarvis.macbridge`, up since Aug 26. It is **Objective-C**, not Swift ([main.m](../mac_bridge/Sources/JarvisMacBridge/main.m), 293 lines), with a build/sign/install pipeline already in `scripts/`. Extending it adds **no new language**. |
| "first ambient-desktop-input path" | `ScreenWatcher` already passively ingests **clipboard** (`pbpaste`) and **AX selected text** (`AXSelectedText`, editor apps only) into the system prompt every loop. |
| "small Swift binary … modeled on Sutando" | Sutando's menu-bar app **does not send to a backend over HTTP**. It writes files to a workspace queue that a separate watcher consumes. |

**~60% of this item already exists.** What's missing is not the menu-bar app — it's the *hotkeys*, the *capture chain*, and a *reverse data path* that does not exist today.

---

## 1. Sutando — what it actually does

⚠️ First: "Sutando" is ambiguous. The dominant GitHub result is an unrelated
**Node.js ORM**. The intended reference is [sonichi/sutando](https://github.com/sonichi/sutando)
("My AI Stand… Summon my AI superpower"). Worth pinning the URL in the backlog
so the next person doesn't read the ORM docs.

Read from its actual `src/Sutando/main.swift`:

| aspect | implementation |
|---|---|
| language | **Swift**, frameworks Cocoa + **Carbon** + ApplicationServices + AVFoundation |
| hotkeys | **Carbon `RegisterEventHotKey`** + `InstallEventHandler`, dispatched by action name from a `hotKeyActions` dict |
| bindings | published to `state/hotkeys.json`, per-machine override at `~/.config/sutando/hotkeys.json` |
| gestures | **⌃⇧C** drop context, **⌃S** drop screenshot, **⌃⇧R** drop video clip |
| selected text | **three-stage fallback**: external `ax-read` subprocess → in-process `AXUIElementCopyAttributeValue(kAXSelectedTextAttribute)` → **synthesize ⌘C via `CGEventPost`, read `NSPasteboard` after 0.3s** |
| Finder file | **AppleScript** — `tell application "Finder" … POSIX path of (anItem as alias)`, multiple files emit a JSON array |
| screenshot | HTTP POST to a local capture server (:7845) → `NSPasteboard.png` → `screencapture -i -c`, with an in-flight guard against stacked crosshairs |
| **delivery** | **writes a task file to `<workspace>/tasks/`**; a separate watcher process consumes it. Not a direct backend call. |
| lifecycle | menu-bar app is **optional and separate from the headless core**, never launched by the startup script |

Two things worth stealing outright: the **fallback chain** for selection, and
**decoupling delivery from the backend's liveness**.

Note the brief says "Ctrl-C"; Sutando uses **⌃⇧C**. Plain ⌃C is SIGINT in every
terminal — a global grab would be hostile. Use ⌃⇧C.

---

## 2. Transport — the bridge is a server; this needs the opposite

Today: `main.m` opens a **plain TCP socket on 127.0.0.1:18790**, reads one
newline-terminated JSON object, replies, closes. Token auth against
`~/Library/Application Support/Jarvis/bridge.token`. Python drives it via
[tools/mac_bridge_client.py](../tools/mac_bridge_client.py).

Live, right now:

```json
{"port": 18790, "bundle_id": "com.jarvis.macbridge",
 "accessibility": 1, "screen_capture": true, "input_control": 1,
 "version": "0.1.0"}
```

Existing methods: `ping`, `capabilities`, `frontmost_app`, `permissions.request`,
`app.open`, `screen.capture`, `input.click`, `input.type`, `ui.snapshot`,
`ui.perform`.

**The problem: data flows Python → bridge. Item 21 needs bridge → Python.** The
bridge has no outbound client code at all. And on the FastAPI side there is **no
ad-hoc context ingestion endpoint** — `/api/transcribe` (audio) is the only POST
that accepts content. Both directions need new surface.

Three options:

| option | pros | cons |
|---|---|---|
| **A. File-drop queue** (Sutando's own choice) — bridge writes JSON+blobs to `var/context_drops/`, Python watches | survives backend restarts (the service was down for hours this week); no auth, no ports, no CORS; trivially inspectable; natural audit trail | needs a watcher (the `ScreenWatcher` loop or `AmbientContextEngine` can host it — both already poll) |
| **B. New FastAPI endpoint** — bridge POSTs to `127.0.0.1:8000/api/context` | one hop, immediate | bridge gains an HTTP client + token handling; **drops are lost while the backend is down**; new authenticated write endpoint = new attack surface |
| **C. Reuse the bridge socket inverted** — Python long-polls the bridge | no new listener | turns a request/response server into a queue; most work for least gain |

**Recommendation: A.** It matches the reference implementation, it is the only
option that survives a backend restart, and Jarvis already has two polling loops
that can host the watcher without a new thread.

---

## 3. Permissions — the good news, and the one real risk

The bridge **already holds every grant this needs**, verified live above:
`accessibility: 1`, `screen_capture: true`. Its `Info.plist` is already the right
shape: `LSUIElement` true (menu-bar agent, no Dock icon),
`NSAppleEventsUsageDescription` and `NSScreenCaptureUsageDescription` both
present.

What each gesture needs:

| capability | permission | status |
|---|---|---|
| Carbon `RegisterEventHotKey` | **none** — Carbon hotkeys need no TCC grant (unlike a `CGEventTap` or `NSEvent` global monitor, which need Accessibility) | ✅ free |
| AX selected text | Accessibility | ✅ already granted |
| synthetic ⌘C fallback | Accessibility (for `CGEventPost`) | ✅ already granted |
| screenshot | Screen Recording | ✅ already granted |
| Finder selection via AppleScript | **Automation → Finder** (a *separate* grant) | ⚠️ **not held by the bridge** |

On that last row, a useful discovery from the user TCC database:

```
kTCCServiceAppleEvents | …/python3.13 | 2 | com.apple.finder     ← already allowed
kTCCServiceAppleEvents | com.microsoft.VSCode | 2 | com.apple.finder
```

**Jarvis's Python interpreter already has Automation→Finder.** The bridge does
not. So the Finder query is cheapest to run **on the Python side**, where trust
already exists, rather than adding a new Automation prompt to the bridge.

### ⚠️ The one real scope risk: ad-hoc signing vs TCC

`build_mac_bridge.sh` signs with `IDENTITY="${JARVIS_CODESIGN_IDENTITY:--}"` —
default `-`, i.e. **ad-hoc**. TCC pins a grant to a code-signing requirement
(`csreq`). For an ad-hoc signature that requirement is effectively the binary's
cdhash, so **rebuilding the bridge changes its identity and can silently drop
the existing Accessibility and Screen Recording grants**, requiring the user to
re-approve in System Settings — and AX failures are *silent* (`AXIsProcessTrusted()`
goes False; every call degrades to "nothing found").

This is **untested**. I deliberately did not rebuild — the bridge has been up and
trusted since Aug 26 and breaking it to satisfy curiosity is not worth it. But
it is the single thing most likely to turn this item into a bad afternoon, and it
is **cheap to de-risk first**: rebuild once, re-run `capabilities`, see whether
`accessibility` stays `1`. Do that before writing any feature code.

Mitigation if it does drop: sign with a stable self-signed identity
(`JARVIS_CODESIGN_IDENTITY`) so the requirement survives rebuilds.

---

## 4. Clipboard vs selection — what the scoping should mean

The distinction matters more than the brief assumes, and Item 17's measurements
settle it.

- **AX-only selection is not viable as the sole mechanism.** Item 17 measured AX
  coverage as sparse outside native apps — in Chrome, all 121 sampled points
  resolved to four unlabelled `AXGroup`s. Jarvis's own `get_selected_text` reads
  `AXSelectedText` but is wired **only for the editor app**, and browsers and
  Electron frequently return nothing. "Select text in a web page and drop it" —
  the single most likely use — is exactly where AX fails.
- **Clipboard-only is lossy in the other direction**: it captures whatever was
  copied *whenever*, not what the user meant *now*. `ScreenWatcher` already
  exposes `clipboard_preview` with a 120s freshness window, which shows the team
  has already felt this.

**Recommendation: adopt Sutando's chain, in this order** — AX `AXSelectedText`
first (free, no side effects, correct where it works) → **synthetic ⌘C +
`NSPasteboard` read** as the fallback (works *everywhere*, because it uses the
app's own copy implementation rather than an accessibility tree).

Two consequences to design for, both real:
1. The synthetic-copy fallback **clobbers the user's clipboard**. Save and
   restore the previous pasteboard contents around it.
2. It needs a settle delay (Sutando uses 0.3s) — and per Item 17's finding that a
   click's effects are not instantaneous, don't assume a fixed delay always
   suffices; read back and compare against the pre-copy contents.

---

## 5. Finder file selection — concrete answer

**AppleScript, not AX, not NSWorkspace.**

- `NSWorkspace` has no selected-file API; it reports frontmost app and can open
  files, nothing about selection.
- An AX tree walk of Finder is possible but fragile — selection state lives in
  view-specific subtrees that differ across icon/list/column/gallery views, and
  Item 17 measured Finder window chrome as one of the places hit-test/tree-walk
  disagree.
- AppleScript `tell application "Finder" to get selection` is the supported path
  and what the reference implementation uses. Returns aliases; convert with
  `POSIX path of (anItem as alias)`.

Run it **from Python**, which already holds Automation→Finder (§3), rather than
granting the bridge a new one.

---

## 6. Screenshot — reuse, don't rebuild

Three screenshot implementations already exist in this repo:

| path | mechanism |
|---|---|
| bridge `screen.capture` | `/usr/sbin/screencapture -x -C` → PNG in `~/Library/Caches/Jarvis/Bridge` |
| `MacController.see_screen` | screenshot → base64 → `call_model(MODEL_SIMPLE)` vision |
| ambient vision | `vision_control.capture_and_describe` / `mc.see_screen`, rate-limited `VISION_MIN_GAP=60`, `VISION_PERIOD=300` |

**Use the bridge's existing `screen.capture`.** It is already TCC-trusted, already
returns a file path, and needs no new code. `screencapture` also gives
window-scoped and interactive-region capture for free via flags — worth exposing
`-w` (window) and `-i` (region) as params rather than writing a
`CGDisplayCreateImage`/ScreenCaptureKit path.

⚠️ **Do not route the drop through the ambient vision path.** Ambient vision
*describes* a screenshot with a Claude vision call. A context drop should
**attach the image**, not a description of it — and as of tonight, that path is
live spend (~$0.07/hr steady). Attaching costs nothing until the turn actually
runs.

---

## 7. Where captured context lands

There is a natural seam, but it is **too small for this payload**.

`ScreenWatcher.get_context_string()` assembles editor file, selection, terminal
state, active app, and clipboard into the `screen_context` injected into the
system prompt — **truncated to 200 characters**
([screen_watcher.py:99](../tools/screen_watcher.py#L99)). Fine for ambient hints;
useless for a dropped file, a code block, or an image.

So the existing seam confirms the *concept* but cannot carry the *payload*.

**Recommended shape — staged, not auto-injected:**

1. Bridge writes a drop to `var/context_drops/<ts>.json` (+ blob for images).
2. A watcher (host it in the existing `ScreenWatcher` or `AmbientContextEngine`
   loop — both already poll) picks it up and stages it as **pending context**.
3. Jarvis **acknowledges audibly/visually** ("Got it — a screenshot of Xcode")
   and holds it.
4. The **next** conversational turn consumes it, attached in full to the message
   rather than squeezed into the 200-char prompt suffix.

Why staged rather than direct injection:
- **It is untrusted content.** A dropped file or web selection is exactly the
  intake the FIDES/output-firewall work exists for, and the turn-boundary
  findings already flag that taint fires on *flagged* content, not on *reading*
  untrusted data. A drop should mark its turn tainted.
- Auto-injecting into "the next turn" is ambiguous when the next turn is 40
  minutes later. Staging with a visible pending state and a TTL matches the
  existing `approval_store` pattern.
- Mem0 is the wrong home: it extracts durable *facts*, and the salience filter
  would drop most transient drops anyway.

---

## Honest scope estimate

**Not small as originally rated — but for different reasons than expected.**

Cheaper than assumed:

- No new binary, no new language, no new build pipeline, **no new TCC grants** for the hotkey, selection, or screenshot paths.
- Menu-bar shell, RPC transport, token auth, and screenshot capture all already exist.
- Carbon hotkey registration needs no permission at all.

More expensive than assumed:

- **The reverse data path does not exist** — the bridge has no outbound code, and the backend has no ingestion endpoint. That is the bulk of the work.
- **The 200-char context seam cannot carry the payload**, so a real staging mechanism is needed, not a one-line hook.
- **Selection capture is a fallback chain**, not a single API call, including clipboard save/restore.
- **The ad-hoc-signing TCC risk is unquantified** and could cost an afternoon of re-granting and debugging silent AX failures.

Rough shape, assuming the TCC risk lands well:

| piece | size |
|---|---|
| de-risk: rebuild bridge, confirm grants survive | **do this first**, ~30 min |
| Carbon hotkey registration + config | small |
| selection chain (AX → synthetic ⌘C → pasteboard, with restore) | medium |
| Finder selection (Python-side AppleScript) | small |
| screenshot (reuse `screen.capture`) | trivial |
| file-drop queue + watcher | medium |
| pending-context staging + turn consumption + taint marking | **medium-large — the real work** |

Call it a **two-session item**, not a one-afternoon item, with a hard
dependency on the TCC de-risk step going first.

## Open questions for the build session

- Does a bridge rebuild survive TCC? (test before anything else)
- Should a drop *interrupt* (speak immediately) or *wait* (silent until the next turn)? Affects whether the watcher lives in the ambient loop or the voice path.
- Multi-file Finder selections: attach all, or the first?
- Should drops be FIDES-taint sources? (I think yes — argued in §7.)

## Sources

- [sonichi/sutando](https://github.com/sonichi/sutando) — the reference implementation
- [sutandojs/sutando](https://github.com/sutandojs/sutando) — the unrelated Node.js ORM that dominates search results
- [EYHN/appshots](https://github.com/EYHN/appshots) — closest independent prior art: menu-bar app capturing window screenshot + AX state for coding agents
