package com.animedubad.player.acoustic

import android.content.Context
import android.net.Uri
import com.animedubad.player.data.OverlayManifest
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import java.io.File
import java.security.MessageDigest
import kotlin.math.abs

@Serializable
data class StoredAcousticIndexEntry(
    @SerialName("reference_id") val referenceId: String,
    @SerialName("content_id") val contentId: String,
    val title: String,
    val edition: String,
    @SerialName("duration_sec") val durationSec: Double,
    val season: Int? = null,
    val episode: Int? = null,
    @SerialName("algo_version") val algoVersion: String,
    @SerialName("landmark_count") val landmarkCount: Int,
    @SerialName("file_name") val fileName: String,
    val sha256: String,
    @SerialName("size_bytes") val sizeBytes: Long,
    @SerialName("imported_at_epoch_ms") val importedAtEpochMs: Long = 0L,
    @SerialName("script_video_id") val scriptVideoId: String? = null,
    @SerialName("work_id") val workId: String? = null,
    @SerialName("source_kind") val sourceKind: String = "imported_sraf",
    @SerialName("source_partial_sha256") val sourcePartialSha256: String? = null,
    @SerialName("integrity_status") val integrityStatus: String = "VALID",
    @SerialName("link_status") val linkStatus: String = "LINKED",
    @SerialName("truncated_sraf_v1") val truncatedToSrafV1Limit: Boolean = false,
    @SerialName("indexed_coverage_sec") val indexedCoverageSec: Double = 0.0,
)

@Serializable
private data class AcousticIndexCatalog(
    @SerialName("schema_version") val schemaVersion: Int = 1,
    val entries: List<StoredAcousticIndexEntry> = emptyList(),
)

sealed class SrafValidationResult {
    data class Valid(
        val fingerprint: ReferenceFingerprint,
        val sha256: String,
        val sizeBytes: Long,
    ) : SrafValidationResult()

    data class Invalid(
        val code: String,
        val reasonEs: String,
    ) : SrafValidationResult()
}

/**
 * Validador puro de archivos .sraf:
 * - Verifica cabecera SRAF, versión de formato, descompresión zlib, algo_version, landmarks, SHA-256 opcional.
 * - Verifica identidad del contenido contra un OverlayManifest (nunca asocia solo por título).
 */
object SrafIndexValidator {
    const val MAX_DURATION_DIFF_SEC = 5.0

    fun computeSha256(bytes: ByteArray): String {
        val md = MessageDigest.getInstance("SHA-256")
        return md.digest(bytes).joinToString("") { "%02x".format(it) }
    }

    fun validateBytes(
        rawBytes: ByteArray,
        expectedSha256: String? = null,
        targetManifest: OverlayManifest? = null,
    ): SrafValidationResult {
        if (rawBytes.isEmpty()) {
            return SrafValidationResult.Invalid("empty_file", "El archivo .sraf está vacío.")
        }
        val actualSha256 = computeSha256(rawBytes)
        if (!expectedSha256.isNullOrBlank() && !actualSha256.equals(expectedSha256.trim(), ignoreCase = true)) {
            return SrafValidationResult.Invalid(
                "sha256_mismatch",
                "La verificación de integridad SHA-256 del índice .sraf falló.",
            )
        }

        val fp = try {
            FingerprintEncoder.deserializeBinary(rawBytes)
        } catch (t: Throwable) {
            return SrafValidationResult.Invalid(
                "corrupt_sraf",
                t.message ?: "El archivo .sraf está corrupto o no tiene un formato válido.",
            )
        }

        val meta = fp.metadata
        if (!meta.algoVersion.equals(AcousticConstants.ALGO_VERSION, ignoreCase = false)) {
            return SrafValidationResult.Invalid(
                "incompatible_algo",
                "Versión de algoritmo incompatible (${meta.algoVersion}). Se requiere ${AcousticConstants.ALGO_VERSION}.",
            )
        }
        if (meta.contentId.isBlank() || meta.referenceId.isBlank()) {
            return SrafValidationResult.Invalid(
                "missing_identity",
                "El índice .sraf no contiene identificadores de contenido válidos.",
            )
        }
        if (fp.landmarks.isEmpty()) {
            return SrafValidationResult.Invalid(
                "empty_landmarks",
                "El índice .sraf no contiene landmarks acústicos.",
            )
        }
        if (meta.durationSec <= 0.0) {
            return SrafValidationResult.Invalid(
                "invalid_duration",
                "El índice .sraf no tiene una duración válida.",
            )
        }

        if (targetManifest != null) {
            val compatError = checkManifestCompatibility(meta, targetManifest)
            if (compatError != null) {
                return compatError
            }
        }

        return SrafValidationResult.Valid(
            fingerprint = fp,
            sha256 = actualSha256,
            sizeBytes = rawBytes.size.toLong(),
        )
    }

