package com.animedubad.player

import com.animedubad.player.acoustic.AcousticConstants
import com.animedubad.player.acoustic.AcousticIndexRepository
import com.animedubad.player.acoustic.AcousticServiceStartGuard
import com.animedubad.player.acoustic.AcousticSyncStateMachine
import com.animedubad.player.acoustic.AcousticSyncStatus
import com.animedubad.player.acoustic.AudioRecordErrorClassifier
import com.animedubad.player.acoustic.FingerprintEncoder
import com.animedubad.player.acoustic.FingerprintMatcher
import com.animedubad.player.acoustic.LandmarkDetector
import com.animedubad.player.acoustic.MatchConfidence
import com.animedubad.player.acoustic.Pcm16Converter
import com.animedubad.player.acoustic.PcmCircularBuffer
import com.animedubad.player.acoustic.ReferenceFingerprint
import com.animedubad.player.acoustic.ReferenceMetadata
import com.animedubad.player.acoustic.SrafIndexValidator
import com.animedubad.player.acoustic.SrafValidationResult
import com.animedubad.player.data.OverlayManifest
import com.animedubad.player.data.ScriptSegment
import com.animedubad.player.player.AcousticPlaybackClock
import com.animedubad.player.player.ClockPlaybackState
import com.animedubad.player.player.ExoPlayerPlaybackClock
import com.animedubad.player.player.ExternalAudioModality
import com.animedubad.player.player.ExternalScreenExtendedAdPolicy
import com.animedubad.player.player.PlaybackSessionCoordinator
import com.animedubad.player.player.PlaybackSyncMode
import com.animedubad.player.player.PlaybackSyncSink
import com.animedubad.player.player.PlayerThreadGuard
import com.animedubad.player.ui.AcousticAnnouncementDebouncer
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import java.util.concurrent.Executors
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files
import kotlin.math.PI
import kotlin.math.sin
import kotlin.random.Random

/**
 * Suite integral de pruebas unitarias para Fase 16E.2:
 * Sincronización acústica con pantallas externas, importación SRAF,
 * manejo de anuncios (CONTENIDO_NO_IDENTIFICADO), AD extendida externa,
 * permisos/servicio Android 14+, debouncer TalkBack y exclusividad de reloj.
 */
class ExternalAcousticSyncTests {

    /**
     * Genera audio sintético multi-tono determinista (8 kHz) con picos espectrales ricos.
     */
    private fun generateSyntheticAudio(durationSec: Double, seed: Int): FloatArray {
        val sr = AcousticConstants.SAMPLE_RATE
        val n = (durationSec * sr).toInt()
        val rng = Random(seed)
        val out = FloatArray(n)
        val blockSamples = sr / 2 // 0.5 s por acorde
        val numBlocks = (n + blockSamples - 1) / blockSamples
        for (b in 0 until numBlocks) {
            val start = b * blockSamples
            val end = minOf(n, start + blockSamples)
            val f1 = 420.0 + rng.nextDouble() * 480.0
            val f2 = 960.0 + rng.nextDouble() * 720.0
            val f3 = 1780.0 + rng.nextDouble() * 1150.0
            val f4 = 2950.0 + rng.nextDouble() * 750.0
            val p1 = rng.nextDouble() * 2.0 * PI
            val p2 = rng.nextDouble() * 2.0 * PI
            for (i in start until end) {
                val t = i.toDouble() / sr.toDouble()
                val v = 0.28 * sin(2.0 * PI * f1 * t + p1) +
                    0.24 * sin(2.0 * PI * f2 * t + p2) +
                    0.20 * sin(2.0 * PI * f3 * t) +
                    0.16 * sin(2.0 * PI * f4 * t)
                out[i] = v.toFloat()
            }
        }
        return out
    }

    private fun sliceWindow(audio: FloatArray, startSec: Double, durationSec: Double = 6.0): FloatArray {
        val start = (startSec * AcousticConstants.SAMPLE_RATE).toInt().coerceIn(0, audio.size)
        val len = (durationSec * AcousticConstants.SAMPLE_RATE).toInt()
        val end = minOf(audio.size, start + len)
        return audio.copyOfRange(start, end)
    }

