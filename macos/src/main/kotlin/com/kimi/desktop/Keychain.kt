package com.kimi.desktop

import java.util.concurrent.TimeUnit

/**
 * P1c（macOS）：client token 存储升级 Keychain——Prefs(config.properties) 不再明文落盘。
 *
 * 实现走 macOS 自带 `security` CLI（login keychain，generic password），无需 JNI/第三方库；
 * service 统一前缀 [SERVICE]，account = 逻辑键（device_token / prefs_inbox_token /
 * prefs_registry_token / host_profile_token.<profileId>）。
 *
 * 平台策略：
 * - macOS：读 miss 时返回 null（调用方回退 Prefs 旧值并迁移）；写成功即清 Prefs 明文。
 * - 非 macOS：supported=false，所有方法 no-op/返回 null，调用方维持 Prefs 存储（行为同旧版）。
 * - 测试：backend 可替换为内存 Map，避免单测触碰真实登录钥匙串。
 */
object Keychain {
    private const val SERVICE = "com.cotyk.desktop"
    private const val WRITE_TIMEOUT_MS = 5_000L

    /** 逻辑键常量（account 名） */
    const val ACCOUNT_DEVICE_TOKEN = "device_token"
    const val ACCOUNT_LEDGER_TOKEN = "prefs_inbox_token"
    const val ACCOUNT_REGISTRY_TOKEN = "prefs_registry_token"

    fun accountForProfile(profileId: String) = "host_profile_token.$profileId"

    val isMac: Boolean
        get() = System.getProperty("os.name").lowercase().contains("mac")

    /** 可替换后端：测试注入内存实现；null = 真实 security CLI。 */
    interface Backend {
        fun get(account: String): String?
        fun set(account: String, value: String): Boolean
        fun delete(account: String)
    }

    @Volatile
    var backend: Backend? = null

    val supported: Boolean get() = backend != null || isMac

    private fun runSecurity(args: List<String>, input: String? = null): Pair<Int, String> {
        val pb = ProcessBuilder(listOf("security") + args)
        pb.redirectErrorStream(true)
        val proc = pb.start()
        if (input != null) {
            proc.outputStream.use { it.write(input.toByteArray(Charsets.UTF_8)) }
        } else {
            proc.outputStream.close()
        }
        val out = proc.inputStream.readBytes().toString(Charsets.UTF_8)
        if (!proc.waitFor(WRITE_TIMEOUT_MS, TimeUnit.MILLISECONDS)) {
            proc.destroyForcibly()
            return -1 to "timeout"
        }
        return proc.exitValue() to out.trim()
    }

    /** 读：返回 null = 无此条目（或非 mac 无后端）；空串条目视为无。 */
    fun get(account: String): String? {
        backend?.let { return it.get(account)?.takeIf { v -> v.isNotEmpty() } }
        if (!isMac) return null
        val (code, out) = runSecurity(
            listOf("find-generic-password", "-s", SERVICE, "-a", account, "-w")
        )
        if (code != 0) return null
        return out.takeIf { it.isNotEmpty() }
    }

    /** 写：true = 已入 Keychain（调用方可清 Prefs 明文）；false = 不支持/失败（保留 Prefs）。 */
    fun set(account: String, value: String): Boolean {
        backend?.let { it.set(account, value); return true }
        if (!isMac) return false
        // -U：存在即更新；-w 经 stdin 传入避免密码出现在进程参数表（ps 可见）。
        val (code, _) = runSecurity(
            listOf("add-generic-password", "-U", "-s", SERVICE, "-a", account, "-w"),
            input = value
        )
        return code == 0
    }

    /**
     * 事务化写入：set 成功后立即 get 读回比对，一致才返回 true（调用方据此才允许删除旧明文兜底）。
     *
     * 为什么需要读回：`security` CLI 的 add-generic-password 在 login keychain 锁定/无头
     * （锁屏、SSH 会话、LaunchDaemon 无 WindowServer 上下文）场景下并非总是可靠失败——
     * 部分系统版本上 CLI 对锁定的 keychain 仍返回 0（静默不落盘）或对无 ACL 条目交互式
     * 弹授权框（无头时挂起到超时）。只信退出码会在「写假成功」时删掉旧明文，
     * 下次读不出 → 全主机 401（2026-11-30 实证链）。读回比对把「写成功」定义为
     * 「确实能读回来」，任一步失败返回 false，调用方保留旧值继续从文件读，功能不中断。
     */
    fun setVerified(account: String, value: String): Boolean {
        if (value.isEmpty()) return false
        if (!set(account, value)) return false
        val readBack = get(account) ?: return false
        return readBack == value
    }

    fun delete(account: String) {
        backend?.let { it.delete(account); return }
        if (!isMac) return
        runSecurity(listOf("delete-generic-password", "-s", SERVICE, "-a", account))
    }
}
