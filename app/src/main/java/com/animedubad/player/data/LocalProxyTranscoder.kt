package com.animedubad.player.data

import android.content.Context
import android.media.MediaExtractor
import android.media.MediaFormat
import android.net.Uri
import android.os.Handler
import android.os.Looper
import androidx.annotation.OptIn
import androidx.media3.common.MediaItem
import androidx.media3.common.MimeTypes
import androidx.media3.common.util.UnstableApi
import androidx.media3.effect.FrameDropEffect
import androidx.media3.effect.Presentation
import androidx.media3.transformer.Composition
import androidx.media3.transformer.DefaultEncoderFactory
import androidx.media3.transformer.EditedMediaItem
import androidx.media3.transformer.Effects
import androidx.media3.transformer.ExportException
import androidx.media3.transformer.ExportResult
import androidx.media3.transformer.ProgressHolder
import androidx.media3.transformer.Transformer
import androidx.media3.transformer.VideoEncoderSettings
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.suspendCancellableCoroutine
import java.io.File
import java.util.UUID
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

data class LocalMediaInspection(
    val sizeBytes: Long,
    val durationMs: Long,
    val width: Int,
    val height: Int,
    val containerMime: String,
    val videoMime: String?,
    val audioMime: String?,
    val audioTrackCount: Int,
    val selectedAudioTrackIndex: Int,
    val selectedAudioLanguage: String?,
    val hasVideo: Boolean,
    val hasAudio: Boolean,
)

data class ProxyTranscodePlan(
    val targetHeight: Int,
    val targetFps: Float,
    val targetVideoBitrateBps: Int,
    val targetAudioBitrateBps: Int,
    val estimatedProxyBytes: Long,
    val usesReducedBitrate: Boolean,
)

sealed class ProxyPlanResult {
    data class Ready(val plan: ProxyTranscodePlan) : ProxyPlanResult()
    data class Rejected(val code: ProcessingErrorCode, val reasonEs: String) : ProxyPlanResult()
}

data class ProxyTranscodeOutcome(
    val proxyFile: File,
    val proxySizeBytes: Long,
    val inspection: LocalMediaInspection,
    val plan: ProxyTranscodePlan,
    val elapsedMs: Long,
)

/**
 * Planificador puro (testeable en JVM) para generación del proxy 480p antes de subir a Render.
 * - Garantiza margen preventivo <= 80 MB (muy por debajo del límite de 125 MB).
 * - Verifica pista de audio, espacio en caché y bitrate objetivo sin modificar el archivo original.
 */
object ProxyTranscodePlanner {
    const val MAX_PROXY_UPLOAD_BYTES = 80L * 1024L * 1024L // 80 MB preventivo
    const val MIN_CACHE_HEADROOM_BYTES = 16L * 1024L * 1024L // 16 MB margen de seguridad en caché
    const val MAX_PROXY_HEIGHT = 480
    const val TARGET_FPS = 1.0f
    const val DEFAULT_VIDEO_BITRATE_BPS = 320_000 // 320 kbps (rango 250–400 kbps)
    const val REDUCED_VIDEO_BITRATE_BPS = 200_000 // 200 kbps para videos largos
    const val TARGET_AUDIO_BITRATE_BPS = 64_000   // AAC 64 kbps

    fun estimateProxyBytes(durationMs: Long, videoBitrateBps: Int, audioBitrateBps: Int): Long {
        val durSec = (durationMs.coerceAtLeast(1_000L)) / 1000.0
        val totalBytesPerSec = (videoBitrateBps + audioBitrateBps) / 8.0
        // +12 % overhead de contenedor MP4/keyframes
        return (durSec * totalBytesPerSec * 1.12).toLong().coerceAtLeast(256L * 1024L)
    }

