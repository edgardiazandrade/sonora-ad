package com.animedubad.player.data

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import java.io.File

@Serializable
data class DownloadedPackageMetadata(
    @SerialName("package_id") val packageId: String,
    @SerialName("video_id") val videoId: String,
    val title: String,
    @SerialName("media_type") val mediaType: String = "youtube",
    val season: Int? = null,
    val episode: Int? = null,
    val year: Int? = null,
    val language: String = "es-MX",
    val edition: String? = null,
    @SerialName("downloaded_at_epoch_ms") val downloadedAtEpochMs: Long = 0L,
    @SerialName("has_ad") val hasAd: Boolean = false,
    @SerialName("has_dub") val hasDub: Boolean = false,
    @SerialName("manifest_schema_version") val manifestSchemaVersion: Int = 1,
)

/**
 * Almacenamiento persistente, validado y atómico para guiones de texto descargados de la biblioteca.
 * - Valida respuesta vacía, JSON corrupto, videoId esperado y segmentos válidos ANTES de escribir.
 * - Escribe en archivos temporales (.part) y renombra atómicamente para nunca corromper ni sobrescribir
 *   un paquete válido existente ante descargas interrumpidas.
 * - Evita descargas duplicadas y guarda package_meta.json con metadatos completos de persistencia.
 */
