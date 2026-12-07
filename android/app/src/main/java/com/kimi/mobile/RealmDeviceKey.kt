package com.kimi.mobile

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import java.security.KeyPairGenerator
import java.security.KeyStore
import java.security.Signature
import java.security.interfaces.ECPublicKey
import java.security.spec.ECGenParameterSpec

/**
 * ADR-REALM-v1 M3：每 Realm 派生设备密钥（Android Keystore，不可导出）。
 * 防跨 Realm 稳定追踪标识：密钥按 realm_id 派生，不同 Realm 密钥无关联。
 * 旧身份一次性绑定后退役（绑定/退役记录在 RealmStore；旧 token 保留兼容）。
 */
object RealmDeviceKey {
    private const val PROVIDER = "AndroidKeyStore"

    fun alias(realmId: String) = "realm_dev_$realmId"

    /** 取/生成该 Realm 的 EC P-256 密钥对；Keystore 不可用（如 JVM 测试）返回 null。 */
    fun ensureKeyPair(ctx: Context, realmId: String): java.security.KeyPair? {
        return try {
            val ks = KeyStore.getInstance(PROVIDER).apply { load(null) }
            if (!ks.containsAlias(alias(realmId))) {
                val gen = KeyPairGenerator.getInstance(KeyProperties.KEY_ALGORITHM_EC, PROVIDER)
                gen.initialize(
                    KeyGenParameterSpec.Builder(
                        alias(realmId),
                        KeyProperties.PURPOSE_SIGN or KeyProperties.PURPOSE_VERIFY
                    )
                        .setDigests(KeyProperties.DIGEST_SHA256)
                        .setAlgorithmParameterSpec(ECGenParameterSpec("secp256r1"))
                        .build()
                )
                gen.generateKeyPair()
            }
            val cert = ks.getCertificate(alias(realmId))
            val priv = ks.getKey(alias(realmId), null) as java.security.PrivateKey
            java.security.KeyPair(cert.publicKey, priv)
        } catch (e: Exception) {
            null
        }
    }

    /** 用该 Realm 设备密钥签名（SHA256withECDSA，base64）；不可用返回 null。 */
    fun sign(ctx: Context, realmId: String, data: ByteArray): String? {
        return try {
            val ks = KeyStore.getInstance(PROVIDER).apply { load(null) }
            val priv = ks.getKey(alias(realmId), null) as java.security.PrivateKey
            val sig = Signature.getInstance("SHA256withECDSA")
            sig.initSign(priv)
            sig.update(data)
            android.util.Base64.encodeToString(sig.sign(), android.util.Base64.NO_WRAP)
        } catch (e: Exception) {
            null
        }
    }

    /** 该 Realm 设备公钥的指纹（上报/绑定校验用）；不可用返回空。 */
    fun publicKeyFingerprint(ctx: Context, realmId: String): String {
        val kp = ensureKeyPair(ctx, realmId) ?: return ""
        val pub = kp.public as? ECPublicKey ?: return ""
        return RealmCrypto.fingerprint(pub.encoded)
    }
}
