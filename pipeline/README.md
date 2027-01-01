# APK patch pipeline — YouTube-minimize auto-PiP

Implements [`APK_PIP_PATCH_PIPELINE_SPEC.md`](../APK_PIP_PATCH_PIPELINE_SPEC.md):
produces a patched Fenix Nightly arm64 APK from the **official** nightly
(no Gradle/Gecko rebuild), close to official size (~140 MB), installable
side-by-side with official builds when a distinct package id is used.

## Layout

| file | role |
|---|---|
| `apk_pip_patch.py` | orchestrator: resolve → download → decode → patch → repackage → build → align → sign → verify → report |
| `smali_patch.py` | fingerprint-based smali patch engine (primary: R8-minified, secondary: unminified AC class) + `PipYtPatch` helper class generation |
| `axml.py` | pure-Python AXML reader/rewriter — rewrites `package`, provider `authorities`, `sharedUserId`, and the app's `<permission>` declarations **and their `uses-permission`/`@permission` references** in the binary manifest without recompiling resources (class names and intent `action` strings are deliberately left alone — they must keep matching the unpatched dex/smali) |
| `zipalign.py` | pure-Python `zipalign -p -f 4` fallback for hosts without x86_64 build-tools |

Stdlib only. Native tools (apktool, zipalign, apksigner, aapt2, keytool) are
auto-discovered; zipalign and manifest inspection fall back to Python when the
native tools are missing or not executable on the host (e.g. arm64 dev boxes
with x86_64 build-tools).

## The patch

Target (located by fingerprint, never by obfuscated name): the method
containing `enterPictureInPictureMode` + `"Entering PipMode failed"` +
the fullScreen/playback gate — in current nightlies that is
`org.mozilla.fenix.browser.BaseBrowserFragment.onHomePressed()Z`
(called from `HomeActivity.onUserLeaveHint()`).

New gate semantics:

```
enter PiP  iff  hasSystemFeature(PIP)  and  (
      fullScreen && playback == PLAYING
   || (!fullScreen && isYouTubeHost(url) && (playback == PLAYING || playback == PAUSED))
)
```

* `isYouTubeHost` lives in the generated helper `org.mozilla.fenix.pip.PipYtPatch`
  (host lowercased via `Locale.ROOT`, null-safe; allowlist: `youtube.com`,
  `m.youtube.com`, `youtube-nocookie.com`, `youtu.be`, `*.youtube.com` —
  override with `--hosts-config '{"hosts":[...],"subdomain_suffix":"..."}'`).
* `PAUSED` is accepted for inline YouTube because minimizing can flip the AC
  `MediaSession.PlaybackState` before `onUserLeaveHint` fires.
* `PictureInPictureParams.Builder` gets `setAutoEnterEnabled(true)` on
  API >= 31 (guarded by an `SDK_INT` branch).
* `--debug-logs` adds six `Log.d("PipYt", ...)` breadcrumbs (method entry,
  hasSystemFeature, relaxation url/playing/playback-state, eligible result,
  gate-passed, enterPictureInPictureMode result). They use two *dedicated*
  registers the original code never touches (total stays within the 16-register
  dex cap); off by default.

Every obfuscated type/register/label (playback enum, tab interface, session
state, content state, fullScreen/url fields, gate registers) is re-derived
from the target method on every run; the content-URL field is found by a
dex-wide scan for `ContentState.<field>:String` sites fed to `Uri.parse`.
If any fingerprint is missing or ambiguous the pipeline **fails loudly** —
it never guesses. Verified against two consecutive nightlies whose R8 names
had fully drifted (e.g. `Lr8c;`→`Lw6c;`, `Lm14;`→`Lj14;`) with identical
results.

## Local usage

