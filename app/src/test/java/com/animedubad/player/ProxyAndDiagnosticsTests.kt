package com.animedubad.player

import com.animedubad.player.acoustic.AcousticIndexRepository
import com.animedubad.player.acoustic.LocalVideoFingerprintGenerator
import com.animedubad.player.acoustic.ReferenceMetadata
import com.animedubad.player.acoustic.SrafValidationResult
import com.animedubad.player.acoustic.StreamingFingerprintBuilder
import com.animedubad.player.data.BackendClient
import com.animedubad.player.data.LocalMediaInspection
import com.animedubad.player.data.OverlayManifest
import com.animedubad.player.data.ProcessingErrorClassifier
import com.animedubad.player.data.ProcessingErrorCode
import com.animedubad.player.data.ProcessingStage
import com.animedubad.player.data.ProxyCacheManager
import com.animedubad.player.data.ProxyPlanResult
import com.animedubad.player.data.ProxyTranscodePlanner
import com.animedubad.player.data.ScriptSegment
import kotlinx.coroutines.CancellationException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.net.SocketTimeoutException
import java.nio.file.Files
import kotlin.math.PI
import kotlin.math.sin

class ProxyAndDiagnosticsTests {

    private fun synthSamples8k(seconds: Double): FloatArray {
        val n = (seconds * 8000.0).toInt()
        return FloatArray(n) { i ->
            val t = i / 8000.0
            (0.3 * sin(2.0 * PI * (450.0 + 180.0 * sin(2.0 * PI * 0.5 * t)) * t) +
                0.25 * sin(2.0 * PI * (1200.0 + 250.0 * sin(2.0 * PI * 0.8 * t)) * t) +
                0.2 * sin(2.0 * PI * (2300.0 + 220.0 * sin(2.0 * PI * 1.1 * t)) * t)).toFloat()
        }
    }

    @Test
    fun errorClassifier_distinguishesFfmpegTimeoutUploadTooLargeQuotaAndRedactsSecrets() {
        val ffmpegTimeout = ProcessingErrorClassifier.classify(
            error = RuntimeException("Error temporal: make_analysis_clip | line 220 | RuntimeError: FFmpeg excedió el tiempo límite (240 s)"),
            stage = ProcessingStage.ANALYZING_GEMINI,
            jobId = "job_abc123",
            originalSizeBytes = 90L * 1024L * 1024L,
            videoCodec = "video/hevc",
            audioCodec = "audio/mp4a-latm",
        )
        assertEquals(ProcessingErrorCode.FFMPEG_TIMEOUT, ffmpegTimeout.code)
        assertFalse("No debe usar la máscara genérica de preparar audio", ffmpegTimeout.userMessageEs.contains("preparar el audio"))
        assertTrue(ffmpegTimeout.userMessageEs.contains("FFmpeg"))
        val tech = ffmpegTimeout.toTechnicalLogString()
        assertTrue(tech.contains("code=ffmpeg_timeout"))
        assertTrue(tech.contains("job_id=job_abc123"))
        assertTrue(tech.contains("vcodec=video/hevc"))

        // HTTP 413 -> UPLOAD_TOO_LARGE
        val tooLarge = ProcessingErrorClassifier.classify(
            error = IllegalStateException("Error del servidor (HTTP 413): El archivo excede el tamaño máximo permitido (125 MB)."),
            stage = ProcessingStage.UPLOADING_PROXY,
        )
        assertEquals(ProcessingErrorCode.UPLOAD_TOO_LARGE, tooLarge.code)
        assertEquals(413, tooLarge.httpStatus)

        // HTTP 429 -> GEMINI_QUOTA_ERROR
        val quota = ProcessingErrorClassifier.classify(
            error = IllegalStateException("Error del servidor (HTTP 429): Límite de cuota de Gemini alcanzado."),
            stage = ProcessingStage.ANALYZING_GEMINI,
        )
        assertEquals(ProcessingErrorCode.GEMINI_QUOTA_ERROR, quota.code)

        // Cancelación -> PROCESSING_CANCELLED
        val cancelled = ProcessingErrorClassifier.classify(CancellationException("cancelado"), ProcessingStage.PREPARING_PROXY)
        assertEquals(ProcessingErrorCode.PROCESSING_CANCELLED, cancelled.code)

        // Red -> UPLOAD_NETWORK_ERROR
        val net = ProcessingErrorClassifier.classify(SocketTimeoutException("timeout"), ProcessingStage.UPLOADING_PROXY)
        assertEquals(ProcessingErrorCode.UPLOAD_NETWORK_ERROR, net.code)

        // Sanitización estricta de secretos (API key, Bearer, signed URL)
        val dirty = "Failed with AIzaSyDUMMYKEY12345678901234567890 and Bearer secret_token_abc123 https://r2.example/x?X-Amz-Signature=deadbeef99"
        val clean = ProcessingErrorClassifier.sanitizeTechnicalDetail(dirty)
        assertFalse(clean.contains("AIzaSyDUMMYKEY"))
        assertFalse(clean.contains("secret_token_abc123"))
        assertFalse(clean.contains("deadbeef99"))

        // BackendClient.formatNetworkError ya no oculta FFmpeg timeout como error de audio
        val formatted = BackendClient.formatNetworkError(RuntimeException("FFmpeg excedió el tiempo límite (240 s)"))
        assertTrue(formatted.contains("FFmpeg"))
    }

