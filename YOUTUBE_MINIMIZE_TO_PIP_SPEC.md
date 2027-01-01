# Spec: Auto-PiP when minimizing a playing YouTube video (Fenix nightly)

## Goal
When a YouTube video is playing (inline or fullscreen) and the user swipes home/recents to minimize Firefox, enter Android Picture-in-Picture automatically so the current video keeps showing (not just audio/background play). Shipped as a patch applied during the `ff-yt` nightly build.

## Current behavior (mainline)
- `video-bg-play` (`/home/dev/work/source/video-bg-play/video-bg-play-content.js`) only spoofs Page Visibility/Fullscreen events to prevent sites pausing on hide; it does not trigger Android PiP.
- `mobile/android/fenix/.../HomeActivity.kt:1455-1467` `onUserLeaveHint()` (minimize gesture) forwards to the active fragment’s `UserInteractionHandler.onHomePressed()` unless a notification-permission prompt is in progress, then calls `super`.
- `mobile/android/fenix/.../browser/BaseBrowserFragment.kt:385,987-996,1508-1512,2525-2540` wires `PictureInPictureFeature(store, requireActivity(), crashReporter, customTabSessionId)`, delegates `onHomePressed()` to it, and forwards `onPictureInPictureModeChanged` (also records telemetry).
- `mobile/android/android-components/components/feature/session/src/main/java/mozilla/components/feature/session/PictureInPictureFeature.kt:40-74` enters PiP only when `hasSystemFeature(PIP) && tab.content.fullScreen == true && mediaSessionState.playbackState == PLAYING`; calls `activity.enterPictureInPictureMode(PictureInPictureParams.Builder().build())`. On mode change it notifies engine session and dispatches `ContentAction.PictureInPictureChangedAction`.
- Result: YouTube inline (non-fullscreen) playback never enters PiP on minimize; fullscreen video does.

## Proposed change (minimal, scoped)
1. **Relax the PiP gate for playing video (YouTube-first).** In `PictureInPictureFeature.onHomePressed()`, allow entry when media is `PLAYING` and either `fullScreen` OR the tab URL is a YouTube host (`youtube.com`/`*.youtube.com`/`youtube-nocookie.com`/`youtu.be`). Keep the existing fullscreen+playing path unchanged for all sites.
   - Rationale: YouTube’s mobile web player is commonly inline; MediaSession playback state is the reliable “video is playing” signal already used. Scoping to YouTube limits surprise PiP on audio-only/other sites; can be widened later behind a flag.
   - Note: Activity-level PiP shrinks the whole Fenix window (shows the current video). This matches existing Fenix fullscreen PiP behavior and needs no Gecko session-cloning.

2. **(Optional but recommended) Android 12+ auto-enter hint.** When building `PictureInPictureParams`, set `setAutoEnterEnabled(true)` on `Build.VERSION.SDK_INT >= S` and set a `setSourceRectHint` from the activity/view when available. This improves the system transition; `onUserLeaveHint` remains the explicit trigger for pre-S / determinism.

3. **No change needed to state/fragment wiring.** `ContentState.pictureInPictureEnabled/fullScreen`, `ContentAction.PictureInPictureChangedAction`, `BaseBrowserFragment.pipModeChanged()` (exits fullscreen on PiP exit), and `HomeActivity.onUserLeaveHint()` already behave correctly for this case.

## Patch (source changes)
Target revision: the Firefox commit checked out by the workflow (`$SOURCE_DIR`, main).

### A. `mobile/android/android-components/components/feature/session/src/main/java/mozilla/components/feature/session/PictureInPictureFeature.kt`
- Add `private fun isPipEligibleHost(url: String): Boolean` (parse host; allow `youtube.com`, `*.youtube.com`, `m.youtube.com`, `youtube-nocookie.com`, `youtu.be`).
- Change `onHomePressed()`:
  - `val playing = session?.mediaSessionState?.playbackState == MediaSession.PlaybackState.PLAYING`
  - `val eligible = session != null && playing && (session.content.fullScreen || isPipEligibleHost(session.content.url))`
  - return `eligible && try { enterPipModeCompat() } catch (ISE) { log+report; false }`
- Change `enterPipModeForO()` to build params:
  - `val b = PictureInPictureParams.Builder()`
  - if `SDK_INT >= S` `b.setAutoEnterEnabled(true)` (guarded)
  - `activity.enterPictureInPictureMode(b.build())`

### B. Tests `.../feature/session/src/test/java/mozilla/components/feature/session/PictureInPictureFeatureTest.kt`
- Keep existing fullscreen tests (they still pass: fullscreen+playing => true).
- Add: playing + non-fullscreen + youtube.com URL => `enterPipModeCompat()` called / returns true.
- Add: playing + non-fullscreen + non-youtube URL => no PiP.
- Add: paused + youtube + non-fullscreen => no PiP.
- (Update the “fullscreen without media playing…” cases unchanged.)

### C. (Optional, only if product wants all sites)
Gate behind a Nimbus/setting or broaden to `playing && hasVideo` (would need engine/media metadata) — defer; YouTube-only is the safe v1.

## Workflow integration (`/home/dev/work/source/ff-yt`)
Since builds clone upstream Firefox fresh, apply the patch at build time:
1. Add `patches/fenix-youtube-auto-pip.patch` (checked into `ff-yt`) containing the diff above.
2. In `.github/workflows/android-nightly-apk.yml`, after `Fetch and stage prebuilt native code` (or right after clone, before build) add:
   - `name: Apply local patches`
   - `working-directory: ${{ env.SOURCE_DIR }}`
   - `run: git apply --check ../patches/fenix-youtube-auto-pip.patch && git apply ../patches/fenix-youtube-auto-pip.patch` (path relative to workspace; `actions/checkout` repo is at `$GITHUB_WORKSPACE`).
3. Keep patch rebased against `main`; on apply failure, fail the job loudly (don’t silently skip) so drift is noticed.
4. Cache key consideration: staged-artifact cache is keyed to source `sha`+mozconfig; the patch changes Kotlin/app code (not staged native artifacts) so no staged-cache key change needed. Gradle build-cache remains valid as normal incremental input.

## Verification
- Unit: `./mach gradle :feature-session:test` (or the android-components task that runs `PictureInPictureFeatureTest`) on the patched tree.
- Manual on built APK (`org.mozilla.fenix.brj`): open m.youtube.com, play a video inline (not fullscreen), swipe home => PiP window shows the playing video; expand returns to tab; pause/non-YouTube/non-playing does not PiP.
- Confirm `onUserLeaveHint` not blocked by permission prompt; confirm fullscreen YouTube still works; confirm exiting PiP from fullscreen still exits fullscreen (`pipModeChanged`).

## Risks / notes
- Activity PiP shows the whole page surface (toolbars visible) for inline video; acceptable v1, but visually less “video-only” than fullscreen PiP. GeckoView’s `SessionPictureInPicture` (token-cloned session, see `geckoview_example/PictureInPictureActivity.java` + `GeckoViewActivity.java`) is the path to a true video-only window — larger change, separate follow-up.
- MediaSession `PLAYING` can include audio; YouTube host scoping mitigates. Do not gate on `isAudio` alone.
- Android PIP requires `FEATURE_PICTURE_IN_PICTURE` and manifest support (already present for Fenix/HomeActivity path). 
- Policy/UX: auto-PiP on leave is consistent with existing fullscreen behavior; scope keeps it predictable.
