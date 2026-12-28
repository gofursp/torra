package app.torra.android;

import java.io.File;
import java.io.IOException;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;

/**
 * Java face of the native torrent engine (libtorrent via JNI,
 * {@code app/src/main/cpp/torra_jni.cpp}).
 *
 * <p>The native library {@code libtorra_jni.so} is only present in
 * builds made with {@code TORRA_BUILD_LIBTORRENT=on} (see
 * apps/android/README.md). The default/CI build ships without it, so
 * loading is best-effort: {@link #isNativeAvailable()} reports the
 * truth and every entry point fails with an honest message instead of
 * pretending a magnet can play.
 *
 * <p>Scheduling policy lives here, mirroring the Python core
 * ({@code torrent_player/scheduler.py}): pieces at the playhead get
 * hard deadlines, priority decays across a ~60 s buffer window, and
 * the container header/tail pieces are demanded first. The JNI layer
 * only exposes primitives (deadline/priority/have/read).
 *
 * <p>One engine holds one session and one torrent (the title being
 * played). Not thread-safe for lifecycle calls ({@link #addMagnet},
 * {@link #close}); {@link #demand} and {@link #readRange} may be
 * called from range-bridge threads while playback runs.
 */
public final class TorrentEngine implements AutoCloseable {

    private static final String LIBRARY_NAME = "torra_jni";

    private static final boolean NATIVE_AVAILABLE;
    private static final String NATIVE_LOAD_ERROR;

    static {
        boolean available;
        String error;
        try {
            System.loadLibrary(LIBRARY_NAME);
            available = true;
            error = null;
        } catch (UnsatisfiedLinkError | SecurityException e) {
            available = false;
            error = e.getMessage();
        }
        NATIVE_AVAILABLE = available;
        NATIVE_LOAD_ERROR = error;
    }

    /** True when libtorra_jni.so is present and loaded. */
    public static boolean isNativeAvailable() {
        return NATIVE_AVAILABLE;
    }

    /** Why the native library could not load, or null when it did. */
    public static String nativeLoadError() {
        return NATIVE_LOAD_ERROR;
    }

    /** libtorrent version string, or null when the library is absent. */
    public static String libtorrentVersion() {
        return NATIVE_AVAILABLE ? nativeLibtorrentVersion() : null;
    }

    // -- value types -------------------------------------------------------

    /** One file inside the torrent (metadata view). */
    public static final class TorrentFileInfo {
        public final int index;
        public final String path;
        public final long size;
        /** Byte offset of this file within the torrent payload. */
        public final long offset;

        TorrentFileInfo(int index, String path, long size, long offset) {
            this.index = index;
            this.path = path;
            this.size = size;
            this.offset = offset;
        }

        public String displayName() {
            int slash = Math.max(path.lastIndexOf('/'), path.lastIndexOf('\\'));
            return slash >= 0 ? path.substring(slash + 1) : path;
        }

        @Override
        public String toString() {
            return index + ": " + path + " (" + size + " bytes)";
        }
    }

    /** Torrent metadata, available once the magnet resolves. */
    public static final class Metadata {
        public final String name;
        public final int pieceLength;
        public final int pieceCount;
        public final long totalSize;
        public final List<TorrentFileInfo> files;

        Metadata(String name, int pieceLength, int pieceCount,
                 long totalSize, List<TorrentFileInfo> files) {
            this.name = name;
            this.pieceLength = pieceLength;
            this.pieceCount = pieceCount;
            this.totalSize = totalSize;
            this.files = Collections.unmodifiableList(files);
        }
    }

    private static final String[] VIDEO_EXTENSIONS = {
            ".mkv", ".mp4", ".m4v", ".webm", ".avi", ".mov", ".ts",
            ".m2ts", ".wmv", ".flv", ".mpg", ".mpeg",
    };

    /**
     * Pick the file to play: the largest video file, or the largest
     * file overall when nothing looks like video. Null for no files.
     */
    public static TorrentFileInfo choosePlayableFile(List<TorrentFileInfo> files) {
        TorrentFileInfo largestVideo = null;
        TorrentFileInfo largest = null;
        for (TorrentFileInfo file : files) {
            if (file.size <= 0) {
                continue;
            }
            if (largest == null || file.size > largest.size) {
                largest = file;
            }
            String lower = file.path.toLowerCase(Locale.ROOT);
            for (String ext : VIDEO_EXTENSIONS) {
                if (lower.endsWith(ext)) {
                    if (largestVideo == null || file.size > largestVideo.size) {
                        largestVideo = file;
                    }
                    break;
                }
            }
        }
        return largestVideo != null ? largestVideo : largest;
    }

    // -- engine state ------------------------------------------------------

