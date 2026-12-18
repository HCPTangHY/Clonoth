package app.clonoth.mobile

/** One heartbeat schedule for routine traffic and for checking an existing link after resume. */
internal class WorkerHeartbeat {
    companion object {
        const val INTERVAL_MS = 12_000L
        const val HANDSHAKE_MS = 25_000L
        const val PROBE_MS = 8_000L
    }

    private var received = 0L
    private var probeUntil = 0L

    fun received(now: Long) {
        received = now
        probeUntil = 0L
    }

    fun probe(now: Long): Boolean {
        if (probeUntil != 0L) return false
        probeUntil = now + PROBE_MS
        return true
    }

    fun expired(now: Long, connected: Boolean): Boolean = when {
        !connected -> now - received >= HANDSHAKE_MS
        probeUntil != 0L -> now >= probeUntil
        else -> now - received >= 3 * INTERVAL_MS
    }
}
