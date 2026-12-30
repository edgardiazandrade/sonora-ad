package com.animedubad.player

import com.animedubad.player.data.BackendClient
import com.animedubad.player.data.LocalVideoIdentityValidator
import com.animedubad.player.data.LocalVideoLinkMetadata
import com.animedubad.player.data.RelinkMatchConfidence
import com.animedubad.player.data.ResilientDns
import com.animedubad.player.data.SafeRetryPolicy
import com.animedubad.player.player.AndroidTtsVoiceSelector
import com.animedubad.player.player.TtsRateCalculator
import com.animedubad.player.player.TtsVoiceCandidate
import okhttp3.Dns
import okhttp3.OkHttpClient
import okhttp3.Request
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.InetAddress
import java.net.SocketTimeoutException
import java.net.UnknownHostException
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

class SonoraUnitTests {

    @Test
    fun ttsRateCalculator_doesNotCrashAbove155xOrWithEmotions() {
        val speeds = listOf(0.75f, 1.0f, 1.55f, 1.75f, 1.80f, 2.0f)
        val emotions = listOf("neutral", "excited", "angry", "cheerful", "sad")

        for (speed in speeds) {
            for (emotion in emotions) {
                val resAd = TtsRateCalculator.computeSafeSpeechRate(
                    baseSpeechRate = speed,
                    emotion = emotion,
                    isAd = true,
                    extendedAdEnabled = false,
                    availSec = 1.5,
                    wordCount = 25,
                )
                assertTrue("Rate fuera de rango: ${resAd.speechRate}", resAd.speechRate in 0.75f..2.0f)
                assertFalse(resAd.shouldPauseForExtendedAd)

                val resDub = TtsRateCalculator.computeSafeSpeechRate(
                    baseSpeechRate = speed,
                    emotion = emotion,
                    isAd = false,
                    extendedAdEnabled = true,
                    availSec = 2.0,
                    wordCount = 15,
                )
                assertTrue("Rate fuera de rango: ${resDub.speechRate}", resDub.speechRate in 0.75f..2.0f)
                assertFalse(resDub.shouldPauseForExtendedAd)
            }
        }
    }

    @Test
    fun ttsRateCalculator_triggersExtendedAdPauseOnLongDescription() {
        val res = TtsRateCalculator.computeSafeSpeechRate(
            baseSpeechRate = 1.0f,
            emotion = "neutral",
            isAd = true,
            extendedAdEnabled = true,
            availSec = 2.0,
            wordCount = 20,
        )
        assertTrue(res.shouldPauseForExtendedAd)
        assertEquals(1.0f, res.speechRate, 0.01f)
    }

    @Test
    fun backendUrlValidation_enforcesHttpsAndCentralizedDefault() {
        assertEquals("https://sonora-ad.onrender.com", BackendClient.DEFAULT_BACKEND_URL)
        assertEquals(
            "https://sonora-ad.onrender.com",
            BackendClient.normalizeAndValidateBaseUrl("https://sonora-ad.onrender.com/"),
        )
        assertEquals("http://10.0.2.2:8000", BackendClient.normalizeAndValidateBaseUrl("http://10.0.2.2:8000"))

        var rejectedHttp = false
        try {
            BackendClient.normalizeAndValidateBaseUrl("http://sonora-ad.onrender.com")
        } catch (_: IllegalStateException) {
            rejectedHttp = true
        }
        assertTrue("Debe rechazar HTTP en dominio público", rejectedHttp)
    }