    // Scheduler constants, mirroring torrent_player/scheduler.py.
    private static final long DEFAULT_BITRATE_BPS = 8_000_000L;
    private static final double TARGET_BUFFER_SECONDS = 60.0;
    private static final int PRIORITY_SKIP = 0;
    private static final int PRIORITY_DEFAULT = 4;
    private static final int PRIORITY_TOP = 7;

    private long nativeHandle;
    private Metadata metadata;
    private TorrentFileInfo selectedFile;
    private volatile boolean closed;

    // Single-piece read cache: range requests are mostly sequential,
    // so the last piece serves many chunks without another JNI read.
    private int cachedPiece = -1;
    private byte[] cachedPieceData;

    private TorrentEngine(long nativeHandle) {
        this.nativeHandle = nativeHandle;
    }

    /**
     * Create a session downloading into {@code saveDir} (created if
     * needed; use the app cache dir so Android can reap it).
     *
     * @throws IOException when the native library is absent or the
     *                     session cannot be created
     */
    public static TorrentEngine open(File saveDir) throws IOException {
        if (!NATIVE_AVAILABLE) {
            throw new IOException("native torrent engine is not in this build"
                    + (NATIVE_LOAD_ERROR == null ? ""
                            : " (" + NATIVE_LOAD_ERROR + ")")
                    + "; rebuild with TORRA_BUILD_LIBTORRENT=on");
        }
        if (saveDir == null) {
            throw new IOException("save directory is required");
        }
        if (!saveDir.isDirectory() && !saveDir.mkdirs()
                && !saveDir.isDirectory()) {
            throw new IOException("could not create save directory " + saveDir);
        }
        long handle = nativeCreate(saveDir.getAbsolutePath());
        if (handle == 0) {
            throw new IOException("could not create torrent session");
        }
        return new TorrentEngine(handle);
    }

    /** Add a magnet URI, replacing any torrent already in the session. */
    public void addMagnet(String magnetUri) throws IOException {
        ensureOpen();
        if (magnetUri == null
                || !magnetUri.toLowerCase(Locale.ROOT).startsWith("magnet:")) {
            throw new IOException("not a magnet URI");
        }
        metadata = null;
        selectedFile = null;
        synchronized (this) {
            cachedPiece = -1;
            cachedPieceData = null;
        }
        nativeAddMagnet(nativeHandle, magnetUri);
    }

    public boolean hasMetadata() throws IOException {
        ensureOpen();
        return nativeHasMetadata(nativeHandle);
    }

    /**
     * Block until magnet metadata arrives or the timeout passes.
     * Returns the metadata, or null on timeout (no reachable peers).
     */
    public Metadata awaitMetadata(long timeoutMs) throws IOException {
        ensureOpen();
        if (metadata != null) {
            return metadata;
        }
        long deadline = System.currentTimeMillis() + Math.max(0, timeoutMs);
        while (true) {
            if (closed) {
                throw new IOException("torrent engine closed while waiting"
                        + " for metadata");
            }
            if (nativeHasMetadata(nativeHandle)) {
                metadata = readMetadata();
                return metadata;
            }
            if (System.currentTimeMillis() >= deadline) {
                return null;
            }
            try {
                Thread.sleep(100);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                throw new IOException("interrupted waiting for metadata", e);
            }
        }
    }

    private Metadata readMetadata() throws IOException {
        int pieceLength = nativePieceLength(nativeHandle);
        int pieceCount = nativePieceCount(nativeHandle);
        int fileCount = nativeFileCount(nativeHandle);
        if (pieceLength <= 0 || pieceCount <= 0 || fileCount < 0) {
            throw new IOException("torrent metadata is incomplete");
        }
        List<TorrentFileInfo> files = new ArrayList<>(fileCount);
        for (int i = 0; i < fileCount; i++) {
            String path = nativeFilePath(nativeHandle, i);
            files.add(new TorrentFileInfo(
                    i,
                    path == null ? ("file-" + i) : path,
                    nativeFileSize(nativeHandle, i),
                    nativeFileOffset(nativeHandle, i)));
        }
        String name = nativeTorrentName(nativeHandle);
        return new Metadata(name == null ? "" : name, pieceLength,
                pieceCount, nativeTotalSize(nativeHandle), files);
    }

    /** Metadata after {@link #awaitMetadata}, or null before it. */
    public Metadata metadata() {
        return metadata;
    }

    /**
     * Select the file to stream. Other files are set to
     * do-not-download so bandwidth goes to the played file; the
     * header/tail pieces are demanded immediately.
     */
    public void selectFile(TorrentFileInfo file) throws IOException {
        ensureOpen();
        if (metadata == null) {
            throw new IllegalStateException("metadata not available yet");
        }
        if (file == null) {
            throw new IOException("no playable file in this torrent");
        }
        selectedFile = file;
        for (TorrentFileInfo other : metadata.files) {
            nativeSetFilePriority(nativeHandle, other.index,
                    other.index == file.index
                            ? PRIORITY_DEFAULT : PRIORITY_SKIP);
        }
        demand(0, Math.min(file.size - 1, metadata.pieceLength - 1L));
    }

