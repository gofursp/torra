package app.torra.android;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.ThreadFactory;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Local HTTP range bridge: translates ExoPlayer range requests into
 * torrent piece demand. The player sees a slow local server, never an
 * error, while pieces are fetched. Android mirror of
 * {@code torrent_player/range_bridge.py}.
 *
 * <p>Binds {@code 127.0.0.1} on an ephemeral port and serves the one
 * selected torrent file at {@code /stream}. Cleartext HTTP to
 * 127.0.0.1 is the one exception in network_security_config.xml, so
 * ExoPlayer can open the bridge URL directly. Nothing is exposed off
 * the device.
 *
 * <p>Each connection is handled on its own daemon thread and closed
 * after the response ({@code Connection: close}); ExoPlayer reopens
 * per range, which also makes seeks trivially move the demand window.
 * Bodies stream in piece-sized chunks so playback starts as soon as
 * the first piece lands, not the whole range.
 */
public final class TorrentRangeBridge implements AutoCloseable {

    /** What the bridge needs from the torrent engine. */
    public interface PieceSource {
        long fileLength();

        int pieceLength();

        String contentType();

        /** Signal that file bytes [start, end] are wanted now. */
        void demand(long start, long end);

        /** Bytes [start, end] inclusive; blocks until pieces arrive. */
        byte[] readRange(long start, long end, long timeoutMs)
                throws IOException;
    }

    /** Adapt a {@link TorrentEngine} with a selected file. */
    public static PieceSource engineSource(final TorrentEngine engine) {
        return new PieceSource() {
            @Override
            public long fileLength() {
                TorrentEngine.TorrentFileInfo file = engine.selectedFile();
                return file == null ? 0 : file.size;
            }

            @Override
            public int pieceLength() {
                TorrentEngine.Metadata metadata = engine.metadata();
                return metadata == null ? 0 : metadata.pieceLength;
            }

            @Override
            public String contentType() {
                TorrentEngine.TorrentFileInfo file = engine.selectedFile();
                return contentTypeFor(file == null ? "" : file.path);
            }

            @Override
            public void demand(long start, long end) {
                engine.demand(start, end);
            }

            @Override
            public byte[] readRange(long start, long end, long timeoutMs)
                    throws IOException {
                return engine.readRange(start, end, timeoutMs);
            }
        };
    }

    static String contentTypeFor(String path) {
        String lower = path == null ? "" : path.toLowerCase(Locale.ROOT);
        if (lower.endsWith(".mkv")) {
            return "video/x-matroska";
        }
        if (lower.endsWith(".mp4") || lower.endsWith(".m4v")) {
            return "video/mp4";
        }
        if (lower.endsWith(".webm")) {
            return "video/webm";
        }
        if (lower.endsWith(".avi")) {
            return "video/x-msvideo";
        }
        if (lower.endsWith(".mov")) {
            return "video/quicktime";
        }
        if (lower.endsWith(".ts") || lower.endsWith(".m2ts")) {
            return "video/mp2t";
        }
        return "application/octet-stream";
    }

    /**
     * Parse a Range header against {@code length}, mirroring
     * {@code parse_range} in range_bridge.py. Returns inclusive
     * {@code [start, end]}, or null for a full-body request.
     *
     * @throws IllegalArgumentException for malformed/unsatisfiable ranges
     */
    static long[] parseRange(String header, long length) {
        if (header == null || header.trim().isEmpty()) {
            return null;
        }
        String value = header.trim();
        if (!value.startsWith("bytes=")) {
            throw new IllegalArgumentException("malformed Range header");
        }
        String spec = value.substring("bytes=".length()).trim();
        int dash = spec.indexOf('-');
        if (dash < 0) {
            throw new IllegalArgumentException("malformed Range header");
        }
        String startText = spec.substring(0, dash).trim();
        String endText = spec.substring(dash + 1).trim();
        // Multi-range requests are not served; ExoPlayer does not
        // send them, and a 416 makes it fall back to a single range.
        if (endText.contains(",")) {
            throw new IllegalArgumentException("multi-range not supported");
        }
        try {
            if (startText.isEmpty() && endText.isEmpty()) {
                throw new IllegalArgumentException("empty Range");
            }
            if (startText.isEmpty()) {
                // Suffix range: last N bytes.
                long suffix = Long.parseLong(endText);
                if (suffix == 0) {
                    throw new IllegalArgumentException("zero suffix range");
                }
                if (suffix < 0) {
                    throw new IllegalArgumentException("malformed Range header");
                }
                return new long[]{Math.max(0, length - suffix), length - 1};
            }
            long start = Long.parseLong(startText);
            long end = endText.isEmpty() ? length - 1 : Long.parseLong(endText);
            if (start < 0 || start >= length || end < start) {
                throw new IllegalArgumentException("range not satisfiable");
            }
            return new long[]{start, Math.min(end, length - 1)};
        } catch (NumberFormatException e) {
            throw new IllegalArgumentException("malformed Range header", e);
        }
    }

