import org.jetbrains.compose.desktop.application.dsl.TargetFormat
import org.jetbrains.kotlin.gradle.dsl.JvmTarget
import org.gradle.language.jvm.tasks.ProcessResources

plugins {
    kotlin("jvm") version "2.4.21"
    id("org.jetbrains.compose") version "1.10.3"
    id("org.jetbrains.kotlin.plugin.compose") version "2.4.21"
}

group = "com.kimi.desktop"
version = "1.1.24"

// 版本号唯一来源是上面的 version；此任务把它写进资源 version.properties，代码从 classpath 读取
val generateVersionProperties = tasks.register("generateVersionProperties") {
    val outDir = layout.buildDirectory.dir("generated/versionResources")
    outputs.dir(outDir)
    // 必须声明 version 为输入：否则任务只声明 outputs，版本号变更后任务仍判 up-to-date，
    // 打出的包里 version.properties 停留在旧版本（2026-11-14 事故：0.9.0 包内写 1.0.39）
    inputs.property("appVersion", project.version.toString())
    doLast {
        val f = outDir.get().file("version.properties").asFile
        f.parentFile.mkdirs()
        f.writeText("version=${project.version}\n")
    }
}

tasks.named<ProcessResources>("processResources") {
    dependsOn(generateVersionProperties)
    from(layout.buildDirectory.dir("generated/versionResources"))
}

repositories {
    google()
    mavenCentral()
    maven("https://maven.pkg.jetbrains.space/public/p/compose/dev")
}

kotlin {
    compilerOptions {
        jvmTarget.set(JvmTarget.JVM_17)
    }
}

java {
    sourceCompatibility = JavaVersion.VERSION_17
    targetCompatibility = JavaVersion.VERSION_17
}

dependencies {
    implementation(compose.desktop.currentOs)
    implementation(compose.material3)
    // CMP 1.9 起 material-icons 不再随 material3 传递，需显式依赖；图标包停留在 1.7.3（与 CMP 插件内 materialIconsExtended 同款版本）
    implementation("org.jetbrains.compose.material:material-icons-core:1.7.3")
    implementation("org.json:json:20240303")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-core:1.9.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-swing:1.9.0")
    implementation("com.mikepenz:multiplatform-markdown-renderer:0.45.0")
    implementation("com.google.zxing:core:3.5.4")

    testImplementation(kotlin("test"))
    @OptIn(org.jetbrains.compose.ExperimentalComposeLibrary::class)
    testImplementation(compose.desktop.uiTestJUnit4)
}

// RenderTest.mainScreenRenders 打真实服务端（WS + 流式回合），环境数据不满足时天然 flaky，
// 不进默认 check 门禁；需要跑时手动执行 ./gradlew e2eTest
tasks.test {
    filter {
        excludeTestsMatching("com.kimi.desktop.RenderTest")
    }
    // 凭据守卫/Keychain 迁移测试会读写 Prefs（~/.cotyk/config.properties）：
    // 测试进程统一重定向 user.home 到临时目录，绝不触碰开发者真实配置与登录钥匙串
    // （Keychain 由用例注入内存 backend；此处兜住 Properties 落盘一侧）。
    val testHome = layout.buildDirectory.dir("test-home").get().asFile
    testHome.mkdirs()
    systemProperty("user.home", testHome.absolutePath)
}
tasks.register<Test>("e2eTest") {
    group = "verification"
    description = "离屏渲染 e2e 冒烟（依赖真实服务端与有效会话）"
    testClassesDirs = tasks.test.get().testClassesDirs
    classpath = tasks.test.get().classpath
    include("com/kimi/desktop/RenderTest*")
}