    public TorrentFileInfo selectedFile() {
        return selectedFile;
    }

    // -- scheduling (mirror of torrent_player/scheduler.py) ----------------

    private int pieceForByte(long fileByte) {
        return (int) ((selectedFile.offset + fileByte) / metadata.pieceLength);
    }

    /**
     * Signal that file bytes {@code [start, end]} are wanted now
     * (playhead/seek). Applies the deadline plan: header/tail pieces
     * first, then the buffer window from {@code start} with priority
     * decaying 7 -&gt; 2 and deadlines from the assumed bitrate.
     * Pieces already downloaded are skipped.
     */
    public void demand(long start, long end) {
        if (closed || metadata == null || selectedFile == null
                || selectedFile.size <= 0) {
            return;
        }
        long playhead = Math.max(0, Math.min(start, selectedFile.size - 1));
        long windowBytes = (long) (DEFAULT_BITRATE_BPS / 8
                * TARGET_BUFFER_SECONDS);
        int startPiece = pieceForByte(playhead);
        int endPiece = Math.min(
                pieceForByte(Math.min(selectedFile.size - 1,
                        playhead + windowBytes)),
                metadata.pieceCount - 1);
        int headerPiece = pieceForByte(0);
        int tailPiece = pieceForByte(selectedFile.size - 1);

        demandPiece(headerPiece, PRIORITY_TOP, 0);
        if (tailPiece != headerPiece) {
            demandPiece(tailPiece, PRIORITY_TOP, 0);
        }
        int span = Math.max(1, endPiece - startPiece);
        long bytesPerSecond = Math.max(1, DEFAULT_BITRATE_BPS / 8);
        for (int piece = startPiece; piece <= endPiece; piece++) {
            long aheadBytes = (long) piece * metadata.pieceLength
                    - selectedFile.offset - playhead;
            int deadlineMs = (int) Math.max(0,
                    aheadBytes * 1000 / bytesPerSecond);
            int priority = PRIORITY_TOP
                    - (int) Math.round(5.0 * (piece - startPiece) / span);
            demandPiece(piece, Math.max(2, priority), deadlineMs);
        }
    }

    private void demandPiece(int piece, int priority, int deadlineMs) {
        if (piece < 0 || piece >= metadata.pieceCount) {
            return;
        }
        try {
            if (nativeHavePiece(nativeHandle, piece)) {
                return;
            }
            nativeSetPiecePriority(nativeHandle, piece, priority);
            nativeSetPieceDeadline(nativeHandle, piece, deadlineMs);
        } catch (IOException | IllegalStateException e) {
            // Best-effort scheduling: a failed deadline must not kill
            // the range request that triggered it; readRange will
            // surface real errors.
        }
    }

    /** Explicit piece deadline (ms from now); demand() is the usual path. */
    public void setPieceDeadline(int piece, int deadlineMs) throws IOException {
        ensureOpen();
        nativeSetPieceDeadline(nativeHandle, piece, deadlineMs);
    }

    public void resetPieceDeadline(int piece) throws IOException {
        ensureOpen();
        nativeResetPieceDeadline(nativeHandle, piece);
    }

    public void setPiecePriority(int piece, int priority) throws IOException {
        ensureOpen();
        nativeSetPiecePriority(nativeHandle, piece,
                Math.max(0, Math.min(PRIORITY_TOP, priority)));
    }

    public int piecePriority(int piece) throws IOException {
        ensureOpen();
        return nativePiecePriority(nativeHandle, piece);
    }

    // -- reading -----------------------------------------------------------

    public boolean havePiece(int piece) throws IOException {
        ensureOpen();
        return nativeHavePiece(nativeHandle, piece);
    }

    /**
     * Read file bytes {@code [start, end]} inclusive, blocking until
     * the covering pieces arrive or {@code timeoutMs} passes.
     * Returns fewer bytes only at end of file.
     */
    public byte[] readRange(long start, long end, long timeoutMs)
            throws IOException {
        ensureOpen();
        if (metadata == null || selectedFile == null) {
            throw new IllegalStateException("no file selected yet");
        }
        if (start < 0 || end < start || start >= selectedFile.size) {
            throw new IOException("read range out of bounds: "
                    + start + "-" + end + " of " + selectedFile.size);
        }
        long clampedEnd = Math.min(end, selectedFile.size - 1);
        int length = (int) (clampedEnd - start + 1);
        byte[] out = new byte[length];
        long deadline = System.currentTimeMillis() + Math.max(1, timeoutMs);
        int written = 0;
        long pos = start;
        while (pos <= clampedEnd) {
            int piece = pieceForByte(pos);
            byte[] pieceData = readPieceBlocking(piece, deadline);
            long pieceStartInFile = (long) piece * metadata.pieceLength
                    - selectedFile.offset;
            int from = (int) (pos - pieceStartInFile);
            int available = pieceData.length - from;
            if (available <= 0) {
                throw new IOException("short piece " + piece
                        + " at file offset " + pos);
            }
            int copy = (int) Math.min(available, clampedEnd - pos + 1);
            System.arraycopy(pieceData, from, out, written, copy);
            written += copy;
            pos += copy;
        }
        return out;
    }