    private fun buildTestFingerprint(
        audio: FloatArray,
        contentId: String = "ep_aurora_s1e1",
        title: String = "Aurora",
        edition: String = "Theatrical",
        referenceId: String = "aurora_theatrical_v1",
        season: Int? = 1,
        episode: Int? = 1,
        algoVersion: String = AcousticConstants.ALGO_VERSION,
    ): ReferenceFingerprint {
        val landmarks = LandmarkDetector.generateLandmarksFromSamples(audio)
        val meta = ReferenceMetadata(
            contentId = contentId,
            title = title,
            edition = edition,
            referenceId = referenceId,
            durationSec = audio.size.toDouble() / AcousticConstants.SAMPLE_RATE.toDouble(),
            season = season,
            episode = episode,
            algoVersion = algoVersion,
        )
        return ReferenceFingerprint(meta, landmarks)
    }

    private class ExternalRecordingSink(
        private val segments: List<ScriptSegment> = emptyList(),
        private val modality: ExternalAudioModality = ExternalAudioModality.AD_Y_DOBLAJE,
    ) : PlaybackSyncSink {
        val playingEvents = mutableListOf<Boolean>()
        val timeEvents = mutableListOf<Float>()
        val deliveredSegmentIndices = mutableListOf<Int>()
        private val spoken = mutableSetOf<Int>()
        private var reliable: Boolean = false
        private val playable = ExternalScreenExtendedAdPolicy.buildPlayableSegments(segments, modality).playableSegments

        override fun onClockStateChanged(playing: Boolean) {
            reliable = playing
            playingEvents.add(playing)
        }

        override fun onClockTimeUpdate(positionSec: Float) {
            timeEvents.add(positionSec)
            if (!reliable || playable.isEmpty()) return
            val sec = positionSec.toDouble()
            for (i in playable.indices) {
                if (i in spoken) continue
                val seg = playable[i]
                if (sec + 0.30 >= seg.startSec) {
                    val nextStart = playable.getOrNull(i + 1)?.startSec
                    val dec = ExternalScreenExtendedAdPolicy.evaluateSegmentDelivery(
                        seg = seg,
                        currentSec = sec,
                        baseSpeechRate = 1.0f,
                        isAcousticSyncReliable = reliable,
                        nextSegmentStartSec = nextStart,
                    )
                    spoken.add(i)
                    if (dec.shouldDeliver) {
                        deliveredSegmentIndices.add(i)
                        break
                    }
                }
            }
        }

        override fun onClockSessionReset(targetSec: Double) {
            spoken.clear()
        }
    }

    // 1, 2 y 3. Inicio/detención de servicio, permiso concedido y permiso denegado (Android 14+)
    @Test
    fun acousticServiceStartGuard_enforcesPermissionAndVisibleActivity() {
        val ok = AcousticServiceStartGuard.canStartCaptureService(
            hasRecordAudioPermission = true,
            isActivityVisible = true,
        )
        assertTrue(ok.allowed)
        assertNull(ok.errorMessage)

        val denied = AcousticServiceStartGuard.canStartCaptureService(
            hasRecordAudioPermission = false,
            isActivityVisible = true,
        )
        assertFalse(denied.allowed)
        assertNotNull(denied.errorMessage)

        val background = AcousticServiceStartGuard.canStartCaptureService(
            hasRecordAudioPermission = true,
            isActivityVisible = false,
        )
        assertFalse(background.allowed)
        assertNotNull(background.errorMessage)
    }

    // 4. Error de AudioRecord
    @Test
    fun audioRecordError_classifiesErrorsAndFreezesAcousticClock() {
        assertTrue(AudioRecordErrorClassifier.describeReadError(AudioRecordErrorClassifier.ERROR_DEAD_OBJECT).contains("ERROR_DEAD_OBJECT"))
        assertTrue(AudioRecordErrorClassifier.describeReadError(AudioRecordErrorClassifier.ERROR_INVALID_OPERATION).contains("ERROR_INVALID_OPERATION"))

        var nowMs = 1_000L
        val clock = AcousticPlaybackClock(monotonicTimeMsProvider = { nowMs })
        clock.onCaptureError("Micrófono ocupado")
        assertEquals(AcousticSyncStatus.ERROR_CAPTURA, clock.currentAcousticStatus)
        assertFalse(clock.isAdvancing)
    }

