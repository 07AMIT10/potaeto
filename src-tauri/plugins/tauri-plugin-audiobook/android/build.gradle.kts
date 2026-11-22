// Android library project for the `tauri-plugin-audiobook` Tauri plugin.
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
    namespace = "com.potaeto.audiobook"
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

    // Media3 1.11.1: ExoPlayer + HLS + MediaSession/MediaSessionService.
    implementation("androidx.media3:media3-exoplayer:1.11.1")
    implementation("androidx.media3:media3-exoplayer-hls:1.11.1")
    implementation("androidx.media3:media3-session:1.11.1")
}