    private byte[] readPieceBlocking(int piece, long deadlineMs)
            throws IOException {
        synchronized (this) {
            if (piece == cachedPiece && cachedPieceData != null) {
                return cachedPieceData;
            }
        }
        while (true) {
            if (closed) {
                throw new IOException("torrent engine closed while reading"
                        + " piece " + piece);
            }
            long remaining = deadlineMs - System.currentTimeMillis();
            if (remaining <= 0) {
                throw new IOException("timed out waiting for piece " + piece
                        + " (peers " + nativeNumPeers(nativeHandle)
                        + ", download " + nativeDownloadRate(nativeHandle)
                        + " B/s)");
            }
            if (nativeHavePiece(nativeHandle, piece)) {
                byte[] data = nativeReadPiece(nativeHandle, piece,
                        (int) Math.min(remaining, 30_000));
                if (data != null && data.length > 0) {
                    synchronized (this) {
                        cachedPiece = piece;
                        cachedPieceData = data;
                    }
                    return data;
                }
                // Native read timed out despite have-piece; retry
                // until the caller's deadline.
                continue;
            }
            // Not here yet: keep the deadline pressure on this piece.
            demandPiece(piece, PRIORITY_TOP, 0);
            try {
                Thread.sleep(100);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                throw new IOException("interrupted reading piece " + piece, e);
            }
        }
    }

    // -- status ------------------------------------------------------------

    public int downloadRateBytesPerSecond() {
        return closed ? 0 : nativeDownloadRate(nativeHandle);
    }

    public int numPeers() {
        return closed ? 0 : nativeNumPeers(nativeHandle);
    }

    /** Overall progress in parts per million (0..1_000_000). */
    public int progressPpm() {
        return closed ? 0 : nativeProgressPpm(nativeHandle);
    }

    // -- lifecycle ---------------------------------------------------------

    private void ensureOpen() {
        if (closed || nativeHandle == 0) {
            throw new IllegalStateException("torrent engine is closed");
        }
    }

    /**
     * Remove the torrent and destroy the session. Downloaded data
     * stays in the save directory (streaming cache). Idempotent.
     * Reader threads must be stopped first (the range bridge does
     * this); in-flight native reads are unblocked by the native
     * stopping flag but their Java callers may still be waiting.
     */
    @Override
    public void close() {
        long handle;
        synchronized (this) {
            if (closed) {
                return;
            }
            closed = true;
            handle = nativeHandle;
            nativeHandle = 0;
            cachedPiece = -1;
            cachedPieceData = null;
        }
        if (handle != 0) {
            nativeStop(handle);
        }
    }

    // -- native primitives (torra_jni.cpp) ---------------------------------

    private static native String nativeLibtorrentVersion();

    private static native long nativeCreate(String savePath) throws IOException;

    private static native void nativeAddMagnet(long handle, String magnetUri)
            throws IOException;

    private static native boolean nativeHasMetadata(long handle)
            throws IOException;

    private static native String nativeTorrentName(long handle);

    private static native int nativePieceLength(long handle);

    private static native int nativePieceCount(long handle);

    private static native long nativeTotalSize(long handle);

    private static native int nativeFileCount(long handle);

    private static native String nativeFilePath(long handle, int index);

    private static native long nativeFileSize(long handle, int index);

    private static native long nativeFileOffset(long handle, int index);

    private static native void nativeSetFilePriority(long handle, int index,
                                                     int priority)
            throws IOException;

    private static native boolean nativeHavePiece(long handle, int piece)
            throws IOException;

    private static native void nativeSetPieceDeadline(long handle, int piece,
                                                      int deadlineMs)
            throws IOException;

    private static native void nativeResetPieceDeadline(long handle, int piece)
            throws IOException;

    private static native void nativeSetPiecePriority(long handle, int piece,
                                                      int priority)
            throws IOException;

    private static native int nativePiecePriority(long handle, int piece)
            throws IOException;

    /** Piece bytes, or null on timeout. */
    private static native byte[] nativeReadPiece(long handle, int piece,
                                                 int timeoutMs)
            throws IOException;

    private static native int nativeDownloadRate(long handle);

    private static native int nativeNumPeers(long handle);

    private static native int nativeProgressPpm(long handle);

    private static native void nativeStop(long handle);
}
