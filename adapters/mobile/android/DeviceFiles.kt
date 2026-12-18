package app.clonoth.mobile

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.os.Environment
import android.util.Base64
import android.webkit.MimeTypeMap
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.nio.ByteBuffer
import java.nio.charset.CharacterCodingException
import java.nio.file.FileAlreadyExistsException
import java.nio.file.Files
import java.nio.file.LinkOption.NOFOLLOW_LINKS
import java.nio.file.NoSuchFileException
import java.nio.file.Path
import java.nio.file.StandardOpenOption.CREATE_NEW
import java.nio.file.StandardOpenOption.WRITE
import java.nio.file.attribute.BasicFileAttributes
import java.util.PriorityQueue

/** Keep only the requested prefix. For the latest file this holds just one entry. */
internal class NewestFiles(offset: Int, limit: Int) {
    companion object {
        const val MAX_RESULTS = 10_000
    }

    init {
        require(offset in 0 until MAX_RESULTS && limit in 1..100) { "最新文件查询超出范围" }
    }

    private val capacity = minOf(offset + limit, MAX_RESULTS)
    private val order = compareByDescending<Pair<String, BasicFileAttributes>> { it.second.lastModifiedTime() }
        .thenBy { it.first }
    private val files = PriorityQueue(order.reversed())
    var hasMore = false
        private set

    fun add(name: String, attr: BasicFileAttributes) {
        if (!attr.isRegularFile) return
        val entry = name to attr
        if (files.size == capacity) {
            hasMore = true
            if (order.compare(entry, files.peek()) >= 0) return
            files.remove()
        }
        files.add(entry)
    }

    fun sorted() = files.sortedWith(order)
}

/** File sharing is authorized for the selected server when the user starts the Worker. */
internal object DeviceFiles {
    private const val MIB = 1024 * 1024
    private const val TEXT_BYTES = 64 * 1024

    private fun checkActive(active: () -> Boolean) {
        check(active() && !Thread.currentThread().isInterrupted) { "操作已取消" }
    }

    // Do not send platform exception messages containing absolute paths to the server.
    private fun operation(active: () -> Boolean, block: (Path) -> JSONObject): JSONObject {
        checkActive(active)
        return try {
            @Suppress("DEPRECATION")
            val root = Environment.getExternalStorageDirectory().canonicalFile.toPath()
            block(root).also { checkActive(active) }
        } catch (_: FileAlreadyExistsException) {
            error("目标已存在，不允许覆盖")
        } catch (_: NoSuchFileException) {
            error("文件或目录不存在")
        } catch (_: CharacterCodingException) {
            error("文件不是有效的 UTF-8 文本")
        } catch (_: SecurityException) {
            error("没有文件访问权限")
        } catch (_: IOException) {
            error("文件操作失败，请检查权限、路径和剩余空间")
        }
    }

    private fun validName(name: String): Boolean = name.isNotEmpty() && name.length <= 255 &&
        name == name.trim() && !name.startsWith('.') && !name.endsWith('.') &&
        !name.equals("Android", ignoreCase = true) && name.none {
            it == '/' || it == '\\' || it.isISOControl() || it in '\u202a'..'\u202e' || it in '\u2066'..'\u2069'
        }

    private fun attributes(path: Path): BasicFileAttributes =
        Files.readAttributes(path, BasicFileAttributes::class.java, NOFOLLOW_LINKS)

    // Check every existing ancestor, not just the final filename. A new target's
    // parent must already exist; CREATE_NEW below also rejects dangling links.
    private fun resolve(root: Path, relative: String, newTarget: Boolean = false): Path {
        require(relative.length in 1..1024) { "需要共享存储中的相对路径" }
        val parts = relative.split('/')
        require(parts.size <= 64 && parts.all(::validName)) { "不允许访问该路径" }
        var path = root
        for (index in parts.indices) {
            path = path.resolve(parts[index])
            if (index != parts.lastIndex) require(attributes(path).isDirectory) { "父目录无效" }
        }
        if (!newTarget) {
            val attr = attributes(path)
            require(attr.isDirectory || attr.isRegularFile) { "不支持链接或特殊文件" }
        }
        return path
    }

