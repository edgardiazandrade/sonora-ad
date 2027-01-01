package com.animedubad.player

import com.animedubad.player.acoustic.AcousticConstants
import com.animedubad.player.acoustic.AcousticIndexRepository
import com.animedubad.player.acoustic.FingerprintMatcher
import com.animedubad.player.acoustic.LocalVideoFingerprintGenerator
import com.animedubad.player.acoustic.MatchConfidence
import com.animedubad.player.acoustic.ReferenceMetadata
import com.animedubad.player.acoustic.SrafIndexValidator
import com.animedubad.player.acoustic.SrafValidationResult
import com.animedubad.player.acoustic.StreamingFingerprintBuilder
import com.animedubad.player.data.ContentMediaCategory
import com.animedubad.player.data.ContentSourceKind
import com.animedubad.player.data.OverlayManifest
import com.animedubad.player.data.ScriptSegment
import com.animedubad.player.data.SonoradEntitlementPolicy
import com.animedubad.player.data.SonoradEntitlementSnapshot
import com.animedubad.player.data.SonoradPlanTier
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files
import kotlin.math.PI
import kotlin.math.sin

/**
 * Pruebas automatizadas de preparación de generación de huellas acústicas (.sraf),
 * biblioteca local persistente y matriz de permisos Estándar / Pro.
 */
class LocalFingerprintLibraryTests {