    private static final long READ_TIMEOUT_MS = 120_000;
    private static final int MAX_HEADER_BYTES = 64 * 1024;

    private final PieceSource source;
    private final ServerSocket serverSocket;
    private final ExecutorService connectionExecutor;
    private final Set<Socket> openSockets =
            Collections.newSetFromMap(new ConcurrentHashMap<>());
    private final AtomicBoolean stopped = new AtomicBoolean(false);
    private Thread acceptThread;

    public TorrentRangeBridge(PieceSource source) throws IOException {
        if (source == null) {
            throw new IOException("piece source is required");
        }
        this.source = source;
        this.serverSocket = new ServerSocket(
                0, 50, InetAddress.getByName("127.0.0.1"));
        ThreadFactory daemonFactory = runnable -> {
            Thread thread = new Thread(runnable, "torra-range-bridge");
            thread.setDaemon(true);
            return thread;
        };
        this.connectionExecutor = Executors.newCachedThreadPool(daemonFactory);
    }

    /** Stream URL for ExoPlayer, e.g. http://127.0.0.1:54321/stream */
    public String url() {
        return "http://127.0.0.1:" + serverSocket.getLocalPort() + "/stream";
    }

    /** Start accepting; returns the stream URL. Idempotent while running. */
    public synchronized String start() {
        if (stopped.get()) {
            throw new IllegalStateException("range bridge already stopped");
        }
        if (acceptThread == null) {
            acceptThread = new Thread(this::acceptLoop, "torra-range-accept");
            acceptThread.setDaemon(true);
            acceptThread.start();
        }
        return url();
    }

    private void acceptLoop() {
        while (!stopped.get()) {
            final Socket socket;
            try {
                socket = serverSocket.accept();
            } catch (IOException e) {
                // stop() closes the server socket; anything else is
                // transient for a loopback listener, keep accepting
                // unless we are shutting down.
                if (stopped.get() || serverSocket.isClosed()) {
                    return;
                }
                continue;
            }
            openSockets.add(socket);
            try {
                connectionExecutor.execute(() -> handle(socket));
            } catch (RuntimeException e) {
                openSockets.remove(socket);
                closeQuietly(socket);
                if (stopped.get()) {
                    return;
                }
            }
        }
    }

    private void handle(Socket socket) {
        try {
            socket.setTcpNoDelay(true);
            InputStream in = new BufferedInputStream(socket.getInputStream());
            OutputStream out =
                    new BufferedOutputStream(socket.getOutputStream());
            String headerBlock = readHeaderBlock(in);
            if (headerBlock == null) {
                return;
            }
            String[] lines = headerBlock.split("\r\n|\n");
            if (lines.length == 0) {
                return;
            }
            String[] requestLine = lines[0].trim().split("\\s+");
            if (requestLine.length < 2) {
                writeSimple(out, 400, "Bad Request");
                return;
            }
            String method = requestLine[0].toUpperCase(Locale.ROOT);
            String path = requestLine[1];
            int query = path.indexOf('?');
            if (query >= 0) {
                path = path.substring(0, query);
            }
            if (!"/stream".equals(path)) {
                writeSimple(out, 404, "Not Found");
                return;
            }
            if (!"GET".equals(method) && !"HEAD".equals(method)) {
                writeSimple(out, 405, "Method Not Allowed");
                return;
            }
            String rangeHeader = null;
            for (int i = 1; i < lines.length; i++) {
                int colon = lines[i].indexOf(':');
                if (colon > 0 && "range".equalsIgnoreCase(
                        lines[i].substring(0, colon).trim())) {
                    rangeHeader = lines[i].substring(colon + 1).trim();
                }
            }
            serve(out, "HEAD".equals(method), rangeHeader);
        } catch (IOException e) {
            // Player went away (seek/close) or a piece read timed
            // out: dropping the connection is the signal; ExoPlayer
            // retries with a fresh range request.
        } finally {
            openSockets.remove(socket);
            closeQuietly(socket);
        }
    }

