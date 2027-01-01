package com.animedubad.player.data

import android.content.Context
import android.media.MediaMetadataRetriever
import android.net.Uri
import android.provider.DocumentsContract
import android.provider.OpenableColumns
import androidx.documentfile.provider.DocumentFile
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import java.io.File
import java.security.MessageDigest
import kotlin.math.abs

@Serializable
data class TrackInfo(
    val file: String,
    val codec: String = "opus",
    @SerialName("size_bytes") val sizeBytes: Long = 0L,
)

@Serializable
data class DuckingRegion(
    val start: Double,
    val end: Double,
    @SerialName("target_volume") val targetVolume: Float = 0.20f,
    val type: String = "ad",
)

@Serializable
data class ScriptSegment(
    val type: String = "dialogue",
    @SerialName("start_sec") val startSec: Double = 0.0,
    @SerialName("end_sec") val endSec: Double = 0.0,
    @SerialName("character_name") val characterName: String = "",
    @SerialName("voice_profile") val voiceProfile: String = "",
    val emotion: String = "neutral",
    @SerialName("is_thought") val isThought: Boolean = false,
    val text: String = "",
)

@Serializable
data class ManifestGroundingSource(
    val url: String = "",
    val title: String = "",
    val domain: String = "",
)

@Serializable
data class ManifestIdentificationMetadata(
    @SerialName("original_filename") val originalFilename: String = "",
    @SerialName("detected_title") val detectedTitle: String? = null,
    @SerialName("canonical_title") val canonicalTitle: String? = null,
    @SerialName("original_title") val originalTitle: String? = null,
    @SerialName("localized_title") val localizedTitle: String? = null,
    @SerialName("release_year") val releaseYear: Int? = null,
    @SerialName("media_type") val mediaType: String = "unknown",
    @SerialName("season_number") val seasonNumber: Int? = null,
    @SerialName("episode_number") val episodeNumber: Int? = null,
    @SerialName("episode_title") val episodeTitle: String? = null,
    val aliases: List<String> = emptyList(),
    @SerialName("identification_status") val identificationStatus: String = "UNRESOLVED",
    val confidence: Double = 0.0,
    @SerialName("verification_method") val verificationMethod: String = "NONE",
    val sources: List<ManifestGroundingSource> = emptyList(),
    @SerialName("identified_at") val identifiedAt: String? = null,
    @SerialName("schema_version") val schemaVersion: Int = 1,
)

@Serializable
data class OverlayManifest(
    @SerialName("schema_version") val schemaVersion: Int = 1,
    @SerialName("source_type") val sourceType: String = "youtube",
    @SerialName("source_url") val sourceUrl: String? = null,
    @SerialName("video_id") val videoId: String,
    val title: String,
    val summary: String = "",
    @SerialName("duration_sec") val durationSec: Double = 0.0,
    val language: String = "es-MX",
    val mode: String = "both",
    @SerialName("default_track") val defaultTrack: String = "dub_ad",
    val tracks: Map<String, TrackInfo> = emptyMap(),
    @SerialName("ducking_regions") val duckingRegions: List<DuckingRegion> = emptyList(),
    @SerialName("ducking_by_track") val duckingByTrack: Map<String, List<DuckingRegion>> = emptyMap(),
    val segments: List<ScriptSegment> = emptyList(),
    @SerialName("created_at") val createdAt: String? = null,
    @SerialName("media_type") val mediaType: String? = null,
    val season: Int? = null,
    val episode: Int? = null,
    val year: Int? = null,
    val edition: String? = null,
    val identification: ManifestIdentificationMetadata? = null,
) {
    fun duckingForTrack(trackKey: String): List<DuckingRegion> {
        return duckingByTrack[trackKey] ?: duckingRegions
    }
}

data class InstalledOverlayPackage(
    val manifest: OverlayManifest,
    val directory: File,
    val totalSizeBytes: Long,
) {
    fun audioFileFor(trackKey: String): File? {
        val info = manifest.tracks[trackKey] ?: return null
        val file = File(directory, info.file)
        return if (file.exists()) file else null
    }
}

