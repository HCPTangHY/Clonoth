package app.clonoth.mobile

import android.Manifest
import android.app.AlertDialog
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.Settings
import android.text.InputType
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import java.net.URI
import java.util.UUID
import org.json.JSONObject

internal fun Context.storageGranted() = if (Build.VERSION.SDK_INT >= 30) Environment.isExternalStorageManager()
    else checkSelfPermission(Manifest.permission.WRITE_EXTERNAL_STORAGE) == PackageManager.PERMISSION_GRANTED &&
        checkSelfPermission(Manifest.permission.READ_EXTERNAL_STORAGE) == PackageManager.PERMISSION_GRANTED

internal fun Context.workerPrefs() = getSharedPreferences("worker-profile", Context.MODE_PRIVATE)

/** Only native input can start the Worker. The chat document cannot read the form. */
internal class WorkerSettings(private val activity: MainActivity) {
    private var dialog: AlertDialog? = null
    fun dismiss() { dialog?.dismiss(); dialog = null }

    fun open() {
        if (dialog?.isShowing == true) return
        val prefs = activity.workerPrefs()
        val saved = prefs.getString("origin", "").orEmpty()
        val active = WorkerService.current
        val form = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val pad = (20 * resources.displayMetrics.density).toInt()
            setPadding(pad, pad, pad, pad)
        }
        fun label(s: String) = TextView(activity).apply { text = s; form.addView(this) }
        fun field(hintText: String, initial: String = "") = EditText(activity).apply {
            hint = hintText
            setSingleLine()
            setText(initial)
            importantForAutofill = EditText.IMPORTANT_FOR_AUTOFILL_NO
            form.addView(this)
        }
        val box = AlertDialog.Builder(activity).setTitle("本机 Worker 设置")
            .setView(ScrollView(activity).apply { addView(form) }).setNegativeButton("关闭", null)
        if (active != null) {
            label("${active.status}\n${active.origin}\n${active.sessionStatus()}")
            label("断开或重连后需要重新确认会话。系统文件权限请在 Android 设置中管理。")
            box.setPositiveButton("断开连接") { _, _ -> active.shutdown() }
                .setNeutralButton("撤销会话授权") { _, _ -> active.revoke() }
            dialog = box.show()
            return
        }
        val enrolled = saved.isNotEmpty()
        label(prefs.getString("status", "未连接").orEmpty())
        label("设备名称")
        val name = field("设备名称", prefs.getString("name", Build.MODEL).orEmpty())
        label("Worker 服务器（与聊天登录独立）")
        val address = field("https://…", saved).apply { isEnabled = !enrolled }
        val secret = if (enrolled) null else field("接入密钥或完整连接配置").apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        label("首次连接请允许通知和共享存储访问。一次连接最长 1 小时；文件共享限手机解锁且应用在前台时使用，按会话确认，有效期 15 分钟。")
        val error = label("")
        box.setPositiveButton("连接", null)
        if (enrolled) box.setNeutralButton("忘记设备") { _, _ ->
            dialog = AlertDialog.Builder(activity).setTitle("清除本机设备凭据？")
                .setMessage("仅清除手机保存的凭据。请另在目标实例撤销旧设备。")
                .setNegativeButton("取消", null).setPositiveButton("清除") { _, _ ->
                    runCatching {
                        Credentials(activity, worker = true).write(saved, "")
                        check(prefs.edit().clear().commit())
                    }.onFailure { Toast.makeText(activity, "凭据清除失败", Toast.LENGTH_LONG).show() }
                }.show()
        }
        val view = box.show()
        dialog = view
        view.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
            val raw = secret?.text?.toString()?.trim().orEmpty()
            val config = if (raw.startsWith("{")) runCatching { JSONObject(raw) }.getOrNull() else null
            val token = config?.optString("token") ?: raw
            val target = address.text.toString().trim().removeSuffix("/").ifEmpty { config?.optString("supervisor").orEmpty().removeSuffix("/") }
            val uri = runCatching { URI(target) }.getOrNull()
            val host = uri?.host.orEmpty().lowercase()
            val display = name.text.toString().trim()
            if (uri == null || host.isEmpty() || uri.host != host || uri.rawUserInfo != null || target != "https://${uri.rawAuthority}" ||
                uri.port == 0 || uri.port > 65535 || host.endsWith('.') ||
                (host.matches(Regex("cln[0-9]+-.*")) && !host.startsWith("cln3-")) ||
                (config != null && target != config.optString("supervisor").removeSuffix("/")) ||
                ((host.startsWith("cln3-") || host.endsWith(".invalid")) && !host.matches(Regex("cln3-[a-z2-7]{51}[aq]\\.[a-z0-9.-]+\\.invalid")))) {
                error.text = "请核对 HTTPS 或 cln3 实例地址，不含路径、账号和参数。"
                return@setOnClickListener
            }
            address.setText(target)
            if (display.length !in 1..64 || display.any { it.isISOControl() }) {
                error.text = "设备名称需要 1 到 64 个字符。"; return@setOnClickListener
            }
            if (!enrolled && !token.matches(Regex("cln_join_[A-Za-z0-9_-]{43}"))) {
                error.text = "请填写实例的 Worker 接入密钥。"; return@setOnClickListener
            }
            if (!activity.getSystemService(NotificationManager::class.java).areNotificationsEnabled()) {
                error.text = "启用通知后再点击连接。"
                if (Build.VERSION.SDK_INT >= 33) activity.requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 385)
                else activity.startActivity(Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, activity.packageName))
                return@setOnClickListener
            }
            if (!activity.storageGranted()) {
                error.text = "请在系统中授权文件访问，返回后再次点击连接。"
                if (Build.VERSION.SDK_INT >= 30) {
                    runCatching { activity.startActivity(Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION,
                        Uri.parse("package:${activity.packageName}"))) }.onFailure { error.text = "请在系统设置中启用所有文件访问权限。" }
                } else activity.requestPermissions(arrayOf(Manifest.permission.READ_EXTERNAL_STORAGE, Manifest.permission.WRITE_EXTERNAL_STORAGE), 386)
                return@setOnClickListener
            }
            val id = prefs.getString("id", null) ?: "android-${UUID.randomUUID()}"
            runCatching {
                activity.startForegroundService(Intent(activity, WorkerService::class.java)
                    .putExtra("origin", target).putExtra("id", id).putExtra("name", display).putExtra("join", token))
            }.onSuccess { secret?.text?.clear(); view.dismiss() }.onFailure { error.text = "无法开始共享，请检查系统通知和后台限制。" }
        }
    }
}
