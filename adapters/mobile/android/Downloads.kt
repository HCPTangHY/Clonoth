package app.clonoth.mobile

import android.content.ContentResolver
import android.content.ContentValues
import android.provider.MediaStore.Downloads
import java.io.IOException
import java.net.URL
import javax.net.ssl.HttpsURLConnection

// Only the server's single-use, 30-second ticket crosses the download bridge.
// Publish the file to Downloads once, after the last byte has arrived.
fun saveAttachment(resolver: ContentResolver, origin: String, ticket: String, name: String,
                   cancelled: () -> Boolean) {
    require(ticket.matches(Regex("[a-zA-Z0-9_-]{43}")))
    val filename = name.substringAfterLast('/').substringAfterLast('\\').trim().trimEnd('.')
    require(filename.isNotEmpty() && filename.length <= 255 && filename.none { it.isISOControl() })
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
        val values = ContentValues().apply {
            put(Downloads.DISPLAY_NAME, filename)
            put(Downloads.MIME_TYPE, "application/octet-stream")
            put(Downloads.IS_PENDING, 1)
        }
        val uri = checkNotNull(resolver.insert(Downloads.EXTERNAL_CONTENT_URI, values))
        try {
            var received = 0L
            connection.inputStream.use { input ->
                checkNotNull(resolver.openOutputStream(uri)).use { output ->
                    val buffer = ByteArray(65536)
                    while (true) {
                        if (cancelled()) throw IOException("Cancelled")
                        val count = input.read(buffer)
                        if (count < 0) break
                        output.write(buffer, 0, count)
                        received += count
                    }
                }
            }
            val total = connection.contentLengthLong
            check(!cancelled() && (total < 0 || total == received))
            values.clear()
            values.put(Downloads.IS_PENDING, 0)
            check(resolver.update(uri, values, null, null) == 1)
        } catch (e: Exception) {
            resolver.delete(uri, null, null)
            throw e
        }
    } finally {
        connection.disconnect()
    }
}
