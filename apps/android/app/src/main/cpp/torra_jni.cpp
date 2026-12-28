// Torra Android JNI bridge over libtorrent-rasterbar.
//
// One native Engine per TorrentEngine Java object: a libtorrent
// session plus at most one torrent handle (the title being played).
// The Java side (TorrentEngine.java) owns scheduling policy -- which
// pieces get deadlines/priorities, mirroring torrent_player/
// scheduler.py -- and this bridge only exposes the primitives:
// session create/stop, add magnet, metadata/file info, piece
// deadline+priority, have-piece, and a blocking read-piece.
//
// read_piece in libtorrent's C++ API is asynchronous: the data comes
// back as a read_piece_alert. nativeReadPiece turns that into the
// blocking call the range bridge wants, serialized on alert_mutex so
// concurrent range requests cannot steal each other's alerts. Alerts
// for other pieces (e.g. a late answer to a timed-out read) are
// discarded; the data is still on disk and a fresh read re-posts it.
//
// Errors are reported by throwing java.io.IOException /
// IllegalStateException with the libtorrent message; a read timeout
// is not an error and returns null so the caller can re-demand and
// retry. No Java object construction happens here beyond String and
// byte[] -- metadata is exposed as primitives and assembled in Java.
#include <jni.h>

#include <atomic>
#include <chrono>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

#include "libtorrent/add_torrent_params.hpp"
#include "libtorrent/alert.hpp"
#include "libtorrent/alert_types.hpp"
#include "libtorrent/download_priority.hpp"
#include "libtorrent/error_code.hpp"
#include "libtorrent/file_storage.hpp"
#include "libtorrent/magnet_uri.hpp"
#include "libtorrent/session.hpp"
#include "libtorrent/settings_pack.hpp"
#include "libtorrent/torrent_flags.hpp"
#include "libtorrent/torrent_handle.hpp"
#include "libtorrent/torrent_info.hpp"
#include "libtorrent/torrent_status.hpp"
#include "libtorrent/version.hpp"

namespace lt = libtorrent;

namespace {

struct Engine {
    explicit Engine(lt::settings_pack pack) : session(std::move(pack)) {}

    lt::session session;
    lt::torrent_handle handle;
    std::string save_path;
    // Serializes alert consumption (read_piece). Other handle calls
    // are internally thread-safe in libtorrent.
    std::mutex alert_mutex;
    std::atomic<bool> stopping{false};
};

Engine* from_handle(jlong handle) {
    return reinterpret_cast<Engine*>(static_cast<intptr_t>(handle));
}

void throw_exception(JNIEnv* env, const char* class_name,
                     const std::string& message) {
    jclass cls = env->FindClass(class_name);
    if (cls != nullptr) {
        env->ThrowNew(cls, message.c_str());
        env->DeleteLocalRef(cls);
    }
}

void throw_io(JNIEnv* env, const std::string& message) {
    throw_exception(env, "java/io/IOException", message);
}

void throw_illegal_state(JNIEnv* env, const std::string& message) {
    throw_exception(env, "java/lang/IllegalStateException", message);
}

// RAII for GetStringUTFChars.
struct UtfChars {
    UtfChars(JNIEnv* env, jstring value) : env_(env), value_(value) {
        chars_ = value != nullptr ? env->GetStringUTFChars(value, nullptr)
                                  : nullptr;
    }
    ~UtfChars() {
        if (chars_ != nullptr) {
            env_->ReleaseStringUTFChars(value_, chars_);
        }
    }
    UtfChars(const UtfChars&) = delete;
    UtfChars& operator=(const UtfChars&) = delete;
    const char* get() const { return chars_; }

private:
    JNIEnv* env_;
    jstring value_;
    const char* chars_ = nullptr;
};

Engine* require_engine(JNIEnv* env, jlong handle) {
    Engine* engine = from_handle(handle);
    if (engine == nullptr) {
        throw_illegal_state(env, "torrent engine is closed");
    }
    return engine;
}

bool require_torrent(JNIEnv* env, Engine* engine) {
    if (!engine->handle.is_valid()) {
        throw_illegal_state(env, "no torrent added to this engine yet");
        return false;
    }
    return true;
}

// Metadata snapshot, or nullptr (with no exception) while the magnet
// metadata has not arrived yet.
std::shared_ptr<const lt::torrent_info> metadata(Engine* engine) {
    if (!engine->handle.is_valid()) {
        return nullptr;
    }
    if (!engine->handle.status(lt::torrent_handle::query_name)
             .has_metadata) {
        return nullptr;
    }
    return engine->handle.torrent_file();
}

}  // namespace