object TextScriptPackageStore {
    const val MANIFEST_FILE = "manifest.json"
    const val META_FILE = "package_meta.json"

    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
        encodeDefaults = true
    }

    data class SaveResult(
        val installedPackage: InstalledOverlayPackage,
        val metadata: DownloadedPackageMetadata,
        val alreadyExisted: Boolean,
    )

    fun sanitizePackageId(videoId: String): String =
        videoId.trim().replace(Regex("[^A-Za-z0-9_-]"), "_").ifBlank { "overlay_pkg" }

    fun validateAndParseManifest(
        rawManifestJson: String,
        expectedVideoId: String? = null,
    ): OverlayManifest {
        val trimmed = rawManifestJson.trim()
        if (trimmed.isEmpty()) {
            error("La respuesta del servidor está vacía; no se pudo descargar el guion.")
        }
        val manifest = try {
            json.decodeFromString<OverlayManifest>(trimmed)
        } catch (t: Throwable) {
            throw IllegalArgumentException("El manifiesto recibido tiene JSON inválido o corrupto.", t)
        }
        if (manifest.videoId.isBlank()) {
            error("El manifiesto está incompleto: falta el identificador del video.")
        }
        if (manifest.title.isBlank()) {
            error("El manifiesto está incompleto: falta el título del contenido.")
        }
        if (!expectedVideoId.isNullOrBlank() &&
            !manifest.videoId.equals(expectedVideoId.trim(), ignoreCase = true)
        ) {
            error("El identificador del manifiesto (${manifest.videoId}) no coincide con el solicitado ($expectedVideoId).")
        }
        val validSegments = manifest.segments.filter { seg ->
            seg.text.isNotBlank() && seg.startSec >= 0.0 && seg.endSec >= seg.startSec
        }
        if (validSegments.isEmpty()) {
            error("El guion descargado no contiene segmentos válidos para reproducción TTS.")
        }
        return manifest
    }

    fun buildMetadata(
        manifest: OverlayManifest,
        downloadedAtEpochMs: Long,
    ): DownloadedPackageMetadata {
        val cov = ExistingContentDetector.coverageOf(manifest)
        val resolvedMedia = manifest.mediaType?.takeIf { it.isNotBlank() } ?: when {
            manifest.season != null || manifest.episode != null -> "series"
            manifest.sourceType == "local" -> "local"
            manifest.sourceType == "community_movie" -> "movie"
            manifest.sourceType == "community_series" -> "series"
            else -> "youtube"
        }
        return DownloadedPackageMetadata(
            packageId = sanitizePackageId(manifest.videoId),
            videoId = manifest.videoId,
            title = manifest.title,
            mediaType = resolvedMedia,
            season = manifest.season,
            episode = manifest.episode,
            year = manifest.year,
            language = manifest.language.ifBlank { "es-MX" },
            edition = manifest.edition,
            downloadedAtEpochMs = downloadedAtEpochMs,
            hasAd = cov == ExistingCoverage.AD_ONLY || cov == ExistingCoverage.AD_AND_DUB,
            hasDub = cov == ExistingCoverage.DUB_ONLY || cov == ExistingCoverage.AD_AND_DUB,
            manifestSchemaVersion = manifest.schemaVersion,
        )
    }

    fun saveTextScriptAtomically(
        overlaysRoot: File,
        rawManifestJson: String,
        expectedVideoId: String? = null,
        overwriteExisting: Boolean = false,
        nowEpochMs: Long = System.currentTimeMillis(),
    ): SaveResult {
        // 1. Validar completamente ANTES de tocar el disco (nunca destruir un paquete válido)
        val manifest = validateAndParseManifest(rawManifestJson, expectedVideoId)
        val safeId = sanitizePackageId(manifest.videoId)
        overlaysRoot.mkdirs()
        val pkgDir = File(overlaysRoot, safeId)
        val manifestFinal = File(pkgDir, MANIFEST_FILE)
        val metaFinal = File(pkgDir, META_FILE)

        // 2. Evitar duplicación si ya existe un paquete válido en disco
        if (!overwriteExisting && manifestFinal.isFile && manifestFinal.length() > 0L) {
            val existing = runCatching {
                val existingManifest = validateAndParseManifest(manifestFinal.readText(Charsets.UTF_8))
                val existingMeta = if (metaFinal.isFile) {
                    runCatching { json.decodeFromString<DownloadedPackageMetadata>(metaFinal.readText(Charsets.UTF_8)) }
                        .getOrNull()
                } else {
                    null
                } ?: buildMetadata(existingManifest, manifestFinal.lastModified().takeIf { it > 0L } ?: nowEpochMs)
                val size = pkgDir.listFiles()?.filter { !it.name.endsWith(".part") }?.sumOf { it.length() }
                    ?: manifestFinal.length()
                SaveResult(
                    installedPackage = InstalledOverlayPackage(existingManifest, pkgDir, size),
                    metadata = existingMeta,
                    alreadyExisted = true,
                )
            }.getOrNull()
            if (existing != null) {
                return existing
            }
        }

        pkgDir.mkdirs()
        val metadata = buildMetadata(manifest, nowEpochMs)
        val manifestTmp = File(pkgDir, "$MANIFEST_FILE.part")
        val metaTmp = File(pkgDir, "$META_FILE.part")
        try {
            manifestTmp.writeText(rawManifestJson.trim(), Charsets.UTF_8)
            if (manifestTmp.length() <= 0L) {
                error("Error de escritura temporal al guardar el manifiesto.")
            }
            metaTmp.writeText(json.encodeToString(metadata), Charsets.UTF_8)
            if (metaTmp.length() <= 0L) {
                error("Error de escritura temporal al guardar los metadatos del paquete.")
            }
            atomicReplace(manifestTmp, manifestFinal)
            atomicReplace(metaTmp, metaFinal)
        } catch (t: Throwable) {
            manifestTmp.delete()
            metaTmp.delete()
            throw t
        }

        val totalSize = pkgDir.listFiles()?.filter { !it.name.endsWith(".part") }?.sumOf { it.length() }
            ?: manifestFinal.length()
        return SaveResult(
            installedPackage = InstalledOverlayPackage(manifest, pkgDir, totalSize),
            metadata = metadata,
            alreadyExisted = false,
        )
    }

    fun readPackageMetadata(pkgDir: File): DownloadedPackageMetadata? {
        val metaFile = File(pkgDir, META_FILE)
        if (!metaFile.isFile) return null
        return runCatching {
            json.decodeFromString<DownloadedPackageMetadata>(metaFile.readText(Charsets.UTF_8))
        }.getOrNull()
    }

    fun loadPersistedPackages(overlaysRoot: File): List<InstalledOverlayPackage> {
        val dirs = overlaysRoot.listFiles()?.filter { it.isDirectory } ?: return emptyList()
        return dirs.mapNotNull { dir ->
            val manifestFile = File(dir, MANIFEST_FILE)
            if (!manifestFile.isFile || manifestFile.length() <= 0L) return@mapNotNull null
            runCatching {
                val manifest = json.decodeFromString<OverlayManifest>(manifestFile.readText(Charsets.UTF_8))
                if (manifest.videoId.isBlank()) return@mapNotNull null
                val size = dir.listFiles()?.filter { !it.name.endsWith(".part") }?.sumOf { it.length() } ?: 0L
                InstalledOverlayPackage(manifest, dir, size)
            }.getOrNull()
        }.sortedByDescending { it.manifest.createdAt ?: "" }
    }

    private fun atomicReplace(tmpFile: File, targetFile: File) {
        if (tmpFile.renameTo(targetFile)) return
        // En algunos sistemas Windows/Android renameTo falla si el destino existe; usar respaldo temporal seguro
        val backup = File(targetFile.parentFile, "${targetFile.name}.bak")
        if (backup.exists()) backup.delete()
        val hadTarget = targetFile.exists()
        if (hadTarget && !targetFile.renameTo(backup)) {
            targetFile.writeBytes(tmpFile.readBytes())
            tmpFile.delete()
            return
        }
        if (tmpFile.renameTo(targetFile)) {
            if (backup.exists()) backup.delete()
        } else {
            if (hadTarget && backup.exists()) backup.renameTo(targetFile)
            error("No se pudo guardar atómicamente ${targetFile.name}.")
        }
    }
}

