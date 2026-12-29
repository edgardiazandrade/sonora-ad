package com.animedubad.player.data

import android.content.Context
import android.net.Uri
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder

@Serializable
data class CatalogItem(
    @SerialName("video_id") val videoId: String,
    val title: String,
    val summary: String = "",
    @SerialName("source_type") val sourceType: String = "youtube",
    @SerialName("duration_sec") val durationSec: Double = 0.0,
    val mode: String = "both",
    val tracks: List<String> = emptyList(),
    @SerialName("total_size_bytes") val totalSizeBytes: Long = 0L,
)

@Serializable
data class CatalogResponse(
    val count: Int = 0,
    val items: List<CatalogItem> = emptyList(),
)

@Serializable
data class TrackLookupResponse(
    val cached: Boolean = true,
    @SerialName("video_id") val videoId: String,
    @SerialName("manifest_url") val manifestUrl: String,
    @SerialName("track_urls") val trackUrls: Map<String, String> = emptyMap(),
)

@Serializable
data class CreateJobPayload(
    val url: String,
    val mode: String = "both",
    @SerialName("tts_provider") val ttsProvider: String = "device",
    val general: Boolean = true,
    @SerialName("daily_token_limit") val dailyTokenLimit: Long? = null,
)

@Serializable
data class JobStatusResponse(
    @SerialName("job_id") val jobId: String,
    @SerialName("video_id") val videoId: String,
    val status: String,
    val cached: Boolean = false,
    @SerialName("progress_percent") val progressPercent: Int = 0,
    @SerialName("progress_message") val progressMessage: String = "",
    @SerialName("live_summary") val liveSummary: String = "",
)

@Serializable
data class RegisterClientResponse(
    @SerialName("client_id") val clientId: String,
    @SerialName("client_secret") val clientSecret: String,
)