    fun plan(
        inspection: LocalMediaInspection,
        freeCacheBytes: Long,
        requireAudioTrack: Boolean = true,
    ): ProxyPlanResult {
        if (!inspection.hasVideo) {
            return ProxyPlanResult.Rejected(
                ProcessingErrorCode.PROXY_TRANSCODE_ERROR,
                "El archivo seleccionado no contiene una pista de video válida.",
            )
        }
        if (requireAudioTrack && !inspection.hasAudio) {
            return ProxyPlanResult.Rejected(
                ProcessingErrorCode.LOCAL_AUDIO_MISSING,
                "El video no contiene pista de audio; no se puede generar un proxy con sonido para análisis.",
            )
        }

        val targetHeight = if (inspection.height in 1..MAX_PROXY_HEIGHT) inspection.height else MAX_PROXY_HEIGHT
        var videoBitrate = DEFAULT_VIDEO_BITRATE_BPS
        var estBytes = estimateProxyBytes(inspection.durationMs, videoBitrate, TARGET_AUDIO_BITRATE_BPS)
        var reduced = false

        if (estBytes > MAX_PROXY_UPLOAD_BYTES) {
            videoBitrate = REDUCED_VIDEO_BITRATE_BPS
            estBytes = estimateProxyBytes(inspection.durationMs, videoBitrate, TARGET_AUDIO_BITRATE_BPS)
            reduced = true
        }

        if (estBytes > MAX_PROXY_UPLOAD_BYTES) {
            val estMb = estBytes / (1024.0 * 1024.0)
            return ProxyPlanResult.Rejected(
                ProcessingErrorCode.UPLOAD_TOO_LARGE,
                "Incluso comprimido a 480p (${"%.0f".format(estMb)} MB estimados), este video supera el límite preventivo de 80 MB. Se requiere procesamiento por bloques.",
            )
        }

        val requiredFree = estBytes + MIN_CACHE_HEADROOM_BYTES
        if (freeCacheBytes in 1 until requiredFree) {
            return ProxyPlanResult.Rejected(
                ProcessingErrorCode.INSUFFICIENT_STORAGE,
                "Espacio libre insuficiente en caché para preparar el proxy de análisis (${requiredFree / (1024 * 1024)} MB requeridos).",
            )
        }

        return ProxyPlanResult.Ready(
            ProxyTranscodePlan(
                targetHeight = targetHeight,
                targetFps = TARGET_FPS,
                targetVideoBitrateBps = videoBitrate,
                targetAudioBitrateBps = TARGET_AUDIO_BITRATE_BPS,
                estimatedProxyBytes = estBytes,
                usesReducedBitrate = reduced,
            )
        )
    }
}

/**
 * Gestión segura del directorio temporal de proxies en cacheDir:
 * - Nombres únicos por trabajo (sin colisiones).
 * - Limpieza de huérfanos tras cierres inesperados sin tocar nunca el video original.
 * - Validación estricta <= 80 MB antes de autorizar cualquier subida HTTP.
 */
object ProxyCacheManager {
    private const val PROXY_DIR_NAME = "sonorad_proxies"

    fun proxyDirectory(cacheRoot: File): File = File(cacheRoot, PROXY_DIR_NAME).apply { mkdirs() }

    fun allocateProxyFile(cacheRoot: File, jobToken: String = UUID.randomUUID().toString().take(12)): File {
        val safeToken = jobToken.replace(Regex("[^A-Za-z0-9_-]"), "_").ifBlank { "job" }
        return File(proxyDirectory(cacheRoot), "proxy_${safeToken}_${System.currentTimeMillis()}.mp4")
    }

    fun deleteQuietly(proxyFile: File?): Boolean {
        if (proxyFile == null) return false
        return runCatching { proxyFile.exists() && proxyFile.delete() }.getOrDefault(false)
    }

    fun findReusableProxy(cacheRoot: File, fileName: String?): File? {
        val clean = fileName?.trim().orEmpty()
        if (clean.isEmpty() || clean.contains('/') || clean.contains('\\') || clean.contains("..")) {
            return null
        }
        val candidate = File(proxyDirectory(cacheRoot), clean)
        return if (candidate.isFile && validateProxyReadyForUpload(candidate) == null) candidate else null
    }

    fun cleanupStaleProxies(cacheRoot: File, keepFileNames: Set<String> = emptySet()): Int {
        val dir = File(cacheRoot, PROXY_DIR_NAME)
        if (!dir.isDirectory) return 0
        var removed = 0
        dir.listFiles()?.forEach { file ->
            if (file.isFile && file.name !in keepFileNames) {
                if (runCatching { file.delete() }.getOrDefault(false)) {
                    removed++
                }
            }
        }
        return removed
    }