    @Test
    fun provisionalFingerprint_persistsWithoutManifestAndLinksLaterWithoutDuplicates() {
        val tempDir = Files.createTempDirectory("sonorad_prov_sraf").toFile()
        try {
            val builder = StreamingFingerprintBuilder()
            builder.appendMono8k(synthSamples8k(10.0))
            val partialHash = "aabbccddeeff001122334455"
            val workId = AcousticIndexRepository.buildProvisionalWorkId(partialHash, 350L * 1024L * 1024L)
            val fp = builder.finish(
                ReferenceMetadata(
                    contentId = workId,
                    title = "Episodio 1",
                    edition = "Local",
                    referenceId = LocalVideoFingerprintGenerator.buildDeterministicReferenceId(workId, "Local", partialHash),
                    durationSec = 10.0,
                )
            )

            // 1. Guardar provisionalmente (sin manifest, p. ej. sin internet o Gemini falló)
            val repo = AcousticIndexRepository(tempDir)
            val provRes = repo.saveProvisionalFingerprint(
                fingerprint = fp,
                sourcePartialSha256 = partialHash,
                originalSizeBytes = 350L * 1024L * 1024L,
                processedDurationSec = 10.0,
                truncatedToSrafV1Limit = false,
            )
            assertTrue(provRes is SrafValidationResult.Valid)
            val savedProv = repo.findByPartialSha256(partialHash)
            assertNotNull(savedProv)
            assertEquals("PROVISIONAL_UNLINKED", savedProv!!.linkStatus)
            assertNull(savedProv.scriptVideoId)

            // 2. Simular que Gemini termina después y genera manifest definitivo -> vincular sin duplicar
            val manifest = OverlayManifest(
                sourceType = "local",
                videoId = "local_ep1_final",
                title = "Episodio 1 Definitivo",
                durationSec = 10.0,
                edition = "Local",
                segments = listOf(ScriptSegment(type = "ad", startSec = 1.0, endSec = 3.0, text = "Inicio.")),
            )
            val linkRes = repo.linkProvisionalFingerprintToManifest(partialHash, manifest)
            assertTrue(linkRes is SrafValidationResult.Valid)

            val allAfterLink = repo.listStoredIndices()
            assertEquals("No debe duplicar archivos .sraf al vincular", 1, allAfterLink.size)
            assertEquals("LINKED", allAfterLink[0].linkStatus)
            assertEquals("local_ep1_final", allAfterLink[0].scriptVideoId)
            assertEquals("VALID", repo.inspectIntegrity(allAfterLink[0]))
            val srafFilesOnDisk = tempDir.listFiles()?.filter { it.name.endsWith(".sraf") }.orEmpty()
            assertEquals("El archivo .sraf provisional antiguo debe eliminarse al renombrar", 1, srafFilesOnDisk.size)
        } finally {
            tempDir.deleteRecursively()
        }
    }

    @Test
    fun srafV1Truncation_reportedExplicitlyWithoutClaimingFullMovieCoverage() {
        val tempDir = Files.createTempDirectory("sonorad_trunc_sraf").toFile()
        try {
            val builder = StreamingFingerprintBuilder()
            builder.appendMono8k(synthSamples8k(8.0))
            val fp = builder.finish(
                ReferenceMetadata("prov_long", "Película 2h", "Local", "ref_long", durationSec = 7200.0)
            )
            val repo = AcousticIndexRepository(tempDir)
            repo.saveProvisionalFingerprint(
                fingerprint = fp,
                sourcePartialSha256 = "9988776655",
                originalSizeBytes = 1_500_000_000L,
                processedDurationSec = 2097.12, // Límite uint16 SRAF v1 (~34:57)
                truncatedToSrafV1Limit = true,
            )
            val entry = repo.findByPartialSha256("9988776655")!!
            assertTrue(entry.truncatedToSrafV1Limit)
            val summary = AcousticIndexRepository.formatCoverageSummaryEs(entry)
            assertTrue("Debe informar explícitamente cobertura parcial SRAF v1", summary.contains("Cobertura parcial SRAF v1"))
            assertTrue(summary.contains("34:57"))
        } finally {
            tempDir.deleteRecursively()
        }
    }

