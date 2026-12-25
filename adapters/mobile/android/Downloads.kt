package app.clonoth.mobile

import android.content.ClipData
import android.content.ClipboardManager
import android.content.ContentResolver
import android.content.Context
import android.content.ContentValues
import android.provider.MediaStore.Downloads
import android.util.Base64
import androidx.core.content.FileProvider
import java.io.File
import java.io.IOException
import java.io.OutputStream
import java.net.URL
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.TimeUnit
import javax.net.ssl.HttpsURLConnection
import org.json.JSONObject

// Both paths publish to Downloads only after the complete file has arrived.
private fun publishAttachment(resolver: ContentResolver, name: String, cancelled: () -> Boolean,
                              mime: String = "application/octet-stream", write: (OutputStream) -> Unit) {
    val filename = name.substringAfterLast('/').substringAfterLast('\\').trim().trimEnd('.')
    require(filename.isNotEmpty() && filename.length <= 255 && filename.none { it.isISOControl() })
    val values = ContentValues().apply {
        put(Downloads.DISPLAY_NAME, filename)
        put(Downloads.MIME_TYPE, mime)
        put(Downloads.IS_PENDING, 1)
    }
    val uri = checkNotNull(resolver.insert(Downloads.EXTERNAL_CONTENT_URI, values))
    try {
        checkNotNull(resolver.openOutputStream(uri)).use(write)
        check(!cancelled())
        values.clear()
        values.put(Downloads.IS_PENDING, 0)
        check(resolver.update(uri, values, null, null) == 1)
    } catch (e: Exception) {
        resolver.delete(uri, null, null)
        throw e
    }
}

// Ordinary HTTPS servers issue a single-use ticket for this transfer.
fun saveAttachment(resolver: ContentResolver, origin: String, ticket: String, name: String,
                   cancelled: () -> Boolean) {
    require(ticket.matches(Regex("[a-zA-Z0-9_-]{43}")))
    val connection = URL("$origin/v1/attachments/download").openConnection() as HttpsURLConnection
    try {
        connection.instanceFollowRedirects = false
        connection.connectTimeout = 15000
        connection.readTimeout = 30000
        connection.useCaches = false
        connection.doOutput = true
        connection.requestMethod = "POST"
        connection.setRequestProperty("Content-Type", "application/x-www-form-urlencoded")
        connection.setRequestProperty("Accept-Encoding", "identity")
        connection.outputStream.use { it.write("ticket=$ticket".toByteArray()) }
        check(connection.responseCode == 200 && !cancelled())
        publishAttachment(resolver, name, cancelled) { output ->
            var received = 0L
            connection.inputStream.use { input ->
                val buffer = ByteArray(65536)
                while (true) {
                    if (cancelled()) throw IOException("Cancelled")
                    val count = input.read(buffer)
                    if (count < 0) break
                    output.write(buffer, 0, count)
                    received += count
                }
            }
            val total = connection.contentLengthLong
            check(total < 0 || total == received)
        }
    } finally {
        connection.disconnect()
    }
}

// Only this private directory is mapped by FileProvider. Retain the current
// clipboard entry for pasting, and remove stale files on startup or next copy.
internal fun cleanClipboardImages(context: Context, keep: File? = null) {
    val cutoff = System.currentTimeMillis() - TimeUnit.HOURS.toMillis(1)
    File(context.cacheDir, "clipboard-images").listFiles()?.forEach { file ->
        if (file != keep && (file.lastModified() < cutoff || (keep != null && file.extension == "png"))) file.delete()
    }
}

private fun copyImage(context: Context, cancelled: () -> Boolean, write: (OutputStream) -> Unit) {
    val dir = File(context.cacheDir, "clipboard-images")
    check(dir.isDirectory || dir.mkdirs() || dir.isDirectory)
    val temporary = File.createTempFile("image-", ".part", dir)
    val image = File(dir, "${temporary.nameWithoutExtension}.png")
    try {
        temporary.outputStream().use(write)
        // Serialize publication so concurrent copies cannot delete one another.
        synchronized(InstanceDownload::class.java) {
            check(!cancelled() && temporary.renameTo(image))
            val uri = FileProvider.getUriForFile(context, "${context.packageName}.fileprovider", image)
            val clip = ClipData.newUri(context.contentResolver, "Clonoth", uri)
            check(!cancelled())
            context.getSystemService(ClipboardManager::class.java).setPrimaryClip(clip)
            cleanClipboardImages(context, image)
        }
    } catch (e: Exception) {
        temporary.delete()
        image.delete()
        throw e
    }
}