@Serializable
data class LocalVideoLinkMetadata(
    @SerialName("uri_string") val uriString: String,
    @SerialName("size_bytes") val sizeBytes: Long = -1L,
    @SerialName("duration_ms") val durationMs: Long = -1L,
    @SerialName("mime_type") val mimeType: String = "",
    @SerialName("display_name") val displayName: String = "",
    @SerialName("partial_sha256") val partialSha256: String = "",
    @SerialName("has_persistable_permission") val hasPersistablePermission: Boolean = false,
)

enum class LocalVideoAccessStatus {
    OK,
    MISSING_LINK,
    NOT_FOUND_OR_MOVED,
    PERMISSION_REVOKED,
    MISMATCH,
}

data class LocalVideoCheckResult(
    val status: LocalVideoAccessStatus,
    val uri: Uri?,
    val metadata: LocalVideoLinkMetadata?,
    val userMessage: String,
)

enum class RelinkMatchConfidence {
    EXACT_MATCH,
    LEGACY_DURATION_MATCH,
    UNCERTAIN,
    MISMATCH,
}

data class RelinkValidationResult(
    val confidence: RelinkMatchConfidence,
    val candidate: LocalVideoLinkMetadata,
    val reason: String,
)

/**
 * Validación determinista de identidad de videos locales mediante tamaño, duración y huella parcial SHA-256
 * (primeros 64 KB + últimos 64 KB + tamaño total). Nunca usa solo el nombre del archivo.
 */
object LocalVideoIdentityValidator {
    const val PARTIAL_HASH_CHUNK_BYTES = 64 * 1024

    fun computePartialSha256FromBytes(
        firstChunk: ByteArray,
        lastChunk: ByteArray,
        totalSize: Long,
    ): String {
        val md = MessageDigest.getInstance("SHA-256")
        md.update("sonora_v1:$totalSize:".toByteArray(Charsets.UTF_8))
        md.update(firstChunk)
        md.update(lastChunk)
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    fun validateRelink(
        expected: LocalVideoLinkMetadata?,
        expectedManifestDurationSec: Double,
        candidate: LocalVideoLinkMetadata,
    ): RelinkValidationResult {
        if (expected != null && expected.partialSha256.isNotBlank() && expected.sizeBytes > 0L) {
            val sizeMatches = candidate.sizeBytes > 0L && candidate.sizeBytes == expected.sizeBytes
            val hashMatches = candidate.partialSha256.isNotBlank() &&
                candidate.partialSha256.equals(expected.partialSha256, ignoreCase = true)
            if (sizeMatches && hashMatches) {
                return RelinkValidationResult(
                    confidence = RelinkMatchConfidence.EXACT_MATCH,
                    candidate = candidate,
                    reason = "El archivo coincide exactamente en tamaño y huella digital con el video procesado.",
                )
            }
            val mismatchDetail = when {
                candidate.sizeBytes > 0L && candidate.sizeBytes != expected.sizeBytes ->
                    "El tamaño del archivo seleccionado (${candidate.sizeBytes} bytes) no coincide con el original (${expected.sizeBytes} bytes)."
                else ->
                    "La huella digital del archivo seleccionado no coincide con el video procesado originalmente."
            }
            return RelinkValidationResult(
                confidence = RelinkMatchConfidence.MISMATCH,
                candidate = candidate,
                reason = mismatchDetail,
            )
        }

        // Compatibilidad con paquetes antiguos que no tenían local_link.json ni huella SHA-256
        if (expectedManifestDurationSec > 1.0 && candidate.durationMs > 0L) {
            val candSec = candidate.durationMs / 1000.0
            val diffSec = abs(candSec - expectedManifestDurationSec)
            if (diffSec <= 2.5) {
                return RelinkValidationResult(
                    confidence = RelinkMatchConfidence.LEGACY_DURATION_MATCH,
                    candidate = candidate,
                    reason = "Este paquete fue creado sin huella digital previa, pero la duración coincide (%.1f s). Confirma si corresponde al mismo video.".format(candSec),
                )
            }
            return RelinkValidationResult(
                confidence = RelinkMatchConfidence.MISMATCH,
                candidate = candidate,
                reason = "La duración del video seleccionado (%.1f s) no coincide con el guion procesado (%.1f s).".format(candSec, expectedManifestDurationSec),
            )
        }

        return RelinkValidationResult(
            confidence = RelinkMatchConfidence.UNCERTAIN,
            candidate = candidate,
            reason = "No fue posible verificar automáticamente la identidad completa del archivo. Confirma manualmente si deseas vincularlo.",
        )
    }
}

object YouTubeUrlParser {
    private val idRegex = Regex("^[A-Za-z0-9_-]{11}$")

