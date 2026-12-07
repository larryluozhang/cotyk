package com.kimi.mobile

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * client token（配对设备凭证 device_token）的 Keystore 加密存储。
 *
 * ADR-REALM-v1 M4 配套：device_token 是 app 访问账本/bridge-proxy 的 client
 * 凭证，此前与 device_id/realm_id 一起明文落 SharedPreferences（pairing_store）。
 * 现改为：AES/GCM 密钥由 Android Keystore 托管（不可导出），密文
 * （iv+ciphertext base64）落盘；Keystore 不可用（JVM 单测等）降级明文并
 * 标记 degraded=true（行为与旧版一致，不阻断配对）。
 *
 * 迁移：首次读取时若发现旧明文 device_token，自动加密重写并删明文键。
 */
object SecureTokenStore {
    private const val PROVIDER = "AndroidKeyStore"
    private const val KEY_ALIAS = "cotyk_client_token_v1"
    private const val PREFS_NAME = "pairing_store"
    private const val KEY_TOKEN_ENC = "device_token_enc"
    private const val KEY_TOKEN_PLAIN = "device_token"
    private const val TRANSFORMATION = "AES/GCM/NoPadding"

    private fun sp(ctx: Context) =
        ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    /** Keystore 可用性（进程内缓存；单测 JVM 无 AndroidKeyStore → false） */
    @Volatile private var keystoreAvailable: Boolean? = null

    fun keystoreAvailable(): Boolean {
        keystoreAvailable?.let { return it }
        val ok = try {
            KeyStore.getInstance(PROVIDER).apply { load(null) }
            true
        } catch (e: Exception) { false }
        keystoreAvailable = ok
        return ok
    }

    private fun secretKey(): SecretKey? {
        return try {
            val ks = KeyStore.getInstance(PROVIDER).apply { load(null) }
            (ks.getKey(KEY_ALIAS, null) as? SecretKey) ?: run {
                val gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, PROVIDER)
                gen.init(
                    KeyGenParameterSpec.Builder(
                        KEY_ALIAS,
                        KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
                    )
                        .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                        .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                        .setKeySize(256)
                        .build()
                )
                gen.generateKey()
            }
        } catch (e: Exception) { null }
    }

    fun encrypt(plain: String): String? {
        val key = secretKey() ?: return null
        return try {
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.ENCRYPT_MODE, key)
            val iv = cipher.iv
            val ct = cipher.doFinal(plain.toByteArray(Charsets.UTF_8))
            Base64.encodeToString(iv, Base64.NO_WRAP) + ":" + Base64.encodeToString(ct, Base64.NO_WRAP)
        } catch (e: Exception) { null }
    }

    fun decrypt(enc: String): String? {
        val key = secretKey() ?: return null
        return try {
            val (ivB64, ctB64) = enc.split(":", limit = 2).takeIf { it.size == 2 } ?: return null
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, Base64.decode(ivB64, Base64.NO_WRAP)))
            String(cipher.doFinal(Base64.decode(ctB64, Base64.NO_WRAP)), Charsets.UTF_8)
        } catch (e: Exception) { null }
    }

    /** 写入 client token：Keystore 可用时密文落盘并清明文键；不可用时明文落盘（旧行为） */
    fun saveToken(ctx: Context, token: String) {
        if (keystoreAvailable()) {
            val enc = encrypt(token)
            if (enc != null) {
                sp(ctx).edit().putString(KEY_TOKEN_ENC, enc).remove(KEY_TOKEN_PLAIN).apply()
                return
            }
        }
        sp(ctx).edit().putString(KEY_TOKEN_PLAIN, token).remove(KEY_TOKEN_ENC).apply()
    }

    /** 读取 client token：密文优先；旧明文自动迁移（加密重写 + 删明文键） */
    fun loadToken(ctx: Context): String? {
        val s = sp(ctx)
        val enc = s.getString(KEY_TOKEN_ENC, null)
        if (!enc.isNullOrEmpty()) {
            decrypt(enc)?.let { return it }
            // 密文损坏/密钥失效：清掉，让上层按未配对处理
            s.edit().remove(KEY_TOKEN_ENC).apply()
        }
        val plain = s.getString(KEY_TOKEN_PLAIN, null)?.takeIf { it.isNotBlank() } ?: return null
        // 旧明文迁移：Keystore 可用即加密重写
        if (keystoreAvailable()) {
            encrypt(plain)?.let { enc2 ->
                s.edit().putString(KEY_TOKEN_ENC, enc2).remove(KEY_TOKEN_PLAIN).apply()
            }
        }
        return plain
    }

    fun clearToken(ctx: Context) {
        sp(ctx).edit().remove(KEY_TOKEN_ENC).remove(KEY_TOKEN_PLAIN).apply()
    }
}