```sh
# full pipeline, latest nightly, side-by-side package id, generated debug key
python3 pipeline/apk_pip_patch.py run \
    --package-id org.mozilla.fenix.brj \
    --out firefox-nightly-arm64-v8a-patched.apk

# pin a build / use a local APK / keep intermediates / debug breadcrumbs
python3 pipeline/apk_pip_patch.py run --date 2026-12-31 --keep --debug-logs
python3 pipeline/apk_pip_patch.py run --apk ./fenix-nightly-arm64.apk
python3 pipeline/apk_pip_patch.py run --apk-url https://archive.mozilla.org/.../fenix-164.0a1.multi.android-arm64-v8a.apk

# just resolve the newest artifact URL (JSON)
python3 pipeline/apk_pip_patch.py resolve [--date YYYY-MM-DD]

# sign with your own key instead of the generated debug keystore
python3 pipeline/apk_pip_patch.py run --keystore ks.p12 --keystore-password ... \
    --key-alias ... --key-password ...
```

Options worth knowing: `--workdir` (default `.cache/patch-work`; source APK is
cached there and reused when the URL matches), `--apktool <jar|bin>`,
`--build-tools <dir>`, `--report <path>`, `--force-download`.

Outputs: the APK plus `patch-report.json` (source URL + SHA-256, resolved
build dir, fingerprint captures, package rewrite details, signer cert
SHA-256, tool versions, durations).

## CI

`.github/workflows/apk-pip-patch.yml` (daily + dispatch) runs the pipeline on
`ubuntu-latest` (x86_64, so zipalign/apksigner/aapt2 from the preinstalled
Android SDK run natively). Signing uses the repo secrets
`APK_SIGNING_KEYSTORE_BASE64` (+ optional `APK_KEYSTORE_PASSWORD`,
`APK_KEY_ALIAS`, `APK_KEY_PASSWORD`); without the secret it falls back to an
ephemeral generated debug keystore (warning in the log). The ~140 MB source
APK is cached keyed by the resolved URL.

## Verified end-to-end (2027-01-01, this repo's dev box)

* official `fenix-164.0a1.multi.android-arm64-v8a.apk` (2026-12-31 and
  2027-01-01 builds) → patched APK ~142.5 MB
* `apktool b` assembles the patched smali (dexlib2 verifies every method)
* package id rewritten to `org.mozilla.fenix.brj` incl. all 10 provider
  authorities; rewritten AXML re-parses with an independent decoder
* python-zipalign fallback: 4162/4159 entries, all STORED data aligned,
  CRCs intact; native `zipalign -c` path exercised on x86_64
* `apksigner verify`: v2 + v3 schemes verified (v1 JAR files are appended by
  apksigner post-alignment — normal; irrelevant at Fenix minSdk 26; note
  apksigner 0.9 under Java 25 misreports the v1 scheme as false while
  `jarsigner -verify` confirms it)

## Device smoke test (manual — spec step 8)

1. Uninstall/keep aside the official build; install the patched APK
   (side-by-side works because of the distinct package id).
2. Play a video inline on `m.youtube.com` → press Home → PiP window appears.
3. Paused YouTube video → Home → PiP still allowed (v1 behavior).
4. Non-YouTube inline video/audio → Home → no PiP.
5. Fullscreen YouTube → Home → PiP as before.
6. URL-bar PiP (`PictureInPictureAction` path) unaffected.
7. With `--debug-logs` builds: `adb logcat -s PipYt` shows the breadcrumb.

## Caveats

* **Permission names are rewritten too.** Fenix declares custom permissions
  under its package id (e.g. androidx's
  `org.mozilla.fenix.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION`). If a
  side-by-side build re-declared them under the official id, install fails
  with `INSTALL_FAILED_DUPLICATE_PERMISSION` against the installed official
  app. The rewriter moves declarations *and* references to the new id in
  lockstep; unknown extra references fail the run loudly.
* Intent `action` strings (`org.mozilla.fenix.ACTION_PRINT`, …) are **not**
  rewritten — they are also compiled into smali, and rewriting only one side
  would break the QA/messaging tooling they belong to. Both apps answering
  the same implicit actions is accepted for v1.
* Re-signed APKs cannot update over official builds; the generated debug key
  differs per run unless a keystore is pinned (CI secret).
* Patching official binaries: respect Mozilla's trademark/license and
  distribute only as permitted.
* Fingerprint drift (a nightly that restructures the gate) fails the run
  loudly; update the pattern expectations in `smali_patch.py` deliberately.