    fun extractVideoId(rawInput: String): String? {
        val trimmed = rawInput.trim()
        if (idRegex.matches(trimmed)) return trimmed

        // Extraer primera URL si viene dentro de texto compartido por la app de YouTube
        val urlMatch = Regex("https?://\\S+").find(trimmed)?.value ?: trimmed
        val uri = runCatching { Uri.parse(urlMatch) }.getOrNull() ?: return null
        val host = uri.host?.lowercase() ?: return null
        val segments = uri.pathSegments ?: emptyList()

        val candidate = when {
            host == "youtu.be" || host == "www.youtu.be" -> segments.firstOrNull()
            host.contains("youtube.com") -> when {
                uri.path == "/watch" -> uri.getQueryParameter("v")
                segments.size >= 2 && segments[0] in listOf("shorts", "embed", "live", "v") -> segments[1]
                else -> null
            }
            else -> null
        }
        return candidate?.takeIf { idRegex.matches(it) }
    }
}

class OverlayRepository(private val context: Context) {
    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
    }

    private val overlaysRoot: File
        get() = File(context.filesDir, "overlays").apply { mkdirs() }

    private val prefs
        get() = context.getSharedPreferences("audiodub_free_api_prefs", Context.MODE_PRIVATE)

    fun listInstalledPackages(): List<InstalledOverlayPackage> {
        return TextScriptPackageStore.loadPersistedPackages(overlaysRoot)
    }

    fun saveDownloadedTextScript(
        rawManifestJson: String,
        expectedVideoId: String? = null,
        overwriteExisting: Boolean = false,
    ): TextScriptPackageStore.SaveResult {
        return TextScriptPackageStore.saveTextScriptAtomically(
            overlaysRoot = overlaysRoot,
            rawManifestJson = rawManifestJson,
            expectedVideoId = expectedVideoId,
            overwriteExisting = overwriteExisting,
        )
    }

    fun findByVideoId(videoId: String): InstalledOverlayPackage? {
        return listInstalledPackages().firstOrNull { it.manifest.videoId == videoId }
    }

    fun deletePackage(pkg: InstalledOverlayPackage): Boolean {
        return pkg.directory.deleteRecursively()
    }

    fun preparePackageDir(videoId: String): File {
        val safeId = videoId.replace(Regex("[^A-Za-z0-9_-]"), "_").ifBlank { "overlay_pkg" }
        return File(overlaysRoot, safeId).apply {
            if (exists()) deleteRecursively()
            mkdirs()
        }
    }

