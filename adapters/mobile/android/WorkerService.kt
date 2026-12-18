package app.clonoth.mobile

import android.app.AlertDialog
import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import org.json.JSONArray
import org.json.JSONObject
import java.lang.ref.WeakReference
import java.util.concurrent.Executors

/** User-started file sharing only. Neither boot nor process recreation may start it. */
internal class WorkerService : Service() {
    companion object {
        private const val CHANNEL = "worker-share"
        private const val NOTICE = 27
        private var foreground = WeakReference<MainActivity>(null)
        var current: WorkerService? = null
            private set
        fun attach(activity: MainActivity) {
            foreground = WeakReference(activity)
            current?.resumeRequest()
        }
        fun detach(activity: MainActivity) {
            if (foreground.get() !== activity) return
            foreground.clear()
            current?.pauseRequest()
        }
    }

    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private val notices by lazy { getSystemService(NotificationManager::class.java) }
    private val lock by lazy { getSystemService(KeyguardManager::class.java) }
    private val credentials by lazy { Credentials(this, worker = true) }
    private val consent = FileConsent(SystemClock::elapsedRealtime)
    private var wire: WorkerWire? = null
    private var connection = ""
    private var workerId = ""
    private var display = ""
    private var retry = 1000L
    private var received = 0L
    private var started = 0L
    private var prompt: AlertDialog? = null
    private var drawing: DeviceDrawing? = null
    private data class Call(val id: String, val session: WorkerSession, val tool: String, val args: JSONObject, val until: Long)
    @Volatile private var call: Call? = null
    @Volatile private var visible = false
    private var executing = false
    private val expireCall = Runnable { call?.let { fail(it, "手机请求已过期") } }
    var origin = ""
        private set
    var status = "连接中"
        private set

