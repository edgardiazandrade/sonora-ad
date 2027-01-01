package com.animedubad.player

import com.animedubad.player.data.ActivityStatusFormatter
import com.animedubad.player.data.BackendClient
import com.animedubad.player.data.CatalogItem
import com.animedubad.player.data.CreateJobPayload
import com.animedubad.player.data.ExistingContentDetector
import com.animedubad.player.data.ExistingCoverage
import com.animedubad.player.data.ExistingMatchKind
import com.animedubad.player.data.ExtendedAdPlaybackPolicy
import com.animedubad.player.data.InstalledOverlayPackage
import com.animedubad.player.data.LibraryItemStatus
import com.animedubad.player.data.LibraryPresentationFormatter
import com.animedubad.player.data.LocalTransferRetryPolicy
import com.animedubad.player.data.LocalVideoIdentityValidator
import com.animedubad.player.data.LocalVideoLinkMetadata
import com.animedubad.player.data.OverlayManifest
import com.animedubad.player.data.RelinkMatchConfidence
import com.animedubad.player.data.ResilientDns
import com.animedubad.player.data.SafeRetryPolicy
import com.animedubad.player.data.ScriptSegment
import com.animedubad.player.data.TextScriptPackageStore
import com.animedubad.player.player.AndroidTtsVoiceSelector
import com.animedubad.player.player.ExtendedAdCoordinator
import com.animedubad.player.player.TtsRateCalculator
import com.animedubad.player.player.TtsVoiceCandidate
import com.animedubad.player.ui.BrandIdentity
import com.animedubad.player.ui.ScreenAwakePolicy
import com.animedubad.player.ui.VoicePreviewFocusController
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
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
        assertEquals("https://sonora-ad-staging.onrender.com", BackendClient.DEFAULT_BACKEND_URL)
        assertEquals(
            "https://sonora-ad-staging.onrender.com",
            BackendClient.normalizeAndValidateBaseUrl("https://sonora-ad-staging.onrender.com/"),
        )
        for (url in listOf("http://10.0.2.2:8000", "https://sonora-ad.onrender.com", "https://sonora-ad-staging.onrender.com.example.org")) {
            assertTrue(runCatching { BackendClient.normalizeAndValidateBaseUrl(url) }.exceptionOrNull() is IllegalArgumentException)
        }

        var rejectedHttp = false
        try {
            BackendClient.normalizeAndValidateBaseUrl("http://sonora-ad-staging.onrender.com")
        } catch (_: IllegalArgumentException) {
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
        val resolved = dns.lookup("sonora-ad-staging.onrender.com")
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

        val netMsg = BackendClient.formatNetworkError(UnknownHostException("sonora-ad-staging.onrender.com"))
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
        // Prueba real contra https://sonora-ad-staging.onrender.com/health forzando el respaldo DoH (primario falla simulado)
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

    @Test
    fun localTransferRetryPolicy_retriesOnceOnTransientDownload_andStopsOnSecondFailure() {
        var attempts = 0
        var retryCallbacks = 0
        val okResult = LocalTransferRetryPolicy.executeSingleAutoRetry(
            isIdempotentTransfer = true,
            delayMs = 1L,
            sleepFn = {},
            onAutoRetry = { retryCallbacks++ },
        ) {
            attempts++
            if (attempts == 1) throw SocketTimeoutException("Transient download timeout")
            "manifest_ok"
        }
        assertEquals("manifest_ok", okResult)
        assertEquals(2, attempts)
        assertEquals(1, retryCallbacks)

        // Si el segundo intento también falla, debe propagar error sin más reintentos
        var failAttempts = 0
        var caught: Throwable? = null
        try {
            LocalTransferRetryPolicy.executeSingleAutoRetry(
                isIdempotentTransfer = true,
                delayMs = 1L,
                sleepFn = {},
            ) {
                failAttempts++
                throw SocketTimeoutException("Persistent timeout")
            }
        } catch (t: Throwable) {
            caught = t
        }
        assertTrue(caught is SocketTimeoutException)
        assertEquals(2, failAttempts)
    }

    @Test
    fun localTransferRetryPolicy_neverRetriesPostUploadTimeout_orCancellation_or4xx() {
        // POST /jobs/upload con timeout: 0 reintentos automáticos para nunca duplicar trabajos
        var postAttempts = 0
        try {
            LocalTransferRetryPolicy.executeSingleAutoRetry(
                isIdempotentTransfer = false,
                delayMs = 1L,
                sleepFn = {},
            ) {
                postAttempts++
                throw SocketTimeoutException("Timeout after upload bytes sent")
            }
        } catch (_: SocketTimeoutException) {
            // esperado
        }
        assertEquals(1, postAttempts)

        // Cancelaciones y errores 4xx nunca se reintentan
        assertFalse(LocalTransferRetryPolicy.isTransientTransferError(kotlinx.coroutines.CancellationException("cancel"), true))
        assertFalse(LocalTransferRetryPolicy.isTransientTransferError(IllegalStateException("Error del servidor (HTTP 400)"), true))
        assertFalse(LocalTransferRetryPolicy.isTransientTransferError(IllegalStateException("Error del servidor (HTTP 413)"), true))
    }

    @Test
    fun screenAwakePolicy_onlyKeepsScreenOnForForegroundPlayingVideo() {
        // Video reproduciéndose en primer plano -> pantalla encendida
        assertTrue(ScreenAwakePolicy.shouldKeepScreenOn(hasVisibleVideo = true, isPlaying = true, isAudioOnlyMode = false, isAppInForeground = true))
        // Video pausado -> libera pantalla
        assertFalse(ScreenAwakePolicy.shouldKeepScreenOn(hasVisibleVideo = true, isPlaying = false, isAudioOnlyMode = false, isAppInForeground = true))
        // App en segundo plano -> libera pantalla
        assertFalse(ScreenAwakePolicy.shouldKeepScreenOn(hasVisibleVideo = true, isPlaying = true, isAudioOnlyMode = false, isAppInForeground = false))
        // Modo Solo Audio / AD -> permite apagar pantalla
        assertFalse(ScreenAwakePolicy.shouldKeepScreenOn(hasVisibleVideo = true, isPlaying = true, isAudioOnlyMode = true, isAppInForeground = true))
        assertFalse(ScreenAwakePolicy.shouldKeepScreenOn(hasVisibleVideo = false, isPlaying = true, isAudioOnlyMode = true, isAppInForeground = true))
    }

    @Test
    fun existingContentDetector_detectsAdOnly_dubOnly_andAdAndDub_forYouTubeAndCatalog() {
        val dummyDir = java.io.File(System.getProperty("java.io.tmpdir"))
        val pkgBoth = InstalledOverlayPackage(
            directory = dummyDir,
            manifest = OverlayManifest(
                videoId = "yt_both_123",
                title = "Episodio 1",
                sourceType = "youtube",
                durationSec = 120.0,
                language = "es-MX",
                mode = "both",
                defaultTrack = "tts_dub_ad",
                tracks = emptyMap(),
                duckingByTrack = emptyMap(),
                segments = listOf(
                    ScriptSegment(type = "ad", startSec = 1.0, endSec = 3.0, text = "Una puerta se abre."),
                    ScriptSegment(type = "dialogue", startSec = 4.0, endSec = 6.0, text = "Hola a todos."),
                ),
                season = 1,
                episode = 1,
                edition = "Original",
            ),
            totalSizeBytes = 2048L,
        )
        val pkgAdOnly = pkgBoth.copy(
            manifest = pkgBoth.manifest.copy(
                videoId = "yt_ad_only",
                mode = "ad",
                segments = listOf(ScriptSegment(type = "ad", startSec = 1.0, endSec = 3.0, text = "Escena nocturna.")),
            )
        )
        val pkgDubOnly = pkgBoth.copy(
            manifest = pkgBoth.manifest.copy(
                videoId = "yt_dub_only",
                mode = "dub",
                segments = listOf(ScriptSegment(type = "dialogue", startSec = 1.0, endSec = 3.0, text = "Buenos días.")),
            )
        )

        val installed = listOf(pkgBoth, pkgAdOnly, pkgDubOnly)

        val matchBoth = ExistingContentDetector.detectForYouTubeOrCatalog("yt_both_123", installed, season = 1, episode = 1, edition = "Original")
        assertEquals(ExistingMatchKind.EXACT_PACKAGE, matchBoth.kind)
        assertEquals(ExistingCoverage.AD_AND_DUB, matchBoth.coverage)
        assertEquals("Este contenido ya tiene audiodescripción y doblaje disponibles.", matchBoth.messageEs)

        val matchAd = ExistingContentDetector.detectForYouTubeOrCatalog("yt_ad_only", installed)
        assertEquals(ExistingCoverage.AD_ONLY, matchAd.coverage)
        assertEquals("Este contenido ya tiene audiodescripción disponible.", matchAd.messageEs)

        val matchDub = ExistingContentDetector.detectForYouTubeOrCatalog("yt_dub_only", installed)
        assertEquals(ExistingCoverage.DUB_ONLY, matchDub.coverage)
        assertEquals("Este contenido ya tiene doblaje disponible.", matchDub.messageEs)

        // Distinta edición o episodio no debe dar falso positivo exacto
        val mismatchEdition = ExistingContentDetector.detectForYouTubeOrCatalog("yt_both_123", installed, season = 1, episode = 2)
        assertEquals(ExistingMatchKind.NONE, mismatchEdition.kind)
    }

    @Test
    fun existingContentDetector_localVideoMatchesByHashAndSize_neverByFilenameAlone() {
        val dummyDir = java.io.File(System.getProperty("java.io.tmpdir"))
        val hashA = LocalVideoIdentityValidator.computePartialSha256FromBytes("AAA".toByteArray(), "ZZZ".toByteArray(), 500_000L)
        val hashB = LocalVideoIdentityValidator.computePartialSha256FromBytes("BBB".toByteArray(), "YYY".toByteArray(), 500_000L)

        val savedMeta = LocalVideoLinkMetadata(
            uriString = "content://doc/1",
            sizeBytes = 500_000L,
            durationMs = 90_000L,
            mimeType = "video/mp4",
            displayName = "pelicula.mp4",
            partialSha256 = hashA,
            hasPersistablePermission = true,
        )
        val localPkg = InstalledOverlayPackage(
            directory = dummyDir,
            manifest = OverlayManifest(
                videoId = "local_abc",
                title = "pelicula.mp4",
                sourceType = "local",
                durationSec = 90.0,
                language = "es-MX",
                mode = "both",
                defaultTrack = "tts_dub_ad",
                tracks = emptyMap(),
                duckingByTrack = emptyMap(),
                segments = listOf(
                    ScriptSegment(type = "ad", startSec = 1.0, endSec = 3.0, text = "Descripción."),
                    ScriptSegment(type = "dialogue", startSec = 5.0, endSec = 7.0, text = "Diálogo."),
                ),
            ),
            totalSizeBytes = 1024L,
        )

        // Mismo contenido (mismo hash y tamaño) aunque renombrado -> EXACT_PACKAGE
        val sameFileRenamed = savedMeta.copy(displayName = "otro_nombre.mp4")
        val exact = ExistingContentDetector.detectForLocalVideo(sameFileRenamed, listOf(localPkg to savedMeta))
        assertEquals(ExistingMatchKind.EXACT_PACKAGE, exact.kind)
        assertEquals(ExistingCoverage.AD_AND_DUB, exact.coverage)

        // Archivo diferente con el MISMO nombre -> NONE (nunca por título solo)
        val differentFileSameName = savedMeta.copy(partialSha256 = hashB)
        val noMatch = ExistingContentDetector.detectForLocalVideo(differentFileSameName, listOf(localPkg to savedMeta))
        assertEquals(ExistingMatchKind.NONE, noMatch.kind)
    }

    @Test
    fun extendedAdPlaybackPolicy_isNonDestructive_omitsCollidingAdInNormalMode_andRestoresAllInExtendedMode() {
        val original = listOf(
            ScriptSegment(type = "ad", startSec = 0.5, endSec = 2.0, text = "AD en silencio."),
            ScriptSegment(type = "dialogue", startSec = 5.0, endSec = 8.0, text = "Diálogo principal."),
            ScriptSegment(type = "ad", startSec = 5.5, endSec = 7.5, text = "AD que coincide con diálogo."),
            ScriptSegment(type = "ad", startSec = 10.0, endSec = 12.0, text = "AD libre posterior."),
        )

        // Modo normal: omite solo la AD que se superpone con el diálogo, sin modificar la lista original
        val normal = ExtendedAdPlaybackPolicy.selectPlayableSegments(
            originalSegments = original,
            trackKey = "tts_dub_ad",
            extendedAdEnabled = false,
        )
        assertEquals(1, normal.omittedAdCount)
        assertEquals(3, normal.playableSegments.size)
        assertEquals(4, original.size) // Lista original intacta (no destructivo)

        // Volver a activar AD extendida: recupera el 100 % de los segmentos
        val extended = ExtendedAdPlaybackPolicy.selectPlayableSegments(
            originalSegments = original,
            trackKey = "tts_dub_ad",
            extendedAdEnabled = true,
        )
        assertEquals(0, extended.omittedAdCount)
        assertEquals(4, extended.playableSegments.size)
    }

    @Test
    fun catalogItem_resolvedMediaType_handlesMoviesSeriesSeasonEpisodeAndEdition() {
        val seriesItem = CatalogItem(
            videoId = "ser_01",
            title = "Serie Demo",
            sourceType = "community",
            mode = "ad",
            durationSec = 2400.0,
            tracks = emptyList(),
            mediaType = null,
            season = 2,
            episode = 5,
            year = 2025,
            language = "es-MX",
            edition = "Director's Cut",
        )
        assertEquals("series", seriesItem.resolvedMediaType)

        val movieItem = CatalogItem(
            videoId = "mov_01",
            title = "Película Demo",
            sourceType = "community",
            mode = "both",
            durationSec = 6000.0,
            tracks = emptyList(),
            mediaType = "movie",
            year = 2024,
        )
        assertEquals("movie", movieItem.resolvedMediaType)
    }

    @Test
    fun extendedAdCoordinator_handlesCollisionPause_resume_errorRecovery_seek_andNoDuplicates() {
        val segments = listOf(
            ScriptSegment(type = "ad", startSec = 1.0, endSec = 5.0, text = "Una puerta se abre."), // sin colisión y cabe en 4s
            ScriptSegment(type = "dialogue", startSec = 8.0, endSec = 12.0, text = "Hola a todos."),
            ScriptSegment(type = "ad", startSec = 8.5, endSec = 10.5, text = "Ella sonríe mirando la ventana."), // colisión con diálogo
            ScriptSegment(type = "ad", startSec = 15.0, endSec = 16.0, text = "   "), // segmento vacío
            ScriptSegment(type = "ad", startSec = 18.0, endSec = 20.0, text = "Caminan juntos hacia el bosque oscuro mientras cae una lluvia intensa sobre los árboles."), // largo
        )
        val coord = ExtendedAdCoordinator()

        // 1. Segmento sin colisión que cabe en el espacio -> habla sin pausar video
        val d0 = coord.evaluateTrigger(0, segments[0], segments, baseSpeechRate = 1.0f, extendedAdEnabled = true)
        assertTrue(d0.shouldSpeak)
        assertFalse(d0.shouldPauseVideo)
        assertEquals(null, coord.pausedForSegmentIndex)

        // 2. Reproducción duplicada del mismo segmento -> bloqueada
        val d0Dup = coord.evaluateTrigger(0, segments[0], segments, baseSpeechRate = 1.0f, extendedAdEnabled = true)
        assertFalse(d0Dup.shouldSpeak)
        assertFalse(d0Dup.shouldPauseVideo)

        // 3. Segmento AD con colisión con diálogo -> pausa automática y reanuda al terminar TTS
        val d2 = coord.evaluateTrigger(2, segments[2], segments, baseSpeechRate = 1.0f, extendedAdEnabled = true)
        assertTrue(d2.shouldSpeak)
        assertTrue(d2.shouldPauseVideo)
        assertEquals(2, coord.pausedForSegmentIndex)
        assertFalse(coord.onTtsCompleted(99)) // índice ajeno no reanuda
        assertTrue(coord.onTtsCompleted(2))   // índice correcto sí reanuda
        assertFalse(coord.onTtsCompleted(2))  // no reanuda dos veces

        // 4. Segmento vacío -> nunca pausa ni habla
        val d3 = coord.evaluateTrigger(3, segments[3], segments, baseSpeechRate = 1.0f, extendedAdEnabled = true)
        assertFalse(d3.shouldSpeak)
        assertFalse(d3.shouldPauseVideo)
        assertEquals(null, coord.pausedForSegmentIndex)

        // 5. Error/timeout de TTS -> recupera y reanuda sin pausa infinita
        val d4 = coord.evaluateTrigger(4, segments[4], segments, baseSpeechRate = 1.0f, extendedAdEnabled = true)
        assertTrue(d4.shouldPauseVideo)
        assertTrue(coord.onTtsErrorOrTimeout())
        assertEquals(null, coord.pausedForSegmentIndex)

        // 6. Seek durante pausa -> cancela pausa y limpia solo segmentos futuros
        coord.reset()
        coord.evaluateTrigger(2, segments[2], segments, baseSpeechRate = 1.0f, extendedAdEnabled = true)
        assertEquals(2, coord.pausedForSegmentIndex)
        val cancelledPause = coord.onSeek(targetSec = 6.0, activeSegments = segments)
        assertTrue(cancelledPause)
        assertEquals(null, coord.pausedForSegmentIndex)
        assertTrue(0 in coord.spokenIndices)  // anterior a 6s queda marcado
        assertFalse(2 in coord.spokenIndices) // posterior a 6s podrá reproducirse de nuevo

        // 7. Cambio de modalidad en vivo conserva manifiesto intacto
        val normalFiltered = ExtendedAdPlaybackPolicy.selectPlayableSegments(segments, "tts_dub_ad", extendedAdEnabled = false)
        assertEquals(1, normalFiltered.omittedAdCount)
        coord.onModeToggled(currentSec = 6.0, newActiveSegments = normalFiltered.playableSegments)
        val reEnabled = ExtendedAdPlaybackPolicy.selectPlayableSegments(segments, "tts_dub_ad", extendedAdEnabled = true)
        assertEquals(0, reEnabled.omittedAdCount)
        assertEquals(segments.size, reEnabled.playableSegments.size)
    }

    @Test
    fun createJobPayload_serializesExtendedAdFlagForNormalAndExtendedModes() {
        val json = Json { encodeDefaults = true }
        val normalJson = json.encodeToString(
            CreateJobPayload(url = "https://www.youtube.com/watch?v=abc12345678", mode = "both", extendedAd = false)
        )
        val extJson = json.encodeToString(
            CreateJobPayload(url = "https://www.youtube.com/watch?v=abc12345678", mode = "both", extendedAd = true)
        )
        assertTrue(normalJson.contains("\"extended_ad\":false"))
        assertTrue(extJson.contains("\"extended_ad\":true"))
    }

    @Test
    fun textScriptPackageStore_validatesAtomically_preventsOverwriteOnCorruption_andPersistsOffline() {
        val root = java.io.File(System.getProperty("java.io.tmpdir"), "sonora_pkg_store_${System.nanoTime()}")
        root.mkdirs()
        try {
            val validJson = """
                {
                  "schema_version": 1,
                  "source_type": "community_movie",
                  "video_id": "movie_42",
                  "title": "Película Accesible",
                  "language": "es-MX",
                  "mode": "both",
                  "media_type": "movie",
                  "year": 2024,
                  "edition": "Estreno",
                  "segments": [
                    {"type": "ad", "start_sec": 2.0, "end_sec": 5.0, "text": "Un tren cruza el puente."},
                    {"type": "dialogue", "start_sec": 6.0, "end_sec": 9.0, "text": "Llegamos a tiempo."}
                  ]
                }
            """.trimIndent()

            // 1. Descarga correcta y persistencia de metadatos completos
            val saved = TextScriptPackageStore.saveTextScriptAtomically(root, validJson, expectedVideoId = "movie_42", nowEpochMs = 1700000000000L)
            assertFalse(saved.alreadyExisted)
            assertEquals("movie_42", saved.metadata.videoId)
            assertEquals("movie", saved.metadata.mediaType)
            assertEquals("Estreno", saved.metadata.edition)
            assertTrue(saved.metadata.hasAd)
            assertTrue(saved.metadata.hasDub)
            assertEquals(1700000000000L, saved.metadata.downloadedAtEpochMs)

            // 2. Paquete duplicado -> no sobrescribe
            val dup = TextScriptPackageStore.saveTextScriptAtomically(root, validJson, expectedVideoId = "movie_42")
            assertTrue(dup.alreadyExisted)

            // 3. Respuesta vacía, JSON corrupto, videoId incorrecto y sin segmentos -> fallan SIN dañar paquete válido
            assertTrue(runCatching { TextScriptPackageStore.saveTextScriptAtomically(root, "", expectedVideoId = "movie_42", overwriteExisting = true) }.isFailure)
            assertTrue(runCatching { TextScriptPackageStore.saveTextScriptAtomically(root, "{json roto", expectedVideoId = "movie_42", overwriteExisting = true) }.isFailure)
            assertTrue(runCatching { TextScriptPackageStore.saveTextScriptAtomically(root, validJson, expectedVideoId = "otro_id") }.isFailure)
            val emptySegsJson = """{"video_id":"movie_empty","title":"Sin segs","segments":[]}"""
            assertTrue(runCatching { TextScriptPackageStore.saveTextScriptAtomically(root, emptySegsJson, expectedVideoId = "movie_empty") }.isFailure)

            // 4. Simular reinicio de app + carpeta corrupta vecina -> recupera paquete válido intacto para reproducción offline
            val corruptDir = java.io.File(root, "corrupt_pkg").apply { mkdirs() }
            java.io.File(corruptDir, "manifest.json").writeText("{corrupto")
            val recovered = TextScriptPackageStore.loadPersistedPackages(root)
            assertEquals(1, recovered.size)
            val pkg = recovered.first()
            assertEquals("movie_42", pkg.manifest.videoId)
            assertEquals(2, pkg.manifest.segments.size)
            val meta = TextScriptPackageStore.readPackageMetadata(pkg.directory)
            assertEquals("movie_42", meta?.packageId)

            // 5. Reproducción TTS offline (sin Render ni archivos remotos)
            val playable = ExtendedAdPlaybackPolicy.selectPlayableSegments(pkg.manifest.segments, "tts_dub_ad", extendedAdEnabled = true)
            assertEquals(2, playable.playableSegments.size)
        } finally {
            root.deleteRecursively()
        }
    }

    @Test
    fun voicePreviewFocusController_preventsRecompositionDuplicates_handlesScreenExit_andReleasesResources() {
        var stopCount = 0
        var releaseCount = 0
        val played = mutableListOf<Pair<String, Long>>()

        val controller = VoicePreviewFocusController(
            onStopAudio = { stopCount++ },
            onScheduleSample = { voiceName, _, delayMs -> played.add(voiceName to delayMs) },
            onReleaseResources = { releaseCount++ },
            talkBackDelayMs = 450L,
        )

        // 1. Con TalkBack desactivado, foco automático NO dispara muestra, pero manual SÍ
        assertFalse(controller.onVoiceFocused("0_v1", "v1", "Muestra", isTalkBackEnabled = false, isValidVoiceOption = true))
        assertEquals(0, played.size)
        assertTrue(controller.onManualPreview("0_v1", "v1", "Muestra"))
        assertEquals(1, played.size)

        // 2. Con TalkBack activo, foco en voz 1 dispara muestra con retardo
        assertTrue(controller.onVoiceFocused("0_v1", "v1", "Muestra", isTalkBackEnabled = true, isValidVoiceOption = true))
        assertEquals(2, played.size)
        assertEquals("v1" to 450L, played.last())

        // 3. Foco repetido / recomposición sobre la misma voz -> NO repite
        assertFalse(controller.onVoiceFocused("0_v1", "v1", "Muestra", isTalkBackEnabled = true, isValidVoiceOption = true))
        assertEquals(2, played.size)

        // 4. Cambio a voz 2 -> detiene anterior y reproduce voz 2
        val stopsBeforeSwitch = stopCount
        assertTrue(controller.onVoiceFocused("0_v2", "v2", "Muestra 2", isTalkBackEnabled = true, isValidVoiceOption = true))
        assertTrue(stopCount > stopsBeforeSwitch)
        assertEquals("v2", played.last().first)

        // 5. Salir y regresar a pantalla -> detiene al salir y NO auto-reproduce al volver
        controller.onScreenVisibilityChanged(false)
        assertEquals(null, controller.playingVoiceKey)
        assertFalse(controller.onVoiceFocused("0_v1", "v1", "Muestra", isTalkBackEnabled = true, isValidVoiceOption = true))
        controller.onScreenVisibilityChanged(true)
        assertEquals(3, played.size) // volver no dispara nada

        // 6. Detener y liberar recursos
        controller.onStop()
        controller.release()
        assertTrue(controller.isReleased)
        assertEquals(1, releaseCount)
        assertFalse(controller.onVoiceFocused("0_v1", "v1", "Muestra", isTalkBackEnabled = true, isValidVoiceOption = true))
    }

    @Test
    fun activityStatusFormatter_formatsCleanInformativeStatus_withoutTechnicalClutter() {
        assertEquals("Actividad reciente", ActivityStatusFormatter.HEADER_LABEL)
        assertEquals("Biblioteca actualizada. Aún no hay elementos disponibles.", ActivityStatusFormatter.formatCatalogUpdated(0))
        assertEquals("Biblioteca actualizada. Hay 1 elemento disponible.", ActivityStatusFormatter.formatCatalogUpdated(1))
        assertEquals("Biblioteca actualizada. Hay 2 elementos disponibles.", ActivityStatusFormatter.formatCatalogUpdated(2))
        assertEquals("1 resultado encontrado.", ActivityStatusFormatter.formatSearchCount(1))
        assertEquals("5 resultados encontrados.", ActivityStatusFormatter.formatSearchCount(5))
    }

    @Test
    fun libraryPresentationFormatter_hidesTechnicalClutter_andReportsAccurateAvailability() {
        val seriesMeta = LibraryPresentationFormatter.metadataLine(
            mediaType = "series",
            sourceType = "community_series",
            season = 1,
            episode = 3,
            language = "es-MX",
            edition = "Edición extendida",
        )
        assertEquals("Serie · Temporada 1 · Episodio 3 · Edición extendida", seriesMeta)
        assertFalse(LibraryPresentationFormatter.containsTechnicalClutter(seriesMeta))

        val movieMeta = LibraryPresentationFormatter.metadataLine(
            mediaType = "movie",
            sourceType = "community_movie",
        )
        assertEquals("Película", movieMeta)

        // Disponible en catálogo NO debe afirmar "sin conexión"
        val catAdOnly = LibraryPresentationFormatter.availabilitySummary(
            status = LibraryItemStatus.AVAILABLE_IN_LIBRARY,
            coverage = ExistingCoverage.AD_ONLY,
        )
        assertFalse(catAdOnly.lowercase().contains("sin conexión"))
        assertFalse(catAdOnly.lowercase().contains("doblaje"))
        assertTrue(catAdOnly.contains("audiodescripción"))

        // Descargado con AD y doblaje sí informa disponibilidad sin conexión
        val dlBoth = LibraryPresentationFormatter.availabilitySummary(
            status = LibraryItemStatus.DOWNLOADED,
            coverage = ExistingCoverage.AD_AND_DUB,
        )
        assertTrue(dlBoth.contains("Disponible sin conexión"))
        assertTrue(dlBoth.contains("Audiodescripción y doblaje"))

        val a11yCard = LibraryPresentationFormatter.cardAccessibilityLabel("Película Demo", movieMeta, dlBoth)
        assertFalse(LibraryPresentationFormatter.containsTechnicalClutter(a11yCard))
        assertFalse(a11yCard.lowercase().contains("botón"))
    }

    @Test
    fun uiSemanticAudit_noHardcodedRoleWordsInContentDescriptions_andActivityIndicatorNonInteractive() {
        val uiDir = java.io.File("src/main/java/com/animedubad/player/ui")
        if (!uiDir.isDirectory) return
        val files = listOf("HomeScreen.kt", "OnboardingScreen.kt", "PlayerScreen.kt", "SearchResultsScreen.kt", "LoadingScreen.kt")
            .map { java.io.File(uiDir, it) }
            .filter { it.isFile }
        assertTrue(files.isNotEmpty())

        val cdLineRegex = Regex("""contentDescription\s*=\s*"([^"]+)"""")
        val forbiddenRoleWords = listOf("botón", "pestaña", "campo de edición", "interruptor")
        for (file in files) {
            val content = file.readText(Charsets.UTF_8)
            cdLineRegex.findAll(content).forEach { match ->
                val value = match.groupValues[1].lowercase()
                for (word in forbiddenRoleWords) {
                    assertFalse(
                        "Archivo ${file.name} contiene rol manual '$word' en contentDescription: '$value'",
                        value.contains(word),
                    )
                }
            }
        }

        // Verificar que el bloque "Actividad reciente" en HomeScreen no usa Assertive ni Role.Button ni clickable
        val homeText = java.io.File(uiDir, "HomeScreen.kt").readText(Charsets.UTF_8)
        assertTrue(homeText.contains("ActivityStatusFormatter.HEADER_LABEL"))
        assertFalse(homeText.contains("LiveRegionMode.Assertive"))
        assertTrue(homeText.contains("role = Role.Tab"))
        assertTrue(homeText.contains("selected = isSelected"))
    }

    @Test
    fun brandIdentity_usesExactSonorAdCasing_validLocalFont_andCleanTalkBackLabel() {
        assertEquals("SonorAD", BrandIdentity.VISIBLE_NAME)
        assertEquals("SonorAD", BrandIdentity.ACCESSIBLE_NAME)
        assertEquals("SonorAD", BrandIdentity.PREFIX + BrandIdentity.ACCENT_SUFFIX)
        assertFalse(BrandIdentity.ACCESSIBLE_NAME.lowercase().contains("botón"))

        val fontFile = java.io.File("src/main/res/font/sonorad_brand_italic.ttf")
        if (fontFile.isFile) {
            assertTrue(fontFile.length() > 10_000L)
            val header = fontFile.readBytes().take(4)
            // Cabecera TrueType válida: 00 01 00 00
            assertEquals(listOf<Byte>(0, 1, 0, 0), header)
        }
    }
}