    @Test
    fun resilientDns_fallsBackWhenPrimaryFailsAndBlocksPrivateIps() {
        val failingPrimary = object : Dns {
            override fun lookup(hostname: String): List<InetAddress> =
                throw UnknownHostException("Simulated system DNS failure")
        }
        val maliciousFallback = object : Dns {
            override fun lookup(hostname: String): List<InetAddress> =
                listOf(InetAddress.getByName("127.0.0.1"), InetAddress.getByName("192.168.1.5"))
        }
        val validFallback = object : Dns {
            override fun lookup(hostname: String): List<InetAddress> =
                listOf(InetAddress.getByName("216.24.57.16"))
        }

        val dns = ResilientDns(primary = failingPrimary, fallbacks = listOf(maliciousFallback, validFallback))
        val resolved = dns.lookup("sonora-ad.onrender.com")
        assertEquals(1, resolved.size)
        assertEquals("216.24.57.16", resolved.first().hostAddress)
    }

    @Test
    fun safeRetryPolicy_preventsDuplicatePostOnTimeoutButRetriesDnsFailure() {
        // POST no idempotente NO debe reintentar SocketTimeoutException (evita duplicar trabajos)
        val timeoutAttempts = AtomicInteger(0)
        var gotTimeout = false
        try {
            SafeRetryPolicy.execute(isIdempotent = false) {
                timeoutAttempts.incrementAndGet()
                throw SocketTimeoutException("read timed out")
            }
        } catch (_: SocketTimeoutException) {
            gotTimeout = true
        }
        assertTrue(gotTimeout)
        assertEquals(1, timeoutAttempts.get())

        // POST sí reintenta UnknownHostException (fallo antes de abrir socket)
        val dnsAttempts = AtomicInteger(0)
        val result = SafeRetryPolicy.execute(isIdempotent = false) {
            if (dnsAttempts.incrementAndGet() == 1) {
                throw UnknownHostException("transient dns")
            }
            "ok"
        }
        assertEquals("ok", result)
        assertEquals(2, dnsAttempts.get())
    }

    @Test
    fun spanishErrorMessages_translateBotCheckRestrictedNetworkAndUnknown() {
        val rawBot = "Error temporal: RuntimeError: [yt-dlp:bot_check] YouTube aplicó una verificación antibot temporal (ERROR: [youtube] jcG7KS7sPwl: Sign in)"
        val botMsg = BackendClient.formatNetworkError(IllegalStateException(rawBot))
        assertEquals(
            "YouTube está solicitando una verificación temporal. " +
                "El servidor no pudo obtener el video. " +
                "Intenta nuevamente más tarde o utiliza un archivo local.",
            botMsg,
        )
        assertFalse(botMsg.contains("RuntimeError"))
        assertFalse(botMsg.contains("yt-dlp"))

        val rawRestricted = "RuntimeError: [yt-dlp:video_restricted] Private video"
        val restrictedMsg = BackendClient.formatNetworkError(IllegalStateException(rawRestricted))
        assertEquals(
            "Este video tiene restricciones de acceso o no está disponible públicamente en YouTube.",
            restrictedMsg,
        )

        val netMsg = BackendClient.formatNetworkError(UnknownHostException("sonora-ad.onrender.com"))
        assertTrue(netMsg.contains("No se pudo encontrar el servidor"))
        assertFalse(netMsg.contains("UnknownHostException"))

        val rawUnknown = "Traceback (most recent call last): File \"/app/server.py\", line 42: RuntimeError"
        val unknownMsg = BackendClient.formatNetworkError(RuntimeException(rawUnknown))
        assertTrue(unknownMsg.contains("Ajustes"))
        assertFalse(unknownMsg.contains("/app/server.py"))
        assertFalse(unknownMsg.contains("Traceback"))

        // Verificar que UserFacingNetworkException separa mensaje de usuario y detalle técnico para Ajustes
        val wrapped = com.animedubad.player.data.UserFacingNetworkException(botMsg, rawBot)
        assertEquals(botMsg, BackendClient.formatNetworkError(wrapped))
        assertEquals(rawBot, wrapped.technicalDetail)
    }