    fun validateProxyReadyForUpload(proxyFile: File): ProcessingErrorReport? {
        if (!proxyFile.isFile || proxyFile.length() < 1000L) {
            return ProcessingErrorReport(
                code = ProcessingErrorCode.PROXY_TRANSCODE_ERROR,
                stage = ProcessingStage.PREPARING_PROXY,
                userMessageEs = "El archivo proxy generado está vacío o incompleto.",
                sanitizedCause = "proxy_empty_or_missing len=${proxyFile.length()}",
            )
        }
        if (proxyFile.length() > ProxyTranscodePlanner.MAX_PROXY_UPLOAD_BYTES) {
            val sizeMb = proxyFile.length() / (1024.0 * 1024.0)
            return ProcessingErrorReport(
                code = ProcessingErrorCode.UPLOAD_TOO_LARGE,
                stage = ProcessingStage.PREPARING_PROXY,
                userMessageEs = "El proxy generado (${"%.1f".format(sizeMb)} MB) supera el límite preventivo de 80 MB y no se subirá automáticamente.",
                sanitizedCause = "proxy_exceeds_80mb_guard bytes=${proxyFile.length()}",
                proxySizeBytes = proxyFile.length(),
            )
        }
        return null
    }
}

/**
 * Inspector y transcodificador local a proxy 480p / 1 fps (H.264 + AAC) mediante Media3 Transformer.
 * - Procesa en streaming con memoria acotada y aceleración por hardware cuando esté disponible.
 * - Nunca modifica el video original.
 */
object LocalProxyTranscoder {

    fun inspectLocalMedia(context: Context, videoUri: Uri, fallbackSizeBytes: Long = -1L): LocalMediaInspection {
        val sizeBytes = runCatching {
            context.contentResolver.openAssetFileDescriptor(videoUri, "r")?.use { it.length } ?: fallbackSizeBytes
        }.getOrDefault(fallbackSizeBytes)
        val containerMime = runCatching { context.contentResolver.getType(videoUri) }.getOrNull().orEmpty()

        val extractor = MediaExtractor()
        var durationMs = 0L
        var width = 0
        var height = 0
        var videoMime: String? = null
        var audioMime: String? = null
        var audioCount = 0
        var selectedAudioIdx = -1
        var selectedAudioLang: String? = null

        try {
            extractor.setDataSource(context, videoUri, null)
            for (i in 0 until extractor.trackCount) {
                val fmt = extractor.getTrackFormat(i)
                val mime = fmt.getString(MediaFormat.KEY_MIME).orEmpty()
                if (fmt.containsKey(MediaFormat.KEY_DURATION)) {
                    val dMs = fmt.getLong(MediaFormat.KEY_DURATION) / 1000L
                    if (dMs > durationMs) durationMs = dMs
                }
                if (mime.startsWith("video/") && videoMime == null) {
                    videoMime = mime
                    if (fmt.containsKey(MediaFormat.KEY_WIDTH)) width = fmt.getInteger(MediaFormat.KEY_WIDTH)
                    if (fmt.containsKey(MediaFormat.KEY_HEIGHT)) height = fmt.getInteger(MediaFormat.KEY_HEIGHT)
                } else if (mime.startsWith("audio/")) {
                    audioCount++
                    val lang = if (fmt.containsKey(MediaFormat.KEY_LANGUAGE)) fmt.getString(MediaFormat.KEY_LANGUAGE) else null
                    // Si hay varias pistas, priorizar español; si no, conservar la primera pista (0:a:0)
                    val isSpanish = lang?.lowercase()?.startsWith("es") == true || lang?.lowercase() == "spa"
                    if (selectedAudioIdx < 0 || (isSpanish && selectedAudioLang?.lowercase()?.startsWith("es") != true)) {
                        selectedAudioIdx = i
                        audioMime = mime
                        selectedAudioLang = lang
                    }
                }
            }
        } catch (_: Throwable) {
            // Se devolverán los campos disponibles; el planificador rechazará si falta video o audio
        } finally {
            runCatching { extractor.release() }
        }

        return LocalMediaInspection(
            sizeBytes = sizeBytes,
            durationMs = durationMs,
            width = width,
            height = height,
            containerMime = containerMime,
            videoMime = videoMime,
            audioMime = audioMime,
            audioTrackCount = audioCount,
            selectedAudioTrackIndex = selectedAudioIdx,
            selectedAudioLanguage = selectedAudioLang,
            hasVideo = videoMime != null,
            hasAudio = audioMime != null,
        )
    }

