package com.animedubad.player.data

import kotlinx.coroutines.CancellationException
import java.io.IOException
import java.net.ConnectException
import java.net.SocketTimeoutException
import java.net.UnknownHostException
import javax.net.ssl.SSLException

enum class ProcessingErrorCode(val wireCode: String) {
    UPLOAD_TOO_LARGE("upload_too_large"),
    UPLOAD_NETWORK_ERROR("upload_network_error"),
    UPLOAD_HTTP_ERROR("upload_http_error"),
    PROXY_TRANSCODE_ERROR("proxy_transcode_error"),
    FFMPEG_TIMEOUT("ffmpeg_timeout"),
    FFMPEG_DECODE_ERROR("ffmpeg_decode_error"),
    GEMINI_QUOTA_ERROR("gemini_quota_error"),
    GEMINI_PROCESSING_ERROR("gemini_processing_error"),
    GEMINI_INVALID_RESPONSE("gemini_invalid_response"),
    MANIFEST_MISSING("manifest_missing"),
    MANIFEST_DOWNLOAD_ERROR("manifest_download_error"),
    LOCAL_AUDIO_MISSING("local_audio_missing"),
    LOCAL_AUDIO_UNSUPPORTED_CODEC("local_audio_unsupported_codec"),
    FINGERPRINT_GENERATION_ERROR("fingerprint_generation_error"),
    FINGERPRINT_STORAGE_ERROR("fingerprint_storage_error"),
    INSUFFICIENT_STORAGE("insufficient_storage"),
    PROCESSING_CANCELLED("processing_cancelled"),
    UNKNOWN_ERROR("unknown_error"),
}

enum class ProcessingStage(val labelEs: String, val wireStage: String) {
    READING_LOCAL_VIDEO("Leyendo video original", "reading_local_video"),
    GENERATING_FINGERPRINT("Generando huella acústica", "generating_fingerprint"),
    PREPARING_PROXY("Preparando proxy de análisis", "preparing_proxy"),
    UPLOADING_PROXY("Subiendo proxy", "uploading_proxy"),
    ANALYZING_GEMINI("Analizando con Gemini", "analyzing_gemini"),
    GENERATING_SCRIPT("Generando guion", "generating_script"),
    DOWNLOADING_MANIFEST("Descargando guion", "downloading_manifest"),
    LINKING_RESOURCES("Vinculando huella y guion", "linking_resources"),
    COMPLETED("Finalizado", "completed"),
}

data class ProcessingErrorReport(
    val code: ProcessingErrorCode,
    val stage: ProcessingStage,
    val userMessageEs: String,
    val sanitizedCause: String,
    val jobId: String? = null,
    val httpStatus: Int? = null,
    val originalSizeBytes: Long? = null,
    val proxySizeBytes: Long? = null,
    val containerMime: String? = null,
    val videoCodec: String? = null,
    val audioCodec: String? = null,
    val elapsedMs: Long? = null,
) {
    /**
     * Registro técnico estructurado seguro para Ajustes → Registro técnico.
     * Nunca incluye API keys, tokens, URLs firmadas ni datos privados.
     */
    fun toTechnicalLogString(): String {
        val parts = mutableListOf<String>()
        parts.add("code=${code.wireCode}")
        parts.add("stage=${stage.wireStage}")
        if (!jobId.isNullOrBlank()) parts.add("job_id=${jobId.take(32)}")
        if (httpStatus != null) parts.add("http=$httpStatus")
        if (originalSizeBytes != null && originalSizeBytes > 0L) {
            parts.add("orig_mb=${"%.1f".format(originalSizeBytes / (1024.0 * 1024.0))}")
        }
        if (proxySizeBytes != null && proxySizeBytes > 0L) {
            parts.add("proxy_mb=${"%.1f".format(proxySizeBytes / (1024.0 * 1024.0))}")
        }
        if (!containerMime.isNullOrBlank()) parts.add("mime=$containerMime")
        if (!videoCodec.isNullOrBlank()) parts.add("vcodec=$videoCodec")
        if (!audioCodec.isNullOrBlank()) parts.add("acodec=$audioCodec")
        if (elapsedMs != null && elapsedMs >= 0L) parts.add("elapsed_ms=$elapsedMs")
        parts.add("cause=${ProcessingErrorClassifier.sanitizeTechnicalDetail(sanitizedCause)}")
        return parts.joinToString(" | ")
    }
}

