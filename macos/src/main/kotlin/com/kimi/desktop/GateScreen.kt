package com.kimi.desktop

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.size
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext

/**
 * 门控状态机单次探测结果（可测接缝：GateScreen 注入真实探测，单测注入 fake prober）。
 * 生产实现：解析目标 URL（Prefs fail-fast / URI 校验）→ healthz 探测。
 */
sealed class GateProbe {
    /** 服务可达（任意 HTTP 状态码，401 也算通——进主界面后引导设置 token） */
    object Ok : GateProbe()

    /** 网络层失败（连接拒绝/超时等），按次数累计，达阈值进 failed 态 */
    data class Unreachable(val detail: String) : GateProbe()

    /** 配置/解析层失败（direct 档案缺 url fail-fast、URL 非法），直接进 failed 态 */
    data class BadConfig(val reason: String) : GateProbe()
}

/**
 * 门控状态机循环（纯逻辑，无 Compose 依赖，供单测驱动 fake prober）：
 * connecting →（连续 [maxFailures] 次 Unreachable 或一次 BadConfig）→ failed(reason)。
 * ok / failed 都是终态：ok 由调用方跳转主界面；failed 停止自动重试并返回，
 * 由调用方等人工「重试」后再次调用本循环开启新一轮。
 * @return 结束时所处的终态（Ok 或 Failed）
 */
suspend fun runGateLoop(
    probe: suspend () -> GateProbe,
    maxFailures: Int,
    retryDelayMs: Long,
    onState: (GateState) -> Unit,
    shouldRetry: () -> Boolean
): GateState {
    var failures = 0
    while (true) {
        onState(GateState.Connecting)
        when (val r = probe()) {
            is GateProbe.Ok -> {
                onState(GateState.Ok)
                return GateState.Ok
            }
            is GateProbe.BadConfig -> {
                val failed = GateState.Failed(r.reason)
                onState(failed)
                return failed
            }
            is GateProbe.Unreachable -> {
                failures++
                if (failures >= maxFailures) {
                    val failed = GateState.Failed(r.detail)
                    onState(failed)
                    return failed
                }
            }
        }
        delay(retryDelayMs)
        if (shouldRetry()) failures = 0
    }
}

