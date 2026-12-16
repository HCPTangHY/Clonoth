package app.clonoth.mobile

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.webkit.WebView
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import org.json.JSONObject
import java.net.URI
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors

class MainActivity : TauriActivity() {
    private val credentials by lazy { Credentials(this) }
    private val logins = Executors.newSingleThreadExecutor()
    private val transfers = Executors.newFixedThreadPool(3)
    private val downloads = ConcurrentHashMap.newKeySet<String>()
    private val notices by lazy { getSystemService(NotificationManager::class.java) }
    private val channel = "session"

    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge()
        super.onCreate(savedInstanceState)
        notices.createNotificationChannel(NotificationChannel(channel, "会话提醒", NotificationManager.IMPORTANCE_DEFAULT))
        val content = findViewById<android.view.View>(android.R.id.content)
        ViewCompat.setOnApplyWindowInsetsListener(content) { view, insets ->
            val safe = insets.getInsets(WindowInsetsCompat.Type.systemBars() or
                WindowInsetsCompat.Type.displayCutout() or WindowInsetsCompat.Type.ime())
            view.setPadding(safe.left, safe.top, safe.right, safe.bottom)
            WindowInsetsCompat.CONSUMED
        }
        ViewCompat.requestApplyInsets(content)
    }

    override fun onWebViewCreate(webView: WebView) {
        super.onWebViewCreate(webView)
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                webView.evaluateJavascript("window.dispatchEvent(new Event('clonoth:back',{cancelable:true}))") {
                    if (it != "false") moveTaskToBack(true)
                }
            }
        })
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return
        WebViewCompat.addWebMessageListener(webView, "ClonothAndroid", setOf("http://tauri.localhost")) {
                _, message, _, mainFrame, reply ->
            if (!mainFrame) return@addWebMessageListener
            val request = runCatching { JSONObject(message.data ?: "") }.getOrNull() ?: return@addWebMessageListener
            val id = request.optString("id")
            fun respond(value: String? = null) {
                runOnUiThread {
                    if (!isDestroyed) reply.postMessage(JSONObject().put("id", id).put("value", value).toString())
                }
            }
            val origin = request.optString("origin")
            val url = runCatching { URI(origin) }.getOrNull()
            if (url?.scheme != "https" || url.host == null || url.rawUserInfo != null ||
                origin != "https://${url.rawAuthority}") {
                respond()
                return@addWebMessageListener
            }
            when (request.optString("action")) {
                "read", "write" -> logins.execute {
                    respond(runCatching {
                        if (request.getString("action") == "read") credentials.read(origin)
                        else { credentials.write(origin, request.getString("token")); "ok" }
                    }.getOrNull())
                }
                "download" -> {
                    downloads.add(id)
                    transfers.execute {
                        val result = runCatching {
                            saveAttachment(contentResolver, origin, request.getString("ticket"), request.getString("name")) {
                                id !in downloads
                            }
                            "ok"
                        }
                        downloads.remove(id)
                        respond(result.getOrNull())
                    }
                }
                "cancel" -> downloads.remove(request.optString("transfer"))
                "permission" -> {
                    if (Build.VERSION.SDK_INT >= 33 && !notices.areNotificationsEnabled()) {
                        requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS)) {
                            respond(if (it == true) "granted" else "denied")
                        }
                    } else respond(if (notices.areNotificationsEnabled()) "granted" else "denied")
                }
                "notify" -> if (notices.areNotificationsEnabled() && !hasWindowFocus()) {
                    val tap = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
                    val notification = Notification.Builder(this, channel)
                        .setContentTitle("Clonoth")
                        .setContentText("有新的会话消息或待处理事项")
                        .setSmallIcon(android.R.drawable.ic_dialog_info)
                        .setContentIntent(tap).setAutoCancel(true).build()
                    notices.notify(1, notification)
                }
                "clear" -> notices.cancel(1)
                else -> respond()
            }
        }
    }

    override fun onResume() {
        super.onResume()
        notices.cancel(1)
    }

    override fun onDestroy() {
        downloads.clear()
        transfers.shutdownNow()
        logins.shutdown()
        super.onDestroy()
    }
}