    /**
     * Importa una carpeta overlay (manifest.json + pistas .opus/.m4a) seleccionada con Android SAF.
     * Solo copia los archivos ligeros de audio y metadatos; nunca copia ni almacena video.
     */
    fun importFromTreeUri(treeUri: Uri): Result<InstalledOverlayPackage> = runCatching {
        val tree = DocumentFile.fromTreeUri(context, treeUri)
            ?: error("No se pudo abrir la carpeta seleccionada.")

        val manifestDoc = tree.findFile("manifest.json")
            ?: error("La carpeta seleccionada no contiene manifest.json.")

        val manifestText = context.contentResolver.openInputStream(manifestDoc.uri)?.use {
            it.bufferedReader(Charsets.UTF_8).readText()
        } ?: error("No se pudo leer manifest.json.")

        val manifest = json.decodeFromString<OverlayManifest>(manifestText)
        val safeId = manifest.videoId.replace(Regex("[^A-Za-z0-9_-]"), "_").ifBlank { "overlay_pkg" }
        val targetDir = File(overlaysRoot, safeId).apply {
            if (exists()) deleteRecursively()
            mkdirs()
        }

        File(targetDir, "manifest.json").writeText(manifestText, Charsets.UTF_8)

        var copiedTracks = 0
        for ((_, trackInfo) in manifest.tracks) {
            val audioDoc = tree.findFile(trackInfo.file) ?: continue
            val outFile = File(targetDir, trackInfo.file)
            context.contentResolver.openInputStream(audioDoc.uri)?.use { input ->
                outFile.outputStream().use { output -> input.copyTo(output) }
            }
            if (outFile.exists() && outFile.length() > 0L) {
                copiedTracks++
            }
        }
        if (copiedTracks == 0 && manifest.segments.isEmpty()) {
            targetDir.deleteRecursively()
            error("La carpeta no contiene pistas de audio ni segmentos de guion para TTS.")
        }

        val totalSize = targetDir.listFiles()?.sumOf { it.length() } ?: 0L
        InstalledOverlayPackage(manifest, targetDir, totalSize)
    }

    fun getAuthCredentials(): Pair<String, String>? {
        val encId = prefs.getString("auth_client_id_enc", null).orEmpty()
        val encSecret = prefs.getString("auth_client_secret_enc", null).orEmpty()
        if (encId.isBlank() || encSecret.isBlank()) return null
        val id = SecureKeyStore.decrypt(encId)
        val secret = SecureKeyStore.decrypt(encSecret)
        if (id.isBlank() || secret.isBlank()) return null
        return id to secret
    }

    fun saveAuthCredentials(clientId: String, clientSecret: String) {
        val cleanId = clientId.trim()
        val cleanSecret = clientSecret.trim()
        if (cleanId.isEmpty() || cleanSecret.isEmpty()) return
        runCatching {
            prefs.edit()
                .putString("auth_client_id_enc", SecureKeyStore.encrypt(cleanId))
                .putString("auth_client_secret_enc", SecureKeyStore.encrypt(cleanSecret))
                .remove("client_id_enc")
                .apply()
        }
    }

    fun clearAuthCredentials() {
        prefs.edit()
            .remove("auth_client_id_enc")
            .remove("auth_client_secret_enc")
            .apply()
    }

    data class PendingLocalJob(
        val jobId: String,
        val videoId: String,
        val proxyFileName: String?,
        val updatedAtMs: Long,
    )

    private fun pendingJobPrefKey(key: String): String =
        "pending_local_job_" + key.hashCode().toUInt().toString(16) + "_" + key.length

    fun savePendingLocalJob(
        key: String,
        jobId: String,
        videoId: String,
        proxyFileName: String?,
        nowMs: Long = System.currentTimeMillis(),
    ) {
        val cleanKey = key.trim()
        if (cleanKey.isEmpty()) return
        val encoded = listOf(
            jobId.trim(),
            videoId.trim(),
            proxyFileName?.trim().orEmpty(),
            nowMs.toString(),
        ).joinToString("\n")
        prefs.edit().putString(pendingJobPrefKey(cleanKey), encoded).apply()
    }

    fun getPendingLocalJob(key: String, nowMs: Long = System.currentTimeMillis()): PendingLocalJob? {
        val prefKey = pendingJobPrefKey(key.trim())
        val raw = prefs.getString(prefKey, null) ?: return null
        val parts = raw.split("\n")
        if (parts.size < 4) {
            prefs.edit().remove(prefKey).apply()
            return null
        }
        val updatedAt = parts[3].toLongOrNull() ?: 0L
        if (!PendingLocalJobPolicy.isFresh(updatedAt, nowMs)) {
            prefs.edit().remove(prefKey).apply()
            return null
        }
        val jobId = parts[0].trim()
        val videoId = parts[1].trim()
        val proxyName = parts[2].trim().ifEmpty { null }
        if (jobId.isEmpty() && proxyName == null) {
            prefs.edit().remove(prefKey).apply()
            return null
        }
        return PendingLocalJob(
            jobId = jobId,
            videoId = videoId,
            proxyFileName = proxyName,
            updatedAtMs = updatedAt,
        )
    }

