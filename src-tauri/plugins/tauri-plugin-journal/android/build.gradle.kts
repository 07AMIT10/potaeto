// Android library project for the `tauri-plugin-journal` Tauri plugin.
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
    namespace = "com.potaeto.journal"
    compileSdk = 37

    defaultConfig {
        minSdk = 24
        consumerProguardFiles("consumer-rules.pro")
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_1_8
        targetCompatibility = JavaVersion.VERSION_1_8
    }

    testOptions {
        unitTests.isIncludeAndroidResources = true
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

    // EncryptedSharedPreferences: the configure hand-off (core URL + device
    // token) must survive while the WebView is suspended or dead.
    implementation("androidx.security:security-crypto:1.1.0")

    // JVM store tests (Robolectric); the movement plugin has no unit harness,
    // so the journal plugin introduces this pattern under android/src/test.
    testImplementation("junit:junit:4.13.2")
    testImplementation("androidx.test:core-ktx:1.6.1")
    testImplementation("org.robolectric:robolectric:4.16.1")

    // No kotlinx-coroutines: sealing runs synchronously under the store lock
    // and recovery runs on the plugin load / broadcast threads.
}