// Use the bytes, never the WebView-supplied extension, to identify raster files.
private fun imageFormat(bytes: ByteArray): String {
    val header = String(bytes, 0, minOf(bytes.size, 16), Charsets.ISO_8859_1)
    return when {
        header.startsWith("\u0089PNG\r\n\u001a\n") -> "png"
        header.startsWith("\u00ff\u00d8\u00ff") -> "jpeg"
        header.startsWith("GIF87a") || header.startsWith("GIF89a") -> "gif"
        header.startsWith("RIFF") && header.startsWith("WEBP", 8) -> "webp"
        header.startsWith("BM") -> "bmp"
        header.startsWith("ftypavif", 4) || header.startsWith("ftypavis", 4) -> "avif"
        else -> error("Unsupported image format")
    }
}

// Accept one chunk at a time, and discard partial files if the page disappears.
internal class InstanceDownload {
    private class Chunk(val request: JSONObject, val reply: (String?) -> Unit)
    private val parts = ArrayBlockingQueue<Chunk>(1)
    @Volatile private var cancelled = false

    fun offer(request: JSONObject, reply: (String?) -> Unit) =
        !cancelled && parts.offer(Chunk(request, reply))

    fun cancel() {
        cancelled = true
        parts.offer(Chunk(JSONObject()) {}) // Wake the writer if it is waiting for another chunk.
    }

    fun save(context: Context) {
        var part = parts.remove()
        var awaitingChunk = false
        try {
            check(!cancelled)
            val first = part.request
            val mode = first.optString("mode")
            val total = first.getString("total").toInt()
            val image = mode == "copy" || mode == "save"
            require(if (image) total in 1..32 * 1024 * 1024 else total in 0..24 * 1024 * 1024)
            fun decode(offset: Int): ByteArray {
                check(!cancelled)
                val request = part.request
                require(request.getString("offset").toInt() == offset && request.getString("total").toInt() == total)
                val data = request.getString("data")
                val size = minOf(total - offset, 48 * 1024)
                require(data.length == (size + 2) / 3 * 4)
                return Base64.decode(data, Base64.NO_WRAP).also { require(it.size == size) }
            }
            var bytes = decode(0)
            val format = if (image) imageFormat(bytes) else ""
            fun write(output: OutputStream) {
                var offset = 0
                while (true) {
                    check(!cancelled)
                    output.write(bytes)
                    offset += bytes.size
                    if (offset == total) break
                    awaitingChunk = true
                    part.reply("ok")
                    part = checkNotNull(parts.poll(30, TimeUnit.SECONDS))
                    awaitingChunk = false
                    bytes = decode(offset)
                }
            }
            when (mode) {
                "copy" -> {
                    require(format == "png")
                    copyImage(context, { cancelled }, ::write)
                }
                "save" -> {
                    val name = first.getString("name")
                    val ext = name.substringAfterLast('.', "").lowercase()
                    val matches = ext == format || (ext == "jpg" && format == "jpeg") || (ext == "apng" && format == "png")
                    val filename = if (matches) name else "$name.$format"
                    publishAttachment(context.contentResolver, filename, { cancelled }, "image/$format", ::write)
                }
                "session" -> {
                    val name = first.getString("name")
                    require(name.matches(Regex("session-[a-zA-Z0-9_-]{1,12}\\.clonoth")))
                    require(bytes.size >= 4 && bytes.copyOfRange(0, 4).contentEquals(byteArrayOf(80, 75, 3, 4)))
                    publishAttachment(context.contentResolver, name, { cancelled }, write = ::write)
                }
                "" -> publishAttachment(context.contentResolver, first.getString("name"), { cancelled }, write = ::write)
                else -> error("Unsupported transfer")
            }
            part.reply("ok")
        } catch (_: Exception) {
            if (!awaitingChunk) part.reply(null)
        }
    }
}
