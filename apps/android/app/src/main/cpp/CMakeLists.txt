# Torra Android native torrent engine: JNI bridge (torra_jni.cpp)
# statically linking libtorrent-rasterbar, producing one
# libtorra_jni.so per ABI (arm64-v8a, armeabi-v7a, x86_64).
#
# This file is only wired into the Gradle build when
# TORRA_BUILD_LIBTORRENT=on (see app/build.gradle); the default/CI
# build never invokes CMake or the NDK. Sources are the pinned,
# checksum-verified trees fetched by scripts/fetch-native-deps.sh
# into apps/android/.native-deps/ (pins: native-deps.properties).
#
# It also configures on a desktop host (no Android toolchain) so the
# bridge can be compile-checked against the real libtorrent headers
# without an NDK: pass -DTORRA_LIBTORRENT_SOURCE_DIR=... and
# -DTORRA_BOOST_SOURCE_DIR=... and build target torra_jni.
cmake_minimum_required(VERSION 3.22)
project(torra_jni CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release)
endif()

# Default source locations: apps/android/.native-deps/<pinned trees>.
# app/build.gradle passes explicit paths derived from
# native-deps.properties; the defaults here mirror the current pins
# for manual CMake use and must be bumped together with that file.
get_filename_component(TORRA_ANDROID_DIR
    "${CMAKE_CURRENT_SOURCE_DIR}/../../../.." ABSOLUTE)
set(TORRA_LIBTORRENT_SOURCE_DIR
    "${TORRA_ANDROID_DIR}/.native-deps/libtorrent-rasterbar-2.0.16"
    CACHE PATH "Extracted libtorrent-rasterbar source tree")
set(TORRA_BOOST_SOURCE_DIR
    "${TORRA_ANDROID_DIR}/.native-deps/boost_1_89_0"
    CACHE PATH "Extracted Boost tree (headers under boost/)")

if(NOT EXISTS "${TORRA_LIBTORRENT_SOURCE_DIR}/CMakeLists.txt")
    message(FATAL_ERROR
        "libtorrent source not found at ${TORRA_LIBTORRENT_SOURCE_DIR}. "
        "Run apps/android/scripts/fetch-native-deps.sh first "
        "(pinned version + SHA-256 in native-deps.properties).")
endif()
if(NOT EXISTS "${TORRA_BOOST_SOURCE_DIR}/boost/version.hpp")
    message(FATAL_ERROR
        "Boost headers not found at ${TORRA_BOOST_SOURCE_DIR}/boost. "
        "Run apps/android/scripts/fetch-native-deps.sh first "
        "(pinned version + SHA-256 in native-deps.properties).")
endif()

# --- libtorrent configuration -------------------------------------------
# Static: one self-contained libtorra_jni.so per ABI, no separate
# libtorrent .so to package or version-match at runtime. PIC is
# required to link the static archive into the shared JNI library
# (the Android toolchain defaults to it; desktop hosts do not).
set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
# Streaming is the whole point (piece deadlines); DHT + protocol
# encryption stay on so magnet-only swarms are reachable. I2P, logging
# and mutable torrents are dead weight on a phone.
set(dht ON CACHE BOOL "" FORCE)
set(encryption ON CACHE BOOL "" FORCE)
set(streaming ON CACHE BOOL "" FORCE)
set(exceptions ON CACHE BOOL "" FORCE)
set(i2p OFF CACHE BOOL "" FORCE)
set(logging OFF CACHE BOOL "" FORCE)
set(mutable-torrents OFF CACHE BOOL "" FORCE)
set(deprecated-functions OFF CACHE BOOL "" FORCE)
set(build_tests OFF CACHE BOOL "" FORCE)
set(build_examples OFF CACHE BOOL "" FORCE)
set(build_tools OFF CACHE BOOL "" FORCE)
set(python-bindings OFF CACHE BOOL "" FORCE)
# No OpenSSL/GnuTLS cross-build: protocol encryption uses libtorrent's
# built-in implementation, but HTTPS trackers / SSL torrents will not
# work in this build. Disabling the find keeps host and Android builds
# identical instead of silently picking up a host OpenSSL.
set(CMAKE_DISABLE_FIND_PACKAGE_OpenSSL TRUE)
set(CMAKE_DISABLE_FIND_PACKAGE_GnuTLS TRUE)
set(CMAKE_DISABLE_FIND_PACKAGE_LibGcrypt TRUE)

# Boost headers only (libtorrent >= 1.69 needs no compiled Boost libs).
# Point FindBoost at the fetched tree and nowhere else.
set(BOOST_ROOT "${TORRA_BOOST_SOURCE_DIR}")
set(Boost_ROOT "${TORRA_BOOST_SOURCE_DIR}")
set(Boost_NO_SYSTEM_PATHS ON)
set(Boost_NO_BOOST_CMAKE ON)
set(Boost_USE_STATIC_LIBS ON)

add_subdirectory("${TORRA_LIBTORRENT_SOURCE_DIR}"
    "${CMAKE_CURRENT_BINARY_DIR}/libtorrent" EXCLUDE_FROM_ALL)

# --- JNI bridge ----------------------------------------------------------
add_library(torra_jni SHARED torra_jni.cpp)
target_link_libraries(torra_jni PRIVATE torrent-rasterbar)
target_compile_options(torra_jni PRIVATE -Wall -Wextra)

if(ANDROID)
    # jni.h comes from the NDK sysroot; log is the Android logger.
    find_library(TORRA_LOG_LIB log)
    target_link_libraries(torra_jni PRIVATE ${TORRA_LOG_LIB})
else()
    # Desktop compile-check path (not shipped).
    find_package(JNI REQUIRED)
    target_include_directories(torra_jni PRIVATE ${JNI_INCLUDE_DIRS})
endif()