    fun sessionStatus() = consent.owner()?.let { "文件共享会话：${it.id}" } ?: "尚未授权文件访问"
    private fun notification(): Notification {
        val tap = PendingIntent.getActivity(this, NOTICE, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
        fun action(name: String, text: String): Notification.Action {
            val intent = Intent(this, WorkerService::class.java).setAction(name)
            val pending = PendingIntent.getService(this, 0, intent, PendingIntent.FLAG_IMMUTABLE)
            return Notification.Action.Builder(null, text, pending).build()
        }
        return Notification.Builder(this, CHANNEL).setSmallIcon(android.R.drawable.ic_dialog_info)
            .setContentTitle("Clonoth Worker · $display").setContentText(status)
            .setVisibility(Notification.VISIBILITY_PRIVATE).setOnlyAlertOnce(true).setOngoing(true)
            .setContentIntent(tap).addAction(action("revoke", "撤销授权")).addAction(action("stop", "断开连接")).build()
    }
    private fun update(text: String) {
        status = text
        if (current === this) notices.notify(NOTICE, notification())
    }
    private fun ready() = notices.areNotificationsEnabled() && storageGranted() &&
        notices.getNotificationChannel(CHANNEL)?.importance != NotificationManager.IMPORTANCE_NONE

    override fun onBind(intent: Intent?) = null
    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == "stop" || intent == null) shutdown()
        else if (intent.action == "revoke") {
            if (current === this) revoke() else stopSelf()
        } else if (current == null) {
            origin = intent.getStringExtra("origin").orEmpty()
            workerId = intent.getStringExtra("id").orEmpty()
            display = intent.getStringExtra("name").orEmpty()
            val key = intent.getStringExtra("join").orEmpty()
            intent.removeExtra("join")
            notices.createNotificationChannel(NotificationChannel(CHANNEL, "Worker 文件共享", NotificationManager.IMPORTANCE_LOW))
            current = this
            started = SystemClock.elapsedRealtime()
            try {
                startForeground(NOTICE, notification())
                if (!ready()) shutdown("需要通知和文件权限")
                else connect(key)
            } catch (_: Exception) { shutdown("无法启动文件共享") }
        }
        return START_NOT_STICKY
    }

    private fun connect(join: String = "") {
        if (current !== this) return
        if (!ready()) return shutdown("系统权限已撤销")
        val token = if (join.isNotEmpty()) join else runCatching { credentials.read(origin) }.getOrNull().orEmpty()
        if (!token.matches(Regex("cln_(join|dev)_[A-Za-z0-9_-]{43}"))) return shutdown("请重新核对本机凭据")
        update("正在连接")
        received = SystemClock.elapsedRealtime()
        val enrolling = join.isNotEmpty()
        val socket = WorkerWire(this) { kind, data ->
            runCatching {
                when (kind) {
                    "open" -> send(JSONObject().put("type", "hello").put("protocol_version", 1)
                        .put("worker_id", workerId).put("worker_name", display).put("namespace", "android")
                        .put("heartbeat_interval_sec", 15).put("max_concurrency", 1)
                        .put("capabilities", JSONObject().put("platform", "Android").put("session_consent", 1))
                        .put("tools", JSONArray(assets.open("worker-tools.json").bufferedReader().use { it.readText() })))
                    "frame" -> receive(requireNotNull(data), enrolling)
                    "denied" -> shutdown("实例拒绝接入，请核对设备凭据")
                    else -> disconnected()
                }
            }.onFailure { shutdown("Worker 消息或设备凭据无效") }
        }
        wire = socket
        runCatching { socket.open(origin, token) }.onFailure { shutdown("连接失败，请检查地址和 WebView") }
        if (wire === socket) main.postDelayed(tick, 15000)
    }

    private val tick = object : Runnable {
        override fun run() {
            val now = SystemClock.elapsedRealtime()
            if (!ready()) return shutdown("系统权限已撤销")
            if (now - started >= 60 * 60_000L) return shutdown("本次共享已结束")
            if (now - received > (if (connection.isEmpty()) 25000L else 55000L)) return disconnected()
            if (connection.isNotEmpty()) {
                send(JSONObject().put("type", "heartbeat").put("running_calls", if (call == null) 0 else 1))
                if (call == null && consent.owner() == null && status != "已连接，等待授权") update("已连接，等待授权")
            }
            main.postDelayed(this, 15000)
        }
    }
    private fun send(frame: JSONObject) { wire?.send(frame) }
    private fun disconnected() {
        val enrolled = connection.isNotEmpty() || workerPrefs().getString("id", null) == workerId
        reset()
        if (!enrolled) return shutdown("首次连接中断，请检查实例设备列表后重试")
        if (SystemClock.elapsedRealtime() - started >= 60 * 60_000L) return shutdown("本次共享已结束")
        update("连接中断，正在重连；原授权已取消")
        main.postDelayed({ connect() }, retry)
        retry = (retry * 2).coerceAtMost(30000L)
    }
    private fun reset() {
        main.removeCallbacksAndMessages(null)
        wire?.close()
        wire = null
        connection = ""
        consent.revoke()
        clearCall()
    }
    fun revoke() {
        consent.revoke()
        call?.let { fail(it, "手机已撤销授权") }
        if (connection.isNotEmpty()) update("已连接，等待授权")
    }
    fun shutdown(reason: String = "已断开") {
        if (current === this) {
            current = null
            reset()
            workerPrefs().edit().putString("status", reason).apply()
            if (foreground.get() != null) Toast.makeText(this, reason, Toast.LENGTH_SHORT).show()
        }
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }
    override fun onTimeout(startId: Int, fgsType: Int) { shutdown("系统已结束本次共享") }
    override fun onDestroy() {
        if (current === this) current = null
        reset()
        io.shutdownNow()
        super.onDestroy()
    }

    private fun receive(frame: JSONObject, enrolling: Boolean) {
        received = SystemClock.elapsedRealtime()
        val type = frame.getString("type")
        if (connection.isEmpty()) {
            if (type != "hello_ack" || !frame.optBoolean("accepted") || frame.optString("worker_id") != workerId ||
                frame.optInt("protocol_version") != 1) return shutdown("注册被拒绝，请检查设备和接入密钥")
            val next = frame.getString("connection_id")
            require(next.matches(Regex("[a-f0-9]{32}")))
            if (enrolling) {
                val token = frame.getString("device_token")
                require(token.matches(Regex("cln_dev_[A-Za-z0-9_-]{43}")))
                credentials.write(origin, token)
            }
            check(workerPrefs().edit().putString("origin", origin).putString("id", workerId).putString("name", display)
                .putString("status", "未连接").commit())
            connection = next
            retry = 1000L
            update("已连接，等待授权")
            return
        }
        if (type == "heartbeat_ack") return
        val id = frame.getString("call_id")
        require(id.length in 1..128)
        if (type == "cancel_tool_call") {
            if (call?.id == id) {
                clearCall()
                send(JSONObject().put("type", "tool_cancelled").put("call_id", id).put("ok", true))
                update("已连接")
            }
            return
        }
        require(type == "tool_call" && frame.getString("namespace") == "android" && call == null)
        val ctx = frame.getJSONObject("context")
        val sid = ctx.getString("session_id")
        val epoch = ctx.getString("consent_epoch")
        require(sid.matches(Regex("[A-Za-z0-9_.:-]{1,256}")) && epoch.matches(Regex("[0-9a-f]{32}")))
        val session = WorkerSession(connection, sid, ctx.getLong("session_generation"), epoch)
        val ttl = frame.getLong("deadline_ms").coerceIn(1L, 120000L)
        val next = Call(id, session, frame.getString("tool_name"), frame.getJSONObject("arguments"), received + ttl)
        call = next
        main.postDelayed(expireCall, ttl)
        resumeRequest()
    }

    private fun clearCall() {
        main.removeCallbacks(expireCall)
        call = null
        executing = false
        prompt?.dismiss()
        prompt = null
        drawing?.close()
        drawing = null
    }
    private fun finish(item: Call, result: JSONObject) {
        if (call !== item) return
        clearCall()
        send(result.put("type", "tool_result").put("call_id", item.id))
        update(if (consent.owner() == null) "已连接，等待授权" else "文件共享中 · 可随时撤销")
    }
    private fun fail(item: Call, reason: String) = finish(item, JSONObject().put("ok", false).put("error", reason))
    private fun pauseRequest() {
        visible = false
        prompt?.dismiss()
        prompt = null
        if (executing) call?.let { fail(it, "手机已离开前台") }
        else if (call != null) update("收到请求，点按返回手机确认")
    }
    private fun resumeRequest() {
        val activity = foreground.get()
        visible = activity != null && !lock.isDeviceLocked
        val item = call ?: return
        if (executing || prompt != null) return
        if (activity == null || !visible) return update("收到请求，点按返回手机确认")
        if (!ready() || SystemClock.elapsedRealtime() >= item.until) return fail(item, "权限或请求已过期")
        val file = item.tool in setOf("files", "read", "transfer")
        if (file && consent.allows(item.session)) return execute(activity, item)
        if (file) consent.revoke()
        if (!file && item.tool !in setOf("intent", "execute_js")) return fail(item, "不支持该工具")
        val text = when (item.tool) {
            "intent" -> "打开系统分享面板：\n${item.args.optString("text")}"
            "execute_js" -> "在隔离画布中预览代码，不授予文件访问。\n${item.args}"
            else -> "允许此会话在 15 分钟内列出、读取、上传共享存储文件，以及新建、复制和移动文件。结果会发给服务器及模型。仅在应用前台执行。\n\n首次请求：${item.tool} ${item.args}"
        }
        val body = TextView(activity).apply {
            setPadding(40, 28, 40, 28)
            setTextIsSelectable(true)
            this.text = "服务器：$origin\n会话：${item.session.id}\n\n$text"
        }
        update("收到请求，等待手机确认")
        prompt = AlertDialog.Builder(activity).setTitle(if (file) "允许会话共享文件？" else "确认手机操作")
            .setView(ScrollView(activity).apply { addView(body) })
            .setNegativeButton("拒绝") { _, _ -> fail(item, "手机未授权") }
            .setOnCancelListener { fail(item, "手机未授权") }
            .setPositiveButton(if (file) "允许 15 分钟" else "允许一次") { _, _ ->
                prompt = null
                if (call !== item || foreground.get() !== activity || lock.isDeviceLocked || !ready() ||
                    SystemClock.elapsedRealtime() >= item.until) fail(item, "请求已失效")
                else {
                    if (file) consent.allow(item.session)
                    execute(activity, item)
                }
            }.show()
        prompt?.getButton(AlertDialog.BUTTON_POSITIVE)?.filterTouchesWhenObscured = true
    }

    private fun execute(activity: MainActivity, item: Call) {
        executing = true
        val file = item.tool in setOf("files", "read", "transfer")
        fun active() = call === item && visible && !lock.isDeviceLocked && ready() &&
            SystemClock.elapsedRealtime() < item.until && (!file || consent.allows(item.session))
        if (!active()) return fail(item, "手机未授权")
        fun background(block: () -> JSONObject) {
            io.execute {
                val result = runCatching { check(active()); block() }
                main.post {
                    if (!active()) fail(item, "授权已结束")
                    else result.fold({ finish(item, it) }, { fail(item, "操作失败，请检查路径、大小和权限") })
                }
            }
        }
        when (item.tool) {
            "intent" -> {
                val text = item.args.optString("text")
                if (item.args.optString("action") != "share_text" || text.length !in 1..16384) return fail(item, "分享请求无效")
                val intent = Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, text)
                runCatching { activity.startActivity(Intent.createChooser(intent, "分享文本")) }
                    .onSuccess { finish(item, JSONObject().put("ok", true).put("data", JSONObject().put("result", "已打开系统分享面板"))) }
                    .onFailure { fail(item, "无法分享") }
            }
            "execute_js" -> {
                val preview = DeviceDrawing(activity)
                drawing = preview
                runCatching {
                    preview.open(item.args) { result, png ->
                        if (call !== item) return@open
                        drawing = null
                        if (result == null || !active()) fail(item, "未采用画布结果")
                        else if (png == null) finish(item, JSONObject().put("ok", true).put("data", JSONObject().put("result", result)))
                        else background { DeviceFiles.saveDrawing(item.args.getString("output"), png, ::active) }
                    }
                }.onFailure { fail(item, "无法打开画布") }
            }
            else -> {
                update("文件共享中 · 可随时撤销")
                background { DeviceFiles.run(item.tool, item.args, ::active) }
            }
        }
    }
}