    fun clearPendingLocalJob(key: String) {
        val cleanKey = key.trim()
        if (cleanKey.isEmpty()) return
        prefs.edit().remove(pendingJobPrefKey(cleanKey)).apply()
    }

    fun listActivePendingProxyFileNames(nowMs: Long = System.currentTimeMillis()): Set<String> {
        val keep = mutableSetOf<String>()
        val staleKeys = mutableListOf<String>()
        prefs.all.forEach { (prefKey, value) ->
            if (!prefKey.startsWith("pending_local_job_") || value !is String) return@forEach
            val parts = value.split("\n")
            val updatedAt = parts.getOrNull(3)?.toLongOrNull() ?: 0L
            if (!PendingLocalJobPolicy.isFresh(updatedAt, nowMs)) {
                staleKeys.add(prefKey)
                return@forEach
            }
            val proxyName = parts.getOrNull(2)?.trim().orEmpty()
            if (proxyName.isNotEmpty()) {
                keep.add(proxyName)
            }
        }
        if (staleKeys.isNotEmpty()) {
            val ed = prefs.edit()
            staleKeys.forEach { ed.remove(it) }
            ed.apply()
        }
        return keep
    }

    fun getFreeGeminiApiKey(): String {
        val enc = prefs.getString("gemini_api_key_enc", null).orEmpty()
        if (enc.isNotBlank()) {
            return SecureKeyStore.decrypt(enc)
        }
        // Migración automática de clave heredada en texto plano a Android Keystore
        val legacy = prefs.getString("gemini_api_key", "")?.trim().orEmpty()
        if (legacy.isNotBlank()) {
            saveFreeGeminiApiKey(legacy)
            return legacy
        }
        return ""
    }

    fun saveFreeGeminiApiKey(key: String) {
        val clean = key.trim()
        val editor = prefs.edit().remove("gemini_api_key")
        if (clean.isEmpty()) {
            editor.remove("gemini_api_key_enc")
        } else {
            runCatching {
                editor.putString("gemini_api_key_enc", SecureKeyStore.encrypt(clean))
            }
        }
        editor.apply()
    }

    fun getDailyTokenLimit(): Long = prefs.getLong("daily_token_limit", 800_000L)

    fun saveDailyTokenLimit(limit: Long) {
        val safe = limit.coerceIn(10_000L, 2_000_000L)
        prefs.edit().putLong("daily_token_limit", safe).apply()
    }

    fun getServerUrl(): String {
        val defaultCloudUrl = BackendClient.DEFAULT_BACKEND_URL
        val saved = prefs.getString("server_url", null)?.trim().orEmpty()
        if (saved.isBlank() || saved == "http://10.0.2.2:8000") {
            return defaultCloudUrl
        }
        // Migración única para usuarios que probaron antes con IP local LAN
        if (!prefs.getBoolean("migrated_cloud_v1", false) &&
            (saved.startsWith("http://192.168.") || saved.startsWith("http://10.0."))
        ) {
            prefs.edit()
                .putString("server_url", defaultCloudUrl)
                .putBoolean("migrated_cloud_v1", true)
                .apply()
            return defaultCloudUrl
        }
        return saved
    }

    fun saveServerUrl(url: String) {
        prefs.edit()
            .putString("server_url", url.trim().trimEnd('/'))
            .putBoolean("migrated_cloud_v1", true)
            .apply()
    }

    // Mejora 2: 4 voces independientes del teléfono (Narrador AD, Masculina, Femenina, Extras) y velocidad
    fun getAdVoiceName(): String = prefs.getString("tts_ad_voice", "") ?: ""
    fun saveAdVoiceName(name: String) {
        prefs.edit().putString("tts_ad_voice", name.trim()).apply()
    }

