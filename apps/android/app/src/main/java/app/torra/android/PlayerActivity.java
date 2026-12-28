package app.torra.android;

import android.Manifest;
import android.app.Activity;
import android.content.ComponentName;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.View;
import android.view.Window;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.widget.TextView;

import androidx.media3.common.MediaItem;
import androidx.media3.common.MediaMetadata;
import androidx.media3.common.PlaybackException;
import androidx.media3.common.Player;
import androidx.media3.session.MediaController;
import androidx.media3.session.SessionCommand;
import androidx.media3.session.SessionResult;
import androidx.media3.session.SessionToken;
import androidx.media3.ui.PlayerView;

import com.google.common.util.concurrent.ListenableFuture;

import java.util.concurrent.ExecutionException;
import java.util.concurrent.Executor;

/**
 * Full-screen native player.
 *
 * <p>This activity owns no player: it connects a {@link MediaController}
 * to {@link PlaybackService} (which owns the ExoPlayer + MediaSession)
 * and attaches that controller to the {@link PlayerView}. Closing or
 * backgrounding this screen therefore does not stop playback; the
 * foreground service and its notification keep it alive and controllable.
 *
 * <p>Entry points (all normalized by {@link PlaybackRequest}):
 * intent extras {@code stream_url}/{@code title}/{@code magnet_uri}
 * from the catalog JS bridge, the {@code torra://play?url=...} deep
 * link, and raw {@code magnet:} VIEW intents. A magnet URI is handed
 * to {@link PlaybackService} through its custom session command; the
 * service resolves it with the native torrent engine and plays the
 * local range-bridge URL. In builds without the native library the
 * screen says exactly that instead of pretending.
 */
public class PlayerActivity extends Activity {

    private static final int REQUEST_POST_NOTIFICATIONS = 1001;

    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final Executor mainExecutor = mainHandler::post;

    private PlayerView playerView;
    private TextView statusView;

    private ListenableFuture<MediaController> controllerFuture;
    private MediaController controller;

    /** Request waiting for the controller connection, if any. */
    private PlaybackRequest pendingRequest;
    /** Magnet request waiting for the controller connection, if any. */
    private PlaybackRequest pendingMagnetRequest;
    /** Key of the request already handed to the session, if any. */
    private String appliedRequestKey;

    private final Player.Listener playerListener = new Player.Listener() {
        @Override
        public void onPlayerError(PlaybackException error) {
            showStatus(getString(R.string.player_error,
                    error.getErrorCodeName(),
                    error.getMessage() == null ? "" : error.getMessage()));
        }

        @Override
        public void onPlaybackStateChanged(int playbackState) {
            if (playbackState == Player.STATE_READY
                    || playbackState == Player.STATE_BUFFERING) {
                hideStatus();
            } else if (playbackState == Player.STATE_ENDED) {
                showStatus(getString(R.string.player_ended));
            }
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_player);
        playerView = findViewById(R.id.player_view);
        statusView = findViewById(R.id.player_status);
        playerView.setShowBuffering(PlayerView.SHOW_BUFFERING_WHEN_PLAYING);
        playerView.setControllerShowTimeoutMs(3000);
        requestNotificationPermissionIfNeeded();
        handleRequest(PlaybackRequest.fromIntent(getIntent()));
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleRequest(PlaybackRequest.fromIntent(intent));
    }

    @Override
    protected void onStart() {
        super.onStart();
        enterFullscreen();
        connectController();
    }