enum class LibraryItemStatus(val labelEs: String) {
    AVAILABLE_IN_LIBRARY("Disponible en biblioteca"),
    DOWNLOADED("Descargado en el dispositivo"),
    PENDING_DOWNLOAD("Pendiente de descarga"),
    UNAVAILABLE("No disponible"),
}

enum class ExistingMatchKind {
    EXACT_PACKAGE,
    POSSIBLE_MATCH,
    NONE,
}

enum class ExistingCoverage {
    AD_AND_DUB,
    AD_ONLY,
    DUB_ONLY,
    NONE,
}

data class ExistingContentMatch(
    val kind: ExistingMatchKind,
    val coverage: ExistingCoverage,
    val matchedPackage: InstalledOverlayPackage?,
    val messageEs: String,
)

/**
 * Detector determinista de paquetes AD / Doblaje ya descargados antes de reproducir o reprocesar.
 * - Para YouTube / comunidad: compara videoId exacto (y temporada/episodio/edición cuando existen).
 * - Para archivos locales: utiliza únicamente tamaño + huella parcial SHA-256 (nunca solo el nombre).
 */
object ExistingContentDetector {

    fun coverageOf(manifest: OverlayManifest): ExistingCoverage {
        val hasAd = manifest.segments.any { it.type == "ad" } ||
            manifest.tracks.keys.any { it.contains("ad") }
        val hasDub = manifest.segments.any { it.type == "dialogue" } ||
            manifest.tracks.keys.any { it.contains("dub") }
        return when {
            hasAd && hasDub -> ExistingCoverage.AD_AND_DUB
            hasAd -> ExistingCoverage.AD_ONLY
            hasDub -> ExistingCoverage.DUB_ONLY
            else -> ExistingCoverage.NONE
        }
    }

    fun messageFor(coverage: ExistingCoverage, isExact: Boolean): String {
        val base = when (coverage) {
            ExistingCoverage.AD_AND_DUB -> "Este contenido ya tiene audiodescripción y doblaje disponibles."
            ExistingCoverage.AD_ONLY -> "Este contenido ya tiene audiodescripción disponible."
            ExistingCoverage.DUB_ONLY -> "Este contenido ya tiene doblaje disponible."
            ExistingCoverage.NONE -> ""
        }
        return if (isExact || base.isBlank()) {
            base
        } else {
            "Posible coincidencia encontrada: $base Revisa los detalles antes de reproducir."
        }
    }

