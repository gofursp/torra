package app.torra.android;

import android.app.PendingIntent;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;

import androidx.media3.common.AudioAttributes;
import androidx.media3.common.C;
import androidx.media3.common.MediaItem;
import androidx.media3.common.MediaMetadata;
import androidx.media3.common.Player;
import androidx.media3.common.util.UnstableApi;
import androidx.media3.exoplayer.ExoPlayer;
import androidx.media3.session.DefaultMediaNotificationProvider;
import androidx.media3.session.MediaSession;
import androidx.media3.session.MediaSessionService;
import androidx.media3.session.SessionCommand;
import androidx.media3.session.SessionCommands;
import androidx.media3.session.SessionResult;

import com.google.common.util.concurrent.ListenableFuture;
import com.google.common.util.concurrent.SettableFuture;

import java.io.File;
import java.io.IOException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Foreground playback service: owns the single {@link ExoPlayer} and its
 * {@link MediaSession} so playback (and its media notification) survives
 * {@link PlayerActivity} being backgrounded or closed.
 *
 * <p>Declared in the manifest with
 * {@code android:foregroundServiceType="mediaPlayback"} plus the
 * {@code FOREGROUND_SERVICE} / {@code FOREGROUND_SERVICE_MEDIA_PLAYBACK}
 * permissions. {@link MediaSessionService} starts this service in the
 * foreground and posts/updates the notification through the
 * {@link DefaultMediaNotificationProvider} configured below while
 * playback is ongoing; tapping the notification reopens
 * {@link PlayerActivity} via the session activity pending intent.
 *
 * <p>Magnet playback: {@link PlayerActivity} sends the custom session
 * command {@link #ACTION_PLAY_MAGNET}; this service resolves it on a
 * background thread through {@link TorrentEngine} (libtorrent/JNI) and
 * {@link TorrentRangeBridge} (local 127.0.0.1 range server), then hands
 * ExoPlayer the bridge URL. The engine + bridge live here, not in the
 * activity, so background playback keeps its piece source. When the
 * native library is absent from the build (the default), the command
 * fails with an honest error instead of pretending to play.
 */
@UnstableApi // DefaultMediaNotificationProvider / setMediaNotificationProvider
public class PlaybackService extends MediaSessionService {

    private static final String TAG = "TorraPlayback";

    /** Custom session command: resolve a magnet and play it. */
    static final String ACTION_PLAY_MAGNET = "app.torra.android.PLAY_MAGNET";
    /** Bundle key in the command result carrying the failure message. */
    static final String EXTRA_ERROR_MESSAGE = "error_message";

    private static final long METADATA_TIMEOUT_MS = 120_000;

    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final ExecutorService torrentExecutor =
            Executors.newSingleThreadExecutor(runnable -> {
                Thread thread = new Thread(runnable, "torra-torrent-resolve");
                thread.setDaemon(true);
                return thread;
            });

    private ExoPlayer player;
    private MediaSession mediaSession;

    // Torrent session state, guarded by torrentLock. resolveGeneration
    // invalidates a slow resolve when a newer request supersedes it.
    private final Object torrentLock = new Object();
    private TorrentEngine torrentEngine;
    private TorrentRangeBridge rangeBridge;
    private String bridgeUrl;
    private int resolveGeneration;

    @Override
    public void onCreate() {
        super.onCreate();

        player = new ExoPlayer.Builder(this)
                .setAudioAttributes(
                        new AudioAttributes.Builder()
                                .setUsage(C.USAGE_MEDIA)
                                .setContentType(C.AUDIO_CONTENT_TYPE_MOVIE)
                                .build(),
                        /* handleAudioFocus= */ true)
                .setHandleAudioBecomingNoisy(true)
                .build();
        // Keep the network awake while streaming; needs WAKE_LOCK.
        player.setWakeMode(C.WAKE_MODE_NETWORK);
        player.addListener(new Player.Listener() {
            @Override
            public void onMediaItemTransition(MediaItem mediaItem, int reason) {
                // A non-bridge item (resolved stream URL from the
                // catalog) replaces torrent playback: release the
                // engine/bridge instead of downloading in the dark.
                String currentBridgeUrl;
                synchronized (torrentLock) {
                    currentBridgeUrl = bridgeUrl;
                }
                if (currentBridgeUrl != null && (mediaItem == null
                        || !currentBridgeUrl.equals(mediaItem.mediaId))) {
                    torrentExecutor.execute(
                            PlaybackService.this::stopTorrentSession);
                }
            }
        });

        DefaultMediaNotificationProvider notificationProvider =
                new DefaultMediaNotificationProvider(this);
        notificationProvider.setSmallIcon(R.drawable.ic_stat_play);
        setMediaNotificationProvider(notificationProvider);

        Intent sessionActivityIntent = new Intent(this, PlayerActivity.class);
        PendingIntent sessionActivity = PendingIntent.getActivity(
                this,
                /* requestCode= */ 0,
                sessionActivityIntent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);

        mediaSession = new MediaSession.Builder(this, player)
                .setId("torra_playback")
                .setSessionActivity(sessionActivity)
                .setCallback(new MediaSession.Callback() {
                    @Override
                    public MediaSession.ConnectionResult onConnect(
                            MediaSession session,
                            MediaSession.ControllerInfo controller) {
                        SessionCommands commands =
                                MediaSession.ConnectionResult
                                        .DEFAULT_SESSION_COMMANDS
                                        .buildUpon()
                                        .add(new SessionCommand(
                                                ACTION_PLAY_MAGNET,
                                                Bundle.EMPTY))
                                        .build();
                        return MediaSession.ConnectionResult.accept(
                                commands,
                                MediaSession.ConnectionResult
                                        .DEFAULT_PLAYER_COMMANDS);
                    }

                    @Override
                    public ListenableFuture<SessionResult> onCustomCommand(
                            MediaSession session,
                            MediaSession.ControllerInfo controller,
                            SessionCommand customCommand, Bundle args) {
                        if (ACTION_PLAY_MAGNET.equals(
                                customCommand.customAction)) {
                            String magnetUri = args == null ? null
                                    : args.getString(
                                            PlaybackRequest.EXTRA_MAGNET_URI);
                            String title = args == null ? null
                                    : args.getString(
                                            PlaybackRequest.EXTRA_TITLE);
                            return playMagnet(magnetUri, title);
                        }
                        return MediaSession.Callback.super.onCustomCommand(
                                session, controller, customCommand, args);
                    }
                })
                .build();
    }

    @Override
    public MediaSession onGetSession(MediaSession.ControllerInfo controllerInfo) {
        return mediaSession;
    }

    /**
     * Resolve a magnet into a bridge URL and play it. The returned
     * future completes once playback has been handed to ExoPlayer
     * (metadata + first demand), or with an error result explaining
     * why not (native library absent, metadata timeout, no file).
     */
    private ListenableFuture<SessionResult> playMagnet(
            String magnetUri, String title) {
        SettableFuture<SessionResult> result = SettableFuture.create();
        if (magnetUri == null || magnetUri.isEmpty()) {
            result.set(errorResult(SessionResult.RESULT_ERROR_BAD_VALUE,
                    "empty magnet URI"));
            return result;
        }
        if (!TorrentEngine.isNativeAvailable()) {
            String loadError = TorrentEngine.nativeLoadError();
            result.set(errorResult(
                    SessionResult.RESULT_ERROR_NOT_SUPPORTED,
                    "native torrent engine is not in this build"
                            + (loadError == null ? "" : " (" + loadError + ")")
                            + "; rebuild with TORRA_BUILD_LIBTORRENT=on"));
            return result;
        }
        final int generation;
        synchronized (torrentLock) {
            generation = ++resolveGeneration;
        }
        torrentExecutor.execute(() -> {
            TorrentEngine engine = null;
            TorrentRangeBridge bridge = null;
            try {
                stopTorrentSession();
                File saveDir = new File(getCacheDir(), "torra-torrents");
                engine = TorrentEngine.open(saveDir);
                engine.addMagnet(magnetUri);
                TorrentEngine.Metadata metadata =
                        engine.awaitMetadata(METADATA_TIMEOUT_MS);
                if (metadata == null) {
                    throw new IOException("timed out waiting for torrent"
                            + " metadata (no reachable peers?)");
                }
                TorrentEngine.TorrentFileInfo file =
                        TorrentEngine.choosePlayableFile(metadata.files);
                if (file == null) {
                    throw new IOException(
                            "torrent contains no playable file");
                }
                engine.selectFile(file);
                bridge = new TorrentRangeBridge(
                        TorrentRangeBridge.engineSource(engine));
                String url = bridge.start();
                String displayTitle = title != null ? title
                        : file.displayName();

                TorrentEngine finalEngine = engine;
                TorrentRangeBridge finalBridge = bridge;
                mainHandler.post(() -> {
                    synchronized (torrentLock) {
                        if (generation != resolveGeneration) {
                            // Superseded by a newer request while
                            // resolving; drop this session quietly.
                            closeQuietly(finalBridge);
                            closeQuietly(finalEngine);
                            result.set(errorResult(
                                    SessionResult.RESULT_INFO_SKIPPED,
                                    "superseded by a newer request"));
                            return;
                        }
                        torrentEngine = finalEngine;
                        rangeBridge = finalBridge;
                        bridgeUrl = url;
                    }
                    MediaItem mediaItem = new MediaItem.Builder()
                            .setUri(Uri.parse(url))
                            .setMediaId(url)
                            .setMediaMetadata(new MediaMetadata.Builder()
                                    .setTitle(displayTitle)
                                    .build())
                            .build();
                    player.setMediaItem(mediaItem);
                    player.prepare();
                    player.play();
                    result.set(new SessionResult(
                            SessionResult.RESULT_SUCCESS));
                });
                // Ownership moved to the fields above (or the
                // superseded branch closed them); do not close here.
                engine = null;
                bridge = null;
            } catch (IOException | RuntimeException e) {
                Log.w(TAG, "magnet playback failed", e);
                closeQuietly(bridge);
                closeQuietly(engine);
                result.set(errorResult(SessionResult.RESULT_ERROR_IO,
                        e.getMessage() == null ? e.toString()
                                : e.getMessage()));
            }
        });
        return result;
    }

    private static SessionResult errorResult(int code, String message) {
        Bundle extras = new Bundle();
        extras.putString(EXTRA_ERROR_MESSAGE, message);
        return new SessionResult(code, extras);
    }

    /** Stop bridge first (no new reads), then the engine. Idempotent. */
    private void stopTorrentSession() {
        TorrentRangeBridge bridge;
        TorrentEngine engine;
        synchronized (torrentLock) {
            bridge = rangeBridge;
            engine = torrentEngine;
            rangeBridge = null;
            torrentEngine = null;
            bridgeUrl = null;
        }
        closeQuietly(bridge);
        closeQuietly(engine);
    }

    private static void closeQuietly(TorrentRangeBridge bridge) {
        if (bridge != null) {
            bridge.close();
        }
    }

    private static void closeQuietly(TorrentEngine engine) {
        if (engine != null) {
            engine.close();
        }
    }

    @Override
    public void onTaskRemoved(Intent rootIntent) {
        // Swiping the app away stops an idle/paused player, but never
        // kills playback that is actually running in the foreground
        // service; the notification remains its control surface.
        if (player == null || !player.getPlayWhenReady()
                || player.getMediaItemCount() == 0) {
            stopSelf();
        }
        super.onTaskRemoved(rootIntent);
    }

    @Override
    public void onDestroy() {
        synchronized (torrentLock) {
            resolveGeneration++;  // invalidate any in-flight resolve
        }
        torrentExecutor.execute(this::stopTorrentSession);
        torrentExecutor.shutdown();
        if (mediaSession != null) {
            mediaSession.release();
            mediaSession = null;
        }
        if (player != null) {
            player.release();
            player = null;
        }
        super.onDestroy();
    }
}
