package app.clonoth.mobile

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

// The WebView receives the current credential only in memory. Bind each
// ciphertext to its server so moving a preference cannot move a login.
class Credentials(context: Context, private val worker: Boolean = false) {
    private val prefs = context.getSharedPreferences(if (worker) "worker-credentials" else "credentials", Context.MODE_PRIVATE)
    private val key by lazy {
        val provider = "AndroidKeyStore"
        val alias = if (worker) "clonoth-worker" else "clonoth-login"
        val store = KeyStore.getInstance(provider).apply { load(null) }
        store.getKey(alias, null) as? SecretKey ?: KeyGenerator.getInstance("AES", provider).run {
            init(KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256).build())
            generateKey()
        }
    }

    fun read(origin: String): String {
        val value = prefs.getString(origin, null) ?: return ""
        val bytes = Base64.decode(value, Base64.NO_WRAP)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, bytes, 0, 12))
        cipher.updateAAD(origin.toByteArray())
        return cipher.doFinal(bytes, 12, bytes.size - 12).toString(Charsets.UTF_8)
    }

    fun write(origin: String, token: String) {
        if (token.isEmpty()) {
            check(prefs.edit().remove(origin).commit())
            return
        }
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, key)
        cipher.updateAAD(origin.toByteArray())
        val bytes = cipher.iv + cipher.doFinal(token.toByteArray())
        check(prefs.edit().putString(origin, Base64.encodeToString(bytes, Base64.NO_WRAP)).commit())
    }
}