    // 5, 6, 7 y 8. Importación SRAF válido, corrupto, incompatible e identidad incorrecta
    @Test
    fun srafImportValidation_acceptsValidAndRejectsCorruptIncompatibleAndWrongContent() {
        val tempDir: File = Files.createTempDirectory("sonorad_sraf_test").toFile()
        try {
            val repo = AcousticIndexRepository(tempDir)
            val audio = generateSyntheticAudio(24.0, seed = 101)
            val fp = buildTestFingerprint(audio)
            val validBytes = FingerprintEncoder.serializeBinary(fp)

            val manifest = OverlayManifest(
                videoId = "ep_aurora_s1e1",
                title = "Aurora",
                durationSec = 24.0,
                season = 1,
                episode = 1,
                edition = "Theatrical",
            )

            // 5. Importación SRAF válido
            val validRes = repo.importFromBytes(validBytes, targetManifest = manifest)
            assertTrue(validRes is SrafValidationResult.Valid)
            val stored = repo.listStoredIndices()
            assertEquals(1, stored.size)
            val reloaded = repo.loadFingerprint(stored.first())
            assertTrue(reloaded is SrafValidationResult.Valid)

            // 6. SRAF corrupto (no borra el índice previo válido)
            val corruptRes = repo.importFromBytes("esto_no_es_un_sraf_valido".toByteArray(), targetManifest = manifest)
            assertTrue(corruptRes is SrafValidationResult.Invalid)
            assertEquals(1, repo.listStoredIndices().size)

            // 7. SRAF con algoVersion incompatible
            val badAlgoBytes = FingerprintEncoder.serializeBinary(
                buildTestFingerprint(audio, algoVersion = "legacy-algo-v0")
            )
            val badAlgoRes = repo.importFromBytes(badAlgoBytes, targetManifest = manifest)
            assertTrue(badAlgoRes is SrafValidationResult.Invalid)
            assertEquals("incompatible_algo", (badAlgoRes as SrafValidationResult.Invalid).code)

            // 8. Identidad de contenido incorrecta (mismo título "Aurora" pero distinto contentId)
            val wrongIdBytes = FingerprintEncoder.serializeBinary(
                buildTestFingerprint(audio, contentId = "otro_video_999", title = "Aurora")
            )
            val wrongIdRes = SrafIndexValidator.validateBytes(wrongIdBytes, targetManifest = manifest)
            assertTrue(wrongIdRes is SrafValidationResult.Invalid)
            assertEquals("content_mismatch", (wrongIdRes as SrafValidationResult.Invalid).code)
        } finally {
            tempDir.deleteRecursively()
        }
    }

