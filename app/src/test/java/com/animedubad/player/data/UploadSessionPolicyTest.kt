package com.animedubad.player.data

import org.junit.Assert.*
import org.junit.Test

class UploadSessionPolicyTest {
    @Test fun onlyRenewOnceForMissingRecord() {
        val missing = """{"detail":"Credencial de cliente no reconocida."}"""
        assertTrue(UploadSessionPolicy.canRenew(401, missing, false))
        assertFalse(UploadSessionPolicy.canRenew(401, missing, true))
        for (status in listOf(403, 429, 502, 504))
            assertFalse(UploadSessionPolicy.canRenew(status, missing, false))
        for (body in listOf("", "error", """{"detail":"Credencial de cliente revocada."}""",
                """{"detail":"Credencial de cliente inválida o revocada."}"""))
            assertFalse(UploadSessionPolicy.canRenew(401, body, false))
    }
}