compose.desktop {
    application {
        mainClass = "com.kimi.desktop.MainKt"

        nativeDistributions {
            targetFormats(TargetFormat.Dmg, TargetFormat.Msi, TargetFormat.Exe)
            // 1.0.0 COTYK 代际版更名（Windows upgradeUuid 不变，MSI 升级链仍按升级码走；
            // 旧版安装目录残留属代际切换可接受代价）
            packageName = "COTYK"

            // ADR-DEVICE-ENROLLMENT-001：cotyk:// 配对深链 Windows 安装期注册——
            // compose DSL 无注册表合入通道，jpackage 会把 appResourcesRootDir 下的
            // 文件原样拷进 --resource-dir，WiX 构建时自动拾取其中的 .wxs 片段
            // （packaging/windows/cotyk-deeplink.wxs：HKCU\Software\Classes\cotyk →
            // URL Protocol + shell\open\command，免管理员；2026-11-30 X1 实证 MSI
            // 仅写空壳 'URL Protocol' 缺 shell\open\command，深链无法唤起）。
            // macOS 侧该目录为空目录，不进 DMG 产物（dmg 只取 .icns/Info.plist）。
            appResourcesRootDir.set(project.layout.projectDirectory.dir("packaging/windows"))

            // 包版本与 app 版本联动（0.9.0 -> 1.9.0）：平台要求 MAJOR>0 且数字三段式，
            // 前缀 1 占位；单一来源消除 msi/dmg 与 app 版本漂移（2026-11-14 根治）
            // 1.0.0 起 app 版本即包版本（>=1.0 直接可用）；0.x 时代映射 1.+去0前缀
            val pkgVer = if (project.version.toString().startsWith("0."))
                "1." + project.version.toString().removePrefix("0.")
            else project.version.toString()
            macOS {
                bundleID = "com.kimi.desktop"
                packageVersion = pkgVer
                iconFile.set(project.file("packaging/icon.icns"))
                // ADR-DEVICE-ENROLLMENT-001：cotyk:// 配对深链——点链接唤起 app 自动填入配对码
                infoPlist {
                    extraKeysRawXml = """
                        <key>CFBundleURLTypes</key>
                        <array>
                            <dict>
                                <key>CFBundleURLName</key><string>COTYK Pairing</string>
                                <key>CFBundleURLSchemes</key>
                                <array><string>cotyk</string></array>
                            </dict>
                        </array>
                    """.trimIndent()
                }
            }

            windows {
                // MSI/EXE 要求数字三段式版本；upgradeUuid 固定不变才能保证覆盖安装升级
                packageVersion = pkgVer
                menuGroup = "Kimi Mobile"
                upgradeUuid = "C1DFF16D-D7E2-4598-9556-E7ACE97E0EC5"
                // MSI major upgrade 决策（2026-12-05 owner 立项核查，只动打包配置）：
                // 核查结论——升级链本身完好：upgradeUuid 为固定字面量（jpackage 生成固定
                // UpgradeCode 并传 --win-upgrade-uuid，其 WiX 模板带 MajorUpgrade：同版本
                // 重装幂等、跨版本清旧、同用户静默升版无需先卸载）；ProductVersion 由上方
                // version 单一来源联动（发版必须递增，否则 MajorUpgrade 不触发替换）。
                // 决策：显式保留 perMachine——perUserInstall=true 虽可避开 UAC（装
                // %LOCALAPPDATA%），但存量用户是 perMachine 安装（C:\Program Files\COTYK），
                // MSI major upgrade 不跨 per-user/per-machine 安装上下文，切 perUser 会留旧
                // 残装 + 双副本并存，故不切换；UAC 由 AppUpdater 接力的 msiexec /passive
                // 吸收（最多一次确认弹窗，免交互）。
                // 改动守卫：不得把 upgradeUuid 改成表达式/变量（每包 UpgradeCode 漂移 =
                // 升级链断裂），不得删 perUserInstall = false，不得让 windows.packageVersion
                // 脱离 pkgVer（版本回退/停滞会让用户"点了更新装不上"）。
                // Windows 实机验证（构建机无法产 MSI，标记由 owner 在 Windows 执行）：
                // ① msiexec /i 同版本包 /passive → 幂等无残留；② 装旧版后直接装新版 →
                // 旧目录被清、版本号变新；③ 设置页「立即更新」全链路 → 旧进程退出后
                // msiexec /passive（可能一次 UAC）→ 新版自启。
                perUserInstall = false
                // Windows 图标（2026-11-27 修正：此前只有 icns，Windows 构建
                // 回落默认图标与 mac 不一致——权威源 cotyk-brand Clean.iconset
                // 1024px 生成的多尺寸 ico，与 mac 同源）
                iconFile.set(project.file("packaging/icon.ico"))
                // ADR-DEVICE-ENROLLMENT-001：cotyk:// 配对深链 Windows 安装期注册——
                // 主通道为 MSI 合入 packaging/windows/cotyk-deeplink.wxs（经上方
                // appResourcesRootDir 挂接 jpackage --resource-dir，WiX 自动拾取），
                // 运行时 PairingDeepLink.registerScheme 写 HKCU 保留为开发态兜底。
            }
        }
    }
}

// ---- COTYK brand assets: single source in brand/, generated into packaging/ + resources ----
// 单源：brand/icon/cotyk_icon_clean.png（1024 主标）；override：brand/overrides/
// 生成物禁止手改（同目录 GENERATED.txt 标记）；verifyBrandAssets 挂 check + packageImage：
// 资源层 icon.png 与打包层 icns/ico 任一与单源不一致，构建即失败。
// 校验是像素级比对（文件字节哈希会随 Pillow/zlib 版本漂移，2026-12-05 实证恒红）。
val brandScript = rootProject.file("scripts/generate-brand-assets.py")

tasks.register<Exec>("generateBrandAssets") {
    group = "build"
    description = "从 brand/ 单源生成全部品牌派生（iconset/icns/ico/resources icon.png/tray）"
    commandLine("python3", brandScript.absolutePath, "generate")
    inputs.dir(rootProject.file("brand"))
    inputs.file(brandScript)
    outputs.files(
        "packaging/icon.icns",
        "packaging/icon.ico",
        "packaging/win_256.png",
        "src/main/resources/icon.png"
    )
    outputs.dir("packaging/icon.iconset")
}

// 故意不声明 outputs：校验任务一旦声明 outputs 会被 Gradle 判 UP-TO-DATE 跳过，
// 手改生成物后照样放行。无 outputs 才能每次构建实跑。
tasks.register<Exec>("verifyBrandAssets") {
    group = "verification"
    description = "像素级校验资源层 icon.png 与打包层 icns/ico/iconset 与 brand/ 单源一致（不一致退出 1）"
    commandLine("python3", brandScript.absolutePath, "verify")
    inputs.dir(rootProject.file("brand"))
    inputs.file(brandScript)
}

tasks.named("check") {
    dependsOn("verifyBrandAssets")
}

// 打包前门槛：msi/exe/dmg 都经 packageImage，漏换图标在这里失败而不是发出去
tasks.matching { it.name == "packageImage" }.configureEach {
    dependsOn("verifyBrandAssets")
}