    /**
     * Comprueba compatibilidad estricta entre un índice .sraf y un OverlayManifest.
     * Nunca acepta un índice solo porque coincida el título.
     */
    fun checkManifestCompatibility(
        meta: ReferenceMetadata,
        manifest: OverlayManifest,
    ): SrafValidationResult.Invalid? {
        if (!meta.contentId.equals(manifest.videoId.trim(), ignoreCase = true)) {
            return SrafValidationResult.Invalid(
                "content_mismatch",
                "Este índice corresponde a otro contenido (${meta.contentId}) y no a '${manifest.title}'.",
            )
        }
        if (manifest.season != null && meta.season != null && manifest.season != meta.season) {
            return SrafValidationResult.Invalid(
                "season_mismatch",
                "La temporada del índice (T${meta.season}) no coincide con el paquete (T${manifest.season}).",
            )
        }
        if (manifest.episode != null && meta.episode != null && manifest.episode != meta.episode) {
            return SrafValidationResult.Invalid(
                "episode_mismatch",
                "El episodio del índice (E${meta.episode}) no coincide con el paquete (E${manifest.episode}).",
            )
        }
        if (manifest.durationSec > 1.0 && abs(meta.durationSec - manifest.durationSec) > MAX_DURATION_DIFF_SEC) {
            return SrafValidationResult.Invalid(
                "duration_mismatch",
                "La duración del índice (${"%.0f".format(meta.durationSec)} s) no coincide con el guion (${"%.0f".format(manifest.durationSec)} s).",
            )
        }
        if (!manifest.edition.isNullOrBlank() && meta.edition.isNotBlank() &&
            !manifest.edition.equals(meta.edition, ignoreCase = true)
        ) {
            return SrafValidationResult.Invalid(
                "edition_mismatch",
                "La edición del índice (${meta.edition}) no coincide con la del guion (${manifest.edition}).",
            )
        }
        return null
    }
}

/**
 * Repositorio local persistente para índices acústicos .sraf importados vía SAF.
 * 100 % offline; guarda archivos atómicamente y nunca elimina paquetes existentes ante errores.
 */