    fun detectForYouTubeOrCatalog(
        videoId: String,
        installedPackages: List<InstalledOverlayPackage>,
        season: Int? = null,
        episode: Int? = null,
        edition: String? = null,
    ): ExistingContentMatch {
        val cleanId = videoId.trim()
        if (cleanId.isEmpty()) {
            return ExistingContentMatch(ExistingMatchKind.NONE, ExistingCoverage.NONE, null, "")
        }
        val exact = installedPackages.firstOrNull { pkg ->
            pkg.manifest.videoId.equals(cleanId, ignoreCase = true) &&
                (season == null || pkg.manifest.season == null || pkg.manifest.season == season) &&
                (episode == null || pkg.manifest.episode == null || pkg.manifest.episode == episode) &&
                (edition.isNullOrBlank() || pkg.manifest.edition.isNullOrBlank() || pkg.manifest.edition.equals(edition, ignoreCase = true))
        }
        if (exact != null) {
            val cov = coverageOf(exact.manifest)
            if (cov != ExistingCoverage.NONE) {
                return ExistingContentMatch(
                    kind = ExistingMatchKind.EXACT_PACKAGE,
                    coverage = cov,
                    matchedPackage = exact,
                    messageEs = messageFor(cov, isExact = true),
                )
            }
        }
        return ExistingContentMatch(ExistingMatchKind.NONE, ExistingCoverage.NONE, null, "")
    }

    fun detectForLocalVideo(
        candidate: LocalVideoLinkMetadata,
        installedLocalPairs: List<Pair<InstalledOverlayPackage, LocalVideoLinkMetadata?>>,
    ): ExistingContentMatch {
        for ((pkg, savedLink) in installedLocalPairs) {
            if (pkg.manifest.sourceType != "local") continue
            val validation = LocalVideoIdentityValidator.validateRelink(
                expected = savedLink,
                expectedManifestDurationSec = pkg.manifest.durationSec,
                candidate = candidate,
            )
            val cov = coverageOf(pkg.manifest)
            if (cov == ExistingCoverage.NONE) continue
            if (validation.confidence == RelinkMatchConfidence.EXACT_MATCH) {
                return ExistingContentMatch(
                    kind = ExistingMatchKind.EXACT_PACKAGE,
                    coverage = cov,
                    matchedPackage = pkg,
                    messageEs = messageFor(cov, isExact = true),
                )
            }
            if (validation.confidence == RelinkMatchConfidence.LEGACY_DURATION_MATCH) {
                return ExistingContentMatch(
                    kind = ExistingMatchKind.POSSIBLE_MATCH,
                    coverage = cov,
                    matchedPackage = pkg,
                    messageEs = messageFor(cov, isExact = false),
                )
            }
        }
        return ExistingContentMatch(ExistingMatchKind.NONE, ExistingCoverage.NONE, null, "")
    }
}

/**
 * Política no destructiva de reproducción para Audiodescripción Extendida vs Normal:
 * - Nunca elimina ni modifica segmentos en el manifest.json guardado.
 * - En modo Extendido conserva el 100 % de segmentos AD (pausa video cuando falta espacio).
 * - En modo Normal omite durante la reproducción los AD que se superponen directamente con diálogos,
 *   permitiendo recuperarlos íntegros al volver a activar el modo Extendido.
 */
object ExtendedAdPlaybackPolicy {

    data class FilterResult(
        val playableSegments: List<ScriptSegment>,
        val omittedAdCount: Int,
    )

    fun selectPlayableSegments(
        originalSegments: List<ScriptSegment>,
        trackKey: String,
        extendedAdEnabled: Boolean,
    ): FilterResult {
        val sorted = originalSegments.sortedBy { it.startSec }
        val dialogueIntervals = sorted
            .filter { it.type == "dialogue" }
            .map { it.startSec to maxOf(it.startSec + 0.3, it.endSec) }

        val byTrack = sorted.filter { seg ->
            when (trackKey) {
                "tts_ad" -> seg.type == "ad"
                "tts_dub" -> seg.type == "dialogue"
                else -> true
            }
        }

        if (extendedAdEnabled || trackKey == "tts_dub") {
            return FilterResult(playableSegments = byTrack, omittedAdCount = 0)
        }

        var omitted = 0
        val kept = byTrack.filter { seg ->
            if (seg.type != "ad") return@filter true
            val segEnd = maxOf(seg.startSec + 0.3, seg.endSec)
            val overlapsDialogue = dialogueIntervals.any { (dStart, dEnd) ->
                seg.startSec < (dEnd - 0.15) && segEnd > (dStart + 0.15)
            }
            if (overlapsDialogue) {
                omitted++
                false
            } else {
                true
            }
        }
        return FilterResult(playableSegments = kept, omittedAdCount = omitted)
    }
}

/**
 * Formateador claro y accesible para el aviso informativo "Actividad reciente".
 * Evita tecnicismos, paréntesis "(s)" y anuncios redundantes.
 */