class StructuredProcessingException(
    val report: ProcessingErrorReport,
    cause: Throwable? = null,
) : RuntimeException(report.sanitizedCause, cause)

object ProcessingErrorClassifier {

    private val apiKeyRegex = Regex("""AIza[0-9A-Za-z_\-]{20,}""")
    private val bearerRegex = Regex("""(?i)Bearer\s+[A-Za-z0-9._\-]{8,}""")
    private val signedQueryRegex = Regex("""(?i)(X-Amz-[A-Za-z0-9\-]+|Signature|token|api_key|key)=[^&\s]+""")
    private val httpStatusRegex = Regex("""HTTP\s+(\d{3})""", RegexOption.IGNORE_CASE)

    fun sanitizeTechnicalDetail(raw: String, maxLen: Int = 360): String {
        var clean = raw.replace("\r", " ").replace("\n", " | ").trim()
        clean = apiKeyRegex.replace(clean, "[REDACTED_API_KEY]")
        clean = bearerRegex.replace(clean, "Bearer [REDACTED]")
        clean = signedQueryRegex.replace(clean, "$1=[REDACTED]")
        return if (clean.length > maxLen) clean.take(maxLen) + "…" else clean
    }

    fun extractHttpStatus(raw: String): Int? =
        httpStatusRegex.find(raw)?.groupValues?.getOrNull(1)?.toIntOrNull()