class AcousticIndexRepository(
    private val indicesRoot: File,
) {
    constructor(context: Context) : this(File(context.filesDir, "acoustic_indices"))

    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
        encodeDefaults = true
    }

    private val catalogFile: File
        get() = File(indicesRoot, "acoustic_indices.json")

    fun listStoredIndices(): List<StoredAcousticIndexEntry> {
        if (!catalogFile.isFile) return emptyList()
        val entries = runCatching {
            json.decodeFromString<AcousticIndexCatalog>(catalogFile.readText(Charsets.UTF_8)).entries
        }.getOrDefault(emptyList())
        return entries.filter { File(indicesRoot, it.fileName).isFile }
    }

    fun listIndicesForContent(contentId: String): List<StoredAcousticIndexEntry> {
        val clean = contentId.trim()
        return listStoredIndices().filter {
            it.contentId.equals(clean, ignoreCase = true) ||
                it.scriptVideoId?.equals(clean, ignoreCase = true) == true
        }
    }

    /**
     * Comprueba la integridad real en disco (existencia, SHA-256 y decodificación SRAF) de un índice guardado.
     */
    fun inspectIntegrity(entry: StoredAcousticIndexEntry): String {
        val file = File(indicesRoot, entry.fileName)
        if (!file.isFile || file.length() <= 0L) return "MISSING"
        return when (loadFingerprint(entry)) {
            is SrafValidationResult.Valid -> "VALID"
            is SrafValidationResult.Invalid -> "CORRUPT"
        }
    }

    companion object {
        fun buildProvisionalWorkId(partialSha256: String, sizeBytes: Long): String {
            val cleanHash = partialSha256.trim().lowercase().replace(Regex("[^a-f0-9]"), "").take(16)
                .ifBlank { "unknown" }
            return "prov_${cleanHash}_${sizeBytes.coerceAtLeast(0L)}"
        }

        fun formatCoverageSummaryEs(entry: StoredAcousticIndexEntry): String {
            val covSec = if (entry.indexedCoverageSec > 0.0) entry.indexedCoverageSec else entry.durationSec
            val covMin = (covSec / 60.0).toInt()
            val covRem = (covSec % 60.0).toInt()
            val totMin = (entry.durationSec / 60.0).toInt()
            val totRem = (entry.durationSec % 60.0).toInt()
            return if (entry.truncatedToSrafV1Limit) {
                "Cobertura parcial SRAF v1: %d:%02d de %d:%02d (límite de formato v1 ≈ 35 min)".format(
                    covMin, covRem, totMin, totRem,
                )
            } else {
                "Cobertura completa: %d:%02d".format(covMin, covRem)
            }
        }
    }

    fun findByPartialSha256(partialSha256: String): StoredAcousticIndexEntry? {
        val clean = partialSha256.trim()
        if (clean.isEmpty()) return null
        return listStoredIndices().firstOrNull {
            it.sourcePartialSha256?.equals(clean, ignoreCase = true) == true
        }
    }

    /**
     * Guarda una huella acústica generada localmente de forma provisional (sin requerir manifest.json),
     * para que sobreviva aunque falle la red, Render, FFmpeg o Gemini.
     */
    fun saveProvisionalFingerprint(
        fingerprint: ReferenceFingerprint,
        sourcePartialSha256: String,
        originalSizeBytes: Long,
        processedDurationSec: Double,
        truncatedToSrafV1Limit: Boolean,
        nowEpochMs: Long = System.currentTimeMillis(),
        minFreeSpaceBytes: Long = 2L * 1024L * 1024L,
    ): SrafValidationResult {
        val workId = buildProvisionalWorkId(sourcePartialSha256, originalSizeBytes)
        return saveGeneratedFingerprint(
            fingerprint = fingerprint,
            scriptVideoId = "",
            sourceKind = "local_generated",
            workId = workId,
            sourcePartialSha256 = sourcePartialSha256,
            targetManifest = null,
            nowEpochMs = nowEpochMs,
            minFreeSpaceBytes = minFreeSpaceBytes,
            linkStatus = "PROVISIONAL_UNLINKED",
            truncatedToSrafV1Limit = truncatedToSrafV1Limit,
            indexedCoverageSec = processedDurationSec,
        )
    }

    /**
     * Vincula una huella provisional existente con el OverlayManifest definitivo cuando Gemini termina,
     * validando duración/edición y sin duplicar el archivo .sraf.
     */
    fun linkProvisionalFingerprintToManifest(
        sourcePartialSha256: String,
        manifest: OverlayManifest,
        nowEpochMs: Long = System.currentTimeMillis(),
    ): SrafValidationResult {
        val existing = findByPartialSha256(sourcePartialSha256)
            ?: return SrafValidationResult.Invalid(
                "missing_provisional",
                "No existe una huella provisional guardada para vincular.",
            )
        val loaded = loadFingerprint(existing)
        if (loaded !is SrafValidationResult.Valid) {
            return loaded
        }

        // Validar duración y edición antes de vincular (nunca asumir que distinto montaje es idéntico)
        val origMeta = loaded.fingerprint.metadata
        if (manifest.durationSec > 1.0 && origMeta.durationSec > 1.0 &&
            abs(origMeta.durationSec - manifest.durationSec) > SrafIndexValidator.MAX_DURATION_DIFF_SEC
        ) {
            return SrafValidationResult.Invalid(
                "duration_mismatch",
                "La duración de la huella provisional (${"%.0f".format(origMeta.durationSec)} s) no coincide con el guion (${"%.0f".format(manifest.durationSec)} s).",
            )
        }
        if (!manifest.edition.isNullOrBlank() && origMeta.edition.isNotBlank() &&
            !origMeta.edition.equals("Local", ignoreCase = true) &&
            !origMeta.edition.equals(manifest.edition, ignoreCase = true)
        ) {
            return SrafValidationResult.Invalid(
                "edition_mismatch",
                "La edición de la huella (${origMeta.edition}) no coincide con la del guion (${manifest.edition}).",
            )
        }

        val resolvedEdition = manifest.edition?.takeIf { it.isNotBlank() } ?: origMeta.edition.ifBlank { "Local" }
        val newRefId = LocalVideoFingerprintGenerator.buildDeterministicReferenceId(
            contentId = manifest.videoId,
            edition = resolvedEdition,
            partialSha256 = sourcePartialSha256,
        )
        val linkedFp = ReferenceFingerprint(
            metadata = origMeta.copy(
                contentId = manifest.videoId,
                title = manifest.title.ifBlank { origMeta.title },
                edition = resolvedEdition,
                referenceId = newRefId,
                season = manifest.season ?: origMeta.season,
                episode = manifest.episode ?: origMeta.episode,
            ),
            landmarks = loaded.fingerprint.landmarks,
        )
        val saveRes = saveGeneratedFingerprint(
            fingerprint = linkedFp,
            scriptVideoId = manifest.videoId,
            sourceKind = existing.sourceKind,
            workId = existing.workId,
            sourcePartialSha256 = sourcePartialSha256,
            targetManifest = manifest,
            nowEpochMs = nowEpochMs,
            linkStatus = "LINKED",
            truncatedToSrafV1Limit = existing.truncatedToSrafV1Limit,
            indexedCoverageSec = existing.indexedCoverageSec,
        )
        // Eliminar el archivo .sraf provisional antiguo si cambió el nombre de archivo (cero duplicados)
        if (saveRes is SrafValidationResult.Valid) {
            val newFileName = "${newRefId.replace(Regex("[^A-Za-z0-9_-]"), "_")}.sraf"
            if (existing.fileName != newFileName) {
                File(indicesRoot, existing.fileName).delete()
            }
        }
        return saveRes
    }

    /**
     * Guarda de forma atómica una huella acústica generada localmente, evitando duplicados
     * por referenceId o por (contentId + sourcePartialSha256) y verificando espacio disponible.
     */
    fun saveGeneratedFingerprint(
        fingerprint: ReferenceFingerprint,
        scriptVideoId: String,
        sourceKind: String = "local_generated",
        workId: String? = null,
        sourcePartialSha256: String? = null,
        targetManifest: OverlayManifest? = null,
        nowEpochMs: Long = System.currentTimeMillis(),
        minFreeSpaceBytes: Long = 2L * 1024L * 1024L,
        linkStatus: String = if (scriptVideoId.isBlank()) "PROVISIONAL_UNLINKED" else "LINKED",
        truncatedToSrafV1Limit: Boolean = false,
        indexedCoverageSec: Double = fingerprint.metadata.durationSec,
    ): SrafValidationResult {
        val rawBytes = try {
            FingerprintEncoder.serializeBinary(fingerprint)
        } catch (t: Throwable) {
            return SrafValidationResult.Invalid("encode_error", "Error al serializar el índice .sraf: ${t.message}")
        }
        indicesRoot.mkdirs()
        val usable = indicesRoot.usableSpace
        if (usable > 0L && usable < rawBytes.size.toLong() + minFreeSpaceBytes) {
            return SrafValidationResult.Invalid(
                "insufficient_storage",
                "Espacio insuficiente en el dispositivo para guardar la huella acústica (.sraf).",
            )
        }

        val validation = SrafIndexValidator.validateBytes(
            rawBytes = rawBytes,
            targetManifest = targetManifest,
        )
        if (validation !is SrafValidationResult.Valid) {
            return validation
        }

        val meta = validation.fingerprint.metadata
        val safeRef = meta.referenceId.replace(Regex("[^A-Za-z0-9_-]"), "_").ifBlank { "index" }
        val fileName = "$safeRef.sraf"
        val targetFile = File(indicesRoot, fileName)
        val tmpFile = File(indicesRoot, "$fileName.part")

        try {
            tmpFile.writeBytes(rawBytes)
            if (!tmpFile.renameTo(targetFile)) {
                targetFile.writeBytes(rawBytes)
                tmpFile.delete()
            }
            val newEntry = StoredAcousticIndexEntry(
                referenceId = meta.referenceId,
                contentId = meta.contentId,
                title = meta.title.ifBlank { meta.contentId },
                edition = meta.edition.ifBlank { "Estándar" },
                durationSec = meta.durationSec,
                season = meta.season,
                episode = meta.episode,
                algoVersion = meta.algoVersion,
                landmarkCount = validation.fingerprint.landmarks.size,
                fileName = fileName,
                sha256 = validation.sha256,
                sizeBytes = validation.sizeBytes,
                importedAtEpochMs = nowEpochMs,
                scriptVideoId = scriptVideoId.trim().takeIf { it.isNotBlank() },
                workId = workId?.trim()?.takeIf { it.isNotBlank() },
                sourceKind = sourceKind,
                sourcePartialSha256 = sourcePartialSha256?.trim()?.takeIf { it.isNotBlank() },
                integrityStatus = "VALID",
                linkStatus = linkStatus,
                truncatedToSrafV1Limit = truncatedToSrafV1Limit,
                indexedCoverageSec = indexedCoverageSec.coerceAtLeast(0.0),
            )
            // Evitar duplicados por referenceId o por misma huella parcial de archivo
            val existing = listStoredIndices().filterNot { prev ->
                prev.referenceId == newEntry.referenceId ||
                    (!newEntry.sourcePartialSha256.isNullOrBlank() &&
                        prev.sourcePartialSha256.equals(newEntry.sourcePartialSha256, ignoreCase = true))
            }
            saveCatalogAtomically(AcousticIndexCatalog(entries = existing + newEntry))
        } catch (t: Throwable) {
            tmpFile.delete()
            return SrafValidationResult.Invalid("storage_error", "No se pudo guardar el índice .sraf: ${t.message}")
        }
        return validation
    }

    fun importFromUri(
        context: Context,
        uri: Uri,
        targetManifest: OverlayManifest? = null,
    ): SrafValidationResult {
        val bytes = try {
            context.contentResolver.openInputStream(uri)?.use { it.readBytes() }
                ?: return SrafValidationResult.Invalid("read_error", "No se pudo abrir el archivo .sraf seleccionado.")
        } catch (t: Throwable) {
            return SrafValidationResult.Invalid("read_error", "Error al leer el archivo .sraf: ${t.message}")
        }
        return importFromBytes(bytes, targetManifest = targetManifest)
    }

    fun importFromBytes(
        rawBytes: ByteArray,
        expectedSha256: String? = null,
        targetManifest: OverlayManifest? = null,
        nowEpochMs: Long = System.currentTimeMillis(),
    ): SrafValidationResult {
        val validation = SrafIndexValidator.validateBytes(
            rawBytes = rawBytes,
            expectedSha256 = expectedSha256,
            targetManifest = targetManifest,
        )
        if (validation !is SrafValidationResult.Valid) {
            return validation
        }

        indicesRoot.mkdirs()
        val meta = validation.fingerprint.metadata
        val safeRef = meta.referenceId.replace(Regex("[^A-Za-z0-9_-]"), "_").ifBlank { "index" }
        val fileName = "$safeRef.sraf"
        val targetFile = File(indicesRoot, fileName)
        val tmpFile = File(indicesRoot, "$fileName.part")

        try {
            tmpFile.writeBytes(rawBytes)
            if (!tmpFile.renameTo(targetFile)) {
                targetFile.writeBytes(rawBytes)
                tmpFile.delete()
            }
            val newEntry = StoredAcousticIndexEntry(
                referenceId = meta.referenceId,
                contentId = meta.contentId,
                title = meta.title.ifBlank { meta.contentId },
                edition = meta.edition.ifBlank { "Estándar" },
                durationSec = meta.durationSec,
                season = meta.season,
                episode = meta.episode,
                algoVersion = meta.algoVersion,
                landmarkCount = validation.fingerprint.landmarks.size,
                fileName = fileName,
                sha256 = validation.sha256,
                sizeBytes = validation.sizeBytes,
                importedAtEpochMs = nowEpochMs,
            )
            val existing = listStoredIndices().filterNot { it.referenceId == newEntry.referenceId }
            saveCatalogAtomically(AcousticIndexCatalog(entries = existing + newEntry))
        } catch (t: Throwable) {
            tmpFile.delete()
            return SrafValidationResult.Invalid("storage_error", "No se pudo guardar el índice .sraf: ${t.message}")
        }

        return validation
    }

    fun loadFingerprint(entry: StoredAcousticIndexEntry): SrafValidationResult {
        val file = File(indicesRoot, entry.fileName)
        if (!file.isFile) {
            return SrafValidationResult.Invalid("missing_file", "El archivo .sraf guardado ya no existe.")
        }
        val bytes = runCatching { file.readBytes() }.getOrElse {
            return SrafValidationResult.Invalid("read_error", "No se pudo leer el índice guardado.")
        }
        return SrafIndexValidator.validateBytes(bytes, expectedSha256 = entry.sha256)
    }

    fun deleteIndex(referenceId: String): Boolean {
        val current = listStoredIndices()
        val target = current.firstOrNull { it.referenceId == referenceId } ?: return false
        File(indicesRoot, target.fileName).delete()
        saveCatalogAtomically(AcousticIndexCatalog(entries = current.filterNot { it.referenceId == referenceId }))
        return true
    }

    private fun saveCatalogAtomically(catalog: AcousticIndexCatalog) {
        indicesRoot.mkdirs()
        val tmp = File(indicesRoot, "acoustic_indices.json.part")
        tmp.writeText(json.encodeToString(catalog), Charsets.UTF_8)
        if (!tmp.renameTo(catalogFile)) {
            catalogFile.writeText(tmp.readText(Charsets.UTF_8), Charsets.UTF_8)
            tmp.delete()
        }
    }
}