    private fun JSONObject.string(key: String): String = opt(key) as? String ?: error("缺少字符串参数 $key")
    private fun result(value: String) = JSONObject().put("ok", true).put("data", JSONObject().put("result", value))
    private fun attachment(name: String, mime: String, bytes: ByteArray): JSONObject {
        require(bytes.size in 1..MIB) { "附件必须非空且不超过 1 MiB" }
        val item = JSONObject().put("name", name).put("mime_type", mime)
            .put("base64", Base64.encodeToString(bytes, Base64.NO_WRAP))
        return result("$name (${bytes.size} B)").put("attachments", JSONArray().put(item))
    }

    private fun info(name: String, attr: BasicFileAttributes) = JSONObject().put("name", name)
        .put("type", if (attr.isDirectory) "directory" else "file")
        .put("size", attr.size()).put("modified_ms", attr.lastModifiedTime().toMillis())

    private fun list(dir: Path, args: JSONObject, active: () -> Boolean): JSONObject {
        val offset = args.optInt("offset", 0)
        val limit = args.optInt("limit", 50)
        require(offset >= 0 && limit in 1..100) { "offset 不能为负，limit 必须为 1 到 100" }
        require(attributes(dir).isDirectory) { "需要一个目录" }
        val entries = JSONArray()
        val page = JSONObject().put("entries", entries)
        val newest = if (args.optBoolean("newest_files")) NewestFiles(offset, limit) else null
        var count = 0
        Files.newDirectoryStream(dir).use { stream ->
            for (item in stream) {
                checkActive(active)
                val name = item.fileName.toString()
                if (!validName(name)) continue
                val attr = try { attributes(item) } catch (_: NoSuchFileException) { continue }
                if (newest != null) {
                    newest.add(name, attr)
                    continue
                }
                if (!attr.isDirectory && !attr.isRegularFile) continue
                if (count++ < offset) continue
                if (entries.length() == limit) {
                    page.put("next_offset", offset + limit)
                    break
                }
                entries.put(info(name, attr))
            }
        }
        if (newest != null) {
            checkActive(active)
            for ((name, attr) in newest.sorted().drop(offset)) entries.put(info(name, attr))
            if (newest.hasMore) {
                if (offset + limit < NewestFiles.MAX_RESULTS) page.put("next_offset", offset + limit)
                else page.put("truncated", true)
            }
        }
        return result(page.toString())
    }

    private fun writeNew(path: Path, active: () -> Boolean, write: (OutputStream) -> Unit) {
        checkActive(active)
        val out = Files.newOutputStream(path, CREATE_NEW, WRITE)
        try {
            out.use { write(it) }
            checkActive(active)
        } catch (e: Exception) {
            runCatching { Files.deleteIfExists(path) }
            throw e
        }
    }

    private fun copyBytes(input: InputStream, out: OutputStream, max: Long, active: () -> Boolean) {
        val buffer = ByteArray(32 * 1024)
        var size = 0L
        while (true) {
            checkActive(active)
            val n = input.read(buffer)
            if (n < 0) break
            size += n
            require(size <= max) { "文件超过大小限制" }
            out.write(buffer, 0, n)
        }
    }

    private fun readBytes(path: Path, limit: Int, active: () -> Boolean): ByteArray {
        require(attributes(path).size() <= limit) { "文件超过 $limit 字节" }
        val out = ByteArrayOutputStream()
        Files.newInputStream(path, NOFOLLOW_LINKS).use { copyBytes(it, out, limit.toLong(), active) }
        return out.toByteArray()
    }

