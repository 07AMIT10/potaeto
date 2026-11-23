// Android library project for the `tauri-plugin-movement` Tauri plugin.
//
// The Tauri CLI discovers this project through the `cargo:android_library_path`
// emitted by the plugin's build.rs and includes it in the generated app build.
// The plugin project is also usable standalone thanks to settings.gradle, which
// points `:tauri-android` at the `.tauri/tauri-api` copy created by build.rs.

import org.jetbrains.kotlin.gradle.dsl.JvmTarget

plugins {
    id("com.android.library")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.potaeto.movement"
    compileSdk = 37

    defaultConfig {
        minSdk = 24
        consumerProguardFiles("consumer-rules.pro")
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_1_8
        targetCompatibility = JavaVersion.VERSION_1_8
    }
}

kotlin {
    compilerOptions {
        jvmTarget = JvmTarget.JVM_1_8
    }
}

dependencies {
    implementation(project(":tauri-android"))

    implementation("androidx.core:core-ktx:1.19.1")
    implementation("androidx.appcompat:appcompat:1.7.1")

    // Local, on-device fused location provider with a LocationManager fallback.
    // This is the plugin's only Play Services dependency; it does not send
    // anything off the device.
    implementation("com.google.android.gms:play-services-location:21.3.0")
    // EncryptedSharedPreferences: the background uploader needs the core URL
    // and device token while the WebView may be suspended.
    implementation("androidx.security:security-crypto:1.1.0")

    // No kotlinx-coroutines: the service uses a main-thread Handler for the
    // 5 s flush / 30 s heartbeat and a single executor for uploads.
}
