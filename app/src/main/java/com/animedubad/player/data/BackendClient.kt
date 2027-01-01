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
import okhttp3.Dns
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.dnsoverhttps.DnsOverHttps
import okio.BufferedSink
import java.io.EOFException
import java.io.File
import java.io.IOException
import java.net.ConnectException
import java.net.Inet4Address
import java.net.InetAddress
import java.net.SocketException
import java.net.SocketTimeoutException
import java.net.URL
import java.net.URLEncoder
import java.net.UnknownHostException
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLException
import kotlinx.coroutines.CancellationException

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
    @SerialName("created_at") val createdAt: String? = null,
    @SerialName("media_type") val mediaType: String? = null,
    val season: Int? = null,
    val episode: Int? = null,
    val year: Int? = null,
    val language: String = "es-MX",
    val edition: String? = null,
) {
    val resolvedMediaType: String
        get() = mediaType?.lowercase()?.takeIf { it.isNotBlank() } ?: when {
            season != null || episode != null -> "series"
            sourceType == "community_movie" -> "movie"
            sourceType == "community_series" -> "series"
            else -> "youtube"
        }
}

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
    @SerialName("extended_ad") val extendedAd: Boolean = false,
    @SerialName("daily_token_limit") val dailyTokenLimit: Long? = null,
)

