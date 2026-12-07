package com.kimi.mobile

import android.app.Application
import java.util.concurrent.Executors

/**
 * Application 入口：持有 [ConnectionManager] 单例。
 * 连接的所有权在应用级，Activity 只订阅（AND-RT-02）。
 */
class CotykApp : Application() {
    companion object {
        /** 进程级单例：拦截器等无 Context 场景取 appContext 用 */
        lateinit var instance: CotykApp
            private set
    }

    lateinit var connectionManager: ConnectionManager
        private set

    private val realmExecutor = Executors.newSingleThreadExecutor()

    override fun onCreate() {
        super.onCreate()
        instance = this
        connectionManager = ConnectionManager.get(this)
        Api.inboxBaseUrl = preferredInboxUrl()
        // M4：bridge-proxy 派发取 client token 用（LedgerProxy.execute）
        Api.appContext = applicationContext
        // FIX-AUTH-2A：账本写 token 热生效——每次请求现读 SharedPreferences
        Api.ledgerTokenProvider = { Prefs.ledgerToken(this) }
        // 账本读（inbox/ideas/plans）token 热生效：配对设备 deviceToken 优先（proxy 档案场景），
        // 否则回落 Prefs 账本 token 统一读取链；都为空则读请求不带 Authorization（旧部署无鉴权）
        Api.ledgerReadTokenProvider = {
            PairingManager.loadCredentials(this)?.deviceToken
                ?.takeIf { it.isNotBlank() }
                ?: Prefs.ledgerToken(this)
        }
        // ADR-REALM-v1 M2：静默收敛（失败/桥未升级无感知，不阻塞启动）
        realmExecutor.execute {
            try { RealmConvergence.converge(this) } catch (e: Exception) { }
            // D3：启动/收敛（含切 Realm）后拉服务端能力集，绑 Realm Profile 的 realm_id 缓存
            try { RealmCapabilitiesFetcher.refresh(this) } catch (e: Exception) { }
            android.os.Handler(android.os.Looper.getMainLooper()).post { Api.inboxBaseUrl = preferredInboxUrl() }
        }
    }

    /** D1：账本地址服务端化——verified Realm 的服务端下发地址优先，
     *  last-known-good 兜底；从未收敛成功则退回显式缺省（无静默推导）。 */
    private fun preferredInboxUrl(): String {
        val profile = RealmStore.profile(this)
        if (profile?.verified == true) {
            val url = RealmStore.ledgerUrl(this, profile.realmId)
            if (url.isNotEmpty()) return url.trimEnd('/')
        }
        return Prefs.inboxUrl(this)
    }
}