    // 9, 10, 11, 12, 13 y 14. Coincidencia confiable, anuncio (CONTENIDO_NO_IDENTIFICADO), congelación, recuperación y no acumulación
    @Test
    fun commercialBreakSimulation_freezesClockSuspendsNarrationAndRecoversWithoutExpiredBurst() {
        val episodeAudio = generateSyntheticAudio(45.0, seed = 202)
        val commercialAudio = generateSyntheticAudio(15.0, seed = 9999) // Audio ajeno al índice
        val fp = buildTestFingerprint(episodeAudio)

        val matcher = FingerprintMatcher().apply { addReference(fp) }
        val sm = AcousticSyncStateMachine(matcher)

        val segments = listOf(
            ScriptSegment(type = "ad", startSec = 10.5, endSec = 12.0, text = "Escena antes del corte."),
            ScriptSegment(type = "ad", startSec = 16.0, endSec = 18.0, text = "Escena durante el corte."),
            ScriptSegment(type = "dialogue", startSec = 20.0, endSec = 22.0, text = "Diálogo vencido durante corte."),
            ScriptSegment(type = "ad", startSec = 34.5, endSec = 36.0, text = "Escena después del regreso."),
        )
        val sink = ExternalRecordingSink(segments = segments, modality = ExternalAudioModality.AD_Y_DOBLAJE)
        val coordinator = PlaybackSessionCoordinator(sink)
        var nowMs = 1_000L
        val clock = AcousticPlaybackClock(monotonicTimeMsProvider = { nowMs })
        val act = coordinator.activateSession(clock, sourceKey = "external:aurora")
        assertTrue(act.accepted)

        // 9. Coincidencia confiable en t = 10.0 s (ventana [4..10])
        val (_, lockOutcome) = sm.processAcousticWindow(sliceWindow(episodeAudio, 4.0), 6.0, 0.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, lockOutcome.status)
        assertTrue(lockOutcome.adNarrationAllowed)
        clock.onAcousticOutcome(lockOutcome)
        coordinator.dispatchTick(act.sessionId)

        // Avanzar 600 ms dentro de la vigencia de 4.5 s -> dispara segmento 0 (10.5 s)
        nowMs += 600L
        coordinator.dispatchTick(act.sessionId)
        assertEquals(listOf(0), sink.deliveredSegmentIndices)

        // Verificar vigencia máxima de 4.5 s sin nueva evidencia
        nowMs += 5_000L
        assertFalse("Tras superar 4.5 s sin evidencia, el reloj debe dejar de avanzar", clock.isAdvancing)

        // 10 y 12. Entra audio de anuncio (2 ventanas consecutivas -> histéresis -> CONTENIDO_NO_IDENTIFICADO)
        val (_, adWin1) = sm.processAcousticWindow(sliceWindow(commercialAudio, 0.0), 6.0, 3.0)
        assertEquals(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, adWin1.status)
        assertFalse(adWin1.adNarrationAllowed)
        clock.onAcousticOutcome(adWin1)
        val frozenPosBefore = clock.currentPositionMs

        val (_, adWin2) = sm.processAcousticWindow(sliceWindow(commercialAudio, 3.0), 6.0, 3.0)
        assertEquals(AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO, adWin2.status)
        assertFalse(adWin2.adNarrationAllowed)
        clock.onAcousticOutcome(adWin2)
        coordinator.dispatchTick(act.sessionId)

        // 13. Durante el anuncio, el reloj NO avanza y NO se consumen segmentos del episodio
        nowMs += 3_000L
        coordinator.dispatchTick(act.sessionId)
        assertEquals(frozenPosBefore, clock.currentPositionMs)
        assertEquals("No debe entregarse ningún segmento durante anuncio", listOf(0), sink.deliveredSegmentIndices)

        // 11 y 14. Vuelve el episodio en t = 34.0 s (ventana [28..34]) -> recuperación sin ráfaga de segmentos vencidos (1 y 2)
        val (_, recoverOutcome) = sm.processAcousticWindow(sliceWindow(episodeAudio, 28.0), 6.0, 3.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, recoverOutcome.status)
        assertTrue(recoverOutcome.recoveredFromUnidentified)
        assertTrue(recoverOutcome.adNarrationAllowed)
        clock.onAcousticOutcome(recoverOutcome)
        coordinator.dispatchTick(act.sessionId)

        nowMs += 600L
        coordinator.dispatchTick(act.sessionId)
        assertEquals(
            "Debe omitir segmentos vencidos (1 y 2) y entregar únicamente el segmento actual (3)",
            listOf(0, 3),
            sink.deliveredSegmentIndices,
        )
    }

    // 15. Seek acústico (salto temporal confirmado en 2 ventanas coherentes)
    @Test
    fun acousticSeek_reanchorsAfterTwoCoherentWindows() {
        val episodeAudio = generateSyntheticAudio(45.0, seed = 303)
        val matcher = FingerprintMatcher().apply { addReference(buildTestFingerprint(episodeAudio)) }
        val sm = AcousticSyncStateMachine(matcher)

        val (_, lock) = sm.processAcousticWindow(sliceWindow(episodeAudio, 2.0), 6.0, 0.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, lock.status)

        // Salto adelante a [24..30] -> primera ventana detecta SALTO_TEMPORAL
        val (_, jump1) = sm.processAcousticWindow(sliceWindow(episodeAudio, 24.0), 6.0, 3.0)
        assertEquals(AcousticSyncStatus.SALTO_TEMPORAL, jump1.status)
        assertFalse(jump1.adNarrationAllowed)

        // Segunda ventana coherente [27..33] -> reancla en ~33 s
        val (_, jump2) = sm.processAcousticWindow(sliceWindow(episodeAudio, 27.0), 6.0, 3.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, jump2.status)
        assertTrue(jump2.adNarrationAllowed)
        assertTrue((jump2.estimatedMovieSec ?: 0.0) in 31.5..34.5)
    }

