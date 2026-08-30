# Mac Bridge — stable codesign identity: does it fix TCC pinning?

**Verification. 2026-08-28.** Follows
[mac-bridge-tcc-rebuild-check.md](mac-bridge-tcc-rebuild-check.md).
Unblocks [Item 21](item21-menubar-context-drop-findings.md).

## Answer

**Yes — fully, for Accessibility, proven empirically.** A self-signed certificate
replaces TCC's bare-cdhash pin with an identifier + certificate-root requirement.
A real source change was rebuilt and reinstalled under that identity and **the
grant survived with no re-grant**, live AX confirmed.

One caveat and one new trap, both below.

---

## 1. What identity is appropriate — self-signed is enough

**No Apple Developer ID needed.** Developer ID ($99/yr Apple Developer Program)
buys Gatekeeper acceptance and notarization for distribution to *other* machines.
This bridge is built and run on one machine, never distributed, so a **self-signed
certificate with the `codeSigning` extended key usage** is sufficient — and is
what produced a correct certificate-anchored requirement below.

## 2. The identity

```
CN = Jarvis Local Code Signing, O = Jarvis, C = US
EKU = Code Signing (critical)
valid to 2036-08-25
SHA-1 = 6F503580BEFD27C6C9234DE450606E31E5771B47
```

### ⚠️ Setup friction that was not anticipated

Importing the cert is not enough. Immediately after `security import`:

```
security find-identity -v -p codesigning  ->  0 valid identities found
```

The private key and certificate were both present (confirmed by
`security dump-keychain`, class `0x00000010`), and `set-key-partition-list`
applied cleanly (`rc=0`). The blocker was **trust**: a self-signed certificate is
not valid for the codeSign policy until trust is set.

Worse, before trust was set, **`codesign --sign` hung indefinitely on a GUI
prompt** — observed twice, killed at a 3-minute timeout, with `SecurityAgent`
running. It does not fail; it blocks. Anyone scripting this needs a timeout.

`security add-trusted-cert -p codeSign` resolved it in one step and the identity
became valid immediately.

## 3. The requirement actually changes — decoded, not inferred

| | designated requirement |
|---|---|
| ad-hoc (before) | `cdhash H"fcfbfd062910a759792dec671935549ecca126aa"` |
| self-signed (after) | `identifier "com.jarvis.macbridge" and certificate root = H"6f503580befd27c6c9234de450606e31e5771b47"` |

Cross-checked against real cert-signed apps on this machine, which show the same
shape — VS Code: `identifier "com.microsoft.VSCode" and anchor apple generic and
certificate 1[…]`; Chrome likewise. None contain a cdhash.

**And TCC stored exactly that.** After granting, the raw row:

```
FADE0C00 0000004C 00000001
  00000006 00000002 00000014 "com.jarvis.macbridge"
  00000004 FFFFFFFF 00000014 6F503580BEFD27C6C9234DE450606E31E5771B47
```

decoded with the system tool (`csreq -r … -t`):

```
identifier "com.jarvis.macbridge" and certificate root = H"6f503580befd27c6c9234de450606e31e5771b47"
```

Opcode 6 = identifier match, opcode 4 = anchor hash at slot `FFFFFFFF` (root).
**No cdhash opcode anywhere.** Both clauses are stable across rebuilds.

## 4. ⭐ The empirical test — the grant survives a source change

This is the test that failed under ad-hoc signing.

| build | source | cdhash | accessibility | live AX read |
|---|---|---|---|---|
| 1 | `0.1.0` | `a1b2a9fb…6060` | granted here | — |
| 2 | **`0.1.1` (real change)** | **`ba878909…b30a`** | **1 — survived** | **339 nodes** |
| 3 | back to `0.1.0` | `a1b2a9fb…6060` | **1 — survived** | **339 nodes** |

Build 2 reported `version: 0.1.1` over RPC, proving the changed binary was the
one running. **Two distinct cdhashes, one grant, zero re-grants after the initial
one.** Under ad-hoc signing this same change broke both permissions.

(Build 3 returning to the identical cdhash re-confirms last session's finding
that this build is deterministic.)

## 5. ⚠️ The silent failure, observed directly

Between installing the cert-signed build and re-granting, TCC still reported the
old rows as allowed while the app was not trusted:

```
TCC row      : kTCCServiceAccessibility | auth_value = 2      ← says "allowed"
bridge report: accessibility = 0, screen_capture = False      ← actually untrusted
```

The stored csreq named the old ad-hoc cdhash and no longer matched the running
binary, so the grant did not apply — but nothing anywhere reports an error. This
is exactly the silent-failure mode predicted last session, now observed. Note it
also means **`auth_value=2` is not sufficient evidence of a working grant**; only
the app's own `AXIsProcessTrusted()` / a live call is.

`tccutil reset Accessibility com.jarvis.macbridge` clears the stale row so a
fresh grant can be made.

## 6. ⚠️ New trap: `install_mac_bridge.sh` bootstrap is racy

