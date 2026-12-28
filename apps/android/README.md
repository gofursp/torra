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
- **Torrent engine** (opt-in native build, see below):
  `TorrentEngine` (libtorrent via JNI, `app/src/main/cpp/`) plus
  `TorrentRangeBridge`, a local `127.0.0.1` HTTP range server that
  turns ExoPlayer range requests into piece demand, mirroring
  `torrent_player/range_bridge.py`. `PlaybackService` owns both, so
  magnet playback survives the player screen closing.

Media3 is pinned to the stable **1.4.1** line
(`media3-exoplayer`, `media3-ui`, `media3-session` in
`app/build.gradle`).

## How playback is opened

All entry points are normalized by `PlaybackRequest`:

1. **Catalog JS bridge** — in the WebView, `window.TorraNative`:

   ```js
   TorraNative.play(streamUrl, title);        // resolved stream URL
   TorraNative.playMagnet(magnetUri, title);  // magnet (native build)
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

- **Magnet playback needs the native build.** With
  `TORRA_BUILD_LIBTORRENT=on` (below), a magnet is resolved by
  `PlaybackService`: libtorrent session -> metadata (120 s timeout)
  -> largest video file selected, other files set to
  do-not-download -> deadline/priority piece scheduling mirroring
  `torrent_player/scheduler.py` -> `TorrentRangeBridge` on
  `127.0.0.1` -> ExoPlayer plays the bridge URL. Downloaded data
  stays in the app cache dir (`torra-torrents/`). In the default
  build (native off, what CI produces) there is no
  `libtorra_jni.so`: the magnet is received and the player says
  exactly that, with the load error, instead of pretending.
- Native-build limits, honestly: no OpenSSL/GnuTLS is cross-built,
  so **HTTPS trackers and SSL torrents do not work** (DHT, UDP/HTTP
  trackers and protocol encryption do). Piece reads are serialized
  through one alert queue, the read cache holds a single piece, and
  there is no resume-data persistence, file picker, or
  download-progress UI yet. The bridge serves one file per session
  and closes each HTTP connection after its range.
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

## Native torrent engine build (opt-in)

The default build is Java-only: no NDK, no CMake, no native
download, so CI debug stays fast and green. The native engine is
switched on explicitly:

```sh
cd apps/android
scripts/build-android-native.sh
# = fetch pinned sources, then:
#   TORRA_BUILD_LIBTORRENT=on gradle assembleDebug
# and verify lib/<abi>/libtorra_jni.so for all three ABIs in the APK
```

Or by hand: `TORRA_BUILD_LIBTORRENT=on gradle assembleDebug`
(env var or `-PTORRA_BUILD_LIBTORRENT=on`; `off` is the default).
That wires `externalNativeBuild` (CMake 3.22.1) in
`app/build.gradle` with `abiFilters arm64-v8a, armeabi-v7a, x86_64`
and `c++_shared` STL, and makes the CMake tasks depend on the
`fetchTorraNativeDeps` Gradle task.

Pinned sources (`native-deps.properties`, the single source of
truth for Gradle and the shell script):

| Dependency | Version | Source | SHA-256 |
| --- | --- | --- | --- |
| libtorrent-rasterbar | 2.0.16 | upstream GitHub release tarball | `8463b8d7…34b9b` |
| Boost (headers only) | 1.89.0 | archives.boost.io | `9de758db…13c93` |

`scripts/fetch-native-deps.sh` downloads both into
`.native-deps/` (gitignored), verifies SHA-256 before extracting
(a mismatch deletes the file and fails), extracts libtorrent in
full and only the `boost/` header tree (libtorrent >= 1.69 needs
no compiled Boost libraries), and is idempotent via stamp files.
The Boost tarball is ~190 MB, fetched once. libtorrent is built
static (DHT + encryption + streaming on; I2P/logging/mutable
torrents off) into one `libtorra_jni.so` per ABI.

Extra prerequisites for the native build: an NDK (r26 or newer;
AGP uses the installed default, `ndkVersion` is not pinned) and
CMake 3.22.1 from the SDK
(`sdkmanager "ndk;27.2.12479018" "cmake;3.22.1"` or Android
Studio's SDK manager).

The CMake project also configures on a desktop host, which is how
the bridge is compile-checked without an NDK:

```sh
scripts/fetch-native-deps.sh
cmake -S app/src/main/cpp -B /tmp/torra-host-build \
    -DTORRA_LIBTORRENT_SOURCE_DIR=$PWD/.native-deps/libtorrent-rasterbar-2.0.16 \
    -DTORRA_BOOST_SOURCE_DIR=$PWD/.native-deps/boost_1_89_0
cmake --build /tmp/torra-host-build   # host libtorra_jni.so
```

## Prerequisites

- JDK 17
- Android SDK with platform 34 + build-tools 34 (Android Studio, or
  command-line tools + `sdkmanager "platforms;android-34" "build-tools;34.0.0"`)
- `ANDROID_HOME` set, or `sdk.dir=...` in `apps/android/local.properties`
  (gitignored)
- Gradle 8.9+ (or the wrapper, once generated)

Versions: Android Gradle Plugin 8.7.3, compile/target SDK 34,
min SDK 26 (Android 8.0), Media3 1.4.1, libtorrent-rasterbar
2.0.16 + Boost 1.89.0 headers (native build only).

## Build & run

```sh
cd apps/android
gradle assembleDebug
# APK: app/build/outputs/apk/debug/app-debug.apk (Java-only, no magnet)

# With the native torrent engine (NDK required, see above):
scripts/build-android-native.sh

adb install -r app/build/outputs/apk/debug/app-debug.apk
adb shell am start -n app.torra.android/.MainActivity
# Magnet test (native build):
adb shell am start -a android.intent.action.VIEW \
    -d 'magnet:?xt=urn:btih:...&dn=Movie'
```

## Layout

```
apps/android/
├── settings.gradle
├── build.gradle                 # AGP 8.7.3 (apply false)
├── gradle.properties
├── native-deps.properties       # pinned libtorrent/Boost + SHA-256
├── scripts/
│   ├── fetch-native-deps.sh     # download/verify/extract native deps
│   └── build-android-native.sh  # fetch + TORRA_BUILD_LIBTORRENT=on build
├── gradle/wrapper/gradle-wrapper.properties   # Gradle 8.9 (jar TBD)
└── app/
    ├── build.gradle             # namespace/SDK/Media3/signing/native switch
    ├── proguard-rules.pro
    └── src/main/
        ├── AndroidManifest.xml  # activities, PlaybackService, perms
        ├── cpp/
        │   ├── CMakeLists.txt   # libtorrent static + JNI, per ABI
        │   └── torra_jni.cpp    # session/magnet/metadata/pieces/read
        ├── java/app/torra/android/
        │   ├── MainActivity.java       # catalog WebView + JS bridge
        │   ├── PlayerActivity.java     # full-screen PlayerView
        │   ├── PlaybackService.java    # session + ExoPlayer + magnet
        │   ├── PlaybackRequest.java    # deep link / extra parsing
        │   ├── TorrentEngine.java      # JNI face + piece scheduling
        │   └── TorrentRangeBridge.java # 127.0.0.1 range HTTP server
        └── res/
            ├── layout/{activity_main,activity_player}.xml
            ├── drawable/ic_stat_play.xml
            ├── values/{strings,styles}.xml
            └── xml/network_security_config.xml
```
