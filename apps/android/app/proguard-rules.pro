# Torra Android ProGuard/R8 rules.
# minifyEnabled is currently false for release; these rules are ready
# for when it is turned on.

# Media3 ships its own consumer rules; nothing extra is needed for
# ExoPlayer / PlayerView / MediaSessionService themselves.

# The catalog WebView calls the TorraNative JS bridge by name, so its
# @JavascriptInterface methods must keep their names and signatures.
-keepclassmembers class * {
    @android.webkit.JavascriptInterface <methods>;
}

# PlayerActivity / PlaybackService are referenced from the manifest
# and via explicit intents / SessionToken; aapt already keeps
# manifest components, but keep the classes explicit for clarity.
-keep class app.torra.android.PlayerActivity { *; }
-keep class app.torra.android.PlaybackService { *; }

# The libtorrent JNI bridge (torra_jni.cpp) resolves native methods
# by class + method name, so TorrentEngine's native declarations must
# keep their names and signatures.
-keep class app.torra.android.TorrentEngine { *; }
-keepclassmembers class app.torra.android.TorrentEngine {
    native <methods>;
}
