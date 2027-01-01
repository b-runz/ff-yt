# Spec: APK patch pipeline for YouTube-minimize auto-PiP

## Goal
Produce a patched Fenix Nightly arm64 APK by downloading an official APK and applying the YouTube-minimize PiP patch (no full Gradle/Gecko rebuild). Output should stay close to official size (~135MB) and be installable side-by-side with official builds.

## Non-goals (v1)
- No Gecko/native changes (DEX-only patch).
- No Play Store signing/update compatibility.
- No support for non-arm64 ABIs beyond selecting the matching APK.

## Inputs
- `apk_url` (or `date/build` selector) pointing to an official Fenix nightly arm64 APK on `https://archive.mozilla.org/pub/fenix/nightly/`.
- `expected_package_id` (default `org.mozilla.fenix.brj`) for the repackaged APK.
- Signing key (CI secret keystore or generated debug key for test builds).
- Patch config: YouTube host allowlist, playback states considered “eligible”.

## Official APK source
- Index: `https://archive.mozilla.org/pub/fenix/nightly/YYYY/MM/`
- Build dir pattern: `YYYY-MM-DD-HH-MM-SS-fenix-<ver>-android-arm64-v8a/`
- Artifact: `fenix-<ver>.multi.android-arm64-v8a.apk`
- Selection rule: pick latest build dir for target date (or explicit URL input). Record resolved URL + SHA-256 in build metadata.

## Pipeline steps
1. **Resolve & download**
   - Resolve `apk_url` (latest or explicit).
   - Download APK; compute/record SHA-256.
2. **Decode (resources preserved)**
   - `apktool d -r -f -o apkout <apk>` (`-r` avoids aapt2/resource rebuild and arm64 aapt2 issues; DEX is smali-decoded).
   - Confirm `classes*.dex` present and manifest package is `org.mozilla.fenix`.
3. **Locate patch point (fingerprint-based, not name-based)**
   - Primary (official R8-minified): `org/mozilla/fenix/browser/BaseBrowserFragment.smali` method `onHomePressed()Z` (or obfuscated equivalent) fingerprinted by:
     - calls `enterPictureInPictureMode(Landroid/app/PictureInPictureParams;)Z`
     - string `"Entering PipMode failed"`
     - checks fullscreen bool on content state and media playback state == `MediaSession$PlaybackState.PLAYING`
   - Secondary (unminified/our-build): `mozilla/components/feature/session/PictureInPictureFeature.smali` `onHomePressed()` / `isPipEligibleHost()`.
   - Fail loudly if neither fingerprint matches (version drift) — do not guess.
4. **Apply smali patch**
   - Add helper `isPipEligibleHost(String)Z` (host lowercased via `Locale.ROOT`; allow `youtube.com`, `m.youtube.com`, `youtube-nocookie.com`, `youtu.be`, `*.youtube.com`; null-safe).
   - Relax gate: enter PiP when `hasSystemFeature(PIP)` and (`fullScreen && playback==PLAYING`) OR (`!fullScreen && isYouTubeHost(url) && (playback==PLAYING || playback==PAUSED)`).
     - `PAUSED` included because minimize/visibility can flip AC `MediaSession.PlaybackState` before `onUserLeaveHint`; URL-bar PiP remains unaffected (separate `PictureInPictureAction` path).
   - Build `PictureInPictureParams.Builder`; on `SDK_INT >= 31` call `setAutoEnterEnabled(true)`.
   - Optional debug breadcrumb: `Log.d("PipYt", ...)` with fullscreen/url/playback/eligible (guarded by build flag, off by default in release artifact).
   - Keep register usage/.locals valid; verify method still verifies.
5. **Repackage id (side-by-side install)**
   - If `expected_package_id != org.mozilla.fenix`: rewrite `AndroidManifest.xml` `package`/`android:sharedUserId` refs as needed and update any manifest-declared authorities/provider names that must be unique (fail if collisions remain). For v1 prefer keeping official package id only for local test, or set a distinct id + accept provider limitations.
6. **Rebuild**
   - `apktool b apkout -o patched-unsigned.apk` (no resource recompile because of `-r`).
   - Verify APK structure (classes.dex present, manifest intact).
7. **Align & sign**
   - `zipalign -p -f 4` (arm64 build-tools zipalign).
   - Sign with `apksigner sign --ks ...` (v2/v3). For debug/test, debug keystore acceptable.
   - `apksigner verify --print-certs`.
8. **Verify**
   - `aapt2 dump badging` confirms package id/version/ABI.
   - Smoke (manual/device farm): on `m.youtube.com` play inline video -> Home => PiP window appears; non-YouTube inline => no PiP; paused YouTube => PiP allowed by gate (per v1); fullscreen YouTube still PiPs; URL-bar PiP still works.
   - Logcat check for `PipYt` breadcrumb when debug flag enabled.

## Artifact / metadata
- `firefox-nightly-arm64-v8a-patched.apk` (+ SHA-256).
- `patch-report.json`: source APK URL, source SHA-256, patch fingerprint matched, package id, signer cert SHA-256, build timestamp, tool versions.

## CI shape (GitHub Actions)
- Runner: `ubuntu-latest` (x86_64) for Android build-tools (aapt2/zipalign/apksigner) availability; or arm64 with pinned arm64 build-tools.
- Cache: apktool/framework + build-tools.
- Steps mirror above; fail on fingerprint miss / verify failure.
- Concurrency: same as existing nightly workflow.

## Risks / notes
- **R8/name drift:** official nightlies are minified; class/field names change. Fingerprint matching is mandatory; keep a small fixture set of known-good smali patterns.
- **Behavior risk:** `MediaSession.PlaybackState` may be PAUSED/UNKNOWN at leave-hint; v1 allows PAUSED for YouTube-inline as a pragmatic fix (may over-trigger on genuinely paused YT tab — acceptable/monitor). A tighter follow-up is to also check active audio focus / player state.
- **Different PiP paths:** URL-bar uses `PictureInPictureAction`/`PictureInPictureActivity` (GeckoView session PiP). Home-press uses `PictureInPictureFeature.onHomePressed()` -> `enterPictureInPictureMode` (activity PiP). Patch targets the latter.
- **Signing/install:** re-signed APK cannot update over official; package-id conflicts unless rewritten. Debug key differs per-run unless pinned.
- **Alignment:** `-r` rebuild means no aapt2 but also no resource recompile; zipalign still required for optimal install/mmap behavior.
- **Legality/distribution:** patching official binaries; respect Mozilla trademark/license and distribute only as permitted.