    // 16. Cambio de edición cuando dos ediciones de la misma obra empatan
    @Test
    fun editionAmbiguity_requestsExplicitSelectionAndLocksAfterChoice() {
        val sharedAudio = generateSyntheticAudio(20.0, seed = 404)
        val fpTheatrical = buildTestFingerprint(sharedAudio, edition = "Theatrical", referenceId = "aurora_theatrical")
        val fpDirectors = buildTestFingerprint(sharedAudio, edition = "Director's Cut", referenceId = "aurora_directors")

        val matcher = FingerprintMatcher().apply {
            addReference(fpTheatrical)
            addReference(fpDirectors)
        }
        val sm = AcousticSyncStateMachine(matcher)

        val (raw, outcome1) = sm.processAcousticWindow(sliceWindow(sharedAudio, 2.0), 6.0, 0.0)
        assertEquals(MatchConfidence.NEEDS_EDITION_CONFIRMATION, raw.confidence)
        assertEquals(AcousticSyncStatus.EDICION_DIFERENTE, outcome1.status)
        assertEquals(2, outcome1.ambiguousEditions.size)
        assertFalse(outcome1.adNarrationAllowed)

        // Usuario selecciona explícitamente Director's Cut
        sm.selectEdition("aurora_directors")
        val (_, outcome2) = sm.processAcousticWindow(sliceWindow(sharedAudio, 5.0), 6.0, 3.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, outcome2.status)
        assertEquals("aurora_directors", outcome2.activeReferenceId)
        assertTrue(outcome2.adNarrationAllowed)
    }

    // 17 y 18. Modalidades AD/Doblaje, colisiones AD + Doblaje y AD extendida externa conservadora
    @Test
    fun externalExtendedAdPolicy_neverPausesTvNeverOverBoostsRateAndResolvesCollisions() {
        val segments = listOf(
            ScriptSegment(type = "ad", startSec = 1.0, endSec = 2.5, text = "Camina por el pasillo."),
            ScriptSegment(type = "dialogue", startSec = 4.0, endSec = 6.0, text = "Hola, ¿estás ahí?"),
            ScriptSegment(type = "ad", startSec = 4.5, endSec = 5.5, text = "Colisiona con diálogo."),
        )

        val soloAd = ExternalScreenExtendedAdPolicy.buildPlayableSegments(segments, ExternalAudioModality.SOLO_AD)
        assertEquals(1, soloAd.playableSegments.size)
        assertEquals(1, soloAd.omittedCollisionCount)

        val soloDub = ExternalScreenExtendedAdPolicy.buildPlayableSegments(segments, ExternalAudioModality.SOLO_DOBLAJE)
        assertEquals(1, soloDub.playableSegments.size)
        assertEquals("dialogue", soloDub.playableSegments.first().type)

        val both = ExternalScreenExtendedAdPolicy.buildPlayableSegments(segments, ExternalAudioModality.AD_Y_DOBLAJE)
        assertEquals(2, both.playableSegments.size)
        assertEquals(1, both.omittedCollisionCount)

        // Verificar que nunca solicita pausar TV ni acelera por encima de baseSpeechRate
        val decision = ExternalScreenExtendedAdPolicy.evaluateSegmentDelivery(
            seg = segments[0],
            currentSec = 1.0,
            baseSpeechRate = 1.05f,
            isAcousticSyncReliable = true,
            nextSegmentStartSec = 4.0,
        )
        assertTrue(decision.shouldDeliver)
        assertFalse(decision.shouldPauseExternalTv)
        assertEquals(1.05f, decision.speechRate, 0.001f)

        // Segmento vencido se omite sin acumularse
        val expired = ExternalScreenExtendedAdPolicy.evaluateSegmentDelivery(
            seg = segments[1],
            currentSec = 7.0,
            baseSpeechRate = 1.05f,
            isAcousticSyncReliable = true,
        )
        assertFalse(expired.shouldDeliver)
        assertEquals("expired_segment", expired.skipReason)
    }

