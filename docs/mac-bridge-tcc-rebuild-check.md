# Mac Bridge — do TCC grants survive a rebuild?

**Verification only.** 2026-08-27. Prerequisite for
[Item 21](item21-menubar-context-drop-findings.md).
No feature code. **The installed bridge was never modified** and ends this
session exactly as it started: pid 1501, binary from Jul 19, both grants live.

## Answer, in one line

**Rebuilding unchanged source is safe — the build is byte-for-byte reproducible.
But TCC is pinned to the binary's cdhash, so *any source change breaks both
grants*.** Which is precisely what Item 21 would do.

---

## 1. State before touching anything

Installed bundle `~/Applications/Jarvis Mac Bridge.app`, binary dated **Jul 19
17:55** — never rebuilt since. Running as pid 1501 since Aug 26.

```
Identifier      = com.jarvis.macbridge
Format          = app bundle with Mach-O thin (arm64)
CodeDirectory     v=20400 size=365 flags=0x2(adhoc) hashes=5+3
CDHash          = fcfbfd062910a759792dec671935549ecca126aa
Signature       = adhoc
TeamIdentifier  = not set
mach-o sha256   = 303ffaa18d5eb80f0a10d48c7272912c3af80324ae4244806b536654c8802d06
```

### The TCC rows — full, not a boolean summary

Read from the **system** database `/Library/Application Support/com.apple.TCC/TCC.db`
(this shell has Full Disk Access; Accessibility and Screen Recording grants live
there, not in the per-user database):

| service | client | client_type | auth_value | auth_reason |
|---|---|---|---|---|
| `kTCCServiceScreenCapture` | `com.jarvis.macbridge` | 0 (bundle ID) | **2** (allowed) | 4 |
| `kTCCServiceAccessibility` | `com.jarvis.macbridge` | 0 (bundle ID) | **2** (allowed) | 4 |

Both carry an identical `csreq` blob:

```
FADE0C00 00000028 00000001 00000008 00000014 FCFBFD062910A759792DEC671935549ECCA126AA
```

Decoded with the system tool — `csreq -r <blob> -t`:

```
cdhash H"fcfbfd062910a759792dec671935549ecca126aa"
```

**That is the whole requirement.** No identifier clause, no certificate anchor —
just a bare cdhash equality check, matching the installed binary exactly. This is
the ad-hoc signing consequence: with no signing certificate to anchor to, TCC has
nothing stable to pin to and falls back to the hash of that specific build.

*This alone answers the question in principle, before any rebuild.*

## 2. Rebuild — unmodified `build_mac_bridge.sh`

`build_mac_bridge.sh` writes only to `build/`; `install_mac_bridge.sh` is what
copies to `~/Applications` and does `bootout`/`bootstrap`. So the rebuild could
be tested at **zero risk** to the running app. A backup of the working bundle was
taken first regardless (`/tmp/jarvis-bridge-backup-1787877390`) — it was never
needed.

```
$ ./scripts/build_mac_bridge.sh
/tmp/jarvis-mac-bridge.XNdljx/Jarvis Mac Bridge.app: replacing existing signature
build exit: 0
```

## 3. cdhash after rebuild — identical

| | cdhash | mach-o sha256 |
|---|---|---|
| installed / TCC-pinned | `fcfbfd06…26aa` | `303ffaa1…2d06` |
| freshly rebuilt | `fcfbfd06…26aa` | `303ffaa1…2d06` |

**Byte-identical, not merely equivalent.** `clang -fobjc-arc -O2` on this
single-file source, plus ad-hoc `codesign`, is **deterministic** — no embedded
build timestamp, path, or UUID perturbs the output.

This was the surprise. The working assumption going in was "ad-hoc signing
typically produces a new hash per build"; for this project it does not.

## 4. TCC rows after rebuild — unchanged

```
kTCCServiceScreenCapture |com.jarvis.macbridge|2|FADE0C00…FCFBFD062910A759792DEC671935549ECCA126AA
kTCCServiceAccessibility |com.jarvis.macbridge|2|FADE0C00…FCFBFD062910A759792DEC671935549ECCA126AA
```

Identical to §1 — same auth_value, same csreq. Nothing to reconcile, because the
rebuilt artifact hashes to the same value the grant already names.