    @Test
    fun proxyPlanner_handles480pReduction80MbGuardMissingAudioAndStorage() {
        // Caso 1: Video 1080p de 450 MB y 25 min -> proxy 480p ~80 MB? No, a 320k+64k = 48 KB/s * 1500s * 1.12 ≈ 80.6 MB -> baja a 200k (~55 MB)
        val ep25m = LocalMediaInspection(
            sizeBytes = 450L * 1024L * 1024L,
            durationMs = 25L * 60_000L,
            width = 1920,
            height = 1080,
            containerMime = "video/mp4",
            videoMime = "video/avc",
            audioMime = "audio/mp4a-latm",
            audioTrackCount = 1,
            selectedAudioTrackIndex = 1,
            selectedAudioLanguage = "es",
            hasVideo = true,
            hasAudio = true,
        )
        val plan25 = ProxyTranscodePlanner.plan(ep25m, freeCacheBytes = 500L * 1024L * 1024L)
        assertTrue(plan25 is ProxyPlanResult.Ready)
        val ready25 = (plan25 as ProxyPlanResult.Ready).plan
        assertEquals(480, ready25.targetHeight)
        assertEquals(1.0f, ready25.targetFps)
        assertTrue(ready25.estimatedProxyBytes <= ProxyTranscodePlanner.MAX_PROXY_UPLOAD_BYTES)

        // Caso 2: Película de 3 horas -> incluso a 200 kbps supera 80 MB -> rechazo preventivo UPLOAD_TOO_LARGE
        val movie3h = ep25m.copy(durationMs = 180L * 60_000L)
        val plan3h = ProxyTranscodePlanner.plan(movie3h, freeCacheBytes = 2L * 1024L * 1024L * 1024L)
        assertTrue(plan3h is ProxyPlanResult.Rejected)
        assertEquals(ProcessingErrorCode.UPLOAD_TOO_LARGE, (plan3h as ProxyPlanResult.Rejected).code)

        // Caso 3: Video sin pista de audio -> LOCAL_AUDIO_MISSING (nunca genera proxy mudo silenciosamente)
        val noAudio = ep25m.copy(hasAudio = false, audioMime = null)
        val planNoAudio = ProxyTranscodePlanner.plan(noAudio, freeCacheBytes = 500L * 1024L * 1024L)
        assertTrue(planNoAudio is ProxyPlanResult.Rejected)
        assertEquals(ProcessingErrorCode.LOCAL_AUDIO_MISSING, (planNoAudio as ProxyPlanResult.Rejected).code)

        // Caso 4: Espacio insuficiente en caché -> INSUFFICIENT_STORAGE
        val planNoSpace = ProxyTranscodePlanner.plan(ep25m, freeCacheBytes = 5L * 1024L * 1024L)
        assertTrue(planNoSpace is ProxyPlanResult.Rejected)
        assertEquals(ProcessingErrorCode.INSUFFICIENT_STORAGE, (planNoSpace as ProxyPlanResult.Rejected).code)
    }

    @Test
    fun proxyCacheManager_cleansStaleFilesAndBlocksUploadOver80Mb() {
        val tempCache = Files.createTempDirectory("sonorad_proxy_cache").toFile()
        try {
            val stale1 = ProxyCacheManager.allocateProxyFile(tempCache, "crashed_job_1")
            stale1.writeBytes(ByteArray(4096))
            val active = ProxyCacheManager.allocateProxyFile(tempCache, "active_job_2")
            active.writeBytes(ByteArray(4096))

            // Cleanup conserva archivo activo y borra huérfanos
            val removed = ProxyCacheManager.cleanupStaleProxies(tempCache, keepFileNames = setOf(active.name))
            assertEquals(1, removed)
            assertFalse(stale1.exists())
            assertTrue(active.exists())

            // Validación ok para proxy <= 80 MB
            assertNull(ProxyCacheManager.validateProxyReadyForUpload(active))

            // Proxy vacío rechazado
            val emptyFile = File(ProxyCacheManager.proxyDirectory(tempCache), "empty.mp4").apply { writeBytes(ByteArray(10)) }
            assertEquals(ProcessingErrorCode.PROXY_TRANSCODE_ERROR, ProxyCacheManager.validateProxyReadyForUpload(emptyFile)?.code)

            // Limpieza total
            assertTrue(ProxyCacheManager.deleteQuietly(active))
            assertFalse(active.exists())
        } finally {
            tempCache.deleteRecursively()
        }
    }
}