extern "C" {

JNIEXPORT jstring JNICALL
Java_app_torra_android_TorrentEngine_nativeLibtorrentVersion(
        JNIEnv* env, jclass /*clazz*/) {
    return env->NewStringUTF(LIBTORRENT_VERSION);
}

JNIEXPORT jlong JNICALL
Java_app_torra_android_TorrentEngine_nativeCreate(
        JNIEnv* env, jclass /*clazz*/, jstring save_path) {
    UtfChars path(env, save_path);
    if (path.get() == nullptr || path.get()[0] == '\0') {
        throw_io(env, "save path is empty");
        return 0;
    }
    try {
        lt::settings_pack pack;
        pack.set_str(lt::settings_pack::user_agent, "Torra/0.2");
        pack.set_str(lt::settings_pack::listen_interfaces, "0.0.0.0:6881");
        // Only the categories this bridge consumes: storage carries
        // read_piece_alert; error/status keep failures observable.
        pack.set_int(lt::settings_pack::alert_mask,
                     lt::alert_category::error
                         | lt::alert_category::storage
                         | lt::alert_category::status);
        auto engine = std::make_unique<Engine>(std::move(pack));
        engine->save_path = path.get();
        return static_cast<jlong>(
            reinterpret_cast<intptr_t>(engine.release()));
    } catch (const std::exception& e) {
        throw_io(env, std::string("could not create torrent session: ")
                          + e.what());
        return 0;
    }
}

JNIEXPORT void JNICALL
Java_app_torra_android_TorrentEngine_nativeAddMagnet(
        JNIEnv* env, jclass /*clazz*/, jlong handle, jstring magnet_uri) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr) {
        return;
    }
    UtfChars magnet(env, magnet_uri);
    if (magnet.get() == nullptr) {
        throw_io(env, "magnet URI is empty");
        return;
    }
    try {
        lt::error_code ec;
        lt::add_torrent_params params =
            lt::parse_magnet_uri(magnet.get(), ec);
        if (ec) {
            throw_io(env, std::string("invalid magnet URI: ")
                              + ec.message());
            return;
        }
        params.save_path = engine->save_path;
        // Sequential download matches the Python adapter; explicit
        // piece deadlines from the Java scheduler refine it.
        params.flags |= lt::torrent_flags::sequential_download;
        lt::torrent_handle torrent =
            engine->session.add_torrent(params, ec);
        if (ec) {
            throw_io(env, std::string("could not add torrent: ")
                              + ec.message());
            return;
        }
        if (engine->handle.is_valid()) {
            engine->session.remove_torrent(engine->handle);
        }
        engine->handle = torrent;
    } catch (const std::exception& e) {
        throw_io(env, std::string("could not add magnet: ") + e.what());
    }
}

JNIEXPORT jboolean JNICALL
Java_app_torra_android_TorrentEngine_nativeHasMetadata(
        JNIEnv* env, jclass /*clazz*/, jlong handle) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr || !engine->handle.is_valid()) {
        return JNI_FALSE;
    }
    try {
        return engine->handle.status(lt::torrent_handle::query_name)
                       .has_metadata
                   ? JNI_TRUE
                   : JNI_FALSE;
    } catch (const std::exception& e) {
        throw_io(env, std::string("metadata query failed: ") + e.what());
        return JNI_FALSE;
    }
}

JNIEXPORT jstring JNICALL
Java_app_torra_android_TorrentEngine_nativeTorrentName(
        JNIEnv* env, jclass /*clazz*/, jlong handle) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr) {
        return nullptr;
    }
    auto info = metadata(engine);
    if (!info) {
        return nullptr;
    }
    return env->NewStringUTF(info->name().c_str());
}

JNIEXPORT jint JNICALL
Java_app_torra_android_TorrentEngine_nativePieceLength(
        JNIEnv* env, jclass /*clazz*/, jlong handle) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr) {
        return -1;
    }
    auto info = metadata(engine);
    return info ? static_cast<jint>(info->piece_length()) : -1;
}

JNIEXPORT jint JNICALL
Java_app_torra_android_TorrentEngine_nativePieceCount(
        JNIEnv* env, jclass /*clazz*/, jlong handle) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr) {
        return -1;
    }
    auto info = metadata(engine);
    return info ? static_cast<jint>(info->num_pieces()) : -1;
}

JNIEXPORT jlong JNICALL
Java_app_torra_android_TorrentEngine_nativeTotalSize(
        JNIEnv* env, jclass /*clazz*/, jlong handle) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr) {
        return -1;
    }
    auto info = metadata(engine);
    return info ? static_cast<jlong>(info->total_size()) : -1;
}