    private fun synthesizeRichStereo48kPcm16(durationSec: Double): ShortArray {
        val sr = 48_000
        val frames = (durationSec * sr).toInt()
        val stereo = ShortArray(frames * 2)
        for (i in 0 until frames) {
            val t = i.toDouble() / sr.toDouble()
            // Mezcla multi-frecuencia no estacionaria dentro de las bandas de 8 kHz (200..3500 Hz)
            val f1 = 420.0 + 180.0 * sin(2.0 * PI * 0.45 * t)
            val f2 = 980.0 + 240.0 * sin(2.0 * PI * 0.72 * t)
            val f3 = 1850.0 + 310.0 * sin(2.0 * PI * 1.15 * t)
            val f4 = 2650.0 + 200.0 * sin(2.0 * PI * 0.28 * t)
            val env = 0.65 + 0.35 * sin(2.0 * PI * 1.8 * t)
            val sample = (
                0.28 * sin(2.0 * PI * f1 * t) +
                    0.24 * sin(2.0 * PI * f2 * t) +
                    0.22 * sin(2.0 * PI * f3 * t) +
                    0.18 * sin(2.0 * PI * f4 * t)
                ) * env
            val s16 = (sample * 24000.0).toInt().coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt()).toShort()
            stereo[2 * i] = s16
            stereo[2 * i + 1] = s16
        }
        return stereo
    }

    private fun sampleLocalManifest(
        videoId: String = "local_movie_001",
        title: String = "Película de Prueba",
        durationSec: Double = 14.0,
        edition: String = "Local",
    ) = OverlayManifest(
        sourceType = "local",
        videoId = videoId,
        title = title,
        durationSec = durationSec,
        edition = edition,
        segments = listOf(
            ScriptSegment(type = "ad", startSec = 2.0, endSec = 4.5, text = "Una escena nocturna en la ciudad."),
            ScriptSegment(type = "dialogue", startSec = 6.0, endSec = 8.5, text = "Hola a todos.", voiceProfile = "male_young"),
        ),
    )

    @Test
    fun streamingBuilder_generatesValidSrafRecognizedByFingerprintMatcher() {
        val pcm48k = synthesizeRichStereo48kPcm16(durationSec = 14.0)
        val builder = StreamingFingerprintBuilder(blockSamples = 48_000) // Bloques cortos de 6 s para forzar solapamiento

        // Ingestar en fragmentos pequeños simulando MediaCodec
        val chunkShorts = 4096 * 2
        var offset = 0
        while (offset < pcm48k.size) {
            val len = minOf(chunkShorts, pcm48k.size - offset)
            val slice = pcm48k.copyOfRange(offset, offset + len)
            builder.appendPcm16Interleaved(slice, len, sourceSampleRate = 48_000, channelCount = 2)
            offset += len
        }

        val meta = ReferenceMetadata(
            contentId = "local_movie_001",
            title = "Película de Prueba",
            edition = "Local",
            referenceId = LocalVideoFingerprintGenerator.buildDeterministicReferenceId("local_movie_001", "Local", "abcdef123456"),
            durationSec = 14.0,
        )
        val fp = builder.finish(meta)
        assertTrue("Debe generar landmarks acústicos", fp.landmarks.size >= 40)
        assertEquals(AcousticConstants.ALGO_VERSION, fp.metadata.algoVersion)

        // Verificar que una ventana de 6 s (de 4s a 10s) se reconoce por FingerprintMatcher
        val matcher = FingerprintMatcher()
        matcher.addReference(fp)
        val qBuilder = StreamingFingerprintBuilder()
        val queryStart = 4 * 48_000 * 2
        val queryLen = 6 * 48_000 * 2
        // Extraer ventana mono 8 kHz equivalente
        val query8k = FloatArray(AcousticConstants.WINDOW_SAMPLES)
        for (i in query8k.indices) {
            val srcFrame = 4 * 48_000 + i * 6
            query8k[i] = pcm48k[srcFrame * 2].toFloat() / 32768.0f
        }
        val matchRes = matcher.matchWindow(query8k, AcousticConstants.WINDOW_DURATION_SEC)
        assertTrue(
            "La huella generada por bloques debe ser reconocida (conf=${matchRes.confidence})",
            matchRes.confidence == MatchConfidence.CONFIRMED || matchRes.confidence == MatchConfidence.PROBABLE,
        )
        assertEquals(meta.referenceId, matchRes.bestMatch?.referenceId)
        assertEquals(10.0, matchRes.bestMatch!!.estimatedPosSec, 0.5)
        assertTrue(qBuilder.processedDurationSec == 0.0)
    }

    @Test
    fun repository_persistsRecoversAndVerifiesIntegrityAcrossAppRestart() {
        val tempDir = Files.createTempDirectory("sonorad_sraf_persist").toFile()
        try {
            val manifest = sampleLocalManifest()
            val pcm48k = synthesizeRichStereo48kPcm16(14.0)
            val builder = StreamingFingerprintBuilder()
            builder.appendPcm16Interleaved(pcm48k, pcm48k.size, 48_000, 2)
            val refId = LocalVideoFingerprintGenerator.buildDeterministicReferenceId(manifest.videoId, "Local", "1122334455")
            val fp = builder.finish(
                ReferenceMetadata(
                    contentId = manifest.videoId,
                    title = manifest.title,
                    edition = "Local",
                    referenceId = refId,
                    durationSec = 14.0,
                )
            )

            val repo1 = AcousticIndexRepository(tempDir)
            val saveRes = repo1.saveGeneratedFingerprint(
                fingerprint = fp,
                scriptVideoId = manifest.videoId,
                sourceKind = "local_generated",
                sourcePartialSha256 = "1122334455",
                targetManifest = manifest,
                nowEpochMs = 1700000000000L,
            )
            assertTrue(saveRes is SrafValidationResult.Valid)

            // Simular cierre y reapertura de la app con nueva instancia del repositorio
            val repo2 = AcousticIndexRepository(tempDir)
            val entries = repo2.listIndicesForContent(manifest.videoId)
            assertEquals(1, entries.size)
            assertEquals(manifest.videoId, entries[0].scriptVideoId)
            assertEquals("local_generated", entries[0].sourceKind)
            assertEquals("VALID", repo2.inspectIntegrity(entries[0]))

            val loaded = repo2.loadFingerprint(entries[0])
            assertTrue(loaded is SrafValidationResult.Valid)
            val loadedFp = (loaded as SrafValidationResult.Valid).fingerprint
            assertEquals(fp.landmarks.size, loadedFp.landmarks.size)

            // Corromper el archivo en disco -> detecta CORRUPT por SHA-256 / zlib
            val srafFile = File(tempDir, entries[0].fileName)
            srafFile.writeBytes(byteArrayOf(0x00, 0x01, 0x02, 0x03))
            assertEquals("CORRUPT", repo2.inspectIntegrity(entries[0]))

            // Borrar el archivo -> detecta MISSING
            srafFile.delete()
            assertEquals("MISSING", repo2.inspectIntegrity(entries[0]))
        } finally {
            tempDir.deleteRecursively()
        }
    }

    @Test
    fun repository_preventsDuplicatesOnRetryAndRejectsMismatchedManifest() {
        val tempDir = Files.createTempDirectory("sonorad_sraf_dedup").toFile()
        try {
            val manifest = sampleLocalManifest()
            val pcm48k = synthesizeRichStereo48kPcm16(10.0)
            val builder = StreamingFingerprintBuilder()
            builder.appendPcm16Interleaved(pcm48k, pcm48k.size, 48_000, 2)
            val refId = LocalVideoFingerprintGenerator.buildDeterministicReferenceId(manifest.videoId, "Local", "deadbeef01")
            val fp = builder.finish(
                ReferenceMetadata(
                    contentId = manifest.videoId,
                    title = manifest.title,
                    edition = "Local",
                    referenceId = refId,
                    durationSec = 10.0,
                )
            )
            val repo = AcousticIndexRepository(tempDir)
            val manifest10s = manifest.copy(durationSec = 10.0)

            // Guardar 2 veces (reintento) -> debe quedar exactamente 1 entrada
            assertTrue(repo.saveGeneratedFingerprint(fp, manifest10s.videoId, sourcePartialSha256 = "deadbeef01", targetManifest = manifest10s) is SrafValidationResult.Valid)
            assertTrue(repo.saveGeneratedFingerprint(fp, manifest10s.videoId, sourcePartialSha256 = "deadbeef01", targetManifest = manifest10s) is SrafValidationResult.Valid)
            assertEquals(1, repo.listStoredIndices().size)

            // Intentar asociar a otro manifiesto / edición distinta -> rechazado sin corromper lo guardado
            val wrongEdition = manifest10s.copy(edition = "Director's Cut")
            val mismatchRes = repo.saveGeneratedFingerprint(fp, wrongEdition.videoId, targetManifest = wrongEdition)
            assertTrue(mismatchRes is SrafValidationResult.Invalid)
            assertEquals("edition_mismatch", (mismatchRes as SrafValidationResult.Invalid).code)
            assertEquals(1, repo.listStoredIndices().size)

            // Espacio insuficiente simulado -> rechazado limpiamente
            val noSpaceRes = repo.saveGeneratedFingerprint(
                fp,
                manifest10s.videoId,
                targetManifest = manifest10s,
                minFreeSpaceBytes = Long.MAX_VALUE / 2,
            )
            assertTrue(noSpaceRes is SrafValidationResult.Invalid)
            assertEquals("insufficient_storage", (noSpaceRes as SrafValidationResult.Invalid).code)
        } finally {
            tempDir.deleteRecursively()
        }
    }

    @Test
    fun silentAudio_yieldsEmptyLandmarksAndValidationRejectsIt() {
        val builder = StreamingFingerprintBuilder()
        val silence = ShortArray(48_000 * 4) // 2 s de silencio absoluto
        builder.appendPcm16Interleaved(silence, silence.size, 48_000, 2)
        val fp = builder.finish(
            ReferenceMetadata("local_silent", "Silencio", "Local", "ref_silent", 2.0)
        )
        assertTrue(fp.landmarks.isEmpty())
        val raw = com.animedubad.player.acoustic.FingerprintEncoder.serializeBinary(fp)
        val valRes = SrafIndexValidator.validateBytes(raw)
        assertTrue(valRes is SrafValidationResult.Invalid)
        assertEquals("empty_landmarks", (valRes as SrafValidationResult.Invalid).code)
    }

    @Test
    fun entitlementMatrix_enforcesStandardExceptionProAndNoCommunityPublish() {
        val standardTemp = SonoradEntitlementPolicy.currentBuildEntitlement()
        assertFalse("Versión estándar nunca debe simular Pro", standardTemp.isEffectivePro)

        // Estándar con excepción temporal:
        // - Video local: permitido (excepción temporal)
        val stdLocal = SonoradEntitlementPolicy.canGenerateAcousticFingerprint(standardTemp, ContentSourceKind.LOCAL_VIDEO)
        assertTrue(stdLocal.allowed)
        assertTrue(stdLocal.isTemporaryStandardException)
        // - URL: prohibido
        val stdUrl = SonoradEntitlementPolicy.canGenerateAcousticFingerprint(standardTemp, ContentSourceKind.YOUTUBE_OR_OTHER_URL)
        assertFalse(stdUrl.allowed)
        // - Nuvio: prohibido en estándar
        val stdNuvio = SonoradEntitlementPolicy.canGenerateAcousticFingerprint(standardTemp, ContentSourceKind.NUVIO_MEDIA, ContentMediaCategory.MOVIE)
        assertFalse(stdNuvio.allowed)
        // - Publicación comunitaria: ESTRICTAMENTE prohibida en estándar (aun con excepción temporal)
        val stdPublish = SonoradEntitlementPolicy.canPublishToCommunityLibrary(
            entitlement = standardTemp,
            hasValidScript = true,
            hasValidSraf = true,
            isEligibleWork = true,
        )
        assertFalse(stdPublish.allowed)
        assertEquals("community_publish_requires_pro", stdPublish.code)

        // Pro SIN verificación real de licencia -> rechazado
        val fakePro = SonoradEntitlementSnapshot(
            planTier = SonoradPlanTier.PRO,
            isProVerifiedByLicense = false,
            temporaryStandardLocalFingerprintException = false,
        )
        assertFalse(fakePro.isEffectivePro)
        assertFalse(SonoradEntitlementPolicy.canGenerateAcousticFingerprint(fakePro, ContentSourceKind.LOCAL_VIDEO).allowed)
        assertFalse(SonoradEntitlementPolicy.canPublishToCommunityLibrary(fakePro, true, true, true).allowed)

        // Pro VERIFICADO por licencia:
        val verifiedPro = SonoradEntitlementSnapshot(
            planTier = SonoradPlanTier.PRO,
            isProVerifiedByLicense = true,
            temporaryStandardLocalFingerprintException = false,
        )
        assertTrue(SonoradEntitlementPolicy.canGenerateAcousticFingerprint(verifiedPro, ContentSourceKind.LOCAL_VIDEO, ContentMediaCategory.MOVIE).allowed)
        assertTrue(SonoradEntitlementPolicy.canGenerateAcousticFingerprint(verifiedPro, ContentSourceKind.NUVIO_MEDIA, ContentMediaCategory.SERIES).allowed)
        assertFalse(SonoradEntitlementPolicy.canGenerateAcousticFingerprint(verifiedPro, ContentSourceKind.YOUTUBE_OR_OTHER_URL).allowed)
        assertTrue(SonoradEntitlementPolicy.canPublishToCommunityLibrary(verifiedPro, true, true, true).allowed)
        assertFalse(SonoradEntitlementPolicy.canPublishToCommunityLibrary(verifiedPro, true, false, true).allowed)
    }

    @Test
    fun overlayManifest_readsLegacyWithoutIdentificationAndNewWithIdentification() {
        val json = kotlinx.serialization.json.Json {
            ignoreUnknownKeys = true
            isLenient = true
        }
        val legacyJson = """
            {
              "schema_version": 1,
              "source_type": "local",
              "video_id": "local_legacy_01",
              "title": "Video Antiguo",
              "duration_sec": 120.0,
              "segments": [{"type": "ad", "start_sec": 1.0, "end_sec": 3.0, "text": "Hola."}]
            }
        """.trimIndent()
        val legacy = json.decodeFromString<OverlayManifest>(legacyJson)
        assertEquals("local_legacy_01", legacy.videoId)
        assertEquals(null, legacy.identification)

        val newJson = """
            {
              "schema_version": 1,
              "source_type": "local",
              "video_id": "local_new_01",
              "title": "El viaje de Chihiro",
              "duration_sec": 7500.0,
              "segments": [{"type": "ad", "start_sec": 1.0, "end_sec": 3.0, "text": "Hola."}],
              "identification": {
                "original_filename": "Chihiro_1080p.mkv",
                "canonical_title": "El viaje de Chihiro",
                "original_title": "Sen to Chihiro no Kamikakushi",
                "release_year": 2001,
                "media_type": "movie",
                "identification_status": "VERIFIED",
                "confidence": 0.96,
                "verification_method": "GOOGLE_SEARCH_GROUNDING"
              }
            }
        """.trimIndent()
        val modern = json.decodeFromString<OverlayManifest>(newJson)
        assertEquals("local_new_01", modern.videoId)
        assertEquals("El viaje de Chihiro", modern.identification?.canonicalTitle)
        assertEquals("VERIFIED", modern.identification?.identificationStatus)
        assertEquals(2001, modern.identification?.releaseYear)
        assertEquals("Chihiro_1080p.mkv", modern.identification?.originalFilename)
    }
}
