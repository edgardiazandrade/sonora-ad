package com.animedubad.player

import com.animedubad.player.data.BackendClient
import com.animedubad.player.data.ResilientDns
import com.animedubad.player.data.SafeRetryPolicy
import com.animedubad.player.player.TtsRateCalculator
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
}
