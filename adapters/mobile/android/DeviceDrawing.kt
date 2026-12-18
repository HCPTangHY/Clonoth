package app.clonoth.mobile

import android.annotation.SuppressLint
import android.app.AlertDialog
import android.util.Base64
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.webkit.WebViewCompat
import org.json.JSONObject
import java.util.UUID

/** Disposable output-only preview. Never add the chat bridge to this WebView. */
internal class DeviceDrawing(private val activity: MainActivity) {
    private var preview: WebView? = null
    private var dialog: AlertDialog? = null

    fun close() {
        dialog?.dismiss()
        dialog = null
        preview?.apply { stopLoading(); destroy() }
        preview = null
    }

    @SuppressLint("SetJavaScriptEnabled")
    fun open(args: JSONObject, done: (String?, ByteArray?) -> Unit) {
        val width = args.optInt("width", 512)
        val height = args.optInt("height", 512)
        val save = args.optString("output").isNotEmpty()
        require(width in 1..2048 && height in 1..2048 && args.getString("code").length in 1..32768)
        val input = JSONObject().put("code", args.getString("code"))
            .put("width", width).put("height", height).put("save", save)
        val origin = "https://${UUID.randomUUID()}.invalid"
        val page = activity.assets.open("device-draw.html").bufferedReader().use { it.readText() }
        val view = WebView(activity)
        preview = view
        view.settings.apply {
            blockNetworkLoads = true
            allowContentAccess = false
            allowFileAccess = false
            domStorageEnabled = false
            javaScriptEnabled = true
        }
        view.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest) = true
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest) =
                WebResourceResponse("text/plain", "UTF-8", null)
            override fun onPageFinished(view: WebView, url: String) {
                if (preview === view && url == "$origin/") view.evaluateJavascript("draw($input)", null)
            }
        }
        WebViewCompat.addWebMessageListener(view, "DevicePreview", setOf(origin)) { _, message, _, main, _ ->
            if (!main || preview !== view) return@addWebMessageListener
            val result = runCatching {
                val obj = JSONObject(requireNotNull(message.data))
                val text = obj.getString("text")
                require(text.length <= 16384)
                val bytes = if (save) Base64.decode(obj.getString("png"), Base64.NO_WRAP) else null
                text to bytes
            }.getOrNull()
            close()
            done(result?.first, result?.second)
        }
        dialog = AlertDialog.Builder(activity).setTitle("手机画布 · $width × $height")
            .setView(view).setNegativeButton("取消") { _, _ -> close(); done(null, null) }
            .setOnCancelListener { close(); done(null, null) }.show()
        view.loadDataWithBaseURL("$origin/", page, "text/html", "UTF-8", null)
    }
}
