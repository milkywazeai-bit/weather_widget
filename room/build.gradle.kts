plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.milkywaze.room"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.milkywaze.room"
        minSdk = 28
        targetSdk = 33
        versionCode = 1
        versionName = "0.1"
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
    lint {
        // Sideloaded on one phone: the target is held at 33 on purpose.
        disable += listOf("ExpiredTargetSdkVersion", "OldTargetApi", "BatteryLife")
    }
}

dependencies {
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
