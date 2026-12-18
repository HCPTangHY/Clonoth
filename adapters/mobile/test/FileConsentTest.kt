package app.clonoth.mobile

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class FileConsentTest {
    @Test fun boundToOneLiveSession() {
        var time = 100L
        val gate = FileConsent { time }
        val a = WorkerSession("a", "first", 0, "initial")
        val b = a.copy(id = "second")
        assertFalse(gate.allows(a))
        gate.allow(a)
        assertTrue(gate.allows(a))
        assertFalse(gate.allows(b))
        assertFalse(gate.allows(a.copy(connection = "b")))
        assertFalse(gate.allows(a.copy(generation = 1)))
        assertFalse(gate.allows(a.copy(policy = "new")))
        time += 899999
        assertTrue(gate.allows(a))
        time++
        assertFalse(gate.allows(a))
        gate.allow(a)
        gate.allow(b)
        assertFalse(gate.allows(a))
        assertTrue(gate.allows(b))
        gate.revoke()
        assertFalse(gate.allows(b))
    }
}
