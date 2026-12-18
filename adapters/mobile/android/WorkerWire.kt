package app.clonoth.mobile

import android.annotation.SuppressLint
import android.content.Context
import android.os.Handler
import android.os.Looper
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.webkit.WebViewCompat
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.util.UUID
import java.util.concurrent.TimeUnit

/** A fresh transport per attempt. No redirects, URL credentials, chat bridge or cookie jar. */
internal class WorkerWire(private val context: Context, private val event: (String, JSONObject?) -> Unit) {
    private val main = Handler(Looper.getMainLooper())
    private var web: WebView? = null
    private var direct: WebSocket? = null
    private var closed = false
    private fun emit(kind: String, frame: JSONObject? = null) {
        main.post { if (!closed) event(kind, frame) }
    }

    // Only return a status code or exception class. WebSocket reasons and
    // exception messages may contain URLs or other untrusted server data.
    private fun lost(reason: String) = emit("close", JSONObject().put("reason", reason))

    fun open(origin: String, token: String) {
        if (origin.startsWith("https://cln3-")) return relay(origin, token)
        val request = Request.Builder().url("$origin/v1/ws/worker").header("Authorization", "Bearer $token").build()
        direct = client.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) = emit("open")
            override fun onMessage(webSocket: WebSocket, text: String) {
                val value = if (text.length <= 262144) runCatching { JSONObject(text) }.getOrNull() else null
                if (value == null) lost("消息格式或长度异常") else emit("frame", value)
            }
            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) = lost("WebSocket $code")
            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) =
                lost(response?.let { "HTTP ${it.code}" } ?: t.javaClass.simpleName)
        })
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun relay(origin: String, token: String) {
        // A random, non-routable origin. Only the APK's script can send frames to this listener.
        val local = "https://${UUID.randomUUID()}.invalid"
        val view = WebView(context)
        web = view
        view.settings.apply {
            allowContentAccess = false
            allowFileAccess = false
            domStorageEnabled = false
            javaScriptEnabled = true
        }
        view.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest) = true
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                val url = request.url.toString()
                if (url == "$local/worker-relay.js") return WebResourceResponse("application/javascript", "UTF-8", context.assets.open("worker-relay.js"))
                if (request.method == "POST" && request.url.scheme == "https" && request.url.path?.endsWith("/auth") == true) return null
                return WebResourceResponse("text/plain", "UTF-8", null)
            }
            override fun onPageFinished(view: WebView, url: String) {
                if (!closed && url == "$local/") view.evaluateJavascript("WorkerRelay.start(${JSONObject.quote(origin)},${JSONObject.quote(token)})", null)
            }
        }
        WebViewCompat.addWebMessageListener(view, "WorkerPort", setOf(local)) { _, msg, _, top, _ ->
            if (top && !closed) {
                val raw = msg.data.orEmpty()
                val value = if (raw.length <= 262144) runCatching { JSONObject(raw) }.getOrNull() else null
                when (value?.optString("event")) {
                    "open" -> emit("open")
                    "frame" -> emit("frame", value.optJSONObject("data"))
                    "denied" -> emit("denied")
                    else -> lost("中继连接关闭")
                }
            }
        }
        val page = """<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'self'; connect-src https: wss:"><script src="/worker-relay.js"></script>"""
        view.loadDataWithBaseURL("$local/", page, "text/html", "UTF-8", null)
    }

    fun send(value: JSONObject) {
        if (closed) return
        val socket = direct
        if (socket != null) {
            if (!socket.send(value.toString())) lost("发送失败")
        } else web?.evaluateJavascript("WorkerRelay.send(JSON.parse(${JSONObject.quote(value.toString())}))", null)
    }

    fun close() {
        closed = true
        direct?.cancel()
        direct = null
        web?.apply { stopLoading(); destroy() }
        web = null
    }

    companion object {
        // The protocol already has acknowledged heartbeats. A second OkHttp
        // ping timer can tear down a live connection after a short suspension.
        private val client = OkHttpClient.Builder().followRedirects(false).followSslRedirects(false)
            .retryOnConnectionFailure(false).connectTimeout(12, TimeUnit.SECONDS).build()
    }
}
