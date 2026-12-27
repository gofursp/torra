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

# When the libtorrent JNI bridge lands, add -keep rules for its
# native-method classes here.