First install attempt:

```
Bootstrap failed: 5: Input/output error
```

The binary copied fine, but `launchctl bootstrap` failed and **the bridge was
left down** — not running, not registered. The plist was valid. Simply re-running
`launchctl bootstrap gui/$UID …` a few seconds later succeeded (`rc=0`).

The installer does `bootout` immediately followed by `bootstrap`; when the old
process has not fully exited, bootstrap gets EIO. It happened on one of three
installs. Worth a retry loop in the installer, and worth knowing before anyone
concludes a signing change "broke the bridge".

## 7. Reproducible setup

```bash
# 1. Create a self-signed code-signing certificate
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -keyout key.pem -out cert.pem -config csr.cnf   # csr.cnf: EKU = codeSigning (critical)
openssl pkcs12 -export -inkey key.pem -in cert.pem \
  -name "Jarvis Local Code Signing" -out id.p12 -passout pass:<p12pw>

# 2. Dedicated keychain (avoids login-keychain ACL prompts)
security create-keychain -p <kcpw> jarvis-signing.keychain
security set-keychain-settings -lut 21600 jarvis-signing.keychain      # no auto-lock surprises
security unlock-keychain -p <kcpw> jarvis-signing.keychain
security import id.p12 -k jarvis-signing.keychain -P <p12pw> \
  -T /usr/bin/codesign -T /usr/bin/security -A
security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k <kcpw> jarvis-signing.keychain
security list-keychains -d user -s login.keychain-db jarvis-signing.keychain

# 3. REQUIRED — without this, find-identity returns 0 and codesign HANGS on a GUI prompt
security add-trusted-cert -p codeSign -k ~/Library/Keychains/jarvis-signing.keychain-db cert.pem

# 4. Build under the identity (use the SHA-1, not the name — the name can be ambiguous)
export JARVIS_CODESIGN_IDENTITY=6F503580BEFD27C6C9234DE450606E31E5771B47
./scripts/build_mac_bridge.sh && ./scripts/install_mac_bridge.sh

# 5. One-time: grant Accessibility + Screen Recording in System Settings.
#    Screen Recording additionally needs the app restarted after granting.
```

### 🚨 The one thing that will silently undo all of this

`build_mac_bridge.sh` defaults to `IDENTITY="${JARVIS_CODESIGN_IDENTITY:--}"` —
**ad-hoc**. Any build run without that variable exported re-pins TCC to a bare
cdhash and silently breaks the grants again.

The env var was deliberately **not** hardcoded into the script, because the SHA-1
is machine-specific. Recommended follow-up (not done here — this session was
verification-only): have `build_mac_bridge.sh` **fail loudly** rather than fall
back to ad-hoc when `JARVIS_CODESIGN_IDENTITY` is unset, or read it from a
gitignored local config.

## 8. What is not verified

- **Screen Recording was never granted** — you didn't complete that pane, so no
  `kTCCServiceScreenCapture` row exists at all and the bridge still reports
  `screen_capture: False`. This is **not** a mechanism failure: TCC writes the
  app's designated requirement the same way for every service, and that
  requirement is now cdhash-free. It needs one manual grant plus an app restart,
  after which it should behave exactly as Accessibility did. Until then the
  bridge's `screen.capture` will fail.
- Whether the grant survives a **certificate** change (it will not — the
  requirement pins `certificate root`). Keep the cert; back up `id.p12`. If it is
  ever lost, both permissions need re-granting.

## Assessment for Item 21

**Yes — the capture-chain session can proceed without a per-iteration re-grant
tax.** That was the open question and it is settled: iterate on `main.m` freely,
rebuild and reinstall as often as needed, and Accessibility persists.

Residual costs, all one-time or small:

- One manual Screen Recording grant still outstanding.
- Every install carries the racy-bootstrap risk (§6) — retry, don't panic.
- Anyone building without `JARVIS_CODESIGN_IDENTITY` exported silently reverts to
  ad-hoc (§7). This is the single most likely way to lose the fix.

This also settles the earlier open question in the Item 21 findings: extending
the bridge is now clearly the right call over building a separate binary, since a
new binary would start from ad-hoc pinning all over again.

## Session end state

| | |
|---|---|
| bridge pid | 99287, running, `version 0.1.0` |
| installed cdhash | `a1b2a9fb…6060`, cert-signed |
| designated requirement | `identifier "com.jarvis.macbridge" and certificate root = H"6f503580…"` |
| Accessibility | granted, live AX read 339 nodes ✅ |
| Screen Recording | **not granted — one manual step outstanding** ⚠️ |
| `main.m` | restored to committed state (`0.1.0`), `git status` clean |
| keychain | `jarvis-signing.keychain` created; cert also present in login keychain from the first import attempt (harmless duplicate, same SHA-1) |
| backups | `/tmp/jarvis-bridge-backup-adhoc-1787953756` — the original ad-hoc bundle, if a revert is ever wanted |