    @Override
    protected void onStop() {
        disconnectController();
        super.onStop();
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) {
            enterFullscreen();
        }
    }

    // -- request handling -------------------------------------------------

    private void handleRequest(PlaybackRequest request) {
        if (request.hasPlayableStream()) {
            pendingMagnetRequest = null;
            boolean alreadyApplied = request.key().equals(appliedRequestKey);
            boolean finished = controller != null
                    && controller.getPlaybackState() == Player.STATE_ENDED;
            if (!alreadyApplied || finished) {
                pendingRequest = request;
                applyPendingRequest();
            }
            return;
        }
        if (request.hasMagnet()) {
            pendingRequest = null;
            String label = request.title == null
                    ? request.magnetUri : request.title;
            if (!TorrentEngine.isNativeAvailable()) {
                // Honest fallback: this build has no libtorra_jni.so
                // (TORRA_BUILD_LIBTORRENT was off), so a magnet alone
                // cannot be turned into a stream here.
                pendingMagnetRequest = null;
                String loadError = TorrentEngine.nativeLoadError();
                showStatus(getString(R.string.player_magnet_no_native,
                        label, loadError == null ? "" : loadError));
                return;
            }
            boolean alreadyApplied = request.key().equals(appliedRequestKey);
            boolean finished = controller != null
                    && controller.getPlaybackState() == Player.STATE_ENDED;
            if (!alreadyApplied || finished) {
                pendingMagnetRequest = request;
                showStatus(getString(R.string.player_magnet_pending, label));
                sendPendingMagnetRequest();
            }
            return;
        }
        if (!request.isEmpty()) {
            pendingRequest = null;
            pendingMagnetRequest = null;
            showStatus(getString(R.string.player_unsupported_url,
                    request.streamUrl == null ? "" : request.streamUrl));
            return;
        }
        // No request: reopened from the notification or launcher while
        // the session may already hold an item. Only complain if the
        // connected session turns out to be empty (see connectController).
        pendingRequest = null;
        pendingMagnetRequest = null;
    }

    /**
     * Hand the pending magnet to PlaybackService, which owns the
     * torrent engine + range bridge and sets the bridge URL on the
     * player. The result future completes after metadata resolves
     * (or fails), so the status line stays honest while waiting.
     */
    private void sendPendingMagnetRequest() {
        if (controller == null || pendingMagnetRequest == null) {
            return;
        }
        PlaybackRequest request = pendingMagnetRequest;
        pendingMagnetRequest = null;
        appliedRequestKey = request.key();

        Bundle args = new Bundle();
        args.putString(PlaybackRequest.EXTRA_MAGNET_URI, request.magnetUri);
        args.putString(PlaybackRequest.EXTRA_TITLE, request.title);
        SessionCommand command = new SessionCommand(
                PlaybackService.ACTION_PLAY_MAGNET, Bundle.EMPTY);
        ListenableFuture<SessionResult> future =
                controller.sendCustomCommand(command, args);
        future.addListener(() -> {
            SessionResult result;
            try {
                result = future.get();
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                return;
            } catch (ExecutionException e) {
                showStatus(getString(R.string.player_magnet_failed,
                        String.valueOf(e.getCause())));
                return;
            }
            if (result.resultCode == SessionResult.RESULT_SUCCESS) {
                hideStatus();
            } else if (result.resultCode
                    == SessionResult.RESULT_INFO_SKIPPED) {
                // A newer request superseded this one; its status wins.
            } else {
                // Allow re-tapping the same magnet to retry.
                if (request.key().equals(appliedRequestKey)) {
                    appliedRequestKey = null;
                }
                String message = result.extras == null ? null
                        : result.extras.getString(
                                PlaybackService.EXTRA_ERROR_MESSAGE);
                showStatus(getString(R.string.player_magnet_failed,
                        message == null
                                ? ("code " + result.resultCode) : message));
            }
        }, mainExecutor);
    }

    private void applyPendingRequest() {
        if (controller == null || pendingRequest == null) {
            return;
        }
        PlaybackRequest request = pendingRequest;
        pendingRequest = null;
        appliedRequestKey = request.key();
        hideStatus();

        MediaMetadata.Builder metadata = new MediaMetadata.Builder();
        if (request.title != null) {
            metadata.setTitle(request.title);
        }
        MediaItem mediaItem = new MediaItem.Builder()
                .setUri(Uri.parse(request.streamUrl))
                .setMediaId(request.streamUrl)
                .setMediaMetadata(metadata.build())
                .build();
        controller.setMediaItem(mediaItem);
        controller.prepare();
        controller.play();
    }

    // -- MediaController connection ---------------------------------------

    private void connectController() {
        if (controllerFuture != null) {
            return;
        }
        SessionToken sessionToken = new SessionToken(
                this, new ComponentName(this, PlaybackService.class));
        controllerFuture = new MediaController.Builder(this, sessionToken).buildAsync();
        controllerFuture.addListener(() -> {
            try {
                controller = controllerFuture.get();
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                return;
            } catch (ExecutionException e) {
                showStatus(getString(R.string.player_service_error));
                return;
            }
            controller.addListener(playerListener);
            playerView.setPlayer(controller);
            if (pendingRequest != null) {
                applyPendingRequest();
            } else if (pendingMagnetRequest != null) {
                sendPendingMagnetRequest();
            } else if (controller.getMediaItemCount() == 0
                    && statusView.getVisibility() != View.VISIBLE) {
                showStatus(getString(R.string.player_no_stream));
            } else if (controller.getMediaItemCount() > 0
                    && !PlaybackRequest.fromIntent(getIntent()).hasMagnet()) {
                hideStatus();
            }
        }, mainExecutor);
    }

    private void disconnectController() {
        playerView.setPlayer(null);
        if (controller != null) {
            controller.removeListener(playerListener);
            controller = null;
        }
        if (controllerFuture != null) {
            // Releasing the controller only unbinds from the service;
            // playback in PlaybackService continues.
            MediaController.releaseFuture(controllerFuture);
            controllerFuture = null;
        }
    }

    // -- fullscreen / permissions / status --------------------------------

    private void enterFullscreen() {
        Window window = getWindow();
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            WindowManager.LayoutParams attributes = window.getAttributes();
            attributes.layoutInDisplayCutoutMode =
                    WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES;
            window.setAttributes(attributes);
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            WindowInsetsController insetsController = window.getInsetsController();
            if (insetsController != null) {
                insetsController.setSystemBarsBehavior(
                        WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
                insetsController.hide(WindowInsets.Type.systemBars());
            }
        } else {
            // minSdk is 26, so pre-API-30 devices still need the flags.
            @SuppressWarnings("deprecation")
            int flags = View.SYSTEM_UI_FLAG_FULLSCREEN
                    | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                    | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                    | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                    | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                    | View.SYSTEM_UI_FLAG_LAYOUT_STABLE;
            window.getDecorView().setSystemUiVisibility(flags);
        }
    }

    private void requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                        != PackageManager.PERMISSION_GRANTED) {
            // Without it the playback notification is hidden on
            // Android 13+; playback itself is not blocked either way.
            requestPermissions(
                    new String[]{Manifest.permission.POST_NOTIFICATIONS},
                    REQUEST_POST_NOTIFICATIONS);
        }
    }

    private void showStatus(String message) {
        statusView.setText(message);
        statusView.setVisibility(View.VISIBLE);
    }

    private void hideStatus() {
        statusView.setVisibility(View.GONE);
    }
}
