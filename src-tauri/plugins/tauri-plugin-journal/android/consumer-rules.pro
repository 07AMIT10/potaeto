# No consumer ProGuard rules are required for the journal plugin: the Kotlin
# plugin classes are referenced from native code by name (R8 keeps classes
# referenced from JNI manifests) and the store uses only platform APIs.
