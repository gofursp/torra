package app.torra.android;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import java.util.Locale;

/**
 * Torra Android catalog shell.
 *
 * <p>Shows the local Torra web UI in a full-screen WebView. The UI is
 * served by Torra itself (default {@link BuildConfig#TORRA_UI_URL},
 * which points at the host machine from the emulator); override it per
 * launch with the {@code torra_ui_url} intent extra, e.g.
 * {@code adb shell am start -n app.torra.android/.MainActivity
 * --es torra_ui_url http://127.0.0.1:8765/} after
 * {@code adb reverse tcp:8765 tcp:8765} on a real device.
 *
 * <p>Playback is native, not in the WebView: the catalog hands a stream
 * to {@link PlayerActivity} (Media3 ExoPlayer in {@link PlaybackService})
 * through the {@code TorraNative} JS bridge below, and
 * {@code torra://play?...} / {@code magnet:} links tapped in the WebView
 * — or delivered to this activity directly — are forwarded to the same
 * player. See apps/android/README.md for the bridge contract.
 */
public class MainActivity extends Activity {

    private static final String TAG = "TorraMain";
    private static final String EXTRA_UI_URL = "torra_ui_url";

    private final Handler mainHandler = new Handler(Looper.getMainLooper());

    private WebView webView;
    /** Host of the configured catalog UI; the JS bridge trusts only it. */
    private String catalogHost;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        // A player deep link / stream extra delivered here goes straight
        // to the native player instead of loading the catalog first.
        if (forwardToPlayerIfNeeded(getIntent())) {
            finish();
            return;
        }

        setContentView(R.layout.activity_main);
        webView = findViewById(R.id.web_view);
        catalogHost = hostOf(uiUrl());

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        // Video in the web UI should start without an extra tap.
        settings.setMediaPlaybackRequiresUserGesture(false);