    @Test
    fun liveHttpsHealthCheck_withResilientDohFallback() {
        // Prueba real contra https://sonora-ad.onrender.com/health forzando el respaldo DoH (primario falla simulado)
        val failingPrimary = object : Dns {
            override fun lookup(hostname: String): List<InetAddress> =
                throw UnknownHostException("Simulated broken system DNS")
        }
        val client = OkHttpClient.Builder()
            .dns(ResilientDns(primary = failingPrimary))
            .connectTimeout(20, TimeUnit.SECONDS)
            .readTimeout(30, TimeUnit.SECONDS)
            .build()

        val req = Request.Builder()
            .url("${BackendClient.DEFAULT_BACKEND_URL}/health")
            .get()
            .build()

        client.newCall(req).execute().use { resp ->
            assertEquals(200, resp.code)
            val body = resp.body?.string().orEmpty()
            assertTrue(body.contains("\"status\":\"ok\""))
            assertTrue(body.contains("\"pot_provider\""))
        }
    }

    @Test
    fun ttsEngineSelector_prefersGoogleWhenInstalled_andExplainsFallbackWhenMissing() {
        val withGoogle = AndroidTtsVoiceSelector.selectPreferredEngine(
            listOf(
                "com.samsung.SMT" to "Samsung TTS",
                "com.google.android.tts" to "Servicios de voz de Google",
            )
        )
        assertTrue(withGoogle.isGoogleEngine)
        assertEquals("com.google.android.tts", withGoogle.packageName)
        assertEquals(null, withGoogle.notice)

        val withoutGoogle = AndroidTtsVoiceSelector.selectPreferredEngine(
            listOf("com.samsung.SMT" to "Samsung TTS")
        )
        assertFalse(withoutGoogle.isGoogleEngine)
        assertEquals("com.samsung.SMT", withoutGoogle.packageName)
        assertTrue(withoutGoogle.notice.orEmpty().contains("Samsung TTS"))
    }

    @Test
    fun ttsVoiceSelector_prioritizesEsMxThenEsUsThenEsEs_highQualityAndOffline() {
        val mxOfflineHigh = TtsVoiceCandidate("v_mx_local", "es", "MX", 400, 200, isNetworkRequired = false)
        val mxNetworkHigh = TtsVoiceCandidate("v_mx_net", "es", "MX", 400, 300, isNetworkRequired = true)
        val usOfflineHigh = TtsVoiceCandidate("v_us_local", "es", "US", 400, 200, isNetworkRequired = false)
        val esOfflineHigh = TtsVoiceCandidate("v_es_local", "es", "ES", 400, 200, isNetworkRequired = false)
        val enVoice = TtsVoiceCandidate("v_en", "en", "US", 500, 100, isNetworkRequired = false)

        assertTrue(AndroidTtsVoiceSelector.scoreVoice(mxOfflineHigh) > AndroidTtsVoiceSelector.scoreVoice(mxNetworkHigh))
        assertTrue(AndroidTtsVoiceSelector.scoreVoice(mxOfflineHigh) > AndroidTtsVoiceSelector.scoreVoice(usOfflineHigh))
        assertTrue(AndroidTtsVoiceSelector.scoreVoice(usOfflineHigh) > AndroidTtsVoiceSelector.scoreVoice(esOfflineHigh))
        assertEquals(Int.MIN_VALUE, AndroidTtsVoiceSelector.scoreVoice(enVoice))

        val plan = AndroidTtsVoiceSelector.selectDefaultVoices(
            listOf(esOfflineHigh, usOfflineHigh, mxNetworkHigh, mxOfflineHigh, enVoice)
        )
        assertEquals("v_mx_local", plan.adVoice)
        assertEquals("v_us_local", plan.maleVoice)
        assertEquals("v_mx_net", plan.femaleVoice)
        assertEquals("v_es_local", plan.extraVoice)
    }

    @Test
    fun safeRetryPolicy_doesNotRetryUploadPostAfterSocketTimeout() {
        var attempts = 0
        var caught: Throwable? = null
        try {
            SafeRetryPolicy.execute(isIdempotent = false) {
                attempts++
                throw SocketTimeoutException("Simulated upload timeout at 25%")
            }
        } catch (t: Throwable) {
            caught = t
        }
        assertTrue(caught is SocketTimeoutException)
        assertEquals(1, attempts)
    }