**The rebuilt artifact was deliberately not installed.** It is byte-identical to
what is already there, so installing it could not change TCC state — while
`install_mac_bridge.sh` *would* `bootout`/`bootstrap` the bridge, i.e. real
restart risk for zero information gain.

## 5. Live functional verification

Not "the app launches". Two real calls through the running bridge's RPC:

```
capabilities  -> {'accessibility': 1, 'screen_capture': True, 'input_control': 1, ...}

ui.snapshot(app=Finder)   -> ok=True, node_count=339
                             first node {"role":"AXApplication","title":"Finder",…}

screen.capture            -> ok=True
                             /Users/…/Caches/Jarvis/Bridge/screen-1787877462671.png
                             1,800,237 bytes on disk
```

A 339-node AX tree walk and a 1.8 MB PNG. Both grants are functionally live, not
just nominally allowed. (The test screenshot was deleted afterwards.)

---

## 6. ⚠️ The result that actually governs Item 21

§3 answers "does the pipeline preserve trust for *identical* source". Item 21
does not rebuild identical source — it *changes* it. So the governing test is
what a source change does to the cdhash.

Tested safely in a temp directory (nothing installed, TCC untouched): the same
`main.m` with **one character changed** — `kBridgeVersion` `"0.1.0"` → `"0.1.1"` —
compiled and ad-hoc signed identically:

| | cdhash |
|---|---|
| TCC-pinned | `fcfbfd062910a759792dec671935549ecca126aa` |
| one-character source change | **`c2b14278fbaee0b6e317ad976a7dfa3ea571e0a2`** |

Completely different. Since the requirement is a bare `cdhash H"fcfbfd06…"`
equality check, **both Accessibility and Screen Recording break the moment the
source changes** — and they break *silently*: `AXIsProcessTrusted()` returns
False, every AX call degrades to "nothing found", and nothing raises.

## What re-granting would require

Not automatable. Both are user-gesture-gated by design:

- **Accessibility** — System Settings → Privacy & Security → Accessibility. The
  stale entry usually still *appears* listed, which is the trap; the user must
  remove it and re-add, or toggle off/on. `tccutil reset Accessibility
  com.jarvis.macbridge` clears the row so a fresh prompt can fire, but the
  approval itself is still a manual click.
- **Screen Recording** — same flow, and it additionally requires the app to be
  **restarted** after granting before the permission takes effect.

So: **every bridge source change costs a manual re-grant of two permissions plus
a restart**, with silent failure if it is forgotten.

## Recommendation for Item 21

The honest options, in order of preference:

1. **Switch to a stable signing identity before any feature work.** The build
   script already supports it — `JARVIS_CODESIGN_IDENTITY` — and defaults to `-`
   (ad-hoc) only because nothing set it. With a self-signed certificate, TCC has
   a certificate to anchor to and the requirement should stop being a bare
   cdhash, making grants survive rebuilds permanently. ⚠️ **This is inference
   from how csreq is constructed, not something I tested** — it needs its own
   one-off check (create the cert, sign, install, inspect the new csreq) before
   being relied on. That check is cheap and is the single highest-value thing to
   do before Item 21 starts.
2. **Accept the manual re-grant** as a per-change cost. Tolerable for a handful
   of builds, corrosive during iterative development — and the silent-failure
   mode makes "did I forget to re-grant?" a recurring debugging tax.
3. **Build Item 21 as a separate process** to avoid touching the bridge. This now
   looks clearly *worse*: a new binary needs its own two grants from scratch,
   with the same ad-hoc pinning problem, and forfeits the bridge's existing
   trust. The earlier findings pass leaned toward extending the bridge; this
   result reinforces that, provided option 1 lands.

## Session end state

| | |
|---|---|
| bridge pid | **1501** (unchanged, never restarted) |
| installed binary | **Jul 19 17:55**, cdhash `fcfbfd06…26aa` (untouched) |
| TCC rows | both `auth_value=2`, csreq unchanged |
| functional | AX 339 nodes, screen capture 1.8 MB — both live |
| `build/` | rebuilt, byte-identical to what was there |
| backup | `/tmp/jarvis-bridge-backup-1787877390` (unused; safe to delete) |
