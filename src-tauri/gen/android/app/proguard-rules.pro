# Add project specific ProGuard rules here.
# You can control the set of applied configuration files using the
# proguardFiles setting in build.gradle.
#
# For more details, see
#   http://developer.android.com/guide/developing/tools/proguard.html

# If your project uses WebView with JS, uncomment the following
# and specify the fully qualified class name to the JavaScript interface
# class:
#-keepclassmembers class fqcn.of.javascript.interface.for.webview {
#   public *;
#}

# Uncomment this to preserve the line number information for
# debugging stack traces.
#-keepattributes SourceFile,LineNumberTable

# If you keep the line number information, uncomment this to
# hide the original source file name.
#-renamesourcefileattribute SourceFile

# Jackson serializes the native audio state and parses play/seek arguments by
# property name. Keep these models intact so R8 cannot rename their fields or
# merge them with unrelated types. A merged getStatics() previously reached
# androidx.webkit's incompatible-provider stub and broke release playback.
-keep class com.potaeto.audiobook.AudioState { *; }
-keep class com.potaeto.audiobook.Chapter { *; }
-keep class com.potaeto.audiobook.PlayRequest { *; }
-keep class com.potaeto.audiobook.SeekArgs { *; }
-keep class com.potaeto.audiobook.RateArgs { *; }
-keep class com.potaeto.audiobook.SleepTimerArgs { *; }