import java.util.Properties

plugins {
    id("com.android.application")
    // The Flutter Gradle Plugin must be applied after the Android and Kotlin Gradle plugins.
    id("dev.flutter.flutter-gradle-plugin")
}

// versionCode 由版本推出，不靠手動維護 pubspec 的 `+N`（`--build-number` 也不採用）：
//   (major*10000 + minor*100 + patch) * 1000 + hotfix*100 + (rc，正式版為 99)
// 排序：X.Y.Z-rcN < X.Y.Z < X.Y.Z-hotfix1-rcN < X.Y.Z-hotfix1。
// hotfix 與 rc 取自 release tag（環境變數 CHATROOM_RELEASE_TAG，與 build-app.py 同一個）；
// 沒設就當正式版。上限：major 209、minor 99、patch 99、hotfix 9、rc 98。
// 不支援 --split-per-abi：Flutter 會再加 1000*ABI，撞進 patch 的位數。
fun chatroomVersionCode(versionName: String, releaseTag: String): Int {
    val version = Regex("""(\d+)\.(\d+)\.(\d+)""").matchEntire(versionName)
        ?: throw GradleException("versionName 必須是 X.Y.Z：$versionName")
    val (major, minor, patch) = version.destructured.toList().map { it.toInt() }
    var hotfix = 0
    var rc = 0
    if (releaseTag.isNotEmpty()) {
        val tag = Regex("""v?(\d+\.\d+\.\d+)(?:-hotfix(\d+))?(?:-rc(\d+))?""").matchEntire(releaseTag)
            ?: throw GradleException("無法解析 CHATROOM_RELEASE_TAG：$releaseTag")
        if (tag.groupValues[1] != versionName) {
            throw GradleException("CHATROOM_RELEASE_TAG（$releaseTag）與 versionName（$versionName）不符")
        }
        hotfix = tag.groupValues[2].ifEmpty { "0" }.toInt()
        rc = tag.groupValues[3].ifEmpty { "0" }.toInt()
    }
    if (major > 209 || minor > 99 || patch > 99 || hotfix > 9 || rc > 98) {
        throw GradleException("版本超出 versionCode 的編碼上限：$versionName $releaseTag")
    }
    return (major * 10000 + minor * 100 + patch) * 1000 + hotfix * 100 + (if (rc == 0) 99 else rc)
}

// 發版簽章。沒有 key.properties 的環境（其他開發者、CI 的一般建置）退回 debug 簽；
// 發版建置例外（見下方）。
val keystoreProperties = Properties().apply {
    val file = rootProject.file("key.properties")
    if (file.exists()) {
        file.inputStream().use { load(it) }
    }
}

// 發版建置（有 release tag）沒有金鑰就直接失敗，不能靜默發出 debug 簽的 APK。
// 等 task graph 排好才判斷：debug 建置與 IDE sync 不受影響。
val releaseTag = System.getenv("CHATROOM_RELEASE_TAG")?.trim().orEmpty()
if (releaseTag.isNotEmpty() && keystoreProperties.isEmpty) {
    gradle.taskGraph.whenReady {
        if (allTasks.any { it.project == project && it.name.endsWith("Release") }) {
            throw GradleException(
                "發版建置（CHATROOM_RELEASE_TAG=$releaseTag）需要 android/key.properties " +
                    "指向正式 keystore，不接受 debug 簽。"
            )
        }
    }
}

android {
    namespace = "dev.uep.chatroom_app"
    // flutter_secure_storage 11 要求 API 37（Flutter 預設是 36）；targetSdk 仍跟 Flutter
    compileSdk {
        version = release(37) { minorApiLevel = 0 }
    }
    ndkVersion = flutter.ndkVersion

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
        // flutter_local_notifications 需要
        isCoreLibraryDesugaringEnabled = true
    }

    defaultConfig {
        // TODO: Specify your own unique Application ID (https://developer.android.com/studio/build/application-id.html).
        applicationId = "dev.uep.chatroom_app"
        // You can update the following values to match your application needs.
        // For more information, see: https://flutter.dev/to/review-gradle-config.
        minSdk = flutter.minSdkVersion
        targetSdk = flutter.targetSdkVersion
        versionCode = chatroomVersionCode(flutter.versionName, releaseTag)
        versionName = flutter.versionName
    }

    signingConfigs {
        if (!keystoreProperties.isEmpty) {
            create("release") {
                fun required(key: String): String = keystoreProperties.getProperty(key)
                    ?: throw GradleException("android/key.properties 缺少 $key")
                storeFile = rootProject.file(required("storeFile"))
                storePassword = required("storePassword")
                keyAlias = required("keyAlias")
                keyPassword = required("keyPassword")
            }
        }
    }

    buildTypes {
        release {
            signingConfig = signingConfigs.findByName("release")
                ?: signingConfigs.getByName("debug")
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
    coreLibraryDesugaring("com.android.tools:desugar_jdk_libs:2.1.4")
}