    fun getMaleVoiceName(): String = prefs.getString("tts_male_voice", prefs.getString("tts_dub_voice", "") ?: "") ?: ""
    fun saveMaleVoiceName(name: String) {
        prefs.edit().putString("tts_male_voice", name.trim()).apply()
    }

    fun getFemaleVoiceName(): String = prefs.getString("tts_female_voice", "") ?: ""
    fun saveFemaleVoiceName(name: String) {
        prefs.edit().putString("tts_female_voice", name.trim()).apply()
    }

    fun getExtraVoiceName(): String = prefs.getString("tts_extra_voice", "") ?: ""
    fun saveExtraVoiceName(name: String) {
        prefs.edit().putString("tts_extra_voice", name.trim()).apply()
    }

    fun getTtsBaseSpeed(): Float = prefs.getFloat("tts_base_speed", 1.05f).coerceIn(0.75f, 1.8f)
    fun saveTtsBaseSpeed(speed: Float) {
        prefs.edit().putFloat("tts_base_speed", speed.coerceIn(0.75f, 1.8f)).apply()
    }

    // Reproducir resumen y contexto automáticamente mientras carga (activado por defecto)
    fun isAutoReadSummaryOnLoad(): Boolean = prefs.getBoolean("auto_read_summary_on_load", true)
    fun saveAutoReadSummaryOnLoad(enabled: Boolean) {
        prefs.edit().putBoolean("auto_read_summary_on_load", enabled).apply()
    }

    // Mejora 1: Modo AD Extendida (preferencia global + preferencia por paquete sin afectar otros)
    fun isExtendedAdEnabled(): Boolean = prefs.getBoolean("extended_ad_enabled", false)
    fun saveExtendedAdEnabled(enabled: Boolean) {
        prefs.edit().putBoolean("extended_ad_enabled", enabled).apply()
    }

    fun isPackageExtendedAdEnabled(videoId: String): Boolean {
        val key = "pkg_extended_ad_${videoId.trim()}"
        return if (videoId.isNotBlank() && prefs.contains(key)) {
            prefs.getBoolean(key, isExtendedAdEnabled())
        } else {
            isExtendedAdEnabled()
        }
    }

    fun savePackageExtendedAdEnabled(videoId: String, enabled: Boolean) {
        if (videoId.isBlank()) return
        prefs.edit().putBoolean("pkg_extended_ad_${videoId.trim()}", enabled).apply()
    }

    // Mejora 4: Recordar última posición reproducida ("Continuar viendo")
    fun getSavedPositionSec(videoKey: String): Float {
        if (videoKey.isBlank()) return 0f
        return prefs.getFloat("pos_$videoKey", 0f).coerceAtLeast(0f)
    }

    fun savePositionSec(videoKey: String, seconds: Float) {
        if (videoKey.isBlank()) return
        prefs.edit().putFloat("pos_$videoKey", seconds.coerceAtLeast(0f)).apply()
    }

    // Registro del último error para consulta en Ajustes sin ensuciar la pantalla de carga
    fun getLastErrorLog(): String = prefs.getString("last_error_log", "") ?: ""
    fun saveLastErrorLog(message: String) {
        prefs.edit().putString("last_error_log", message.trim()).apply()
    }

    // Asistente de configuración inicial (primera ejecución)
    fun isOnboardingCompleted(): Boolean = prefs.getBoolean("onboarding_completed", false)
    fun saveOnboardingCompleted(completed: Boolean) {
        prefs.edit().putBoolean("onboarding_completed", completed).apply()
    }

    // ---------- Persistencia, verificación y recuperación de videos locales ----------

    private fun localLinkFile(packageDir: File): File = File(packageDir, "local_link.json")

    fun saveLocalVideoLink(packageDir: File, metadata: LocalVideoLinkMetadata) {
        runCatching {
            if (!packageDir.exists()) packageDir.mkdirs()
            localLinkFile(packageDir).writeText(json.encodeToString(metadata), Charsets.UTF_8)
        }
    }