        webView.addJavascriptInterface(new NativeBridge(), "TorraNative");
        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                String scheme = uri.getScheme();
                if (PlaybackRequest.isPlayerLink(uri)) {
                    // torra://play?... and magnet:... open natively.
                    openPlayer(uri, null, null, null);
                    return true;
                }
                if ("http".equals(scheme) || "https".equals(scheme)) {
                    return false; // keep web navigation inside the shell
                }
                // tel:, intent:, ... -> hand off to the system.
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, uri));
                } catch (ActivityNotFoundException ignored) {
                    // No app can handle it; stay in the shell.
                }
                return true;
            }
        });

        if (savedInstanceState == null || webView.restoreState(savedInstanceState) == null) {
            webView.loadUrl(uiUrl());
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        if (forwardToPlayerIfNeeded(intent)) {
            return;
        }
        String extra = intent.getStringExtra(EXTRA_UI_URL);
        if (extra != null && !extra.isEmpty() && webView != null) {
            catalogHost = hostOf(extra);
            webView.loadUrl(extra);
        }
    }

    /**
     * Forwards {@code torra://}/{@code magnet:} data and
     * {@code stream_url}/{@code magnet_uri} extras to PlayerActivity.
     *
     * @return true when the intent was a playback request
     */
    private boolean forwardToPlayerIfNeeded(Intent intent) {
        if (intent == null) {
            return false;
        }
        boolean hasPlayerData = PlaybackRequest.isPlayerLink(intent.getData());
        boolean hasPlayerExtra =
                intent.hasExtra(PlaybackRequest.EXTRA_STREAM_URL)
                        || intent.hasExtra(PlaybackRequest.EXTRA_MAGNET_URI);
        if (!hasPlayerData && !hasPlayerExtra) {
            return false;
        }
        Intent playerIntent = new Intent(this, PlayerActivity.class);
        if (intent.getData() != null) {
            playerIntent.setData(intent.getData());
        }
        playerIntent.putExtras(intent);
        startActivity(playerIntent);
        return true;
    }

    private void openPlayer(Uri data, String streamUrl, String title, String magnetUri) {
        Intent intent = new Intent(this, PlayerActivity.class);
        if (data != null) {
            intent.setData(data);
        }
        if (streamUrl != null) {
            intent.putExtra(PlaybackRequest.EXTRA_STREAM_URL, streamUrl);
        }
        if (title != null) {
            intent.putExtra(PlaybackRequest.EXTRA_TITLE, title);
        }
        if (magnetUri != null) {
            intent.putExtra(PlaybackRequest.EXTRA_MAGNET_URI, magnetUri);
        }
        startActivity(intent);
    }

    private String uiUrl() {
        Intent intent = getIntent();
        String extra = intent != null ? intent.getStringExtra(EXTRA_UI_URL) : null;
        if (extra != null && !extra.isEmpty()) {
            return extra;
        }
        return BuildConfig.TORRA_UI_URL;
    }

    private static String hostOf(String url) {
        String host = url == null ? null : Uri.parse(url).getHost();
        return host == null ? null : host.toLowerCase(Locale.ROOT);
    }

    /**
     * The JS bridge is only honoured on the catalog UI itself (the
     * configured UI host, or a loopback/emulator-host address). Any
     * other page that ends up in this WebView cannot open the player.
     */
    private boolean isTrustedCatalogPage() {
        if (webView == null) {
            return false;
        }
        String host = hostOf(webView.getUrl());
        if (host == null) {
            return false;
        }
        return host.equals(catalogHost)
                || "127.0.0.1".equals(host)
                || "localhost".equals(host)
                || "10.0.2.2".equals(host);
    }

    /**
     * {@code window.TorraNative} in the catalog WebView.
     *
     * <pre>
     * TorraNative.play(streamUrl, title)        // resolved stream URL
     * TorraNative.playMagnet(magnetUri, title)  // magnet (native build; see README)
     * TorraNative.isNativePlayerAvailable()     // -&gt; true
     * </pre>
     *
     * Methods run on a WebView binder thread, so they hop to the main
     * thread before touching the activity or WebView.
     */
    private final class NativeBridge {

        @JavascriptInterface
        public boolean isNativePlayerAvailable() {
            return true;
        }

        @JavascriptInterface
        public void play(String streamUrl, String title) {
            mainHandler.post(() -> {
                if (!isTrustedCatalogPage()) {
                    Log.w(TAG, "TorraNative.play ignored from untrusted page");
                    return;
                }
                if (streamUrl == null || streamUrl.trim().isEmpty()
                        || streamUrl.length() > PlaybackRequest.MAX_URL_LENGTH) {
                    Log.w(TAG, "TorraNative.play ignored: empty/oversized stream_url");
                    return;
                }
                openPlayer(null, streamUrl.trim(), title, null);
            });
        }

        @JavascriptInterface
        public void playMagnet(String magnetUri, String title) {
            mainHandler.post(() -> {
                if (!isTrustedCatalogPage()) {
                    Log.w(TAG, "TorraNative.playMagnet ignored from untrusted page");
                    return;
                }
                if (magnetUri == null || !magnetUri.trim().toLowerCase(Locale.ROOT)
                        .startsWith("magnet:")
                        || magnetUri.length() > PlaybackRequest.MAX_URL_LENGTH) {
                    Log.w(TAG, "TorraNative.playMagnet ignored: not a magnet URI");
                    return;
                }
                openPlayer(null, null, title, magnetUri.trim());
            });
        }
    }

    @Override
    protected void onSaveInstanceState(Bundle outState) {
        super.onSaveInstanceState(outState);
        if (webView != null) {
            webView.saveState(outState);
        }
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onPause() {
        if (webView != null) {
            webView.onPause();
        }
        super.onPause();
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (webView != null) {
            webView.onResume();
        }
    }

    @Override
    protected void onDestroy() {
        if (webView != null) {
            webView.stopLoading();
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
