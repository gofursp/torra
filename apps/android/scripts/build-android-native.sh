#!/bin/sh
# Build the Torra Android debug APK WITH the native torrent engine:
# fetch the pinned libtorrent + Boost sources, then cross-compile
# libtorra_jni.so for arm64-v8a, armeabi-v7a and x86_64 through the
# Gradle externalNativeBuild (CMake + NDK) wiring in app/build.gradle.
#
# This is the opt-in heavy build. The default build
# (TORRA_BUILD_LIBTORRENT=off, what CI runs) skips the NDK entirely
# and produces a Java-only APK whose magnet handling reports honestly
# that the native engine is absent.
#
# Prerequisites: JDK 17, Android SDK platform 34 + build-tools 34,
# an NDK (r26 or newer; AGP picks the installed default unless
# ndkVersion is pinned in app/build.gradle), CMake 3.22.1 from the
# SDK, and Gradle 8.9+ (wrapper if generated, else PATH).
#
# Usage: scripts/build-android-native.sh [extra gradle args...]
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ANDROID_DIR=$(dirname -- "$SCRIPT_DIR")

if [ -z "${ANDROID_HOME:-}" ] && [ -z "${ANDROID_SDK_ROOT:-}" ] \
        && [ ! -f "$ANDROID_DIR/local.properties" ]; then
    echo "build-android-native: set ANDROID_HOME (or sdk.dir in local.properties)" >&2
    exit 1
fi

"$SCRIPT_DIR/fetch-native-deps.sh"

if [ -x "$ANDROID_DIR/gradlew" ]; then
    GRADLE="$ANDROID_DIR/gradlew"
elif command -v gradle >/dev/null 2>&1; then
    GRADLE=gradle
else
    echo "build-android-native: no gradlew and no gradle on PATH (need Gradle 8.9+)" >&2
    exit 1
fi

echo "build-android-native: TORRA_BUILD_LIBTORRENT=on $GRADLE -p $ANDROID_DIR assembleDebug"
TORRA_BUILD_LIBTORRENT=on "$GRADLE" -p "$ANDROID_DIR" assembleDebug "$@"

APK="$ANDROID_DIR/app/build/outputs/apk/debug/app-debug.apk"
if [ ! -f "$APK" ]; then
    echo "build-android-native: expected APK not found: $APK" >&2
    exit 1
fi

# Verify every ABI actually shipped its .so; a silently Java-only APK
# is exactly the failure this script exists to prevent.
missing=0
for abi in arm64-v8a armeabi-v7a x86_64; do
    if unzip -l "$APK" "lib/$abi/libtorra_jni.so" >/dev/null 2>&1; then
        echo "build-android-native: OK  lib/$abi/libtorra_jni.so"
    else
        echo "build-android-native: MISSING lib/$abi/libtorra_jni.so in APK" >&2
        missing=1
    fi
done
if [ "$missing" -ne 0 ]; then
    exit 1
fi
echo "build-android-native: done: $APK"