    @OptIn(UnstableApi::class)
    suspend fun transcodeToProxy(
        context: Context,
        videoUri: Uri,
        inspection: LocalMediaInspection,
        jobToken: String,
        onProgress: (percent: Int) -> Unit = {},
    ): ProxyTranscodeOutcome {
        val startedMs = System.currentTimeMillis()
        val cacheRoot = context.cacheDir
        val freeBytes = runCatching { ProxyCacheManager.proxyDirectory(cacheRoot).usableSpace }.getOrDefault(0L)

        val plan = when (val planned = ProxyTranscodePlanner.plan(inspection, freeCacheBytes = freeBytes)) {
            is ProxyPlanResult.Ready -> planned.plan
            is ProxyPlanResult.Rejected -> {
                throw StructuredProcessingException(
                    ProcessingErrorReport(
                        code = planned.code,
                        stage = ProcessingStage.PREPARING_PROXY,
                        userMessageEs = planned.reasonEs,
                        sanitizedCause = "proxy_plan_rejected:${planned.code.wireCode}",
                        originalSizeBytes = inspection.sizeBytes,
                        containerMime = inspection.containerMime,
                        videoCodec = inspection.videoMime,
                        audioCodec = inspection.audioMime,
                        elapsedMs = System.currentTimeMillis() - startedMs,
                    )
                )
            }
        }

        val proxyFile = ProxyCacheManager.allocateProxyFile(cacheRoot, jobToken)
        val mainHandler = Handler(Looper.getMainLooper())

        try {
            suspendCancellableCoroutine<Unit> { cont ->
                var transformer: Transformer? = null
                var progressPoll: Runnable? = null

                fun stopPolling() {
                    progressPoll?.let { mainHandler.removeCallbacks(it) }
                    progressPoll = null
                }

                cont.invokeOnCancellation {
                    mainHandler.post {
                        stopPolling()
                        runCatching { transformer?.cancel() }
                        ProxyCacheManager.deleteQuietly(proxyFile)
                    }
                }

                mainHandler.post {
                    if (!cont.isActive) {
                        ProxyCacheManager.deleteQuietly(proxyFile)
                        return@post
                    }
                    try {
                        val encoderFactory = DefaultEncoderFactory.Builder(context.applicationContext)
                            .setRequestedVideoEncoderSettings(
                                VideoEncoderSettings.Builder()
                                    .setBitrate(plan.targetVideoBitrateBps)
                                    .build()
                            )
                            .setEnableFallback(true)
                            .build()

                        val listener = object : Transformer.Listener {
                            override fun onCompleted(composition: Composition, exportResult: ExportResult) {
                                stopPolling()
                                onProgress(100)
                                if (cont.isActive) cont.resume(Unit)
                            }

                            override fun onError(
                                composition: Composition,
                                exportResult: ExportResult,
                                exportException: ExportException,
                            ) {
                                stopPolling()
                                ProxyCacheManager.deleteQuietly(proxyFile)
                                val errName = exportException.errorCodeName
                                val isAudioCodecIssue = errName.contains("AUDIO", ignoreCase = true) ||
                                    errName.contains("DECODING_FORMAT_UNSUPPORTED", ignoreCase = true) &&
                                    (inspection.audioMime?.contains("ac3", ignoreCase = true) == true ||
                                        inspection.audioMime?.contains("eac3", ignoreCase = true) == true ||
                                        inspection.audioMime?.contains("dts", ignoreCase = true) == true)
                                val code = if (isAudioCodecIssue) {
                                    ProcessingErrorCode.LOCAL_AUDIO_UNSUPPORTED_CODEC
                                } else {
                                    ProcessingErrorCode.PROXY_TRANSCODE_ERROR
                                }
                                val userMsg = if (isAudioCodecIssue) {
                                    "El códec de audio (${inspection.audioMime ?: "desconocido"}) no es compatible con el decodificador de este teléfono."
                                } else {
                                    "No se pudo transcodificar el video a proxy 480p en el dispositivo ($errName)."
                                }
                                if (cont.isActive) {
                                    cont.resumeWithException(
                                        StructuredProcessingException(
                                            ProcessingErrorReport(
                                                code = code,
                                                stage = ProcessingStage.PREPARING_PROXY,
                                                userMessageEs = userMsg,
                                                sanitizedCause = "Media3Transformer:$errName:${exportException.message}",
                                                originalSizeBytes = inspection.sizeBytes,
                                                containerMime = inspection.containerMime,
                                                videoCodec = inspection.videoMime,
                                                audioCodec = inspection.audioMime,
                                                elapsedMs = System.currentTimeMillis() - startedMs,
                                            ),
                                            cause = exportException,
                                        )
                                    )
                                }
                            }
                        }

                        val t = Transformer.Builder(context.applicationContext)
                            .setVideoMimeType(MimeTypes.VIDEO_H264)
                            .setAudioMimeType(MimeTypes.AUDIO_AAC)
                            .setEncoderFactory(encoderFactory)
                            .addListener(listener)
                            .build()
                        transformer = t

                        val videoEffects = listOf(
                            Presentation.createForHeight(plan.targetHeight),
                            FrameDropEffect.createDefaultFrameDropEffect(plan.targetFps),
                        )
                        val editedItem = EditedMediaItem.Builder(MediaItem.fromUri(videoUri))
                            .setEffects(Effects(emptyList(), videoEffects))
                            .build()

                        val progressHolder = ProgressHolder()
                        val pollTask = object : Runnable {
                            override fun run() {
                                if (!cont.isActive) return
                                val state = runCatching { t.getProgress(progressHolder) }.getOrDefault(Transformer.PROGRESS_STATE_NOT_STARTED)
                                if (state == Transformer.PROGRESS_STATE_AVAILABLE) {
                                    onProgress(progressHolder.progress.coerceIn(0, 99))
                                }
                                mainHandler.postDelayed(this, 400L)
                            }
                        }
                        progressPoll = pollTask
                        mainHandler.postDelayed(pollTask, 400L)
                        t.start(editedItem, proxyFile.absolutePath)
                    } catch (e: Throwable) {
                        stopPolling()
                        ProxyCacheManager.deleteQuietly(proxyFile)
                        if (cont.isActive) {
                            cont.resumeWithException(
                                StructuredProcessingException(
                                    ProcessingErrorReport(
                                        code = ProcessingErrorCode.PROXY_TRANSCODE_ERROR,
                                        stage = ProcessingStage.PREPARING_PROXY,
                                        userMessageEs = "No se pudo inicializar el transcodificador local 480p.",
                                        sanitizedCause = "${e.javaClass.simpleName}:${e.message}",
                                        originalSizeBytes = inspection.sizeBytes,
                                        containerMime = inspection.containerMime,
                                        videoCodec = inspection.videoMime,
                                        audioCodec = inspection.audioMime,
                                        elapsedMs = System.currentTimeMillis() - startedMs,
                                    ),
                                    cause = e,
                                )
                            )
                        }
                    }
                }
            }
        } catch (ce: CancellationException) {
            ProxyCacheManager.deleteQuietly(proxyFile)
            throw ce
        }

        val guardError = ProxyCacheManager.validateProxyReadyForUpload(proxyFile)
        if (guardError != null) {
            ProxyCacheManager.deleteQuietly(proxyFile)
            throw StructuredProcessingException(
                guardError.copy(
                    originalSizeBytes = inspection.sizeBytes,
                    containerMime = inspection.containerMime,
                    videoCodec = inspection.videoMime,
                    audioCodec = inspection.audioMime,
                    elapsedMs = System.currentTimeMillis() - startedMs,
                )
            )
        }

        return ProxyTranscodeOutcome(
            proxyFile = proxyFile,
            proxySizeBytes = proxyFile.length(),
            inspection = inspection,
            plan = plan,
            elapsedMs = System.currentTimeMillis() - startedMs,
        )
    }
}
