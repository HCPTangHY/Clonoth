package app.clonoth.mobile

import java.nio.file.Files
import java.nio.file.attribute.BasicFileAttributes
import java.nio.file.attribute.FileTime
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class FileConsentTest {
    @Test fun sharingLastsOnlyForTheManualStart() {
        val target = "https://worker.example"
        val gate = FileConsent()
        assertFalse(gate.allows(target))
        gate.allow(target)
        assertTrue(gate.allows(target))
        assertFalse(gate.allows("https://other.example"))
        assertFalse(FileConsent().allows(target))
        gate.revoke()
        assertFalse(gate.allows(target))
        gate.allow(target)
        assertTrue(gate.allows(target))
    }

    @Test fun healthyResumeChecksTheLiveLinkInsteadOfReplacingIt() {
        val link = WorkerHeartbeat()
        link.received(0)
        assertFalse(link.expired(24_999, false))
        assertTrue(link.expired(25_000, false))
        link.received(30_000)
        assertFalse(link.expired(65_999, true))
        assertTrue(link.expired(66_000, true))
        assertTrue(link.probe(95_000))
        assertFalse(link.probe(96_000))
        assertFalse(link.expired(102_999, true))
        assertTrue(link.expired(103_000, true))
        link.received(104_000)
        assertTrue(link.probe(105_000))
        link.received(105_100)
        assertFalse(link.expired(113_000, true))
    }

    @Test fun newestFilesKeepOnlyTheRequestedPrefix() {
        val dir = Files.createTempDirectory("newest")
        try {
            val file = Files.createFile(dir.resolve("sample"))
            val latest = NewestFiles(0, 1)
            val page = NewestFiles(1, 2)
            val capped = NewestFiles(NewestFiles.MAX_RESULTS - 1, 100)
            val folder = Files.readAttributes(dir, BasicFileAttributes::class.java)
            latest.add("folder", folder)
            assertTrue(latest.sorted().isEmpty())
            for ((name, time) in listOf("old" to 1000L, "b" to 3000L, "a" to 3000L, "middle" to 2000L)) {
                Files.setLastModifiedTime(file, FileTime.fromMillis(time))
                val attr = Files.readAttributes(file, BasicFileAttributes::class.java)
                latest.add(name, attr)
                page.add(name, attr)
            }
            assertEquals(listOf("a"), latest.sorted().map { it.first })
            assertEquals(listOf("b", "middle"), page.sorted().drop(1).map { it.first })
            assertTrue(page.hasMore)
            val attr = Files.readAttributes(file, BasicFileAttributes::class.java)
            repeat(NewestFiles.MAX_RESULTS + 1) { capped.add(it.toString(), attr) }
            assertEquals(NewestFiles.MAX_RESULTS, capped.sorted().size)
            assertTrue(capped.hasMore)
            assertTrue(runCatching { NewestFiles(Int.MAX_VALUE, 1) }.isFailure)
        } finally {
            dir.toFile().deleteRecursively()
        }
    }

    @Test fun onlyFileToolsCanRunWithoutAnActivity() {
        for (tool in listOf("files", "read", "transfer")) assertTrue(FileConsent.isFile(tool))
        for (tool in listOf("intent", "execute_js", "unknown", "")) assertFalse(FileConsent.isFile(tool))
    }
}