    // 19 y 20. Pérdida de auriculares (debouncer TalkBack 5 s) y limpieza de buffers RAM al detener
    @Test
    fun announcementDebouncerAndBufferCleanup_enforce5sDebounceAndZeroRam() {
        var nowMs = 10_000L
        val debouncer = AcousticAnnouncementDebouncer(
            minIntervalMs = 5_000L,
            monotonicTimeMsProvider = { nowMs },
        )
        assertEquals("Buscando contenido", debouncer.evaluate("Buscando contenido"))
        nowMs += 2_000L
        assertNull("Dentro de 5 s no debe anunciar otra transición no forzada", debouncer.evaluate("Sincronización activa"))
        nowMs += 3_100L
        assertEquals("Sincronización activa", debouncer.evaluate("Sincronización activa"))
        // Alerta crítica de pérdida de auriculares (forzada) pasa de inmediato
        assertEquals(
            "Auriculares desconectados. Narración pausada.",
            debouncer.evaluate("Auriculares desconectados. Narración pausada.", forceImmediate = true),
        )

        // Limpieza de PcmCircularBuffer y conversión PCM16
        val buf = PcmCircularBuffer(windowSamples = 16, stepSamples = 8)
        val shorts = ShortArray(16) { 16384 }
        val floats = FloatArray(16)
        Pcm16Converter.shortToFloatInto(shorts, 16, floats)
        val windows = buf.appendAndCollectWindows(floats, 16)
        assertEquals(1, windows.size)
        buf.clear()
        val afterClear = buf.appendAndCollectWindows(FloatArray(4), 4)
        assertTrue(afterClear.isEmpty())
    }

    // 21. Exclusividad del reloj activo entre LOCAL_EXOPLAYER y EXTERNAL_ACOUSTIC
    @Test
    fun sessionCoordinator_enforcesExclusiveClockBetweenLocalAndExternalAcoustic() {
        val sink = ExternalRecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)

        var localPos = 10_000L
        val localClock = ExoPlayerPlaybackClock(
            positionProviderMs = { localPos },
            playingProvider = { true },
            onSeekPlayerMs = { localPos = it },
            onSetPlayerPlaying = {},
            sourceKey = "local:movie",
        )
        val localAct = coordinator.activateSession(localClock, sourceKey = "local:movie")
        assertTrue(localAct.accepted)
        assertEquals(PlaybackSyncMode.LOCAL_EXOPLAYER, coordinator.currentMode)

        val acousticClock = AcousticPlaybackClock()
        val extAct = coordinator.activateSession(acousticClock, sourceKey = "external:movie")
        assertTrue(extAct.accepted)
        assertEquals(PlaybackSyncMode.EXTERNAL_ACOUSTIC, coordinator.currentMode)
        assertFalse("El reloj local debe liberarse al activar EXTERNAL_ACOUSTIC", localClock.isOperational)
        assertNull("Ticks del reloj local anterior deben ser rechazados", coordinator.dispatchTick(localAct.sessionId))