    fun loadLocalVideoLink(packageDir: File): LocalVideoLinkMetadata? {
        val file = localLinkFile(packageDir)
        if (!file.exists()) return null
        return runCatching {
            json.decodeFromString<LocalVideoLinkMetadata>(file.readText(Charsets.UTF_8))
        }.getOrNull()
    }

    /** Elimina únicamente la vinculación local_link.json sin borrar manifest.json ni pistas de audio. */
    fun unlinkLocalVideo(packageDir: File) {
        runCatching { localLinkFile(packageDir).delete() }
    }

    fun canDeleteOriginalVideo(uri: Uri): Boolean {
        return runCatching {
            context.contentResolver.query(
                uri,
                arrayOf(DocumentsContract.Document.COLUMN_FLAGS),
                null,
                null,
                null,
            )?.use { cur ->
                val idx = cur.getColumnIndex(DocumentsContract.Document.COLUMN_FLAGS)
                if (idx >= 0 && cur.moveToFirst() && !cur.isNull(idx)) {
                    (cur.getInt(idx) and DocumentsContract.Document.FLAG_SUPPORTS_DELETE) != 0
                } else {
                    false
                }
            } ?: false
        }.getOrDefault(false)
    }

    fun deleteOriginalVideo(uri: Uri): Boolean {
        return runCatching {
            DocumentsContract.deleteDocument(context.contentResolver, uri)
        }.getOrDefault(false)
    }

    fun inspectLocalVideoMetadata(
        uri: Uri,
        displayNameFallback: String = "",
        hasPersistablePermission: Boolean = false,
    ): LocalVideoLinkMetadata {
        val mime = runCatching { context.contentResolver.getType(uri) }.getOrNull().orEmpty()
        var displayName = displayNameFallback
        var sizeBytes = -1L

        runCatching {
            context.contentResolver.query(
                uri,
                arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE),
                null,
                null,
                null,
            )?.use { cur ->
                if (cur.moveToFirst()) {
                    val nameIdx = cur.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    val sizeIdx = cur.getColumnIndex(OpenableColumns.SIZE)
                    if (nameIdx >= 0 && !cur.isNull(nameIdx)) {
                        displayName = cur.getString(nameIdx).orEmpty().ifBlank { displayName }
                    }
                    if (sizeIdx >= 0 && !cur.isNull(sizeIdx)) {
                        sizeBytes = cur.getLong(sizeIdx)
                    }
                }
            }
        }

        if (sizeBytes <= 0L) {
            sizeBytes = runCatching {
                context.contentResolver.openAssetFileDescriptor(uri, "r")?.use { it.length } ?: -1L
            }.getOrDefault(-1L)
        }

        val durationMs = runCatching {
            val mmr = MediaMetadataRetriever()
            try {
                mmr.setDataSource(context, uri)
                mmr.extractMetadata(MediaMetadataRetriever.METADATA_KEY_DURATION)?.toLongOrNull() ?: -1L
            } finally {
                runCatching { mmr.release() }
            }
        }.getOrDefault(-1L)