@Serializable
data class JobStatusResponse(
    @SerialName("job_id") val jobId: String,
    @SerialName("video_id") val videoId: String,
    val status: String,
    @SerialName("durable_state") val durableState: String? = null,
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

/**
 * Separa el mensaje claro en español mostrado al usuario del detalle técnico
 * conservado exclusivamente en el registro de Ajustes (lastErrorLog).
 */
class UserFacingNetworkException(
    val userMessage: String,
    val technicalDetail: String,
    cause: Throwable? = null,
) : IOException(userMessage, cause)

/**
 * Política de reintentos controlada:
 * - Para operaciones idempotentes (GET, /auth/register, descargas): reintenta errores transitorios de red.
 * - Para POST /jobs (no idempotente): SOLO reintenta UnknownHostException (fallo DNS previo a abrir socket),
 *   garantizando que nunca se duplique un trabajo si hay incertidumbre de si el servidor recibió la solicitud.
 */
internal object SafeRetryPolicy {
    const val MAX_TRANSIENT_RETRIES = 2
    val BACKOFF_MS = longArrayOf(1000L, 2000L)

    fun shouldRetry(error: Throwable, isIdempotent: Boolean): Boolean {
        if (error is UnknownHostException) return true
        if (!isIdempotent) return false
        return error is ConnectException || error is SocketTimeoutException
    }

    fun <T> execute(isIdempotent: Boolean, block: () -> T): T {
        var lastError: Throwable? = null
        for (attempt in 0..MAX_TRANSIENT_RETRIES) {
            try {
                return block()
            } catch (t: Throwable) {
                lastError = t
                val canRetry = attempt < MAX_TRANSIENT_RETRIES && shouldRetry(t, isIdempotent)
                if (!canRetry) throw t
                runCatching { Thread.sleep(BACKOFF_MS[attempt.coerceAtMost(BACKOFF_MS.lastIndex)]) }
            }
        }
        throw lastError ?: IOException("Error de red inesperado.")
    }
}

/**
 * Resolvedor DNS resiliente:
 * 1) Intenta primero el DNS del sistema (priorizando IPv4).
 * 2) Si el DNS del sistema falla con UnknownHostException en un dominio público, intenta
 *    resolución vía DNS-over-HTTPS (Cloudflare 1.1.1.1 y Google 8.8.8.8), filtrando direcciones
 *    privadas/locales para impedir redirecciones a destinos no autorizados.
 */
internal class ResilientDns(
    private val primary: Dns = Dns.SYSTEM,
    private val fallbacks: List<Dns> = defaultDohFallbacks(),
) : Dns {

    override fun lookup(hostname: String): List<InetAddress> {
        val cleanHost = hostname.trim().lowercase()
        val isLocal = isLocalDebugHost(cleanHost)

        val primaryResult = runCatching { primary.lookup(cleanHost) }.getOrNull()
        if (!primaryResult.isNullOrEmpty()) {
            return sortIpv4First(primaryResult)
        }

        if (isLocal) {
            throw UnknownHostException("No se pudo resolver el host local: $cleanHost")
        }

        for (fallback in fallbacks) {
            val resolved = runCatching { fallback.lookup(cleanHost) }.getOrNull().orEmpty()
                .filterNot { isPrivateOrDisallowedAddress(it) }
            if (resolved.isNotEmpty()) {
                return sortIpv4First(resolved)
            }
        }

        throw UnknownHostException("Unable to resolve host \"$cleanHost\": No address associated with hostname")
    }

    companion object {
        fun isLocalDebugHost(host: String): Boolean {
            val h = host.trim().lowercase()
            return h == "localhost" || h == "127.0.0.1" || h == "10.0.2.2"
        }

        fun isPrivateOrDisallowedAddress(addr: InetAddress): Boolean {
            return addr.isAnyLocalAddress ||
                addr.isLoopbackAddress ||
                addr.isLinkLocalAddress ||
                addr.isSiteLocalAddress ||
                addr.isMulticastAddress
        }

        private fun sortIpv4First(list: List<InetAddress>): List<InetAddress> {
            return list.sortedBy { if (it is Inet4Address) 0 else 1 }
        }

        private fun defaultDohFallbacks(): List<Dns> {
            val bootstrapClient = OkHttpClient.Builder()
                .connectTimeout(8, TimeUnit.SECONDS)
                .readTimeout(8, TimeUnit.SECONDS)
                .build()

            val cloudflareDoh = DnsOverHttps.Builder()
                .client(bootstrapClient)
                .url("https://1.1.1.1/dns-query".toHttpUrl())
                .bootstrapDnsHosts(
                    InetAddress.getByName("1.1.1.1"),
                    InetAddress.getByName("1.0.0.1"),
                )
                .includeIPv6(false)
                .build()

            val googleDoh = DnsOverHttps.Builder()
                .client(bootstrapClient)
                .url("https://dns.google/dns-query".toHttpUrl())
                .bootstrapDnsHosts(
                    InetAddress.getByName("8.8.8.8"),
                    InetAddress.getByName("8.8.4.4"),
                )
                .includeIPv6(false)
                .build()

            return listOf(cloudflareDoh, googleDoh)
        }
    }
}

/**
 * Política de un único reintento automático para transferencias/descargas de video local:
 * - Solo reintenta errores transitorios (nunca cancelaciones, 4xx, TLS ni duplicación de POST tras envío incierto).
 * - Espera breve antes del único reintento; si falla de nuevo, propaga el error para alerta accesible + reintento manual.
 */
object LocalTransferRetryPolicy {
    const val DEFAULT_DELAY_MS = 1800L

    fun isTransientTransferError(error: Throwable, isIdempotentTransfer: Boolean): Boolean {
        if (error is CancellationException || error is SSLException) return false
        val msg = error.message.orEmpty().lowercase()
        if (msg.contains("cancelad") ||
            msg.contains("http 400") ||
            msg.contains("http 401") ||
            msg.contains("http 403") ||
            msg.contains("http 404") ||
            msg.contains("http 413") ||
            msg.contains("http 422")
        ) {
            return false
        }
        if (!isIdempotentTransfer) {
            // Para POST /jobs/upload: solo reintentar si falló ANTES de transmitir el cuerpo (cero duplicados)
            return error is UnknownHostException || error is ConnectException
        }
        if (error is UnknownHostException ||
            error is ConnectException ||
            error is SocketTimeoutException ||
            error is SocketException ||
            error is EOFException ||
            error is IOException
        ) {
            return true
        }
        return msg.contains("http 502") || msg.contains("http 503") || msg.contains("http 504")
    }

    inline fun <T> executeSingleAutoRetry(
        isIdempotentTransfer: Boolean,
        delayMs: Long = DEFAULT_DELAY_MS,
        sleepFn: (Long) -> Unit = { Thread.sleep(it) },
        onAutoRetry: () -> Unit = {},
        block: () -> T,
    ): T {
        return try {
            block()
        } catch (firstErr: Throwable) {
            if (!isTransientTransferError(firstErr, isIdempotentTransfer)) {
                throw firstErr
            }
            onAutoRetry()
            if (delayMs > 0L) {
                sleepFn(delayMs)
            }
            block()
        }
    }
}

class BackendClient(private val repository: OverlayRepository) {
    companion object {
        const val DEFAULT_BACKEND_URL = "https://sonora-ad.onrender.com"
        private val JSON_MEDIA_TYPE = "application/json; charset=utf-8".toMediaType()
        private val OCTET_MEDIA_TYPE = "application/octet-stream".toMediaType()

        fun normalizeAndValidateBaseUrl(baseUrl: String): String {
            val clean = baseUrl.trim().trimEnd('/')
            require(clean.isNotBlank()) { "La URL del servidor está vacía." }
            val parsed = URL(clean)
            val protocol = parsed.protocol.lowercase()
            val host = parsed.host.lowercase()
            if (protocol != "https" && !ResilientDns.isLocalDebugHost(host)) {
                error("Por seguridad, el servidor debe usar HTTPS (solo se permite HTTP en localhost/10.0.2.2).")
            }
            return clean
        }

        fun formatNetworkError(error: Throwable): String {
            if (error is StructuredProcessingException) {
                return error.report.userMessageEs
            }
            if (error is UserFacingNetworkException) {
                return error.userMessage
            }
            val raw = error.message.orEmpty()
            val low = raw.lowercase()
            if (low.contains("[yt-dlp:bot_check]") ||
                low.contains("confirm you're not a bot") ||
                low.contains("verificación antibot")
            ) {
                return "YouTube está solicitando una verificación temporal. " +
                    "El servidor no pudo obtener el video. " +
                    "Intenta nuevamente más tarde o utiliza un archivo local."
            }
            if (low.contains("[yt-dlp:video_restricted]") ||
                low.contains("restricciones de acceso")
            ) {
                return "Este video tiene restricciones de acceso o no está disponible públicamente en YouTube."
            }
            val looksTechnical = raw.isBlank() ||
                low.contains("runtimeerror") ||
                low.contains("traceback") ||
                low.contains("exception") ||
                low.contains("file \"") ||
                low.contains("/app/") ||
                low.contains("c:\\") ||
                low.contains("[yt-dlp:")
            val classified = ProcessingErrorClassifier.classify(error)
            if (classified.code != ProcessingErrorCode.UNKNOWN_ERROR) {
                return classified.userMessageEs
            }
            return if (looksTechnical) {
                "Ocurrió un error técnico durante el procesamiento. Intenta nuevamente más tarde o consulta el registro técnico en Ajustes."
            } else {
                raw
            }
        }
    }

    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
        encodeDefaults = true
    }

    // Cliente OkHttp con validación TLS estricta por defecto, DNS resiliente y sin reintentos ocultos en POST
    private val httpClient: OkHttpClient by lazy {
        OkHttpClient.Builder()
            .dns(ResilientDns())
            .connectTimeout(30, TimeUnit.SECONDS)
            .readTimeout(75, TimeUnit.SECONDS)
            .writeTimeout(60, TimeUnit.SECONDS)
            .retryOnConnectionFailure(false)
            .build()
    }

    private val uploadHttpClient: OkHttpClient by lazy {
        httpClient.newBuilder()
            .readTimeout(300, TimeUnit.SECONDS)
            .writeTimeout(300, TimeUnit.SECONDS)
            .build()
    }

    private fun ensureRegisteredCredentials(base: String, forceRefresh: Boolean = false): Pair<String, String> {
        if (!forceRefresh) {
            repository.getAuthCredentials()?.let { return it }
        } else {
            repository.clearAuthCredentials()
        }
        val text = SafeRetryPolicy.execute(isIdempotent = true) {
            val req = Request.Builder()
                .url("$base/auth/register")
                .post("{}".toRequestBody(JSON_MEDIA_TYPE))
                .build()
            httpClient.newCall(req).execute().use { resp ->
                val body = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    error("No se pudo registrar esta instalación (HTTP ${resp.code}): ${body.take(180)}")
                }
                body
            }
        }
        val reg = json.decodeFromString<RegisterClientResponse>(text)
        repository.saveAuthCredentials(reg.clientId, reg.clientSecret)
        return reg.clientId to reg.clientSecret
    }

    private fun Request.Builder.withAuthHeaders(
        base: String,
        optionalFreeApiKey: String? = null,
        dailyTokenLimit: Long? = null,
        forceRefreshAuth: Boolean = false,
    ): Request.Builder {
        val (clientId, clientSecret) = ensureRegisteredCredentials(base, forceRefresh = forceRefreshAuth)
        header("X-Client-Id", clientId)
        header("Authorization", "Bearer $clientSecret")
        val cleanKey = optionalFreeApiKey?.trim().orEmpty()
        if (cleanKey.isNotEmpty()) {
            header("X-Gemini-Api-Key", cleanKey)
        }
        val limit = dailyTokenLimit ?: repository.getDailyTokenLimit()
        if (limit > 0L) {
            header("X-Daily-Token-Limit", limit.toString())
        }
        return this
    }

    suspend fun fetchCatalog(
        baseUrl: String,
        limit: Int = 30,
        offset: Int = 0,
    ): Result<List<CatalogItem>> = withContext(Dispatchers.IO) {
        runCatching {
            val base = normalizeAndValidateBaseUrl(baseUrl)
            val safeLimit = limit.coerceIn(1, 200)
            val safeOffset = offset.coerceAtLeast(0)
            val body = httpGetText("$base/catalog?limit=$safeLimit&offset=$safeOffset")
            json.decodeFromString<CatalogResponse>(body).items
        }.recoverCatching {
            val tech = (it as? UserFacingNetworkException)?.technicalDetail ?: (it.message ?: it.toString())
            throw UserFacingNetworkException(formatNetworkError(it), tech, it)
        }
    }

    /**
     * Descarga ligera, validada y atómica de guion de texto (manifest.json + package_meta.json)
     * sin descargar archivos de audio TTS innecesarios ni invocar Gemini.
     */
    suspend fun downloadTextScriptPackage(
        baseUrl: String,
        videoId: String,
    ): Result<InstalledOverlayPackage> = withContext(Dispatchers.IO) {
        runCatching {
            val cleanId = videoId.trim()
            require(cleanId.isNotBlank()) { "El identificador de video está vacío." }
            // Evitar descargas duplicadas si ya existe un paquete válido en almacenamiento local
            repository.findByVideoId(cleanId)?.let { existing ->
                if (existing.manifest.segments.any { it.text.isNotBlank() }) {
                    return@runCatching existing
                }
            }

            val base = normalizeAndValidateBaseUrl(baseUrl)
            val lookupText = httpGetText("$base/tracks/youtube/$cleanId")
            val lookup = json.decodeFromString<TrackLookupResponse>(lookupText)

            val manifestText = httpGetText("$base${lookup.manifestUrl}")
            repository.saveDownloadedTextScript(
                rawManifestJson = manifestText,
                expectedVideoId = cleanId,
                overwriteExisting = false,
            ).installedPackage
        }.recoverCatching {
            val tech = (it as? UserFacingNetworkException)?.technicalDetail ?: (it.message ?: it.toString())
            throw UserFacingNetworkException(formatNetworkError(it), tech, it)
        }
    }

    suspend fun cancelRemoteJob(baseUrl: String, jobId: String): Result<Boolean> = withContext(Dispatchers.IO) {
        runCatching {
            if (jobId.isBlank() || jobId.startsWith("cached-")) return@runCatching true
            val base = normalizeAndValidateBaseUrl(baseUrl)
            httpPostJson("$base/jobs/$jobId/cancel", "{}", isIdempotent = true)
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

            val manifestTmp = File(targetDir, "manifest.json.part")
            manifestTmp.writeText(manifestText, Charsets.UTF_8)
            val manifestFinal = File(targetDir, "manifest.json")
            if (!manifestTmp.renameTo(manifestFinal)) {
                manifestFinal.writeText(manifestText, Charsets.UTF_8)
                manifestTmp.delete()
            }

            var downloaded = 0
            for ((trackKey, relUrl) in lookup.trackUrls) {
                val trackInfo = manifest.tracks[trackKey] ?: continue
                val filename = trackInfo.file
                val outFile = File(targetDir, filename)
                val expectedSize = trackInfo.sizeBytes
                if (outFile.exists() && outFile.length() > 0L && (expectedSize <= 0L || outFile.length() == expectedSize)) {
                    downloaded++
                    continue
                }
                httpDownloadToFile("$base$relUrl", outFile, expectedSizeBytes = expectedSize)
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
                extendedAd = repository.isExtendedAdEnabled(),
                dailyTokenLimit = repository.getDailyTokenLimit(),
            )
            // isIdempotent = false: solo reintenta UnknownHostException (antes de abrir socket), evitando duplicados
            val jobRespText = httpPostJson(
                urlStr = "$base/jobs",
                jsonBody = json.encodeToString(payload),
                optionalFreeApiKey = optionalFreeApiKey,
                isIdempotent = false,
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
        }.recoverCatching {
            val tech = (it as? UserFacingNetworkException)?.technicalDetail ?: (it.message ?: it.toString())
            throw UserFacingNetworkException(formatNetworkError(it), tech, it)
        }
    }

    suspend fun uploadLocalVideoAndGenerate(
        context: Context,
        baseUrl: String,
        videoUri: Uri,
        displayName: String,
        mode: String = "both",
        optionalFreeApiKey: String? = null,
        proxyFileOverride: File? = null,
        mediaInspection: LocalMediaInspection? = null,
        deleteProxyAfterUpload: Boolean = true,
        onJobCreated: (String) -> Unit = {},
        onProgress: (percent: Int, message: String, liveSummary: String) -> Unit,
    ): Result<InstalledOverlayPackage> = withContext(Dispatchers.IO) {
        val startedMs = System.currentTimeMillis()
        var currentStage = ProcessingStage.UPLOADING_PROXY
        var createdJobId: String? = null
        val proxyBytes = proxyFileOverride?.length()
        runCatching {
            val base = normalizeAndValidateBaseUrl(baseUrl)
            if (proxyFileOverride != null) {
                val guardErr = ProxyCacheManager.validateProxyReadyForUpload(proxyFileOverride)
                if (guardErr != null) {
                    throw StructuredProcessingException(
                        guardErr.copy(
                            originalSizeBytes = mediaInspection?.sizeBytes,
                            containerMime = mediaInspection?.containerMime,
                            videoCodec = mediaInspection?.videoMime,
                            audioCodec = mediaInspection?.audioMime,
                            elapsedMs = System.currentTimeMillis() - startedMs,
                        )
                    )
                }
            }

            onProgress(35, "Verificando conexión con el servidor...", "")
            // Despertar instancia en reposo (Render Free) y asegurar credenciales válidas antes de transmitir
            runCatching {
                val healthReq = Request.Builder().url("$base/health").get().build()
                httpClient.newCall(healthReq).execute().use { /* wake-up */ }
            }
            ensureRegisteredCredentials(base)

            val uploadDisplayName = if (proxyFileOverride != null) {
                val stem = displayName.substringBeforeLast('.').ifBlank { "video_local" }
                "${stem}_proxy_480p.mp4"
            } else {
                displayName.ifBlank { "video_local.mp4" }
            }
            onProgress(38, if (proxyFileOverride != null) "Subiendo proxy de análisis (480p)..." else "Subiendo video local al servidor...", "")
            val encName = URLEncoder.encode(uploadDisplayName, "UTF-8")
            val encMode = URLEncoder.encode(mode, "UTF-8")
            val extParam = if (repository.isExtendedAdEnabled()) "&extended_ad=true" else ""
            val uploadUrl = "$base/jobs/upload?filename=$encName&mode=$encMode$extParam"

            val progressEstimateBytes: Long
            val exactContentLength: Long
            if (proxyFileOverride != null) {
                progressEstimateBytes = proxyFileOverride.length()
                exactContentLength = proxyFileOverride.length()
            } else {
                val afdLength = runCatching {
                    context.contentResolver.openAssetFileDescriptor(videoUri, "r")?.use { it.length } ?: -1L
                }.getOrDefault(-1L)
                val cursorSize = runCatching {
                    context.contentResolver.query(
                        videoUri,
                        arrayOf(android.provider.OpenableColumns.SIZE),
                        null,
                        null,
                        null,
                    )?.use { cur ->
                        val idx = cur.getColumnIndex(android.provider.OpenableColumns.SIZE)
                        if (idx >= 0 && cur.moveToFirst() && !cur.isNull(idx)) cur.getLong(idx) else -1L
                    } ?: -1L
                }.getOrDefault(-1L)
                progressEstimateBytes = when {
                    afdLength > 0L -> afdLength
                    cursorSize > 0L -> cursorSize
                    else -> -1L
                }
                exactContentLength = if (afdLength > 0L && (cursorSize <= 0L || afdLength == cursorSize)) {
                    afdLength
                } else {
                    -1L
                }
            }

            val streamingBody = object : RequestBody() {
                override fun contentType() = OCTET_MEDIA_TYPE
                override fun contentLength(): Long = exactContentLength
                override fun writeTo(sink: BufferedSink) {
                    val stream = if (proxyFileOverride != null) {
                        proxyFileOverride.inputStream()
                    } else {
                        context.contentResolver.openInputStream(videoUri)
                    }
                    stream?.use { input ->
                        val buffer = ByteArray(64 * 1024)
                        var sent = 0L
                        var lastPct = 38
                        while (true) {
                            val read = input.read(buffer)
                            if (read <= 0) break
                            sink.write(buffer, 0, read)
                            sent += read
                            if (progressEstimateBytes > 0L) {
                                val pct = (38 + (sent * 16L / progressEstimateBytes)).toInt().coerceIn(38, 54)
                                if (pct != lastPct) {
                                    lastPct = pct
                                    onProgress(
                                        pct,
                                        if (proxyFileOverride != null) "Subiendo proxy ligero..." else "Subiendo video local al servidor...",
                                        "",
                                    )
                                }
                            }
                        }
                        sink.flush()
                        onProgress(55, "Proxy enviado. Esperando confirmación del servidor...", "")
                    } ?: error("No se pudo abrir el archivo de video para envío.")
                }
            }

            // Un único reintento automático SOLO en errores transitorios previos al envío (evita duplicar POST /jobs/upload)
            val respText = try {
                LocalTransferRetryPolicy.executeSingleAutoRetry(
                    isIdempotentTransfer = false,
                    onAutoRetry = {
                        onProgress(38, "Error temporal de conexión. Reintentando envío automáticamente (1/1)...", "")
                    },
                ) {
                    fun upload(refresh: Boolean): String? {
                        val req = Request.Builder()
                            .url(uploadUrl)
                            .withAuthHeaders(base = base, optionalFreeApiKey = optionalFreeApiKey,
                                forceRefreshAuth = refresh)
                            .post(streamingBody)
                            .build()
                        return uploadHttpClient.newCall(req).execute().use { resp ->
                            val body = resp.body?.string().orEmpty()
                            when {
                                resp.isSuccessful -> body
                                UploadSessionPolicy.canRenew(resp.code, body, refresh) -> null
                                resp.code == 401 -> error("El servidor rechazó la credencial de esta instalación (HTTP 401).")
                                else -> error("Error del servidor (HTTP ${resp.code}): ${body.take(260)}")
                            }
                        }
                    }
                    upload(false) ?: run {
                        onProgress(38, "Sesión perdida. Renovando la sesión y reenviando el video una vez...", "")
                        checkNotNull(upload(true))
                    }
                }
            } finally {
                // Eliminar el proxy temporal SOLO después de que OkHttp haya terminado de leerlo
                // (cuando deleteProxyAfterUpload=false, el llamador lo conserva para reintentos recuperables)
                if (deleteProxyAfterUpload) {
                    ProxyCacheManager.deleteQuietly(proxyFileOverride)
                }
            }

            currentStage = ProcessingStage.ANALYZING_GEMINI
            var job = json.decodeFromString<JobStatusResponse>(respText)
            createdJobId = job.jobId
            onJobCreated(job.jobId)
            onProgress(
                (55 + (job.progressPercent * 0.35f).toInt()).coerceIn(56, 90),
                job.progressMessage.ifBlank { "Analizando con Gemini..." },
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
                    val mappedPct = (55 + (job.progressPercent * 0.38f).toInt()).coerceIn(56, 93)
                    onProgress(
                        mappedPct,
                        job.progressMessage.ifBlank { "Analizando con Gemini..." },
                        job.liveSummary,
                    )
                } else {
                    consecutivePollErrors++
                    if (consecutivePollErrors >= 6) {
                        throw pollResult.exceptionOrNull() ?: IllegalStateException("Se perdió conexión con el servidor.")
                    }
                    onProgress(
                        (55 + (job.progressPercent * 0.38f).toInt()).coerceIn(56, 93),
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

            currentStage = ProcessingStage.DOWNLOADING_MANIFEST
            onProgress(95, "Descargando guion ligero manifest.json...", job.liveSummary)
            val pkg = LocalTransferRetryPolicy.executeSingleAutoRetry(
                isIdempotentTransfer = true,
                onAutoRetry = {
                    onProgress(95, "Error temporal al descargar resultado. Reintentando automáticamente (1/1)...", job.liveSummary)
                },
            ) {
                downloadYouTubePackage(base, job.videoId).getOrThrow()
            }
            onProgress(98, "Guion recibido correctamente.", pkg.manifest.summary.ifBlank { job.liveSummary })
            pkg
        }.recoverCatching { err ->
            val report = ProcessingErrorClassifier.classify(
                error = err,
                stage = currentStage,
                jobId = createdJobId,
                originalSizeBytes = mediaInspection?.sizeBytes,
                proxySizeBytes = proxyBytes,
                containerMime = mediaInspection?.containerMime,
                videoCodec = mediaInspection?.videoMime,
                audioCodec = mediaInspection?.audioMime,
                elapsedMs = System.currentTimeMillis() - startedMs,
            )
            throw StructuredProcessingException(report, err)
        }
    }

    suspend fun lookupRemoteJobStatus(baseUrl: String, jobId: String): JobStatusResponse? =
        withContext(Dispatchers.IO) {
            val cleanJobId = jobId.trim()
            if (cleanJobId.isEmpty()) return@withContext null
            val base = normalizeAndValidateBaseUrl(baseUrl)
            try {
                val text = httpGetText("$base/jobs/$cleanJobId")
                json.decodeFromString<JobStatusResponse>(text)
            } catch (err: Exception) {
                val msg = err.message.orEmpty()
                if (msg.contains("HTTP 404") || msg.contains("HTTP 403")) null else throw err
            }
        }

    suspend fun resumeOrDownloadExistingLocalJob(
        baseUrl: String,
        initialJob: JobStatusResponse,
        onJobCreated: (String) -> Unit = {},
        onProgress: (percent: Int, message: String, liveSummary: String) -> Unit,
    ): Result<InstalledOverlayPackage> = withContext(Dispatchers.IO) {
        val startedMs = System.currentTimeMillis()
        var currentStage = ProcessingStage.ANALYZING_GEMINI
        runCatching {
            val base = normalizeAndValidateBaseUrl(baseUrl)
            var job = initialJob
            onJobCreated(job.jobId)
            onProgress(
                (55 + (job.progressPercent * 0.38f).toInt()).coerceIn(56, 93),
                job.progressMessage.ifBlank { "Recuperando trabajo previo..." },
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
                    val mappedPct = (55 + (job.progressPercent * 0.38f).toInt()).coerceIn(56, 93)
                    onProgress(
                        mappedPct,
                        job.progressMessage.ifBlank { "Analizando con Gemini..." },
                        job.liveSummary,
                    )
                } else {
                    consecutivePollErrors++
                    if (consecutivePollErrors >= 6) {
                        throw pollResult.exceptionOrNull() ?: IllegalStateException("Se perdió conexión con el servidor.")
                    }
                    onProgress(
                        (55 + (job.progressPercent * 0.38f).toInt()).coerceIn(56, 93),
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

            currentStage = ProcessingStage.DOWNLOADING_MANIFEST
            onProgress(95, "Descargando guion ligero manifest.json...", job.liveSummary)
            val pkg = LocalTransferRetryPolicy.executeSingleAutoRetry(
                isIdempotentTransfer = true,
                onAutoRetry = {
                    onProgress(95, "Error temporal al descargar resultado. Reintentando automáticamente (1/1)...", job.liveSummary)
                },
            ) {
                downloadYouTubePackage(base, job.videoId).getOrThrow()
            }
            onProgress(98, "Guion recibido correctamente.", pkg.manifest.summary.ifBlank { job.liveSummary })
            pkg
        }.recoverCatching { err ->
            val report = ProcessingErrorClassifier.classify(
                error = err,
                stage = currentStage,
                jobId = initialJob.jobId,
                elapsedMs = System.currentTimeMillis() - startedMs,
            )
            throw StructuredProcessingException(report, err)
        }
    }

    private fun httpGetText(urlStr: String, retryOn401: Boolean = true): String {
        val parsed = URL(urlStr)
        val base = "${parsed.protocol}://${parsed.authority}"
        return SafeRetryPolicy.execute(isIdempotent = true) {
            val req = Request.Builder()
                .url(urlStr)
                .withAuthHeaders(base = base, forceRefreshAuth = !retryOn401)
                .get()
                .build()
            httpClient.newCall(req).execute().use { resp ->
                val text = resp.body?.string().orEmpty()
                if (UploadSessionPolicy.canRenew(resp.code, text, renewed = !retryOn401)) {
                    return@execute httpGetText(urlStr, retryOn401 = false)
                }
                if (!resp.isSuccessful) {
                    error("Error del servidor (HTTP ${resp.code}): ${text.take(220)}")
                }
                text
            }
        }
    }

    private fun httpPostJson(
        urlStr: String,
        jsonBody: String,
        optionalFreeApiKey: String? = null,
        isIdempotent: Boolean = false,
        retryOn401: Boolean = true,
    ): String {
        val parsed = URL(urlStr)
        val base = "${parsed.protocol}://${parsed.authority}"
        return SafeRetryPolicy.execute(isIdempotent = isIdempotent) {
            val req = Request.Builder()
                .url(urlStr)
                .withAuthHeaders(
                    base = base,
                    optionalFreeApiKey = optionalFreeApiKey,
                    forceRefreshAuth = !retryOn401,
                )
                .post(jsonBody.toRequestBody(JSON_MEDIA_TYPE))
                .build()
            httpClient.newCall(req).execute().use { resp ->
                val text = resp.body?.string().orEmpty()
                if (UploadSessionPolicy.canRenew(resp.code, text, renewed = !retryOn401)) {
                    return@execute httpPostJson(
                        urlStr = urlStr,
                        jsonBody = jsonBody,
                        optionalFreeApiKey = optionalFreeApiKey,
                        isIdempotent = isIdempotent,
                        retryOn401 = false,
                    )
                }
                if (!resp.isSuccessful) {
                    error("Error del servidor (HTTP ${resp.code}): ${text.take(220)}")
                }
                text
            }
        }
    }

    private fun httpDownloadToFile(
        urlStr: String,
        outFile: File,
        expectedSizeBytes: Long = 0L,
        retryOn401: Boolean = true,
    ) {
        val parsed = URL(urlStr)
        val base = "${parsed.protocol}://${parsed.authority}"
        val partFile = File(outFile.parentFile, "${outFile.name}.part")
        SafeRetryPolicy.execute(isIdempotent = true) {
            val req = Request.Builder()
                .url(urlStr)
                .withAuthHeaders(base = base, forceRefreshAuth = !retryOn401)
                .get()
                .build()
            httpClient.newCall(req).execute().use { resp ->
                if (resp.code == 401 && retryOn401) {
                    val errBody = resp.body?.string().orEmpty()
                    if (UploadSessionPolicy.canRenew(resp.code, errBody, renewed = false)) {
                        httpDownloadToFile(urlStr, outFile, expectedSizeBytes, retryOn401 = false)
                        return@execute
                    }
                    error("No se pudo descargar archivo (HTTP 401): ${errBody.take(220)}")
                }
                if (!resp.isSuccessful) {
                    error("No se pudo descargar archivo (HTTP ${resp.code}).")
                }
                val body = resp.body ?: error("Respuesta vacía al descargar archivo.")
                try {
                    body.byteStream().use { input ->
                        partFile.outputStream().use { output -> input.copyTo(output) }
                    }
                    val actualSize = partFile.length()
                    if (actualSize <= 0L) {
                        error("El archivo descargado está vacío.")
                    }
                    if (expectedSizeBytes > 0L && actualSize != expectedSizeBytes) {
                        error("Descarga incompleta ($actualSize de $expectedSizeBytes bytes).")
                    }
                    if (outFile.exists()) outFile.delete()
                    if (!partFile.renameTo(outFile)) {
                        partFile.copyTo(outFile, overwrite = true)
                        partFile.delete()
                    }
                } catch (t: Throwable) {
                    partFile.delete()
                    throw t
                }
            }
        }
    }
}
