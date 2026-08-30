# AX identifier stability — what can a replay resolver key on?

**Item 17, Piece B. Observational only — no resolver design here.**
Measured 2026-08-25 on macOS 26.5.2 (build 25F84).
Re-run with `./.venv/bin/python3 scripts/probe_ax_stability.py`.

## Method

For each app, snapshot every element of the front window **and** the menu bar in
deterministic DFS order, keyed by **structural path** (the child-index chain,
e.g. `window/0.3.1`). The key deliberately excludes role/title/identifier —
those are the variables under test, so using them as identity would beg the
question. Then diff snapshots taken fresh (A), after quit+relaunch (B), and after
the window is moved to 120,120 and resized to 980×640 (C).

Apps: **TextEdit** (native AppKit), **Safari** (WebKit), **Spotify** (Electron),
plus **Google Chrome** (Chromium) for the click-target section. Same family as
the Piece D spike, for comparability.

## Noise floor first

Two snapshots of the same untouched process, 3s apart. Without this number,
every drift below is unreadable.

| app | shared paths | vanished / new | role | title | identifier |
|---|---|---|---|---|---|
| TextEdit | 378 | 0 / 1 | 0.0% | 0.0% | 0.0% |
| Safari | 786 | 1 / 1 | 0.0% | 0.0% | 0.0% |
| Spotify | 242 | 0 / 0 | 0.0% | 0.0% | 0.0% |

**Attribute noise floor is zero.** Structural noise is ±1 node (a transient
scrollbar or tooltip). So any attribute drift below is real.

One caveat found the hard way: an earlier noise-floor run that did *not* activate
the app first showed Safari's File menu swapping `Print…` / `Import From Browser`
between adjacent indices with nothing changed — an asynchronously-populated menu.
It settles once the app is frontmost, but menu indices are not reliable during
the first moments after activation.

## Quit + relaunch

| app | shared | vanished / new | role | title | identifier | desc |
|---|---|---|---|---|---|---|
| TextEdit | 378 | 0 / 0 | 0.0% | 0.0% | 0.0% | 0.0% |
| Safari | 425 | 0 / 0 | 0.0% | **0.7%** | **0.5%** | 0.2% |
| Spotify | 241 | 0 / 0 | 0.0% | 0.0% | 0.0% | 0.0% |

## Move + resize

| app | shared | vanished / new | role | title | identifier |
|---|---|---|---|---|---|
| TextEdit | 378 | 0 / 1 | 0.0% | 0.0% | 0.0% |
| Safari | 422 | 3 / 7 | 0.0% | 0.2% | 0.2% |
| Spotify | 241 | 0 / 1 | 0.0% | 0.0% | 0.0% |

Geometry changes are essentially free. **Role never drifted once, anywhere, under
any condition** — it is the one field that behaved perfectly across every run.

## What actually drifted (all of it was Safari)

Every drift traced back to content or state, never to the widget identity:

- `window/root` title — the page title and the URL swap places depending on load
  state.
- `window/2.2.3` title — **`'Stop loading this page'` → `'Reload this page'`.**
  Same button, same path; the title tracks the button's *state*.
- `window/0.0.0` identifier — `BrowserView?IsPageLoaded=true&WebViewProcessID=39467`.
  It embeds the **process id**, so it changes on every relaunch by construction.
- `window/root` identifier — `SafariWindow?IsSecure=true&UUID=677D687F-…`.
  A fresh **per-window UUID** each launch.
- `menubar/2.0.26` — `Print…` vs `Import From Browser`, an index shift from the
  asynchronously-populated menu described above.

## Identifier coverage and quality

Stability is the wrong first question. Coverage is.

Classifying every identifier in snapshot A — `_NS:<digits>` is AppKit's
auto-generated nib identifier, "volatile" embeds a UUID/pid/long number:

| app | elements with an id | `_NS:<n>` auto | volatile | semantic |
|---|---|---|---|---|
| TextEdit | 325 / 378 | 56.6% | 0% | 43.4% |
| Safari | 368 / 425 | 10.6% | 0.5% | 88.9% |
| Spotify | 191 / 241 | 45.5% | 0% | 54.5% |

That looks encouraging until it is split by area. Almost all of it is the **menu
bar**, and most of the "semantic" menu identifiers (`NSAlternateQuitMenuItem`,
`_aboutThisMacRequested:`, `_clearRecentItemsRequested:`) are inherited from the
standard AppKit menu every app gets for free — not authored by the app:

| app | area | nodes | semantic id | has title | addressable (title **or** semantic id) |
|---|---|---|---|---|---|
| TextEdit | window | 12 | 1 | 2 | 3 (25%) |
| TextEdit | menubar | 366 | 140 | 281 | 282 (77%) |
| Safari | window | 25 | 13 | 4 | 14 (56%) |
| Safari | menubar | 400 | 314 | 317 | 329 (82%) |
| Spotify | window | 16 | 0 | 2 | **2 (12%)** |
| Spotify | menubar | 225 | 104 | 172 | 172 (76%) |

Safari's window chrome is the one genuinely well-labelled surface
(`BackButton`, `ReloadButton`, `NewTabButton`, `ShareButton`, `SidebarButton`).

## The finding that matters most: click targets have neither

The tables above describe elements reachable by **walking** the tree. A captured
demonstration does not walk — it hit-tests wherever the user clicked. Sampling
121 points across each window with `AXUIElementCopyElementAtPosition`:

| app | tree-walk window nodes | distinct elements hit | with an identifier | with a title |
|---|---|---|---|---|
| Google Chrome | 45 | 4 | **0** | **0** |
| Safari | 387 | 17 | **0** | 15 |
| TextEdit | 13 | 2 | 1 | 0 |

In Chrome, every one of 121 clicks landed on one of four unlabelled `AXGroup`-ish
elements carrying **no title and no identifier at all**. In Safari, titles are
usually there but identifiers never are — the well-named `BackButton`/`ReloadButton`
identifiers belong to the toolbar, and clicks inside page content resolve to
elements with none.

Web content is the common factor. Chromium and WebKit expose a rich AX tree to a
registered assistive client, and Jarvis is not one; `AXManualAccessibility` and
`AXEnhancedUserInterface` were both rejected on Spotify (errors -25205
`AttributeUnsupported` and -25208 `IllegalArgument`), so that lever is not
available as-is.

Also worth noting the asymmetry it creates: hit-test and tree-walk do not see the
same set. In Chrome only 3 of 4 hit-test elements were reachable by walking. A
resolver that searches the tree can therefore fail to find an element that
capture had no trouble hit-testing.

## Summary for a future resolver

- **`role` is the only field that never drifted** — necessary, nowhere near
  sufficient on its own.
- **`identifier` is not more stable than `title`; it is mostly just absent.**
  Where present it is often `_NS:<n>` (nib ordering — a build-fragile number, not
  a name) or embeds a pid/UUID that changes every launch by construction. On the
  click targets that a demonstration actually captures, identifier coverage was
  0% in both browsers.
- **`title` is the better-covered field but is state-dependent** —
  `Stop loading this page` / `Reload this page` is the same button.
- **Native and Electron chrome are rock solid** (0% drift on TextEdit and Spotify
  across restart, move and resize); **web content is where everything falls
  apart**, and it falls apart on coverage before it ever gets to stability.
- **Structural path was stable across restart** for all three apps (0 vanished,
  0 new), but it is not safe on menus, which renumber as they populate.

## Not covered

- **App updates.** No update happened to be available during the session, so the
  "does a minor version bump preserve identifiers" question is untested. The
  `_NS:<n>` prevalence is suggestive — those are nib-ordering artifacts with no
  contract — but that is inference, not measurement.
- Multi-window and multi-display cases.
- Whether registering as a real assistive client would expose web content
  identifiers, which is the obvious follow-up given that web content is the
  weak spot.