JNIEXPORT jint JNICALL
Java_app_torra_android_TorrentEngine_nativeFileCount(
        JNIEnv* env, jclass /*clazz*/, jlong handle) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr) {
        return -1;
    }
    auto info = metadata(engine);
    return info ? static_cast<jint>(info->num_files()) : -1;
}

JNIEXPORT jstring JNICALL
Java_app_torra_android_TorrentEngine_nativeFilePath(
        JNIEnv* env, jclass /*clazz*/, jlong handle, jint index) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr) {
        return nullptr;
    }
    auto info = metadata(engine);
    if (!info || index < 0 || index >= info->num_files()) {
        return nullptr;
    }
    std::string path =
        info->files().file_path(lt::file_index_t{index});
    return env->NewStringUTF(path.c_str());
}

JNIEXPORT jlong JNICALL
Java_app_torra_android_TorrentEngine_nativeFileSize(
        JNIEnv* env, jclass /*clazz*/, jlong handle, jint index) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr) {
        return -1;
    }
    auto info = metadata(engine);
    if (!info || index < 0 || index >= info->num_files()) {
        return -1;
    }
    return static_cast<jlong>(
        info->files().file_size(lt::file_index_t{index}));
}

JNIEXPORT jlong JNICALL
Java_app_torra_android_TorrentEngine_nativeFileOffset(
        JNIEnv* env, jclass /*clazz*/, jlong handle, jint index) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr) {
        return -1;
    }
    auto info = metadata(engine);
    if (!info || index < 0 || index >= info->num_files()) {
        return -1;
    }
    return static_cast<jlong>(
        info->files().file_offset(lt::file_index_t{index}));
}

JNIEXPORT void JNICALL
Java_app_torra_android_TorrentEngine_nativeSetFilePriority(
        JNIEnv* env, jclass /*clazz*/, jlong handle, jint index,
        jint priority) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr || !require_torrent(env, engine)) {
        return;
    }
    try {
        engine->handle.file_priority(
            lt::file_index_t{index},
            lt::download_priority_t{
                static_cast<std::uint8_t>(priority)});
    } catch (const std::exception& e) {
        throw_io(env, std::string("set file priority failed: ") + e.what());
    }
}

JNIEXPORT jboolean JNICALL
Java_app_torra_android_TorrentEngine_nativeHavePiece(
        JNIEnv* env, jclass /*clazz*/, jlong handle, jint piece) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr || !require_torrent(env, engine)) {
        return JNI_FALSE;
    }
    try {
        return engine->handle.have_piece(lt::piece_index_t{piece})
                   ? JNI_TRUE
                   : JNI_FALSE;
    } catch (const std::exception& e) {
        throw_io(env, std::string("have-piece query failed: ") + e.what());
        return JNI_FALSE;
    }
}

JNIEXPORT void JNICALL
Java_app_torra_android_TorrentEngine_nativeSetPieceDeadline(
        JNIEnv* env, jclass /*clazz*/, jlong handle, jint piece,
        jint deadline_ms) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr || !require_torrent(env, engine)) {
        return;
    }
    try {
        engine->handle.set_piece_deadline(lt::piece_index_t{piece},
                                          deadline_ms);
    } catch (const std::exception& e) {
        throw_io(env,
                 std::string("set piece deadline failed: ") + e.what());
    }
}

JNIEXPORT void JNICALL
Java_app_torra_android_TorrentEngine_nativeResetPieceDeadline(
        JNIEnv* env, jclass /*clazz*/, jlong handle, jint piece) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr || !require_torrent(env, engine)) {
        return;
    }
    try {
        engine->handle.reset_piece_deadline(lt::piece_index_t{piece});
    } catch (const std::exception& e) {
        throw_io(env,
                 std::string("reset piece deadline failed: ") + e.what());
    }
}

JNIEXPORT void JNICALL
Java_app_torra_android_TorrentEngine_nativeSetPiecePriority(
        JNIEnv* env, jclass /*clazz*/, jlong handle, jint piece,
        jint priority) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr || !require_torrent(env, engine)) {
        return;
    }
    try {
        engine->handle.piece_priority(
            lt::piece_index_t{piece},
            lt::download_priority_t{
                static_cast<std::uint8_t>(priority)});
    } catch (const std::exception& e) {
        throw_io(env,
                 std::string("set piece priority failed: ") + e.what());
    }
}

JNIEXPORT jint JNICALL
Java_app_torra_android_TorrentEngine_nativePiecePriority(
        JNIEnv* env, jclass /*clazz*/, jlong handle, jint piece) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr || !require_torrent(env, engine)) {
        return -1;
    }
    try {
        return static_cast<jint>(static_cast<std::uint8_t>(
            engine->handle.piece_priority(lt::piece_index_t{piece})));
    } catch (const std::exception& e) {
        throw_io(env,
                 std::string("piece priority query failed: ") + e.what());
        return -1;
    }
}