class BackendClient(private val repository: OverlayRepository) {
    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
        encodeDefaults = true
    }

    private fun normalizeAndValidateBaseUrl(baseUrl: String): String {
        val clean = baseUrl.trim().trimEnd('/')
        require(clean.isNotBlank()) { "La URL del servidor está vacía." }
        val parsed = URL(clean)
        val protocol = parsed.protocol.lowercase()
        val host = parsed.host.lowercase()
        val isLocalDebugHost = host == "localhost" || host == "127.0.0.1" || host == "10.0.2.2"
        if (protocol != "https" && !isLocalDebugHost) {
            error("Por seguridad, el servidor debe usar HTTPS (solo se permite HTTP en localhost/10.0.2.2).")
        }
        return clean
    }

    private fun ensureRegisteredCredentials(base: String, forceRefresh: Boolean = false): Pair<String, String> {
        if (!forceRefresh) {
            repository.getAuthCredentials()?.let { return it }
        } else {
            repository.clearAuthCredentials()
        }
        val conn = (URL("$base/auth/register").openConnection() as HttpURLConnection).apply {
            requestMethod = "POST"
            doOutput = true
            connectTimeout = 30_000
            readTimeout = 60_000
            setRequestProperty("Content-Type", "application/json; charset=utf-8")
        }
        val text = try {
            conn.outputStream.use { it.write("{}".toByteArray(Charsets.UTF_8)) }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val body = stream?.bufferedReader(Charsets.UTF_8)?.readText().orEmpty()
            if (code !in 200..299) {
                error("No se pudo registrar esta instalación (HTTP $code): ${body.take(180)}")
            }
            body
        } finally {
            conn.disconnect()
        }
        val reg = json.decodeFromString<RegisterClientResponse>(text)
        repository.saveAuthCredentials(reg.clientId, reg.clientSecret)
        return reg.clientId to reg.clientSecret
    }

    private fun attachAuthHeaders(
        conn: HttpURLConnection,
        base: String,
        optionalFreeApiKey: String? = null,
        dailyTokenLimit: Long? = null,
        forceRefreshAuth: Boolean = false,
    ) {
        val (clientId, clientSecret) = ensureRegisteredCredentials(base, forceRefresh = forceRefreshAuth)
        conn.setRequestProperty("X-Client-Id", clientId)
        conn.setRequestProperty("Authorization", "Bearer $clientSecret")
        val cleanKey = optionalFreeApiKey?.trim().orEmpty()
        if (cleanKey.isNotEmpty()) {
            conn.setRequestProperty("X-Gemini-Api-Key", cleanKey)
        }
        val limit = dailyTokenLimit ?: repository.getDailyTokenLimit()
        if (limit > 0L) {
            conn.setRequestProperty("X-Daily-Token-Limit", limit.toString())
        }
    }

    suspend fun fetchCatalog(baseUrl: String): Result<List<CatalogItem>> = withContext(Dispatchers.IO) {
        runCatching {
            val base = normalizeAndValidateBaseUrl(baseUrl)
            val body = httpGetText("$base/catalog")
            json.decodeFromString<CatalogResponse>(body).items
        }
    }

    suspend fun cancelRemoteJob(baseUrl: String, jobId: String): Result<Boolean> = withContext(Dispatchers.IO) {
        runCatching {
            if (jobId.isBlank() || jobId.startsWith("cached-")) return@runCatching true
            val base = normalizeAndValidateBaseUrl(baseUrl)
            httpPostJson("$base/jobs/$jobId/cancel", "{}")
            true
        }
    }

    suspend fun downloadYouTubePackage(
        baseUrl: String,
        videoId: String,
    ): Result<InstalledOverlayPackage> = withContext(Dispatchers.IO) {
        runCatching {
            val base = normalizeAndValidateBaseUrl(baseUrl)
            val lookupText = httpGetText("$base/tracks/youtube/$videoId")
            val lookup = json.decodeFromString<TrackLookupResponse>(lookupText)

            val manifestText = httpGetText("$base${lookup.manifestUrl}")
            val manifest = json.decodeFromString<OverlayManifest>(manifestText)
            val targetDir = repository.preparePackageDir(manifest.videoId)

            File(targetDir, "manifest.json").writeText(manifestText, Charsets.UTF_8)

            var downloaded = 0
            for ((trackKey, relUrl) in lookup.trackUrls) {
                val filename = manifest.tracks[trackKey]?.file ?: continue
                val outFile = File(targetDir, filename)
                httpDownloadToFile("$base$relUrl", outFile)
                if (outFile.exists() && outFile.length() > 0L) {
                    downloaded++
                }
            }
            if (downloaded == 0 && manifest.segments.isEmpty()) {
                targetDir.deleteRecursively()
                error("No se encontraron pistas de audio ni guion para TTS en el servidor.")
            }

            val totalSize = targetDir.listFiles()?.sumOf { it.length() } ?: 0L
            InstalledOverlayPackage(manifest, targetDir, totalSize)
        }
    }

    suspend fun requestOrFetchYouTubePackage(
        baseUrl: String,
        videoId: String,
        mode: String = "both",
        optionalFreeApiKey: String? = null,
        onJobCreated: (String) -> Unit = {},
        onProgress: (percent: Int, message: String, liveSummary: String) -> Unit,
    ): Result<InstalledOverlayPackage> = withContext(Dispatchers.IO) {
        runCatching {
            val base = normalizeAndValidateBaseUrl(baseUrl)
            onProgress(5, "Buscando en la caché comunitaria (0 tokens)...", "")

            val cachedResult = downloadYouTubePackage(base, videoId)
            if (cachedResult.isSuccess) {
                val pkg = cachedResult.getOrThrow()
                val hasAd = pkg.manifest.segments.any { it.type == "ad" }
                val hasDub = pkg.manifest.segments.any { it.type == "dialogue" }
                val modeOk = (mode == "ad" && hasAd) ||
                    (mode == "dub" && hasDub) ||
                    (mode == "both" && pkg.manifest.mode == "both" && hasAd && hasDub)
                if (modeOk) {
                    onProgress(100, "Pista descargada al instante desde caché comunitaria.", pkg.manifest.summary)
                    return@runCatching pkg
                }
            }

            onProgress(10, "No está en caché. Solicitando análisis gratuito con Gemini...", "")
            val payload = CreateJobPayload(
                url = "https://www.youtube.com/watch?v=$videoId",
                mode = mode,
                ttsProvider = "device",
                general = true,
                dailyTokenLimit = repository.getDailyTokenLimit(),
            )
            val jobRespText = httpPostJson(
                urlStr = "$base/jobs",
                jsonBody = json.encodeToString(payload),
                optionalFreeApiKey = optionalFreeApiKey,
            )
            var job = json.decodeFromString<JobStatusResponse>(jobRespText)
            onJobCreated(job.jobId)
            onProgress(
                job.progressPercent.coerceIn(5, 95),
                job.progressMessage.ifBlank { "En cola..." },
                job.liveSummary,
            )

            var consecutivePollErrors = 0
            while (job.status == "queued" || job.status == "processing") {
                delay(2500L)
                val pollResult = runCatching {
                    val pollText = httpGetText("$base/jobs/${job.jobId}")
                    json.decodeFromString<JobStatusResponse>(pollText)
                }
                if (pollResult.isSuccess) {
                    consecutivePollErrors = 0
                    job = pollResult.getOrThrow()
                    onProgress(
                        job.progressPercent.coerceIn(5, 98),
                        job.progressMessage.ifBlank { "Procesando video..." },
                        job.liveSummary,
                    )
                } else {
                    consecutivePollErrors++
                    if (consecutivePollErrors >= 6) {
                        throw pollResult.exceptionOrNull() ?: IllegalStateException("Se perdió conexión con el servidor.")
                    }
                    onProgress(
                        job.progressPercent.coerceIn(5, 98),
                        "Reconectando con el servidor ($consecutivePollErrors/6)...",
                        job.liveSummary,
                    )
                }
            }

            if (job.status == "cancelled") {
                error("Trabajo cancelado por el usuario.")
            }
            if (job.status != "completed") {
                error(job.progressMessage.ifBlank { "El servidor no pudo generar la pista." })
            }

            onProgress(98, "Descargando guion ligero manifest.json...", job.liveSummary)
            val pkg = downloadYouTubePackage(base, videoId).getOrThrow()
            onProgress(100, "¡Listo! Abriendo reproductor...", pkg.manifest.summary.ifBlank { job.liveSummary })
            pkg
        }
    }

    suspend fun uploadLocalVideoAndGenerate(
        context: Context,
        baseUrl: String,
        videoUri: Uri,
        displayName: String,
        mode: String = "both",
        optionalFreeApiKey: String? = null,
        onJobCreated: (String) -> Unit = {},
        onProgress: (percent: Int, message: String, liveSummary: String) -> Unit,
    ): Result<InstalledOverlayPackage> = withContext(Dispatchers.IO) {
        runCatching {
            val base = normalizeAndValidateBaseUrl(baseUrl)
            onProgress(8, "Enviando video local al servidor para análisis gratuito...", "")
            val encName = URLEncoder.encode(displayName.ifBlank { "video_local.mp4" }, "UTF-8")
            val encMode = URLEncoder.encode(mode, "UTF-8")
            // Nunca transmitir gemini_api_key en la URL: va exclusivamente en el encabezado X-Gemini-Api-Key
            val uploadUrl = "$base/jobs/upload?filename=$encName&mode=$encMode"

            val totalBytes = runCatching {
                context.contentResolver.openAssetFileDescriptor(videoUri, "r")?.use { it.length } ?: -1L
            }.getOrDefault(-1L)

            val conn = (URL(uploadUrl).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                if (totalBytes > 0L) {
                    setFixedLengthStreamingMode(totalBytes)
                } else {
                    setChunkedStreamingMode(64 * 1024)
                }
                connectTimeout = 30_000
                readTimeout = 300_000
                setRequestProperty("Content-Type", "application/octet-stream")
                setRequestProperty("Connection", "close")
                attachAuthHeaders(this, base = base, optionalFreeApiKey = optionalFreeApiKey)
            }

            val respText = try {
                context.contentResolver.openInputStream(videoUri)?.use { input ->
                    conn.outputStream.use { output ->
                        val buffer = ByteArray(64 * 1024)
                        var sent = 0L
                        var lastPct = 8
                        while (true) {
                            val read = input.read(buffer)
                            if (read <= 0) break
                            output.write(buffer, 0, read)
                            sent += read
                            if (totalBytes > 0L) {
                                val pct = (8 + (sent * 17L / totalBytes)).toInt().coerceIn(8, 25)
                                if (pct != lastPct) {
                                    lastPct = pct
                                    onProgress(pct, "Subiendo video local al servidor...", "")
                                }
                            }
                        }
                        output.flush()
                    }
                } ?: error("No se pudo abrir el archivo de video seleccionado.")

                val code = conn.responseCode
                val stream = if (code in 200..299) conn.inputStream else conn.errorStream
                val text = stream?.bufferedReader(Charsets.UTF_8)?.readText().orEmpty()
                if (code !in 200..299) {
                    error("Error del servidor (HTTP $code): ${text.take(220)}")
                }
                text
            } finally {
                conn.disconnect()
            }

            var job = json.decodeFromString<JobStatusResponse>(respText)
            onJobCreated(job.jobId)
            onProgress(
                job.progressPercent.coerceIn(15, 95),
                job.progressMessage.ifBlank { "Analizando video local..." },
                job.liveSummary,
            )

            var consecutivePollErrors = 0
            while (job.status == "queued" || job.status == "processing") {
                delay(2500L)
                val pollResult = runCatching {
                    val pollText = httpGetText("$base/jobs/${job.jobId}")
                    json.decodeFromString<JobStatusResponse>(pollText)
                }
                if (pollResult.isSuccess) {
                    consecutivePollErrors = 0
                    job = pollResult.getOrThrow()
                    onProgress(
                        job.progressPercent.coerceIn(15, 98),
                        job.progressMessage.ifBlank { "Procesando video local..." },
                        job.liveSummary,
                    )
                } else {
                    consecutivePollErrors++
                    if (consecutivePollErrors >= 6) {
                        throw pollResult.exceptionOrNull() ?: IllegalStateException("Se perdió conexión con el servidor.")
                    }
                    onProgress(
                        job.progressPercent.coerceIn(15, 98),
                        "Reconectando con el servidor ($consecutivePollErrors/6)...",
                        job.liveSummary,
                    )
                }
            }

            if (job.status == "cancelled") {
                error("Trabajo cancelado por el usuario.")
            }
            if (job.status != "completed") {
                error(job.progressMessage.ifBlank { "No se pudo procesar el video local." })
            }

            onProgress(98, "Descargando guion ligero manifest.json...", job.liveSummary)
            val pkg = downloadYouTubePackage(base, job.videoId).getOrThrow()
            onProgress(100, "¡Listo! Abriendo reproductor...", pkg.manifest.summary.ifBlank { job.liveSummary })
            pkg
        }
    }

    private fun httpGetText(urlStr: String, retryOn401: Boolean = true): String {
        val parsed = URL(urlStr)
        val base = "${parsed.protocol}://${parsed.authority}"
        val conn = (parsed.openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 30_000
            readTimeout = 75_000
            attachAuthHeaders(this, base = base, forceRefreshAuth = !retryOn401)
        }
        return try {
            val code = conn.responseCode
            if (code == 401 && retryOn401) {
                conn.disconnect()
                return httpGetText(urlStr, retryOn401 = false)
            }
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val text = stream?.bufferedReader(Charsets.UTF_8)?.readText().orEmpty()
            if (code !in 200..299) {
                error("Error del servidor (HTTP $code): ${text.take(220)}")
            }
            text
        } finally {
            conn.disconnect()
        }
    }

    private fun httpPostJson(
        urlStr: String,
        jsonBody: String,
        optionalFreeApiKey: String? = null,
        retryOn401: Boolean = true,
    ): String {
        val parsed = URL(urlStr)
        val base = "${parsed.protocol}://${parsed.authority}"
        val conn = (parsed.openConnection() as HttpURLConnection).apply {
            requestMethod = "POST"
            doOutput = true
            connectTimeout = 30_000
            readTimeout = 75_000
            setRequestProperty("Content-Type", "application/json; charset=utf-8")
            attachAuthHeaders(
                this,
                base = base,
                optionalFreeApiKey = optionalFreeApiKey,
                forceRefreshAuth = !retryOn401,
            )
        }
        return try {
            conn.outputStream.use { it.write(jsonBody.toByteArray(Charsets.UTF_8)) }
            val code = conn.responseCode
            if (code == 401 && retryOn401) {
                conn.disconnect()
                return httpPostJson(urlStr, jsonBody, optionalFreeApiKey, retryOn401 = false)
            }
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val text = stream?.bufferedReader(Charsets.UTF_8)?.readText().orEmpty()
            if (code !in 200..299) {
                error("Error del servidor (HTTP $code): ${text.take(220)}")
            }
            text
        } finally {
            conn.disconnect()
        }
    }

    private fun httpDownloadToFile(urlStr: String, outFile: File, retryOn401: Boolean = true) {
        val parsed = URL(urlStr)
        val base = "${parsed.protocol}://${parsed.authority}"
        val conn = (parsed.openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 30_000
            readTimeout = 60_000
            attachAuthHeaders(this, base = base, forceRefreshAuth = !retryOn401)
        }
        try {
            val code = conn.responseCode
            if (code == 401 && retryOn401) {
                conn.disconnect()
                httpDownloadToFile(urlStr, outFile, retryOn401 = false)
                return
            }
            if (code !in 200..299) {
                error("No se pudo descargar archivo (HTTP $code).")
            }
            conn.inputStream.use { input ->
                outFile.outputStream().use { output -> input.copyTo(output) }
            }
        } finally {
            conn.disconnect()
        }
    }
}
