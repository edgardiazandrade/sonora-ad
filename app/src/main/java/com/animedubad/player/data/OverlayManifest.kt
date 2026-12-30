package com.animedubad.player.data

import android.content.Context
import android.net.Uri
import androidx.documentfile.provider.DocumentFile
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import java.io.File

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
        val dirs = overlaysRoot.listFiles()?.filter { it.isDirectory } ?: return emptyList()
        return dirs.mapNotNull { dir ->
            val manifestFile = File(dir, "manifest.json")
            if (!manifestFile.exists()) return@mapNotNull null
            runCatching {
                val manifest = json.decodeFromString<OverlayManifest>(manifestFile.readText())
                val size = dir.listFiles()?.sumOf { it.length() } ?: 0L
                InstalledOverlayPackage(manifest, dir, size)
            }.getOrNull()
        }.sortedByDescending { it.manifest.createdAt ?: "" }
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

    // Mejora 1: Modo AD Extendida (pausa automática en descripciones largas)
    fun isExtendedAdEnabled(): Boolean = prefs.getBoolean("extended_ad_enabled", false)
    fun saveExtendedAdEnabled(enabled: Boolean) {
        prefs.edit().putBoolean("extended_ad_enabled", enabled).apply()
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
}