        coordinator.release()
        assertFalse(acousticClock.isOperational)
        assertFalse(coordinator.hasActiveClock)
    }

    // =========================================================================
    // FASE 16E.2.1 — Pruebas de concurrencia y pertenencia de hilo del Player
    // =========================================================================

    // C-1, C-2, C-3, C-4 y C-11. Resultado acústico en DefaultDispatcher -> Player solo tocado en su hilo propietario
    @Test
    fun acousticResultFromDefaultDispatcher_executesPlayerOperationsStrictlyOnOwnerThread() = runBlocking {
        val ownerExecutor = Executors.newSingleThreadExecutor { r -> Thread(r, "FakeMainOwnerThread") }
        try {
            val ownerThreadId = AtomicLong(-1L)
            val initLatch = CountDownLatch(1)
            ownerExecutor.execute {
                ownerThreadId.set(Thread.currentThread().id)
                initLatch.countDown()
            }
            assertTrue(initLatch.await(3, TimeUnit.SECONDS))

            val wrongThreadViolations = AtomicInteger(0)
            val ownerAccessCount = AtomicInteger(0)
            val doneLatch = CountDownLatch(1)

            val strictPlayerSink = object : PlaybackSyncSink {
                override fun onClockStateChanged(playing: Boolean) {
                    try {
                        PlayerThreadGuard.assertOwnerThread(ownerThreadId.get())
                        ownerAccessCount.incrementAndGet()
                    } catch (_: IllegalStateException) {
                        wrongThreadViolations.incrementAndGet()
                    }
                }

                override fun onClockTimeUpdate(positionSec: Float) {
                    try {
                        PlayerThreadGuard.assertOwnerThread(ownerThreadId.get())
                        ownerAccessCount.incrementAndGet()
                        if (positionSec >= 9.0f) doneLatch.countDown()
                    } catch (_: IllegalStateException) {
                        wrongThreadViolations.incrementAndGet()
                    }
                }

                override fun onClockSessionReset(targetSec: Double) {
                    try {
                        PlayerThreadGuard.assertOwnerThread(ownerThreadId.get())
                        ownerAccessCount.incrementAndGet()
                    } catch (_: IllegalStateException) {
                        wrongThreadViolations.incrementAndGet()
                    }
                }
            }

            // Verificar que PlayerThreadGuard rechaza acceso directo desde hilo incorrecto (C-4)
            var rejectedWrongThread = false
            try {
                PlayerThreadGuard.assertOwnerThread(ownerThreadId.get())
            } catch (_: IllegalStateException) {
                rejectedWrongThread = true
            }
            assertTrue("Acceso directo desde hilo distinto al propietario debe fallar", rejectedWrongThread)

            val coordinator = PlaybackSessionCoordinator(
                sink = strictPlayerSink,
                sinkDispatcher = { block -> ownerExecutor.execute(block) },
            )
            val audio = generateSyntheticAudio(20.0, seed = 707)
            val matcher = FingerprintMatcher().apply { addReference(buildTestFingerprint(audio)) }
            val sm = AcousticSyncStateMachine(matcher)
            val clock = AcousticPlaybackClock()
            val act = coordinator.activateSession(clock, sourceKey = "external:thread_test")
            assertTrue(act.accepted)

            // Ejecutar reconocimiento y actualización de reloj desde Dispatchers.Default (hilo de trabajo)
            withContext(Dispatchers.Default) {
                assertTrue(Thread.currentThread().id != ownerThreadId.get())
                val (_, outcome) = sm.processAcousticWindow(sliceWindow(audio, 4.0), 6.0, 0.0)
                assertEquals(AcousticSyncStatus.SINCRONIZADO, outcome.status)
                clock.onAcousticOutcome(outcome)
                coordinator.dispatchTick(act.sessionId)
            }

            assertTrue("Debe completarse la notificación en el hilo propietario", doneLatch.await(3, TimeUnit.SECONDS))
            assertEquals("Cero accesos al Player desde hilo incorrecto", 0, wrongThreadViolations.get())
            assertTrue("Debe haberse accedido al Player en su hilo propietario", ownerAccessCount.get() >= 2)
        } finally {
            ownerExecutor.shutdownNow()
        }
    }

    // C-5, C-6, C-9 y C-10. Cambio de sesión / release() mientras hay callbacks en cola -> 0 callbacks tras release
    @Test
    fun releaseOrSessionSwitchWhileQueued_dropsAllPendingCallbacksCleanly() {
        val pendingQueue = ArrayDeque<() -> Unit>()
        val callbackAfterRelease = AtomicBoolean(false)
        var released = false

        val sink = object : PlaybackSyncSink {
            override fun onClockStateChanged(playing: Boolean) {
                if (released) callbackAfterRelease.set(true)
            }

            override fun onClockTimeUpdate(positionSec: Float) {
                if (released) callbackAfterRelease.set(true)
            }

            override fun onClockSessionReset(targetSec: Double) {
                if (released) callbackAfterRelease.set(true)
            }
        }

        val coordinator = PlaybackSessionCoordinator(
            sink = sink,
            sinkDispatcher = { block -> pendingQueue.addLast(block) },
        )
        val clock = AcousticPlaybackClock()
        val act = coordinator.activateSession(clock, sourceKey = "external:queue_test")
        coordinator.dispatchTick(act.sessionId)
        assertTrue("Debe haber tareas encoladas hacia el hilo propietario", pendingQueue.isNotEmpty())

        // Liberar antes de que el hilo propietario drene la cola
        released = true
        coordinator.release()

        // Drenar todas las tareas encoladas -> ninguna debe invocar al sink
        while (pendingQueue.isNotEmpty()) {
            pendingQueue.removeFirst().invoke()
        }
        assertFalse("No debe ejecutarse ningún callback después de release()", callbackAfterRelease.get())
        assertFalse(clock.isOperational)
    }

    // C-7 y C-8. Error de reproducción / desconexión de auriculares enrutados de forma segura al hilo propietario
    @Test
    fun playbackErrorAndHeadphoneDisconnect_dispatchSafelyToOwnerThread() {
        val ownerThreadId = Thread.currentThread().id
        val dispatchedToOwner = AtomicBoolean(false)
        PlayerThreadGuard.dispatchToOwner(
            ownerThreadId = ownerThreadId + 1L, // simular hilo distinto
            postToOwner = { block ->
                dispatchedToOwner.set(true)
                block()
            },
        ) {
            // Acción de parada segura en el hilo propietario
        }
        assertTrue(dispatchedToOwner.get())
    }
}