    private void serve(OutputStream out, boolean headOnly, String rangeHeader)
            throws IOException {
        long length = source.fileLength();
        if (length <= 0) {
            writeSimple(out, 503, "Service Unavailable");
            return;
        }
        long[] range;
        try {
            range = parseRange(rangeHeader, length);
        } catch (IllegalArgumentException e) {
            StringBuilder headers = new StringBuilder();
            headers.append("HTTP/1.1 416 Range Not Satisfiable\r\n");
            headers.append("Content-Range: bytes */").append(length)
                    .append("\r\n");
            headers.append("Content-Length: 0\r\n");
            headers.append("Connection: close\r\n\r\n");
            out.write(headers.toString().getBytes(StandardCharsets.US_ASCII));
            out.flush();
            return;
        }
        long start = range == null ? 0 : range[0];
        long end = range == null ? length - 1 : range[1];

        // Demand before headers, exactly like range_bridge.py: the
        // seek target starts downloading while the player still
        // waits for the first byte.
        source.demand(start, end);

        StringBuilder headers = new StringBuilder();
        headers.append(range == null
                ? "HTTP/1.1 200 OK\r\n"
                : "HTTP/1.1 206 Partial Content\r\n");
        headers.append("Accept-Ranges: bytes\r\n");
        headers.append("Content-Type: ").append(source.contentType())
                .append("\r\n");
        headers.append("Content-Length: ").append(end - start + 1)
                .append("\r\n");
        if (range != null) {
            headers.append("Content-Range: bytes ")
                    .append(start).append('-').append(end)
                    .append('/').append(length).append("\r\n");
        }
        headers.append("Connection: close\r\n\r\n");
        out.write(headers.toString().getBytes(StandardCharsets.US_ASCII));
        out.flush();
        if (headOnly) {
            return;
        }

        // Stream in piece-sized chunks so playback starts as soon as
        // the first piece lands, not the whole range.
        long chunkSize = Math.max(1, source.pieceLength());
        long pos = start;
        while (pos <= end && !stopped.get()) {
            long chunkEnd = Math.min(end, pos + chunkSize - 1);
            byte[] data = source.readRange(pos, chunkEnd, READ_TIMEOUT_MS);
            if (data.length == 0) {
                break;
            }
            out.write(data);
            out.flush();
            pos += data.length;
        }
    }

    private void writeSimple(OutputStream out, int code, String reason)
            throws IOException {
        String response = "HTTP/1.1 " + code + " " + reason + "\r\n"
                + "Content-Length: 0\r\n"
                + "Connection: close\r\n\r\n";
        out.write(response.getBytes(StandardCharsets.US_ASCII));
        out.flush();
    }

    /** Read until the blank line ending the headers; null on EOF/oversize. */
    private String readHeaderBlock(InputStream in) throws IOException {
        ByteArrayOutputStream buffer = new ByteArrayOutputStream();
        int matched = 0;  // progress through "\r\n\r\n"
        int b;
        while ((b = in.read()) != -1) {
            buffer.write(b);
            if (buffer.size() > MAX_HEADER_BYTES) {
                return null;
            }
            if ((matched == 0 || matched == 2) && b == '\r') {
                matched++;
            } else if ((matched == 1 || matched == 3) && b == '\n') {
                matched++;
                if (matched == 4) {
                    return buffer.toString(StandardCharsets.US_ASCII.name());
                }
            } else if (b == '\n' && buffer.size() >= 2) {
                // Tolerate bare-LF header endings too.
                byte[] bytes = buffer.toByteArray();
                if (bytes[bytes.length - 2] == '\n') {
                    return buffer.toString(StandardCharsets.US_ASCII.name());
                }
                matched = 0;
            } else {
                matched = b == '\r' ? 1 : 0;
            }
        }
        return buffer.size() == 0 ? null
                : buffer.toString(StandardCharsets.US_ASCII.name());
    }

    /** Stop serving and drop open connections. Idempotent. */
    @Override
    public void close() {
        if (!stopped.compareAndSet(false, true)) {
            return;
        }
        closeQuietly(serverSocket);
        for (Socket socket : openSockets) {
            closeQuietly(socket);
        }
        openSockets.clear();
        connectionExecutor.shutdownNow();
        Thread thread = acceptThread;
        if (thread != null && thread != Thread.currentThread()) {
            try {
                thread.join(2000);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
        }
    }

    private static void closeQuietly(Socket socket) {
        try {
            socket.close();
        } catch (IOException ignored) {
            // Already closed by the peer or by stop().
        }
    }

    private static void closeQuietly(ServerSocket socket) {
        try {
            socket.close();
        } catch (IOException ignored) {
            // Already closed.
        }
    }
}
