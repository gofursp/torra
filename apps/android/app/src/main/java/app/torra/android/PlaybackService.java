package app.torra.android;

import android.app.PendingIntent;
import android.content.Intent;

import androidx.media3.common.AudioAttributes;
import androidx.media3.common.C;
import androidx.media3.common.util.UnstableApi;
import androidx.media3.exoplayer.ExoPlayer;
import androidx.media3.session.DefaultMediaNotificationProvider;
import androidx.media3.session.MediaSession;
import androidx.media3.session.MediaSessionService;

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
 * <p>The player itself only opens stream URLs (http/https/content/file,
 * e.g. the local range-bridge URL for a torrent). Resolving a magnet URI
 * into such a URL is the native torrent engine's job and is not wired up
 * yet; see {@link PlaybackRequest} and apps/android/README.md.
 */
@UnstableApi // DefaultMediaNotificationProvider / setMediaNotificationProvider
public class PlaybackService extends MediaSessionService {

    private ExoPlayer player;
    private MediaSession mediaSession;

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
                .build();
    }

    @Override
    public MediaSession onGetSession(MediaSession.ControllerInfo controllerInfo) {
        return mediaSession;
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
