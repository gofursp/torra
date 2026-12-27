# Torra Android

Android shell for Torra: a full-screen WebView showing the local
Torra web UI, same approach as the desktop shell
(`apps/desktop/`). Plain `Activity` + `WebView`, Java, no runtime
dependencies yet.

## Status / honest limits of this scaffold

- The local web UI server is **not in this repo yet**, and nothing in
  this app starts it. The shell only displays it. Default address is
  `http://10.0.2.2:8765/` — from the Android **emulator**, `10.0.2.2`
  is the host machine, so run the Torra UI on your computer at port
  8765 and launch the app in the emulator.
- On a **real device**, `127.0.0.1` is the phone itself. Either
  forward the port from your computer:

  ```sh
  adb reverse tcp:8765 tcp:8765
  adb shell am start -n app.torra.android/.MainActivity \
      --es torra_ui_url http://127.0.0.1:8765/
  ```

  or pass any reachable UI address via the same `torra_ui_url`
  intent extra. Cleartext HTTP is permitted **only** to `127.0.0.1`,
  `localhost`, and `10.0.2.2` (see
  `app/src/main/res/xml/network_security_config.xml`); everything
  else must be HTTPS.
- No launcher icon yet (the platform default is used), no release
  signing config: `assembleRelease` would produce an unsigned APK.
  Add a keystore + signing config (secrets in CI, never in the repo)
  before distributing.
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
min SDK 26 (Android 8.0).

## Build & run

```sh
cd apps/android
gradle assembleDebug
# APK: app/build/outputs/apk/debug/app-debug.apk

adb install -r app/build/outputs/apk/debug/app-debug.apk
adb shell am start -n app.torra.android/.MainActivity
```

## Next stage: native playback (ExoPlayer + libtorrent)

The WebView is a shell for catalog/addon UI, **not** the final video
player (WebView codec support, e.g. HEVC/MKV, is too limited). The
planned native stage:

1. **ExoPlayer (Media3)** for playback:
   `androidx.media3:media3-exoplayer` + `media3-ui` (versions noted
   in `app/build.gradle`), hardware decoding, proper seek/buffering.
2. **libtorrent native** via NDK/JNI: prebuilt `.so` per ABI
   (`arm64-v8a` first, then `armeabi-v7a`, `x86_64` for emulator),
   exposing the same deadline piece scheduling as the Python core.
   ExoPlayer reads through a custom `DataSource` (or a local
   range-bridge HTTP server, mirroring `torrent_player/range_bridge.py`)
   so playback starts on the first pieces.
3. A **foreground service** (`mediaPlayback` type) so streaming
   survives backgrounding, plus the matching permissions
   (`FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_MEDIA_PLAYBACK`,
   `POST_NOTIFICATIONS`).
4. Bridge between the WebView UI and the native player (JS interface
   or intent/deep-link based), so tapping a stream in the catalog
   opens the native player activity.

None of that is in this scaffold; it is deliberately only the
compilable shell + build configuration.

## Layout

```
apps/android/
├── settings.gradle
├── build.gradle                 # AGP 8.7.3 (apply false)
├── gradle.properties
├── gradle/wrapper/gradle-wrapper.properties   # Gradle 8.9 (jar TBD)
└── app/
    ├── build.gradle             # namespace/SDK/BuildConfig.TORRA_UI_URL
    ├── proguard-rules.pro
    └── src/main/
        ├── AndroidManifest.xml
        ├── java/app/torra/android/MainActivity.java   # WebView shell
        └── res/
            ├── values/{strings,styles}.xml
            └── xml/network_security_config.xml
```