object ActivityStatusFormatter {
    const val HEADER_LABEL = "Actividad reciente"

    fun formatCatalogUpdated(count: Int): String = when {
        count <= 0 -> "Biblioteca actualizada. Aún no hay elementos disponibles."
        count == 1 -> "Biblioteca actualizada. Hay 1 elemento disponible."
        else -> "Biblioteca actualizada. Hay $count elementos disponibles."
    }

    fun formatSearchCount(count: Int): String = when {
        count <= 0 -> "No se encontraron resultados."
        count == 1 -> "1 resultado encontrado."
        else -> "$count resultados encontrados."
    }
}

/**
 * Formateador de presentación accesible para tarjetas y detalles de biblioteca.
 * - Oculta peso en KB/MB/GB, videoId, packageId, SHA-256, manifest.json y schema_version
 *   de la vista habitual (conservándolos intactos en modelos y almacenamiento).
 * - Prioriza título, tipo de contenido, disponibilidad real y temporada/episodio/edición.
 */
object LibraryPresentationFormatter {

    fun mediaTypeLabel(mediaType: String?, sourceType: String): String {
        return when (mediaType?.lowercase()?.trim()) {
            "movie" -> "Película"
            "series" -> "Serie"
            else -> when (sourceType.lowercase().trim()) {
                "community_movie" -> "Película"
                "community_series" -> "Serie"
                else -> "Video"
            }
        }
    }

    fun metadataLine(
        mediaType: String?,
        sourceType: String,
        season: Int? = null,
        episode: Int? = null,
        language: String? = null,
        edition: String? = null,
    ): String {
        val parts = mutableListOf(mediaTypeLabel(mediaType, sourceType))
        if (season != null && episode != null) {
            parts.add("Temporada $season · Episodio $episode")
        } else if (season != null) {
            parts.add("Temporada $season")
        }
        val cleanEdition = edition?.trim().orEmpty()
        if (cleanEdition.isNotEmpty()) {
            parts.add(cleanEdition)
        }
        val cleanLang = language?.trim().orEmpty()
        if (cleanLang.isNotEmpty() && !cleanLang.equals("es-MX", ignoreCase = true)) {
            parts.add(cleanLang)
        }
        return parts.joinToString(" · ")
    }

    fun availabilitySummary(
        status: LibraryItemStatus,
        coverage: ExistingCoverage,
    ): String {
        val covText = when (coverage) {
            ExistingCoverage.AD_AND_DUB -> "Audiodescripción y doblaje disponibles"
            ExistingCoverage.AD_ONLY -> "Audiodescripción disponible"
            ExistingCoverage.DUB_ONLY -> "Doblaje disponible"
            ExistingCoverage.NONE -> "Guion disponible para escuchar"
        }
        return when (status) {
            LibraryItemStatus.DOWNLOADED -> "Disponible sin conexión · $covText."
            LibraryItemStatus.AVAILABLE_IN_LIBRARY -> when (coverage) {
                ExistingCoverage.AD_AND_DUB -> "Guion de audiodescripción y doblaje disponible."
                ExistingCoverage.AD_ONLY -> "Guion de audiodescripción disponible."
                ExistingCoverage.DUB_ONLY -> "Guion de doblaje disponible."
                ExistingCoverage.NONE -> "Guion disponible para escuchar."
            }
            LibraryItemStatus.PENDING_DOWNLOAD -> "Descargando guion..."
            LibraryItemStatus.UNAVAILABLE -> "No disponible actualmente."
        }
    }

    fun cardAccessibilityLabel(
        title: String,
        metadataLine: String,
        availabilityLine: String,
    ): String {
        return listOf(title.trim(), metadataLine.trim(), availabilityLine.trim())
            .filter { it.isNotEmpty() }
            .joinToString(". ")
    }

    /** Verifica en pruebas que la presentación habitual no exponga tecnicismos innecesarios. */
    fun containsTechnicalClutter(text: String): Boolean {
        val low = text.lowercase()
        val forbiddenTokens = listOf(
            " kb",
            " mb",
            " gb",
            "sha-256",
            "sha256",
            "manifest.json",
            "schema_version",
            "package_id",
            "package_meta",
            "1920x1080",
        )
        return forbiddenTokens.any { low.contains(it) }
    }
}