JNIEXPORT jbyteArray JNICALL
Java_app_torra_android_TorrentEngine_nativeReadPiece(
        JNIEnv* env, jclass /*clazz*/, jlong handle, jint piece,
        jint timeout_ms) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr || !require_torrent(env, engine)) {
        return nullptr;
    }
    if (timeout_ms <= 0) {
        throw_io(env, "read-piece timeout must be positive");
        return nullptr;
    }
    // Serialize: pop_alerts is destructive, so exactly one reader may
    // consume the queue at a time or alerts get stolen/discarded.
    std::lock_guard<std::mutex> lock(engine->alert_mutex);
    try {
        engine->handle.read_piece(lt::piece_index_t{piece});
        const auto deadline = std::chrono::steady_clock::now()
            + std::chrono::milliseconds(timeout_ms);
        while (!engine->stopping.load()) {
            const auto now = std::chrono::steady_clock::now();
            if (now >= deadline) {
                return nullptr;  // timeout: caller re-demands/retries
            }
            const auto remaining =
                std::chrono::duration_cast<std::chrono::milliseconds>(
                    deadline - now);
            lt::alert* pending = engine->session.wait_for_alert(
                std::min(remaining, std::chrono::milliseconds(250)));
            if (pending == nullptr) {
                continue;
            }
            std::vector<lt::alert*> alerts;
            engine->session.pop_alerts(&alerts);
            for (lt::alert* alert : alerts) {
                auto* read = lt::alert_cast<lt::read_piece_alert>(alert);
                if (read == nullptr
                    || static_cast<int>(read->piece) != piece) {
                    continue;  // stale/other alert: discard
                }
                if (read->error) {
                    throw_io(env, std::string("read piece ")
                                      + std::to_string(piece)
                                      + " failed: "
                                      + read->error.message());
                    return nullptr;
                }
                if (!read->buffer || read->size <= 0) {
                    throw_io(env, std::string("read piece ")
                                      + std::to_string(piece)
                                      + " returned no data");
                    return nullptr;
                }
                jbyteArray result = env->NewByteArray(read->size);
                if (result == nullptr) {
                    return nullptr;  // OutOfMemoryError already pending
                }
                env->SetByteArrayRegion(
                    result, 0, read->size,
                    reinterpret_cast<const jbyte*>(read->buffer.get()));
                return result;
            }
        }
        return nullptr;  // stopping
    } catch (const std::exception& e) {
        throw_io(env, std::string("read piece failed: ") + e.what());
        return nullptr;
    }
}

JNIEXPORT jint JNICALL
Java_app_torra_android_TorrentEngine_nativeDownloadRate(
        JNIEnv* env, jclass /*clazz*/, jlong handle) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr || !engine->handle.is_valid()) {
        return 0;
    }
    return static_cast<jint>(
        engine->handle.status(lt::torrent_handle::query_name)
            .download_rate);
}

JNIEXPORT jint JNICALL
Java_app_torra_android_TorrentEngine_nativeNumPeers(
        JNIEnv* env, jclass /*clazz*/, jlong handle) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr || !engine->handle.is_valid()) {
        return 0;
    }
    return static_cast<jint>(
        engine->handle.status(lt::torrent_handle::query_name).num_peers);
}

JNIEXPORT jint JNICALL
Java_app_torra_android_TorrentEngine_nativeProgressPpm(
        JNIEnv* env, jclass /*clazz*/, jlong handle) {
    Engine* engine = require_engine(env, handle);
    if (engine == nullptr || !engine->handle.is_valid()) {
        return 0;
    }
    return static_cast<jint>(
        engine->handle.status(lt::torrent_handle::query_name)
            .progress_ppm);
}

// Remove the torrent and destroy the session. The Java side must not
// call any other native method on this handle afterwards; in-flight
// read-piece calls are unblocked via the stopping flag first, but
// the caller still owns joining its reader threads before stop().
JNIEXPORT void JNICALL
Java_app_torra_android_TorrentEngine_nativeStop(
        JNIEnv* /*env*/, jclass /*clazz*/, jlong handle) {
    Engine* engine = from_handle(handle);
    if (engine == nullptr) {
        return;
    }
    engine->stopping.store(true);
    if (engine->handle.is_valid()) {
        // Keep downloaded data: it is the streaming cache in the
        // app cache dir, reaped by Android when space is needed.
        engine->session.remove_torrent(engine->handle);
    }
    delete engine;  // session destructor tears the session down
}

}  // extern "C"
