allprojects {
    repositories {
        google()
        mavenCentral()
    }
}

val newBuildDir: Directory =
    rootProject.layout.buildDirectory
        .dir("../../build")
        .get()
rootProject.layout.buildDirectory.value(newBuildDir)

subprojects {
    val newSubprojectBuildDir: Directory = newBuildDir.dir(project.name)
    project.layout.buildDirectory.value(newSubprojectBuildDir)
}
// 在 gradle 層校正外掛的 compileSdk，不必為此動 pubspec 的依賴：
// - 寫 37 的（flutter_secure_storage）：AGP 9.1 找的是 `android-37`，但 API 37 起的
//   平台套件帶次版號（`android-37.0`），會停在找不到 target
// - 低於 36 的一律拉到 36：desktop_drop 宣告 33，過不了 AAR metadata 檢查
// 必須排在下面的 evaluationDependsOn 之前，否則專案已經評估完、掛不上 afterEvaluate。
subprojects {
    afterEvaluate {
        extensions.findByType(com.android.build.api.dsl.LibraryExtension::class.java)?.apply {
            val declared = compileSdk ?: return@apply
            if (declared == 37) {
                compileSdk {
                    version = release(37) { minorApiLevel = 0 }
                }
            } else if (declared < 36) {
                compileSdk = 36
            }
        }
    }
}
subprojects {
    project.evaluationDependsOn(":app")
}

tasks.register<Delete>("clean") {
    delete(rootProject.layout.buildDirectory)
}
