package app.torra.android;

import android.content.Intent;
import android.net.Uri;

import java.util.Locale;

/**
 * One playback request, normalized from every entry point that can open
 * the native player:
 *
 * <ul>
 *   <li>Intent extras from the catalog WebView JS bridge or adb:
 *       {@code stream_url}, {@code title}, {@code magnet_uri}.</li>
 *   <li>Deep link {@code torra://play?url=<encoded stream url>&title=...}
 *       (optional {@code magnet=<encoded magnet uri>} alongside).</li>
 *   <li>Deep link {@code torra://magnet?uri=<encoded magnet uri>}.</li>
 *   <li>A raw {@code magnet:?xt=...} VIEW intent.</li>
 *   <li>A raw {@code http(s)://}, {@code content://} or {@code file://}
 *       VIEW intent.</li>
 * </ul>
 *
 * <p>A request is directly <em>playable</em> when it carries a stream URL
 * in a scheme ExoPlayer can open. A magnet URI alone goes to
 * {@link PlaybackService}, which resolves it through the native torrent
 * engine / local range bridge into a stream URL when libtorra_jni.so is
 * in the build; without the native library the player says so honestly
 * instead of failing silently (see README).
 */
final class PlaybackRequest {

    static final String EXTRA_STREAM_URL = "stream_url";
    static final String EXTRA_TITLE = "title";
    static final String EXTRA_MAGNET_URI = "magnet_uri";

    /** Upper bound accepted from deep links / the JS bridge. */
    static final int MAX_URL_LENGTH = 8192;

    final String streamUrl;
    final String title;
    final String magnetUri;

    PlaybackRequest(String streamUrl, String title, String magnetUri) {
        this.streamUrl = clean(streamUrl);
        this.title = clean(title);
        this.magnetUri = clean(magnetUri);
    }

    static PlaybackRequest fromIntent(Intent intent) {
        if (intent == null) {
            return new PlaybackRequest(null, null, null);
        }
        String streamUrl = intent.getStringExtra(EXTRA_STREAM_URL);
        String title = intent.getStringExtra(EXTRA_TITLE);
        String magnetUri = intent.getStringExtra(EXTRA_MAGNET_URI);

        Uri data = intent.getData();
        if (data != null) {
            String scheme = lower(data.getScheme());
            if ("torra".equals(scheme)) {
                String host = lower(data.getHost());
                if ("play".equals(host)) {
                    if (streamUrl == null) {
                        streamUrl = firstParam(data, "url", "stream_url", "stream");
                    }
                    if (magnetUri == null) {
                        magnetUri = firstParam(data, "magnet", "magnet_uri", "uri");
                    }
                } else if ("magnet".equals(host)) {
                    if (magnetUri == null) {
                        magnetUri = firstParam(data, "uri", "magnet", "magnet_uri", "url");
                    }
                }
                if (title == null) {
                    title = data.getQueryParameter("title");
                }
            } else if ("magnet".equals(scheme)) {
                if (magnetUri == null) {
                    magnetUri = data.toString();
                }
                if (title == null) {
                    title = data.getQueryParameter("dn");
                }
            } else if (isPlayableScheme(scheme)) {
                if (streamUrl == null) {
                    streamUrl = data.toString();
                }
            }
        }

        if (title == null && magnetUri != null) {
            title = Uri.parse(magnetUri).getQueryParameter("dn");
        }
        if (title == null && streamUrl != null) {
            title = Uri.parse(streamUrl).getLastPathSegment();
        }
        return new PlaybackRequest(streamUrl, title, magnetUri);
    }

    /** True when ExoPlayer can open {@link #streamUrl} as-is. */
    boolean hasPlayableStream() {
        return streamUrl != null && isPlayableScheme(lower(Uri.parse(streamUrl).getScheme()));
    }

    boolean hasMagnet() {
        return magnetUri != null && lower(magnetUri).startsWith("magnet:");
    }

    boolean isEmpty() {
        return streamUrl == null && magnetUri == null;
    }

    /** Identity used to avoid restarting the same item on reconnect. */
    String key() {
        return String.valueOf(streamUrl) + "\n" + String.valueOf(magnetUri)
                + "\n" + String.valueOf(title);
    }

    static boolean isPlayableScheme(String scheme) {
        return "http".equals(scheme) || "https".equals(scheme)
                || "content".equals(scheme) || "file".equals(scheme);
    }

    /** True for {@code torra://...} and {@code magnet:...} links. */
    static boolean isPlayerLink(Uri uri) {
        if (uri == null) {
            return false;
        }
        String scheme = lower(uri.getScheme());
        return "torra".equals(scheme) || "magnet".equals(scheme);
    }

    private static String firstParam(Uri uri, String... names) {
        for (String name : names) {
            String value = uri.getQueryParameter(name);
            if (value != null && !value.trim().isEmpty()) {
                return value;
            }
        }
        return null;
    }

    private static String clean(String value) {
        if (value == null) {
            return null;
        }
        String trimmed = value.trim();
        if (trimmed.isEmpty() || trimmed.length() > MAX_URL_LENGTH) {
            return null;
        }
        return trimmed;
    }

    private static String lower(String value) {
        return value == null ? null : value.toLowerCase(Locale.ROOT);
    }
}