        val partialHash = computePartialSha256(uri, sizeBytes)
        return LocalVideoLinkMetadata(
            uriString = uri.toString(),
            sizeBytes = sizeBytes,
            durationMs = durationMs,
            mimeType = mime,
            displayName = displayName.ifBlank { "video_local.mp4" },
            partialSha256 = partialHash,
            hasPersistablePermission = hasPersistablePermission,
        )
    }

    private fun computePartialSha256(uri: Uri, knownSize: Long): String {
        val chunkSize = LocalVideoIdentityValidator.PARTIAL_HASH_CHUNK_BYTES
        return runCatching {
            context.contentResolver.openFileDescriptor(uri, "r")?.use { pfd ->
                java.io.FileInputStream(pfd.fileDescriptor).channel.use { ch ->
                    val realSize = if (knownSize > 0L) knownSize else ch.size()
                    val firstBuf = java.nio.ByteBuffer.allocate(minOf(chunkSize.toLong(), realSize.coerceAtLeast(0L)).toInt())
                    ch.position(0L)
                    while (firstBuf.hasRemaining()) {
                        if (ch.read(firstBuf) <= 0) break
                    }
                    val lastStart = (realSize - chunkSize).coerceAtLeast(0L)
                    val lastLen = (realSize - lastStart).coerceAtLeast(0L).toInt()
                    val lastBuf = java.nio.ByteBuffer.allocate(lastLen)
                    ch.position(lastStart)
                    while (lastBuf.hasRemaining()) {
                        if (ch.read(lastBuf) <= 0) break
                    }
                    LocalVideoIdentityValidator.computePartialSha256FromBytes(
                        firstChunk = firstBuf.array().copyOf(firstBuf.position()),
                        lastChunk = lastBuf.array().copyOf(lastBuf.position()),
                        totalSize = realSize,
                    )
                }
            } ?: ""
        }.getOrDefault("")
    }

    fun checkLocalVideoAccess(pkg: InstalledOverlayPackage): LocalVideoCheckResult {
        val saved = loadLocalVideoLink(pkg.directory)
            ?: return LocalVideoCheckResult(
                status = LocalVideoAccessStatus.MISSING_LINK,
                uri = null,
                metadata = null,
                userMessage = "Este paquete no tiene un video local vinculado. Selecciona el video original para volver a vincularlo sin reprocesar.",
            )
        val uri = runCatching { Uri.parse(saved.uriString) }.getOrNull()
            ?: return LocalVideoCheckResult(
                status = LocalVideoAccessStatus.MISSING_LINK,
                uri = null,
                metadata = saved,
                userMessage = "La referencia del video original no es válida. Vuelve a vincular el video.",
            )

        val persisted = context.contentResolver.persistedUriPermissions.any {
            it.uri == uri && it.isReadPermission
        }
        val canReadNow = try {
            context.contentResolver.openAssetFileDescriptor(uri, "r")?.use { true } ?: false
        } catch (_: SecurityException) {
            return LocalVideoCheckResult(
                status = LocalVideoAccessStatus.PERMISSION_REVOKED,
                uri = uri,
                metadata = saved,
                userMessage = "Se perdió el permiso de lectura para el video original. Usa 'Volver a vincular video' para conceder acceso nuevamente.",
            )
        } catch (_: Throwable) {
            false
        }

        if (!canReadNow) {
            val status = if (!persisted && saved.hasPersistablePermission) {
                LocalVideoAccessStatus.PERMISSION_REVOKED
            } else {
                LocalVideoAccessStatus.NOT_FOUND_OR_MOVED
            }
            val msg = if (status == LocalVideoAccessStatus.PERMISSION_REVOKED) {
                "Se perdió el permiso de acceso al video original. Usa 'Volver a vincular video' para restaurarlo."
            } else {
                "El video original fue eliminado, movido o renombrado. Los audios y el guion siguen guardados; usa 'Volver a vincular video' para ubicarlo."
            }
            return LocalVideoCheckResult(status = status, uri = uri, metadata = saved, userMessage = msg)
        }

        // Comprobar que el archivo no haya sido sustituido por otro diferente
        if (saved.partialSha256.isNotBlank() && saved.sizeBytes > 0L) {
            val current = inspectLocalVideoMetadata(uri, saved.displayName, persisted)
            val validation = LocalVideoIdentityValidator.validateRelink(saved, pkg.manifest.durationSec, current)
            if (validation.confidence == RelinkMatchConfidence.MISMATCH) {
                return LocalVideoCheckResult(
                    status = LocalVideoAccessStatus.MISMATCH,
                    uri = uri,
                    metadata = saved,
                    userMessage = "El archivo encontrado en esa ubicación no corresponde al video procesado. ${validation.reason}",
                )
            }
        }

        return LocalVideoCheckResult(
            status = LocalVideoAccessStatus.OK,
            uri = uri,
            metadata = saved,
            userMessage = "Video original accesible.",
        )
    }
}
