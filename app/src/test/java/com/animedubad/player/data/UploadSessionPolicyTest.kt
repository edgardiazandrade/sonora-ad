package com.animedubad.player.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files

class UploadSessionPolicyTest {
    @Test
    fun onlyRenewOnceForMissingRecord() {
        val missing = """{"detail":"Credencial de cliente no reconocida."}"""
        assertTrue(UploadSessionPolicy.canRenew(401, missing, false))
        assertFalse(UploadSessionPolicy.canRenew(401, missing, true))
        for (status in listOf(403, 429, 502, 503, 504)) {
            assertFalse(UploadSessionPolicy.canRenew(status, missing, false))
        }
        for (
            body in listOf(
                "",
                "error",
                """{"detail":"Credencial de cliente revocada."}""",
                """{"detail":"Credencial de cliente inválida."}""",
                """{"detail":"Credencial de cliente expirada."}""",
                """{"detail":"Credencial de cliente inválida o revocada."}""",
            )
        ) {
            assertFalse(UploadSessionPolicy.canRenew(401, body, false))
        }
    }

    @Test
    fun pendingLocalJobPolicyNormalizesKeysChecksFreshnessAndDecidesResumeAction() {
        val k1 = PendingLocalJobPolicy.buildKey("https://sonora-ad.onrender.com/", "ABC123", 2048L, "BOTH")
        val k2 = PendingLocalJobPolicy.buildKey("https://sonora-ad.onrender.com", "abc123", 2048L, "both")
        assertEquals(k1, k2)

        val now = 1_000_000_000L
        assertTrue(PendingLocalJobPolicy.isFresh(now - 60_000L, now))
        assertFalse(PendingLocalJobPolicy.isFresh(now - PendingLocalJobPolicy.DEFAULT_MAX_AGE_MS - 1L, now))
        assertFalse(PendingLocalJobPolicy.isFresh(0L, now))

        assertEquals(
            PendingLocalJobPolicy.ResumeAction.DOWNLOAD_READY,
            PendingLocalJobPolicy.decideResumeAction("completed", "COMPLETED"),
        )
        assertEquals(
            PendingLocalJobPolicy.ResumeAction.POLL_EXISTING,
            PendingLocalJobPolicy.decideResumeAction("queued", "QUEUED"),
        )
        assertEquals(
            PendingLocalJobPolicy.ResumeAction.POLL_EXISTING,
            PendingLocalJobPolicy.decideResumeAction("processing", "ANALYZING"),
        )
        assertEquals(
            PendingLocalJobPolicy.ResumeAction.REUPLOAD_REUSING_PROXY,
            PendingLocalJobPolicy.decideResumeAction("failed", "RECOVERABLE"),
        )
        assertEquals(
            PendingLocalJobPolicy.ResumeAction.CLEAR_AND_START_FRESH,
            PendingLocalJobPolicy.decideResumeAction("failed", "FAILED"),
        )
        assertEquals(
            PendingLocalJobPolicy.ResumeAction.CLEAR_AND_START_FRESH,
            PendingLocalJobPolicy.decideResumeAction("cancelled", "CANCELLED"),
        )
        assertEquals(
            PendingLocalJobPolicy.ResumeAction.CLEAR_AND_START_FRESH,
            PendingLocalJobPolicy.decideResumeAction(null, null),
        )
    }

    @Test
    fun findReusableProxyValidatesFileNameAndSize() {
        val tempRoot = Files.createTempDirectory("sonorad_proxy_reuse_").toFile()
        try {
            val proxyDir = ProxyCacheManager.proxyDirectory(tempRoot)
            val valid = File(proxyDir, "proxy_ep1.mp4").apply { writeBytes(ByteArray(4096) { 1 }) }
            val tiny = File(proxyDir, "proxy_tiny.mp4").apply { writeBytes(ByteArray(128) { 1 }) }

            assertNotNull(ProxyCacheManager.findReusableProxy(tempRoot, valid.name))
            assertNull(ProxyCacheManager.findReusableProxy(tempRoot, tiny.name))
            assertNull(ProxyCacheManager.findReusableProxy(tempRoot, "missing.mp4"))
            assertNull(ProxyCacheManager.findReusableProxy(tempRoot, "../escape.mp4"))
            assertNull(ProxyCacheManager.findReusableProxy(tempRoot, "sub/proxy_ep1.mp4"))
            assertNull(ProxyCacheManager.findReusableProxy(tempRoot, ""))
        } finally {
            tempRoot.deleteRecursively()
        }
    }
}
