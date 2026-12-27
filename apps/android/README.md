# Torra Android

Android app for Torra, in plain Java (no Kotlin):

- **Catalog**: `MainActivity`, a full-screen WebView showing the local
  Torra web UI, same approach as the desktop shell (`apps/desktop/`).
- **Native player**: `PlayerActivity`, a full-screen Media3
  `PlayerView` bound through a `MediaController` to
  `PlaybackService`, a `MediaSessionService` that owns the single
  ExoPlayer, runs in the foreground (`mediaPlayback` type) while
  playing, and posts the media notification. Closing or backgrounding
  the player screen does not stop playback; the notification (tap to
  reopen the player) is the control surface.

Media3 is pinned to the stable **1.4.1** line
(`media3-exoplayer`, `media3-ui`, `media3-session` in
`app/build.gradle`).

## How playback is opened

All entry points are normalized by `PlaybackRequest`:

1. **Catalog JS bridge** — in the WebView, `window.TorraNative`:

   ```js
   TorraNative.play(streamUrl, title);        // resolved stream URL
   TorraNative.playMagnet(magnetUri, title);  // magnet (see limits)
   TorraNative.isNativePlayerAvailable();     // -> true
   ```

   The bridge is only honoured on the catalog UI itself (the
   configured UI host, or `127.0.0.1` / `localhost` / `10.0.2.2`);
   calls from any other page in the WebView are ignored. It opens
   `PlayerActivity` with the `stream_url` / `title` / `magnet_uri`
   intent extras.

2. **Deep links** (also intercepted when tapped inside the catalog
   WebView, and forwarded if delivered to `MainActivity`):

   ```
   torra://play?url=<url-encoded stream url>&title=<title>
   torra://play?url=<stream url>&magnet=<url-encoded magnet uri>
   torra://magnet?uri=<url-encoded magnet uri>
   magnet:?xt=urn:btih:...&dn=...        (raw magnet VIEW intent)
   ```

3. **Intent extras / adb**, for testing:

   ```sh
   adb shell am start -n app.torra.android/.PlayerActivity \
       --es stream_url 'https://example.com/movie.mp4' \
       --es title 'Movie'
   adb shell am start -a android.intent.action.VIEW \
       -d 'torra://play?url=https%3A%2F%2Fexample.com%2Fmovie.mp4&title=Movie'
   adb shell am start -a android.intent.action.VIEW \
       -d 'magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Movie'
   ```

Playable stream URLs are `http`, `https`, `content` and `file`.
Cleartext HTTP is permitted **only** to `127.0.0.1`, `localhost`, and
`10.0.2.2` (see `app/src/main/res/xml/network_security_config.xml`) —
which covers a local range-bridge URL — everything else must be
HTTPS.

## Status / honest limits

- **A magnet URI alone is not playable yet.** It is received,
  forwarded and shown in the player with an explanation, but turning
  it into a stream still needs the native torrent engine: libtorrent
  via NDK/JNI (prebuilt `.so` per ABI, `arm64-v8a` first), exposing
  the same deadline piece scheduling as the Python core, feeding
  ExoPlayer through a custom `DataSource` or a local range-bridge
  HTTP server (mirroring `torrent_player/range_bridge.py`). None of
  that is in this shell; the player plays resolved stream URLs.
- The local web UI server is **not in this repo yet**, and nothing in
  this app starts it. The catalog only displays it. Default address
  is `http://10.0.2.2:8765/` — from the Android **emulator**,
  `10.0.2.2` is the host machine, so run the Torra UI on your
  computer at port 8765 and launch the app in the emulator.
- On a **real device**, `127.0.0.1` is the phone itself. Either
  forward the port from your computer:

  ```sh
  adb reverse tcp:8765 tcp:8765
  adb shell am start -n app.torra.android/.MainActivity \
      --es torra_ui_url http://127.0.0.1:8765/
  ```

  or pass any reachable UI address via the same `torra_ui_url`
  intent extra.
- Permissions: `INTERNET`, `ACCESS_NETWORK_STATE`,
  `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_MEDIA_PLAYBACK`,
  `POST_NOTIFICATIONS` (requested at runtime by `PlayerActivity` on
  Android 13+; without it the playback notification is hidden, but
  playback is not blocked), and `WAKE_LOCK` (ExoPlayer network wake
  mode).
- No picture-in-picture, no subtitle/track picker UI beyond the
  stock `PlayerView` controller, and no launcher icon yet (the
  platform default is used; `res/drawable/ic_stat_play.xml` is only
  the notification small icon).
- Release signing is env-driven only (`TORRA_ANDROID_KEYSTORE`,
  `TORRA_ANDROID_KEYSTORE_PASSWORD`, `TORRA_ANDROID_KEY_ALIAS`,
  `TORRA_ANDROID_KEY_PASSWORD`; secrets in CI, never in the repo).
  Without those variables `assembleRelease` produces an unsigned
  APK/AAB. `minifyEnabled` is still `false`; `proguard-rules.pro`
  already carries the JS-bridge keep rules for when it is enabled.
- The Gradle **wrapper jar/scripts are not committed** in this
  scaffold (only `gradle/wrapper/gradle-wrapper.properties`, pinned
  to Gradle 8.9). Generate them once with a local Gradle install and
  commit the result:

  ```sh
  cd apps/android && gradle wrapper --gradle-version 8.9
  ```

  Until then, build with a locally installed Gradle 8.9+ (CI installs
  Gradle 8.9 via `gradle/actions/setup-gradle`, so CI does not need
  the wrapper).

## Prerequisites

- JDK 17
- Android SDK with platform 34 + build-tools 34 (Android Studio, or
  command-line tools + `sdkmanager "platforms;android-34" "build-tools;34.0.0"`)
- `ANDROID_HOME` set, or `sdk.dir=...` in `apps/android/local.properties`
  (gitignored)
- Gradle 8.9+ (or the wrapper, once generated)

Versions: Android Gradle Plugin 8.7.3, compile/target SDK 34,
min SDK 26 (Android 8.0), Media3 1.4.1.

## Build & run

```sh
cd apps/android
gradle assembleDebug
# APK: app/build/outputs/apk/debug/app-debug.apk

adb install -r app/build/outputs/apk/debug/app-debug.apk
adb shell am start -n app.torra.android/.MainActivity
```

## Layout

```
apps/android/
├── settings.gradle
├── build.gradle                 # AGP 8.7.3 (apply false)
├── gradle.properties
├── gradle/wrapper/gradle-wrapper.properties   # Gradle 8.9 (jar TBD)
└── app/
    ├── build.gradle             # namespace/SDK/Media3 1.4.1/signing
    ├── proguard-rules.pro
    └── src/main/
        ├── AndroidManifest.xml  # activities, PlaybackService, perms
        ├── java/app/torra/android/
        │   ├── MainActivity.java      # catalog WebView + JS bridge
        │   ├── PlayerActivity.java    # full-screen PlayerView
        │   ├── PlaybackService.java   # MediaSessionService + ExoPlayer
        │   └── PlaybackRequest.java   # deep link / extra parsing
        └── res/
            ├── layout/{activity_main,activity_player}.xml
            ├── drawable/ic_stat_play.xml
            ├── values/{strings,styles}.xml
            └── xml/network_security_config.xml
```
