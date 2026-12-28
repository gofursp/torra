#!/bin/sh
# Fetch + verify + extract the pinned native sources for the Torra
# Android torrent engine (libtorrent + Boost headers).
#
# Pins live in ../native-deps.properties (shared with app/build.gradle).
# Everything lands in ../.native-deps/ (gitignored):
#   .native-deps/libtorrent-rasterbar-<version>/   full source tree
#   .native-deps/boost_<version>/boost/           headers only
#   .native-deps/downloads/                       verified tarballs
#
# Idempotent: a tarball whose SHA-256 already matches is not
# re-downloaded, and an extracted tree with a matching stamp file is
# left alone. A checksum mismatch is a hard failure and the bad file
# is removed, never extracted.
#
# Usage: scripts/fetch-native-deps.sh [dest-dir]
# Env:   TORRA_NATIVE_DEPS_DIR overrides the destination directory.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ANDROID_DIR=$(dirname -- "$SCRIPT_DIR")
PROPS="$ANDROID_DIR/native-deps.properties"
DEST=${1:-${TORRA_NATIVE_DEPS_DIR:-"$ANDROID_DIR/.native-deps"}}

if [ ! -f "$PROPS" ]; then
    echo "fetch-native-deps: missing $PROPS" >&2
    exit 1
fi

# Parse KEY=value lines (no spaces/quotes in the file by contract).
prop() {
    # $1 = key; prints value or fails
    value=$(sed -n "s/^$1=//p" "$PROPS" | head -n 1)
    if [ -z "$value" ]; then
        echo "fetch-native-deps: $1 not set in $PROPS" >&2
        exit 1
    fi
    printf '%s' "$value"
}

LIBTORRENT_VERSION=$(prop TORRA_LIBTORRENT_VERSION)
LIBTORRENT_URL=$(prop TORRA_LIBTORRENT_URL)
LIBTORRENT_SHA256=$(prop TORRA_LIBTORRENT_SHA256)
BOOST_VERSION=$(prop TORRA_BOOST_VERSION)
BOOST_URL=$(prop TORRA_BOOST_URL)
BOOST_SHA256=$(prop TORRA_BOOST_SHA256)
BOOST_UNDERSCORE=$(printf '%s' "$BOOST_VERSION" | tr '.' '_')

DOWNLOADS="$DEST/downloads"
mkdir -p "$DOWNLOADS"

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | awk '{print $1}'
    else
        echo "fetch-native-deps: need sha256sum or shasum" >&2
        exit 1
    fi
}

download() {
    # $1 = url, $2 = output file (written via temp + rename)
    tmp="$2.part"
    rm -f "$tmp"
    if command -v curl >/dev/null 2>&1; then
        curl -fL --retry 3 -o "$tmp" "$1"
    elif command -v wget >/dev/null 2>&1; then
        wget -O "$tmp" "$1"
    else
        echo "fetch-native-deps: need curl or wget" >&2
        exit 1
    fi
    mv "$tmp" "$2"
}

fetch_verified() {
    # $1 = name, $2 = url, $3 = expected sha256, $4 = tarball path
    if [ -f "$4" ] && [ "$(sha256_of "$4")" = "$3" ]; then
        echo "fetch-native-deps: $1 tarball already verified, skipping download"
        return 0
    fi
    echo "fetch-native-deps: downloading $1 from $2"
    download "$2" "$4"
    actual=$(sha256_of "$4")
    if [ "$actual" != "$3" ]; then
        echo "fetch-native-deps: SHA-256 mismatch for $1" >&2
        echo "  expected: $3" >&2
        echo "  actual:   $actual" >&2
        rm -f "$4"
        exit 1
    fi
    echo "fetch-native-deps: $1 SHA-256 OK ($3)"
}

# --- libtorrent (full source) -------------------------------------------
LIBTORRENT_TARBALL="$DOWNLOADS/libtorrent-rasterbar-$LIBTORRENT_VERSION.tar.gz"
LIBTORRENT_DIR="$DEST/libtorrent-rasterbar-$LIBTORRENT_VERSION"
fetch_verified "libtorrent $LIBTORRENT_VERSION" \
    "$LIBTORRENT_URL" "$LIBTORRENT_SHA256" "$LIBTORRENT_TARBALL"
if [ -f "$LIBTORRENT_DIR/.torra-stamp" ] \
        && grep -qx "$LIBTORRENT_SHA256" "$LIBTORRENT_DIR/.torra-stamp" \
        && [ -f "$LIBTORRENT_DIR/CMakeLists.txt" ]; then
    echo "fetch-native-deps: libtorrent already extracted in $LIBTORRENT_DIR"
else
    echo "fetch-native-deps: extracting libtorrent to $LIBTORRENT_DIR"
    rm -rf "$LIBTORRENT_DIR"
    tar -xzf "$LIBTORRENT_TARBALL" -C "$DEST"
    if [ ! -f "$LIBTORRENT_DIR/CMakeLists.txt" ]; then
        echo "fetch-native-deps: extracted libtorrent has no CMakeLists.txt" >&2
        exit 1
    fi
    printf '%s\n' "$LIBTORRENT_SHA256" > "$LIBTORRENT_DIR/.torra-stamp"
fi

# --- Boost (headers only) ------------------------------------------------
BOOST_TARBALL="$DOWNLOADS/boost_$BOOST_UNDERSCORE.tar.gz"
BOOST_DIR="$DEST/boost_$BOOST_UNDERSCORE"
fetch_verified "Boost $BOOST_VERSION" \
    "$BOOST_URL" "$BOOST_SHA256" "$BOOST_TARBALL"
if [ -f "$BOOST_DIR/.torra-stamp" ] \
        && grep -qx "$BOOST_SHA256" "$BOOST_DIR/.torra-stamp" \
        && [ -f "$BOOST_DIR/boost/version.hpp" ]; then
    echo "fetch-native-deps: Boost headers already extracted in $BOOST_DIR"
else
    echo "fetch-native-deps: extracting Boost headers to $BOOST_DIR/boost"
    rm -rf "$BOOST_DIR"
    # libtorrent >= 1.69 only needs Boost headers; skip the rest of the
    # ~190 MB tarball's payload (libs/, tools/, docs/).
    tar -xzf "$BOOST_TARBALL" -C "$DEST" "boost_$BOOST_UNDERSCORE/boost"
    if [ ! -f "$BOOST_DIR/boost/version.hpp" ]; then
        echo "fetch-native-deps: extracted Boost has no boost/version.hpp" >&2
        exit 1
    fi
    printf '%s\n' "$BOOST_SHA256" > "$BOOST_DIR/.torra-stamp"
fi

echo "fetch-native-deps: ready in $DEST"
echo "  TORRA_LIBTORRENT_SOURCE_DIR=$LIBTORRENT_DIR"
echo "  TORRA_BOOST_SOURCE_DIR=$BOOST_DIR"
