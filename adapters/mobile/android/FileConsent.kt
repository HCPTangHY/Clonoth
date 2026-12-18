package app.clonoth.mobile

/** Granted only by a manual start. A transport retry never grants or restores access. */
internal class FileConsent {
    @Volatile private var target: String? = null

    fun allow(origin: String) {
        require(origin.isNotBlank())
        target = origin
    }
    fun revoke() { target = null }
    fun allows(origin: String): Boolean = target == origin

    companion object {
        fun isFile(tool: String) = tool == "files" || tool == "read" || tool == "transfer"
    }
}