    fun classify(
        error: Throwable,
        stage: ProcessingStage = ProcessingStage.ANALYZING_GEMINI,
        jobId: String? = null,
        originalSizeBytes: Long? = null,
        proxySizeBytes: Long? = null,
        containerMime: String? = null,
        videoCodec: String? = null,
        audioCodec: String? = null,
        elapsedMs: Long? = null,
    ): ProcessingErrorReport {
        if (error is StructuredProcessingException) {
            return error.report
        }

        val raw = (error as? UserFacingNetworkException)?.technicalDetail
            ?: error.message
            ?: error.javaClass.simpleName
        val low = raw.lowercase()
        val httpCode = extractHttpStatus(raw)
        val sanitized = sanitizeTechnicalDetail(raw)

        fun build(code: ProcessingErrorCode, userMsg: String): ProcessingErrorReport = ProcessingErrorReport(
            code = code,
            stage = stage,
            userMessageEs = userMsg,
            sanitizedCause = sanitized,
            jobId = jobId,
            httpStatus = httpCode,
            originalSizeBytes = originalSizeBytes,
            proxySizeBytes = proxySizeBytes,
            containerMime = containerMime,
            videoCodec = videoCodec,
            audioCodec = audioCodec,
            elapsedMs = elapsedMs,
        )

        if (error is CancellationException || low.contains("cancelad")) {
            return build(
                ProcessingErrorCode.PROCESSING_CANCELLED,
                "Proceso cancelado por el usuario.",
            )
        }

        if (low.contains("insufficient_storage") || low.contains("enospc") || low.contains("espacio insuficiente")) {
            return build(
                ProcessingErrorCode.INSUFFICIENT_STORAGE,
                "No hay espacio libre suficiente en el dispositivo para completar la operación.",
            )
        }

        if (httpCode == 413 || low.contains("upload_too_large") || low.contains("excede el tamaño") || low.contains("supera el límite de carga")) {
            return build(
                ProcessingErrorCode.UPLOAD_TOO_LARGE,
                "El video preparado excede el límite de tamaño permitido por el servidor. Intenta con un fragmento más corto o menor resolución.",
            )
        }

        if (low.contains("proxy_transcode_error") || stage == ProcessingStage.PREPARING_PROXY) {
            return build(
                ProcessingErrorCode.PROXY_TRANSCODE_ERROR,
                "No se pudo preparar la copia ligera (480p) en el dispositivo para este formato de video.",
            )
        }

        if (low.contains("no_audio_track") || low.contains("local_audio_missing") || low.contains("no contiene una pista de audio")) {
            return build(
                ProcessingErrorCode.LOCAL_AUDIO_MISSING,
                "El archivo seleccionado no contiene una pista de audio compatible.",
            )
        }

        if (low.contains("unsupported_codec") || low.contains("local_audio_unsupported_codec") || low.contains("códec de audio no soportado")) {
            return build(
                ProcessingErrorCode.LOCAL_AUDIO_UNSUPPORTED_CODEC,
                "El códec de audio de este archivo no es compatible con el decodificador de este dispositivo.",
            )
        }

        if (low.contains("ffmpeg") && (low.contains("tiempo límite") || low.contains("timeout") || low.contains("excedió el tiempo"))) {
            return build(
                ProcessingErrorCode.FFMPEG_TIMEOUT,
                "El servidor excedió el tiempo límite al procesar el video con FFmpeg. Intenta nuevamente con el proxy ligero activado.",
            )
        }

        if (low.contains("ffmpeg") || low.contains("make_analysis_clip") || low.contains("error al generar clip")) {
            return build(
                ProcessingErrorCode.FFMPEG_DECODE_ERROR,
                "El servidor no pudo decodificar este video con FFmpeg. Verifica que el archivo no esté dañado.",
            )
        }

        if (httpCode == 429 || low.contains("cuota") || low.contains("quota") || low.contains("resource_exhausted") || low.contains("rate limit")) {
            return build(
                ProcessingErrorCode.GEMINI_QUOTA_ERROR,
                "Se alcanzó temporalmente el límite de cuota de Gemini. Intenta de nuevo más tarde o configura tu propia API key en Ajustes.",
            )
        }

        if (low.contains("json inválido") || low.contains("invalid_response") || low.contains("no devolvió segmentos")) {
            return build(
                ProcessingErrorCode.GEMINI_INVALID_RESPONSE,
                "Gemini devolvió una respuesta incompleta o inválida para este video. Puedes reintentar el proceso.",
            )
        }

        if (low.contains("gemini") || low.contains("generativelanguage")) {
            return build(
                ProcessingErrorCode.GEMINI_PROCESSING_ERROR,
                "Ocurrió un error al analizar el video con Gemini. Intenta nuevamente más tarde.",
            )
        }

        if (low.contains("sin generar manifest.json") || low.contains("manifest_missing")) {
            return build(
                ProcessingErrorCode.MANIFEST_MISSING,
                "El servidor terminó el trabajo pero no generó el archivo manifest.json del guion.",
            )
        }

        if (stage == ProcessingStage.DOWNLOADING_MANIFEST) {
            return build(
                ProcessingErrorCode.MANIFEST_DOWNLOAD_ERROR,
                "No se pudo descargar el guion generado desde el servidor. Puedes reintentar la descarga.",
            )
        }

        if (stage == ProcessingStage.GENERATING_FINGERPRINT) {
            return build(
                if (low.contains("storage") || low.contains("guardar")) {
                    ProcessingErrorCode.FINGERPRINT_STORAGE_ERROR
                } else {
                    ProcessingErrorCode.FINGERPRINT_GENERATION_ERROR
                },
                "No se pudo generar o guardar la huella acústica (.sraf) local.",
            )
        }

        when (error) {
            is UnknownHostException -> return build(
                ProcessingErrorCode.UPLOAD_NETWORK_ERROR,
                "No se pudo encontrar el servidor en Internet. Verifica tu conexión Wi-Fi o datos móviles y que la app tenga permiso de acceso a red.",
            )
            is SocketTimeoutException -> return build(
                ProcessingErrorCode.UPLOAD_NETWORK_ERROR,
                "El servidor tardó demasiado en responder. Si el servidor en la nube estaba en reposo, intenta de nuevo en unos segundos.",
            )
            is SSLException -> return build(
                ProcessingErrorCode.UPLOAD_NETWORK_ERROR,
                "Error de seguridad TLS/HTTPS al conectar con el servidor. Verifica la fecha/hora de tu teléfono y tu red.",
            )
            is ConnectException, is IOException -> return build(
                ProcessingErrorCode.UPLOAD_NETWORK_ERROR,
                "No se pudo establecer conexión con el servidor. Intenta nuevamente en unos segundos.",
            )
        }

        if (httpCode != null) {
            return build(
                ProcessingErrorCode.UPLOAD_HTTP_ERROR,
                "El servidor rechazó la solicitud (HTTP $httpCode). Consulta el registro técnico en Ajustes para más detalles.",
            )
        }

        return build(
            ProcessingErrorCode.UNKNOWN_ERROR,
            "No se pudo completar el procesamiento en la etapa '${stage.labelEs}'. Consulta el registro técnico en Ajustes.",
        )
    }
}
