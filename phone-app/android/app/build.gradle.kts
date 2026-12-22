plugins {
    id("com.android.application")
    // The Flutter Gradle Plugin must be applied after the Android and Kotlin Gradle plugins.
    id("dev.flutter.flutter-gradle-plugin")
}

android {
    namespace = "com.godgpt.phone"
    compileSdk = 36 // pin to stable (Flutter default is the android-37 preview)
    buildToolsVersion = "36.0.0" // the only build-tools version installed on this machine
    ndkVersion = flutter.ndkVersion

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
        isCoreLibraryDesugaringEnabled = true
    }

    packaging {
        jniLibs {
            // Store native libs (LiteRT-LM / flutter_gemma .so files) uncompressed and
            // page-aligned in the APK, as Android 15+ 16 KB page-size devices require.
            useLegacyPackaging = false
        }
    }

    defaultConfig {
        applicationId = "com.godgpt.phone"
        minSdk = 26
        targetSdk = 36
        versionCode = flutter.versionCode
        versionName = flutter.versionName
        // .litertlm (FFI) inference in flutter_gemma is arm64-only.
        ndk {
            abiFilters += "arm64-v8a"
        }
    }

    buildTypes {
        release {
            // No release keystore yet: sign with the debug key so `flutter run --release` works.
            signingConfig = signingConfigs.getByName("debug")
            isMinifyEnabled = false
            isShrinkResources = false
        }
    }
}

kotlin {
    compilerOptions {
        jvmTarget = org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17
    }
}

flutter {
    source = "../.."
}

dependencies {
    coreLibraryDesugaring("com.android.tools:desugar_jdk_libs:2.1.5")
}
