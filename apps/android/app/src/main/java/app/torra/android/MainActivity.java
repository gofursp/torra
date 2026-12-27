package app.torra.android;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

/**
 * Torra Android shell.
 *
 * <p>Shows the local Torra web UI in a full-screen WebView. The UI is
 * served by Torra itself (default {@link BuildConfig#TORRA_UI_URL},
 * which points at the host machine from the emulator); override it per
 * launch with the {@code torra_ui_url} intent extra, e.g.
 * {@code adb shell am start -n app.torra.android/.MainActivity
 * --es torra_ui_url http://127.0.0.1:8765/} after
 * {@code adb reverse tcp:8765 tcp:8765} on a real device.
 *
 * <p>This WebView is a shell, not the final player: native playback
 * (ExoPlayer/Media3 fed by a libtorrent JNI engine) is the next stage.
 * See apps/android/README.md.
 */
public class MainActivity extends Activity {

    private static final String EXTRA_UI_URL = "torra_ui_url";

    private WebView webView;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        webView = new WebView(this);
        setContentView(webView);

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        // Video in the web UI should start without an extra tap.
        settings.setMediaPlaybackRequiresUserGesture(false);

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                String scheme = uri.getScheme();
                if ("http".equals(scheme) || "https".equals(scheme)) {
                    return false; // keep web navigation inside the shell
                }
                // magnet:, tel:, intent:, ... -> hand off to the system.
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

    private String uiUrl() {
        Intent intent = getIntent();
        String extra = intent != null ? intent.getStringExtra(EXTRA_UI_URL) : null;
        if (extra != null && !extra.isEmpty()) {
            return extra;
        }
        return BuildConfig.TORRA_UI_URL;
    }

    @Override
    protected void onSaveInstanceState(Bundle outState) {
        super.onSaveInstanceState(outState);
        webView.saveState(outState);
    }

    @Override
    public void onBackPressed() {
        if (webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onPause() {
        webView.onPause();
        super.onPause();
    }

    @Override
    protected void onResume() {
        super.onResume();
        webView.onResume();
    }

    @Override
    protected void onDestroy() {
        webView.stopLoading();
        webView.destroy();
        super.onDestroy();
    }
}