    private fun thumbnail(path: Path, active: () -> Boolean): JSONObject {
        require(attributes(path).size() <= 32L * MIB) { "缩略图原文件不能超过 32 MiB" }
        val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        Files.newInputStream(path, NOFOLLOW_LINKS).use { BitmapFactory.decodeStream(it, null, opts) }
        require(opts.outWidth in 1..32768 && opts.outHeight in 1..32768) { "图片无效或尺寸过大" }
        opts.inJustDecodeBounds = false
        opts.inSampleSize = 1
        while (maxOf(opts.outWidth, opts.outHeight) > 384 * opts.inSampleSize) opts.inSampleSize *= 2
        checkActive(active)
        val bitmap = Files.newInputStream(path, NOFOLLOW_LINKS).use { BitmapFactory.decodeStream(it, null, opts) }
            ?: error("无法解码图片")
        try {
            checkActive(active)
            require(bitmap.width <= 384 && bitmap.height <= 384) { "无法按比例缩小图片" }
            val out = ByteArrayOutputStream()
            check(bitmap.compress(Bitmap.CompressFormat.PNG, 100, out)) { "无法生成缩略图" }
            return attachment("preview.png", "image/png", out.toByteArray())
        } finally {
            bitmap.recycle()
        }
    }

    fun run(tool: String, args: JSONObject, active: () -> Boolean): JSONObject = operation(active) { root ->
        val relative = args.string("path")
        val action = if (tool == "read") args.string("mode") else args.string("action")
        if (tool == "files" && action == "list") {
            return@operation list(if (relative.isEmpty()) root else resolve(root, relative), args, active)
        }
        if (tool == "files" && action == "mkdir") {
            val target = resolve(root, relative, newTarget = true)
            checkActive(active)
            Files.createDirectory(target)
            return@operation result(relative)
        }
        if (tool == "transfer" && action == "save_text") {
            val bytes = args.string("text").toByteArray(Charsets.UTF_8)
            require(bytes.size <= TEXT_BYTES) { "文本不能超过 64 KiB" }
            writeNew(resolve(root, relative, newTarget = true), active) { it.write(bytes) }
            return@operation result(relative)
        }
        val source = resolve(root, relative)
        val attr = attributes(source)
        if (tool == "read" && action == "info") return@operation result(info(source.fileName.toString(), attr).toString())
        require(attr.isRegularFile) { "需要普通文件" }
        when (tool to action) {
            "files" to "copy", "files" to "move" -> {
                val to = args.string("to")
                val target = resolve(root, to, newTarget = true)
                checkActive(active)
                if (action == "move") {
                    require(!Files.exists(target, NOFOLLOW_LINKS)) { "目标已存在，不允许覆盖" }
                    Files.move(source, target) // No REPLACE_EXISTING or ATOMIC_MOVE (which may overwrite).
                } else {
                    Files.newInputStream(source, NOFOLLOW_LINKS).use { input ->
                        writeNew(target, active) { copyBytes(input, it, attr.size(), active) }
                    }
                }
                result(to)
            }
            "read" to "text" -> {
                val bytes = readBytes(source, TEXT_BYTES, active)
                require(0.toByte() !in bytes) { "不支持二进制文本" }
                result(Charsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(bytes)).toString())
            }
            "read" to "thumbnail" -> thumbnail(source, active)
            "transfer" to "upload" -> {
                val name = source.fileName.toString()
                val mime = MimeTypeMap.getSingleton().getMimeTypeFromExtension(name.substringAfterLast('.', "").lowercase())
                attachment(name, mime ?: "application/octet-stream", readBytes(source, MIB, active))
            }
            else -> error("不支持的文件操作")
        }
    }

    fun saveDrawing(name: String, png: ByteArray, active: () -> Boolean): JSONObject = operation(active) { root ->
        require(validName(name) && name.endsWith(".png", ignoreCase = true)) { "请指定 PNG 文件名，不含目录" }
        require(png.size in 1..16 * MIB) { "PNG 文件不能超过 16 MiB" }
        val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(png, 0, png.size, opts)
        require(opts.outMimeType == "image/png" && opts.outWidth in 1..4096 && opts.outHeight in 1..4096) { "PNG 无效或尺寸过大" }
        val directory = "Pictures/Clonoth"
        for (folder in listOf("Pictures", directory)) {
            val dir = resolve(root, folder, newTarget = true)
            checkActive(active)
            if (!Files.exists(dir, NOFOLLOW_LINKS)) Files.createDirectory(dir)
            require(attributes(dir).isDirectory) { "绘图目录无效" }
        }
        val path = "$directory/$name"
        writeNew(resolve(root, path, newTarget = true), active) { it.write(png) }
        result(path)
    }
}
