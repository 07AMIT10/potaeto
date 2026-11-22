# No consumer ProGuard rules are required for the audiobook plugin: Media3 ships
# its own rules and the Kotlin plugin classes are referenced from native code by
# name (R8 keeps classes referenced from JNI manifests).