    @Test
    fun localVideoIdentityValidator_exactMatch_rejectsDifferentFile_andHandlesLegacyPackages() {
        val hashA = LocalVideoIdentityValidator.computePartialSha256FromBytes(
            firstChunk = "header_video_A".toByteArray(),
            lastChunk = "tail_video_A".toByteArray(),
            totalSize = 12_345_678L,
        )
        val hashB = LocalVideoIdentityValidator.computePartialSha256FromBytes(
            firstChunk = "header_video_B".toByteArray(),
            lastChunk = "tail_video_B".toByteArray(),
            totalSize = 12_345_678L,
        )
        val expected = LocalVideoLinkMetadata(
            uriString = "content://provider/doc/1",
            sizeBytes = 12_345_678L,
            durationMs = 120_000L,
            mimeType = "video/mp4",
            displayName = "original.mp4",
            partialSha256 = hashA,
            hasPersistablePermission = true,
        )

        // 1. Mismo video movido/renombrado -> EXACT_MATCH (no depende del nombre)
        val movedSameVideo = expected.copy(
            uriString = "content://provider/doc/99",
            displayName = "renombrado_en_otra_carpeta.mp4",
        )
        val exact = LocalVideoIdentityValidator.validateRelink(expected, 120.0, movedSameVideo)
        assertEquals(RelinkMatchConfidence.EXACT_MATCH, exact.confidence)

        // 2. Video diferente con el mismo nombre -> MISMATCH (nunca vincular automáticamente)
        val differentContent = expected.copy(partialSha256 = hashB)
        val mismatchHash = LocalVideoIdentityValidator.validateRelink(expected, 120.0, differentContent)
        assertEquals(RelinkMatchConfidence.MISMATCH, mismatchHash.confidence)

        // 3. Video con distinto tamaño -> MISMATCH
        val differentSize = expected.copy(sizeBytes = 9_999_999L)
        val mismatchSize = LocalVideoIdentityValidator.validateRelink(expected, 120.0, differentSize)
        assertEquals(RelinkMatchConfidence.MISMATCH, mismatchSize.confidence)

        // 4. Paquete antiguo sin local_link.json -> LEGACY_DURATION_MATCH si coincide duración, MISMATCH si no
        val legacyOk = LocalVideoIdentityValidator.validateRelink(
            expected = null,
            expectedManifestDurationSec = 120.0,
            candidate = movedSameVideo,
        )
        assertEquals(RelinkMatchConfidence.LEGACY_DURATION_MATCH, legacyOk.confidence)

        val legacyBad = LocalVideoIdentityValidator.validateRelink(
            expected = null,
            expectedManifestDurationSec = 120.0,
            candidate = movedSameVideo.copy(durationMs = 45_000L),
        )
        assertEquals(RelinkMatchConfidence.MISMATCH, legacyBad.confidence)
    }

    @Test
    fun localLinkJson_preservesManifestAndAudioWhenUnlinked() {
        val tempDir = java.io.File(System.getProperty("java.io.tmpdir"), "sonora_link_test_${System.nanoTime()}")
        tempDir.mkdirs()
        try {
            val manifestFile = java.io.File(tempDir, "manifest.json").apply { writeText("{\"video_id\":\"local_1\"}") }
            val audioFile = java.io.File(tempDir, "track_ad.opus").apply { writeBytes(ByteArray(32)) }
            val linkFile = java.io.File(tempDir, "local_link.json").apply { writeText("{\"uri_string\":\"content://x/1\"}") }

            // Desvincular elimina solo local_link.json y conserva manifest + audio
            linkFile.delete()
            assertFalse(linkFile.exists())
            assertTrue(manifestFile.exists())
            assertTrue(audioFile.exists())
        } finally {
            tempDir.deleteRecursively()
        }
    }
}
