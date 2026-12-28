plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "app.jarvisvoice"
    compileSdk = 36

    defaultConfig {
        applicationId = "app.jarvisvoice"
        minSdk = 29          // foreground service types need 29+
        targetSdk = 36
        versionCode = 12
        versionName = "0.12"
        // The Pixel is arm64; the emulator is x86_64. Other ABIs only add size.
        // -Pphone builds arm64 only: small enough to send as a file (<30 MB).
        ndk { abiFilters += if (project.hasProperty("phone")) listOf("arm64-v8a") else listOf("arm64-v8a", "x86_64") }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }
    // Compress ONNX Runtime's native library in the APK (33 MB uncompressed);
    // Android extracts it once at install.
    packaging { jniLibs { useLegacyPackaging = true } }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin {
    compilerOptions {
        jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17)
    }
}

// No AndroidX: the platform APIs are enough for one service and one screen,
// and every dependency is one more thing to keep building. The one exception is
// ONNX Runtime, for the Silero speech detector (see core/SileroVad.kt): in a car
// the loudness rule couldn't tell speech from road noise (25 Sep 2026).
dependencies {
    implementation("com.microsoft.onnxruntime:onnxruntime-android:1.30.0")
    // The same Java API on the desktop JVM, so unit tests run the real model.
    testImplementation("com.microsoft.onnxruntime:onnxruntime:1.30.0")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")   // real org.json for JVM tests (Android's is stubbed there)
}