/** Tailscale 门控页：每 5s 探测 healthz；连续失败 6 次（≈30s）或配置异常进 failed 终态（诊断 + 重试/设置入口） */
@Composable
fun GateScreen(state: AppState) {
    // 不再用“能否 open -a Tailscale”判断（那是 macOS 专属，Windows 会误报）；
    // 按系统检测 tailscaled 进程/服务是否存在，只影响提示文案，不影响重试。
    var tailscaleMissing by remember { mutableStateOf(false) }
    LaunchedEffect(Unit) {
        while (true) {
            tailscaleMissing = !tailscalePresent()
            delay(10_000)
        }
    }

    LaunchedEffect(Unit) {
        AppLog.log("GATE", "门控协程启动，目标 ${runCatching { Prefs.serverUrl() }.getOrDefault("<url 解析失败>")}")
        var consumedRetryNonce = state.gateRetryNonce
        while (true) {
            val terminal = runGateLoop(
                probe = {
                    // URL 解析（含任务1 fail-fast）先行：配置异常直接 BadConfig，不做网络探测
                    val target = try {
                        Prefs.serverUrl()
                    } catch (e: IllegalStateException) {
                        return@runGateLoop GateProbe.BadConfig(e.message ?: "档案 url 配置缺失")
                    }
                    if (target.isEmpty()) {
                        return@runGateLoop GateProbe.BadConfig("目标 URL 为空")
                    }
                    try {
                        java.net.URI(target)
                    } catch (e: Exception) {
                        return@runGateLoop GateProbe.BadConfig("目标 URL 无法解析：$target（${e.message ?: "非法 URL"}）")
                    }
                    val code = try {
                        withContext(Dispatchers.IO) { Api.healthz(target) }
                    } catch (e: Throwable) {
                        AppLog.error("GATE", "healthz 抛出异常（已被吞掉过？现在记录并继续重试）", e)
                        -1
                    }
                    AppLog.log("GATE", "healthz($target) -> $code")
                    // 服务可达即放行（401 说明网络通、token 有问题，进主界面后会引导去设置）
                    if (code > 0) GateProbe.Ok
                    else GateProbe.Unreachable("healthz 返回 $code（连接失败/超时）")
                },
                maxFailures = GATE_MAX_FAILURES,
                retryDelayMs = GATE_RETRY_DELAY_MS,
                onState = { gs ->
                    state.gateState = gs
                    when (gs) {
                        is GateState.Connecting -> {
                            state.gateRetrying = true
                            state.gateMessage = "正在检测 Tailscale 连接…"
                        }
                        is GateState.Ok -> state.gateRetrying = false
                        is GateState.Failed -> {
                            state.gateRetrying = false
                            val target = runCatching { Prefs.serverUrl() }.getOrDefault("<未配置>")
                            state.gateMessage = "无法连接 $target\n${gs.reason}"
                            AppLog.log("GATE", "门控进 failed 终态：target=$target reason=${gs.reason}")
                        }
                    }
                },
                shouldRetry = {
                    if (state.gateRetryNonce != consumedRetryNonce) {
                        consumedRetryNonce = state.gateRetryNonce
                        true
                    } else false
                }
            )
            if (terminal is GateState.Ok) {
                state.screen = Screen.Main
                break
            }
            // failed 终态：自动重试已停，挂起等人工「重试」（nonce 变化）后再进下一轮状态机
            val waitFrom = consumedRetryNonce
            while (state.gateRetryNonce == waitFrom) delay(500)
        }
    }

    Surface(modifier = Modifier.fillMaxSize().background(Canvas), color = Color.Transparent) {
        Column(
            modifier = Modifier.fillMaxSize().padding(48.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.Center
        ) {
            Image(
                painter = painterResource("icon.png"),
                contentDescription = "COTYK 图标",
                contentScale = ContentScale.Fit,
                modifier = Modifier.size(96.dp)
            )
            Text(
                AppVersion.BRAND,
                style = MaterialTheme.typography.headlineLarge,
                color = Color.White,
                fontWeight = FontWeight.Bold
            )
            Text(AppVersion.SLOGAN, style = MaterialTheme.typography.titleMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
            Text(AppVersion.SUBTITLE, style = MaterialTheme.typography.bodyMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
            Spacer(Modifier.height(24.dp))
            if (state.gateRetrying) {
                CircularProgressIndicator(modifier = Modifier.size(36.dp))
                Spacer(Modifier.height(16.dp))
            }
            Text(
                state.gateMessage,
                style = MaterialTheme.typography.bodyLarge,
                color = if (state.gateState is GateState.Failed) MaterialTheme.colorScheme.error
                    else MaterialTheme.colorScheme.onSurfaceVariant,
                textAlign = TextAlign.Center
            )
            Spacer(Modifier.height(24.dp))
            if (state.gateState is GateState.Failed) {
                // failed 终态：停止自动重试，给人工出口（重试 / 打开设置修配置）
                Row(horizontalArrangement = Arrangement.spacedBy(16.dp)) {
                    GradientButton(onClick = { state.gateRetryNonce++ }) {
                        Text("重试")
                    }
                    GradientButton(onClick = { state.settingsOpen = true }) {
                        Text("打开设置")
                    }
                }
                Spacer(Modifier.height(24.dp))
            }
            GradientButton(onClick = {
                when {
                    isWindows() -> {
                        // Windows：Tailscale 已在运行时只提示，不再误报"未找到"
                        if (tailscaleMissing) {
                            Runtime.getRuntime().exec(arrayOf("cmd", "/c", "start", "", "https://tailscale.com/download"))
                        }
                    }
                    else -> {
                        try {
                            Runtime.getRuntime().exec(arrayOf("open", "-a", "Tailscale"))
                        } catch (e: Exception) {
                            tailscaleMissing = true
                        }
                    }
                }
            }) {
                Text(if (isWindows() && !tailscaleMissing) "Tailscale 已在运行" else "打开 Tailscale")
            }
            if (tailscaleMissing) {
                Spacer(Modifier.height(12.dp))
                Text(
                    "未找到 Tailscale 应用，请先到 https://tailscale.com 下载安装",
                    color = MaterialTheme.colorScheme.error,
                    style = MaterialTheme.typography.bodyMedium,
                    textAlign = TextAlign.Center
                )
            }
        }
    }
}

/** 门控连续失败阈值：6 次 × 5s ≈ 30s 进 failed 终态 */
internal const val GATE_MAX_FAILURES = 6

/** 门控轮询间隔（保持既有 5s 节奏） */
internal const val GATE_RETRY_DELAY_MS = 5_000L

private fun isWindows(): Boolean = System.getProperty("os.name").lowercase().contains("win")

/** 检测 Tailscale 是否真的在跑：Windows 查 tailscaled 进程，macOS pgrep Tailscale，Linux systemctl/tailscale status。 */
private fun tailscalePresent(): Boolean = try {
    val os = System.getProperty("os.name").lowercase()
    when {
        os.contains("win") -> {
            val p = ProcessBuilder("cmd", "/c", "tasklist", "/FI", "IMAGENAME eq tailscaled.exe").start()
            p.inputStream.bufferedReader().readText().contains("tailscaled", true)
        }
        os.contains("mac") -> ProcessBuilder("pgrep", "-f", "Tailscale").start().waitFor() == 0
        else -> ProcessBuilder("sh", "-c", "tailscale status >/dev/null 2>&1 || systemctl is-active --quiet tailscaled").start().waitFor() == 0
    }
} catch (e: Exception) {
    false
}
