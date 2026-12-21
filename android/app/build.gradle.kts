plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

val repoRoot = rootProject.projectDir.parentFile
val ytDlpSpec = providers.gradleProperty("ytDlpSpec").orElse("yt-dlp").get()

// 构建前从仓库根目录同步唯一的 downloader.py / server.py / static/，避免双份维护
val syncPythonBackend = tasks.register<Copy>("syncPythonBackend") {
    from(repoRoot) {
        include("downloader.py", "server.py")
    }
    into(layout.projectDirectory.dir("src/main/python"))
}

val syncStaticAssets = tasks.register<Copy>("syncStaticAssets") {
    from(repoRoot.resolve("static"))
    into(layout.projectDirectory.dir("src/main/assets/static"))
}

val syncBackendSources = tasks.register("syncBackendSources") {
    dependsOn(syncPythonBackend, syncStaticAssets)
}

tasks.named("preBuild") {
    dependsOn(syncBackendSources)
}

tasks.configureEach {
    if (
        name != "syncBackendSources" &&
        name != "syncPythonBackend" &&
        name != "syncStaticAssets" &&
        (name.contains("Python", ignoreCase = true) || name.contains("Assets", ignoreCase = true))
    ) {
        dependsOn(syncBackendSources)
    }
}

android {
    namespace = "com.huaxiyao.videodownloader"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.huaxiyao.videodownloader"
        minSdk = 28
        targetSdk = 35
        versionCode = 1
        versionName = "1.0.0"

        ndk {
            abiFilters += listOf("arm64-v8a")
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            // 默认使用内置签名，无需手动配置 keystore 即可直接安装；
            // 如需发布商店，可通过环境变量/签名配置替换为正式 keystore。
            signingConfig = signingConfigs.getByName("debug")
        }
        debug {
            applicationIdSuffix = ".debug"
            versionNameSuffix = "-debug"
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    packaging {
        jniLibs {
            // 必须解压 nativeLibraryDir，确保 Android 10+ 可直接执行 libffmpeg.so
            useLegacyPackaging = true
            pickFirsts += listOf("**/libc++_shared.so")
        }
    }
}

chaquopy {
    defaultConfig {
        version = "3.12"
        pip {
            install(ytDlpSpec)
        }
        pyc {
            src = false
        }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.webkit:webkit:1.12.1")
}
