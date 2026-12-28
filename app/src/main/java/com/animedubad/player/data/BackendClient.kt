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
    @SerialName("gemini_api_key") val geminiApiKey: String? = null,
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

class BackendClient(private val repository: OverlayRepository) {
    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
        encodeDefaults = true
    }

    private fun normalizeBaseUrl(baseUrl: String): String {
        return baseUrl.trim().trimEnd('/')
    }

    suspend fun fetchCatalog(baseUrl: String): Result<List<CatalogItem>> = withContext(Dispatchers.IO) {
        runCatching {
            val base = normalizeBaseUrl(baseUrl)
            val body = httpGetText("$base/catalog")
            json.decodeFromString<CatalogResponse>(body).items
        }
    }

    suspend fun downloadYouTubePackage(
        baseUrl: String,
        videoId: String,
    ): Result<InstalledOverlayPackage> = withContext(Dispatchers.IO) {
        runCatching {
            val base = normalizeBaseUrl(baseUrl)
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
        onProgress: (percent: Int, message: String, liveSummary: String) -> Unit,
    ): Result<InstalledOverlayPackage> = withContext(Dispatchers.IO) {
        runCatching {
            val base = normalizeBaseUrl(baseUrl)
            onProgress(5, "Buscando en la caché comunitaria (0 tokens)...", "")

            val cachedResult = downloadYouTubePackage(base, videoId)
            if (cachedResult.isSuccess) {
                val pkg = cachedResult.getOrThrow()
                onProgress(100, "Pista descargada al instante desde caché comunitaria.", pkg.manifest.summary)
                return@runCatching pkg
            }

            onProgress(10, "No está en caché. Solicitando análisis gratuito con Gemini...", "")
            val payload = CreateJobPayload(
                url = "https://www.youtube.com/watch?v=$videoId",
                mode = mode,
                ttsProvider = "device",
                general = true,
                geminiApiKey = optionalFreeApiKey?.takeIf { it.isNotBlank() },
            )
            val jobRespText = httpPostJson("$base/jobs", json.encodeToString(payload))
            var job = json.decodeFromString<JobStatusResponse>(jobRespText)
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
        onProgress: (percent: Int, message: String, liveSummary: String) -> Unit,
    ): Result<InstalledOverlayPackage> = withContext(Dispatchers.IO) {
        runCatching {
            val base = normalizeBaseUrl(baseUrl)
            onProgress(8, "Enviando video local al servidor para análisis gratuito...", "")
            val encName = URLEncoder.encode(displayName.ifBlank { "video_local.mp4" }, "UTF-8")
            val encMode = URLEncoder.encode(mode, "UTF-8")
            val keyParam = optionalFreeApiKey?.takeIf { it.isNotBlank() }?.let {
                "&gemini_api_key=${URLEncoder.encode(it, "UTF-8")}"
            }.orEmpty()
            val uploadUrl = "$base/jobs/upload?filename=$encName&mode=$encMode$keyParam"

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

            if (job.status != "completed") {
                error(job.progressMessage.ifBlank { "No se pudo procesar el video local." })
            }

            onProgress(98, "Descargando guion ligero manifest.json...", job.liveSummary)
            val pkg = downloadYouTubePackage(base, job.videoId).getOrThrow()
            onProgress(100, "¡Listo! Abriendo reproductor...", pkg.manifest.summary.ifBlank { job.liveSummary })
            pkg
        }
    }

    private fun httpGetText(urlStr: String): String {
        val conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 12_000
            readTimeout = 20_000
        }
        return try {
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
    }

    private fun httpPostJson(urlStr: String, jsonBody: String): String {
        val conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
            requestMethod = "POST"
            doOutput = true
            connectTimeout = 12_000
            readTimeout = 20_000
            setRequestProperty("Content-Type", "application/json; charset=utf-8")
        }
        return try {
            conn.outputStream.use { it.write(jsonBody.toByteArray(Charsets.UTF_8)) }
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
    }

    private fun httpDownloadToFile(urlStr: String, outFile: File) {
        val conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 15_000
            readTimeout = 30_000
        }
        try {
            val code = conn.responseCode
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
