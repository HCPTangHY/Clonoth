package app.clonoth.mobile

/** Volatile, never stored. A new connection, session generation or policy requires a new decision. */
internal data class WorkerSession(val connection: String, val id: String, val generation: Long, val policy: String)

internal class FileConsent(private val now: () -> Long) {
    private data class Grant(val owner: WorkerSession, val until: Long)
    @Volatile private var grant: Grant? = null

    fun allow(session: WorkerSession) { grant = Grant(session, now() + 15 * 60_000L) }
    fun revoke() { grant = null }
    fun owner(): WorkerSession? = grant?.takeIf { now() < it.until }?.owner
    fun allows(session: WorkerSession): Boolean = session == owner()
}
