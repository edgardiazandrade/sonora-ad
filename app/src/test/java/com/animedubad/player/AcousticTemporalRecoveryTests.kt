package com.animedubad.player

import com.animedubad.player.acoustic.AcousticSyncStateMachine
import com.animedubad.player.acoustic.AcousticSyncStatus
import com.animedubad.player.acoustic.ExternalConfirmationState
import com.animedubad.player.acoustic.ExternalTtsContinuityEvaluator
import com.animedubad.player.acoustic.ExternalUtteranceTracker
import com.animedubad.player.acoustic.FingerprintMatcher
import com.animedubad.player.acoustic.JumpDirection
import com.animedubad.player.acoustic.MatchCandidate
import com.animedubad.player.acoustic.MatchConfidence
import com.animedubad.player.acoustic.RecognitionResult
import com.animedubad.player.acoustic.ReferenceMetadata
import com.animedubad.player.acoustic.SignalQuality
import com.animedubad.player.data.ScriptSegment
import com.animedubad.player.player.AcousticPlaybackClock
import com.animedubad.player.player.ExternalAudioModality
import com.animedubad.player.player.ExternalScreenExtendedAdPolicy
import com.animedubad.player.player.PlaybackSessionCoordinator
import com.animedubad.player.player.PlaybackSyncSink
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Suite determinista de Fase 16E.2.4 (20 pruebas obligatorias, reloj inyectable, 0 sleeps):
 * Verifica la separación estricta entre tiempo monotónico, tiempo de reproducción estimado
 * y posición acústica reconocida, eliminando falsos SALTO_TEMPORAL tras microcaídas/pausas
 * sin debilitar los umbrales ni la detección de seeks reales.
 */
class AcousticTemporalRecoveryTests {

    private val metaMain = ReferenceMetadata(
        contentId = "KJsTVZJwRMY",
        title = "Dimash Ep 1",
        edition = "YouTube Original",
        referenceId = "ref_main_v1",
        durationSec = 1034.0,
    )

    private val metaOtherEdition = ReferenceMetadata(
        contentId = "KJsTVZJwRMY",
        title = "Dimash Ep 1",
        edition = "Director's Cut",
        referenceId = "ref_directors_v1",
        durationSec = 1120.0,
    )

    private val metaOtherContent = ReferenceMetadata(
        contentId = "other_movie_999",
        title = "Otra Película",
        edition = "Estándar",
        referenceId = "ref_other_movie",
        durationSec = 5400.0,
    )

    private fun confirmedResult(posSec: Double, meta: ReferenceMetadata = metaMain) = RecognitionResult(
        confidence = MatchConfidence.CONFIRMED,
        bestMatch = MatchCandidate(meta.referenceId, meta, alignedVotes = 60, estimatedPosSec = posSec, confidenceRatio = 3.5),
        runnerUp = null,
        ambiguousEditions = emptyList(),
        reason = "confirmed",
        queryLandmarks = 180,
        signalQuality = SignalQuality(rms = 0.05, flatness = 0.3),
    )

    private fun probableResult(posSec: Double, meta: ReferenceMetadata = metaMain) = RecognitionResult(
        confidence = MatchConfidence.PROBABLE,
        bestMatch = MatchCandidate(meta.referenceId, meta, alignedVotes = 28, estimatedPosSec = posSec, confidenceRatio = 1.4),
        runnerUp = null,
        ambiguousEditions = emptyList(),
        reason = "probable",
        queryLandmarks = 140,
        signalQuality = SignalQuality(rms = 0.04, flatness = 0.4),
    )

    private fun insufficientAudioResult() = RecognitionResult(
        confidence = MatchConfidence.INSUFFICIENT,
        bestMatch = null,
        runnerUp = null,
        ambiguousEditions = emptyList(),
        reason = "insufficient_with_energy",
        queryLandmarks = 30,
        signalQuality = SignalQuality(rms = 0.04, flatness = 0.5),
    )

    private fun silenceResult() = RecognitionResult(
        confidence = MatchConfidence.INSUFFICIENT,
        bestMatch = null,
        runnerUp = null,
        ambiguousEditions = emptyList(),
        reason = "silence",
        queryLandmarks = 0,
        signalQuality = SignalQuality(rms = 0.0002, flatness = 0.9),
    )

    // PRUEBA 1: SINCRONIZACION_CONFIRMADA -> 1 ventana COINCIDENCIA_INSUFICIENTE -> CONFIRMED mismo lockedRefId
    @Test
    fun p01_singleInsufficientWindowThenConfirmedSameRef_recoversWithoutFalseJump() {
        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })

        val lock = sm.processRecognitionResult(confirmedResult(60.0), 0.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, lock.status)

        nowMs += 3_000L
        val dip = sm.processRecognitionResult(insufficientAudioResult(), 3.0)
        assertEquals(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, dip.status)
        assertFalse(dip.adNarrationAllowed)

        nowMs += 3_000L
        val rec = sm.processRecognitionResult(confirmedResult(66.0), 3.0)
        assertEquals("No debe generar falso SALTO_TEMPORAL", AcousticSyncStatus.SINCRONIZADO, rec.status)
        assertTrue(rec.adNarrationAllowed)
        assertTrue(rec.recoveredFromInterruption)
        assertEquals(66.0, rec.estimatedMovieSec!!, 0.01)
    }

    // PRUEBA 2: Microcaída con 1 ventana perdida y contenido avanzando 3 s -> prevalece posición acústica
    @Test
    fun p02_microOutageWithContentAdvancing3s_acousticPositionPrevailsOverArtificialDrift() {
        var nowMs = 5_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        sm.processRecognitionResult(confirmedResult(100.0), 0.0)

        nowMs += 3_000L
        sm.processRecognitionResult(insufficientAudioResult(), 3.0)

        nowMs += 3_000L
        val rec = sm.processRecognitionResult(confirmedResult(106.2), 3.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, rec.status)
        assertEquals(106.2, rec.estimatedMovieSec!!, 0.01)
        assertEquals(6.0, rec.monotonicElapsedSecSinceAnchor!!, 0.01)
    }

    // PRUEBA 3: Microcaída con varias ventanas sin coincidencia -> no asumir cuánto avanzó la TV
    @Test
    fun p03_multipleMissedWindows_doesNotAdvanceEstimatedMovieSecDuringLoss() {
        var nowMs = 10_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        sm.processRecognitionResult(confirmedResult(50.0), 0.0)

        repeat(4) {
            nowMs += 3_000L
            val miss = sm.processRecognitionResult(insufficientAudioResult(), 3.0)
            assertFalse(miss.adNarrationAllowed)
            assertEquals("No debe avanzar posición estimada sin evidencia", 50.0, sm.estimatedMovieSec!!, 0.01)
        }
        assertEquals(AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO, sm.status)
    }

    // PRUEBA 4: PAUSA_CONFIRMADA -> tiempo monotónico avanza 30 s -> CONFIRMED mismo lockedRefId
    @Test
    fun p04_confirmedPause30sMonotonicElapsed_doesNotAdd30sToMoviePosition() {
        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        sm.processRecognitionResult(confirmedResult(120.0), 0.0)

        nowMs += 3_000L
        assertEquals(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, sm.processRecognitionResult(silenceResult(), 3.0).status)
        nowMs += 3_000L
        assertEquals(AcousticSyncStatus.SILENCIO_PROBABLE, sm.processRecognitionResult(silenceResult(), 3.0).status)

        // Transcurren 30 segundos en pausa real
        nowMs += 30_000L
        assertEquals(120.0, sm.estimatedMovieSec!!, 0.01)

        // Usuario quita pausa en TV en 126.0 s -> recupera directamente sin sumar 30 s ni falso salto
        val rec = sm.processRecognitionResult(confirmedResult(126.0), 3.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, rec.status)
        assertTrue(rec.adNarrationAllowed)
        assertEquals(126.0, rec.estimatedMovieSec!!, 0.01)
        assertEquals(36.0, rec.monotonicElapsedSecSinceAnchor!!, 0.01)
    }

    // PRUEBA 5: Silencio dentro de una escena -> recuperación CONFIRMED sin salto artificial
    @Test
    fun p05_inSceneSilence_recoversCleanlyWithoutArtificialJump() {
        var nowMs = 2_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        sm.processRecognitionResult(confirmedResult(40.0), 0.0)

        nowMs += 3_000L
        assertEquals(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, sm.processRecognitionResult(silenceResult(), 3.0).status)
        assertEquals(40.0, sm.estimatedMovieSec!!, 0.01)

        nowMs += 3_000L
        val rec = sm.processRecognitionResult(confirmedResult(46.0), 3.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, rec.status)
        assertEquals(46.0, rec.estimatedMovieSec!!, 0.01)
    }

    // PRUEBA 6: Contenido no identificado -> CONFIRMED mismo lockedRefId
    @Test
    fun p06_unidentifiedContentThenConfirmedSameRef_recoversFromAcousticPosition() {
        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        sm.processRecognitionResult(confirmedResult(80.0), 0.0)

        nowMs += 3_000L
        sm.processRecognitionResult(insufficientAudioResult(), 3.0)
        nowMs += 3_000L
        val unid = sm.processRecognitionResult(insufficientAudioResult(), 3.0)
        assertEquals(AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO, unid.status)

        nowMs += 15_000L
        val rec = sm.processRecognitionResult(confirmedResult(85.0), 3.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, rec.status)
        assertTrue(rec.recoveredFromUnidentified)
        assertEquals(85.0, rec.estimatedMovieSec!!, 0.01)
    }

    // PRUEBA 7: Contenido no identificado -> PROBABLE mismo lockedRefId -> NO recuperar anticipadamente
    @Test
    fun p07_unidentifiedContentThenProbable_doesNotRecoverPrematurely() {
        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        sm.processRecognitionResult(confirmedResult(80.0), 0.0)

        nowMs += 3_000L
        sm.processRecognitionResult(insufficientAudioResult(), 3.0)
        nowMs += 3_000L
        assertEquals(AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO, sm.processRecognitionResult(insufficientAudioResult(), 3.0).status)

        nowMs += 3_000L
        val prob = sm.processRecognitionResult(probableResult(86.0), 3.0)
        assertEquals(AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO, prob.status)
        assertFalse("PROBABLE no debe recuperar anticipadamente", prob.adNarrationAllowed)
    }

    // PRUEBA 8: Seek real hacia adelante superior a 1.5 s
    @Test
    fun p08_realSeekForwardOver1500ms_stillDetectedAndRequiresSecondCoherentWindow() {
        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        sm.processRecognitionResult(confirmedResult(50.0), 0.0)

        nowMs += 3_000L
        val jump = sm.processRecognitionResult(confirmedResult(150.0), 3.0)
        assertEquals(AcousticSyncStatus.SALTO_TEMPORAL, jump.status)
        assertFalse(jump.adNarrationAllowed)
        assertTrue("Drift positivo indica seek adelante", jump.driftSec > 1.5)

        val eval = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.SINCRONIZACION_CONFIRMADA,
            outcome = jump,
            isClockAnchorValid = false,
            hasActiveUtterance = true,
        )
        assertEquals(JumpDirection.FORWARD, eval.jumpDirection)

        nowMs += 3_000L
        val confirm = sm.processRecognitionResult(confirmedResult(153.0), 3.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, confirm.status)
        assertEquals(153.0, confirm.estimatedMovieSec!!, 0.01)
    }

    // PRUEBA 9: Seek real hacia atrás superior a 1.5 s
    @Test
    fun p09_realSeekBackwardOver1500ms_stillDetectedWithBackwardDirection() {
        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        sm.processRecognitionResult(confirmedResult(200.0), 0.0)

        nowMs += 3_000L
        val jump = sm.processRecognitionResult(confirmedResult(80.0), 3.0)
        assertEquals(AcousticSyncStatus.SALTO_TEMPORAL, jump.status)
        assertTrue("Drift negativo indica seek atrás", jump.driftSec < -1.5)

        val eval = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.SINCRONIZACION_CONFIRMADA,
            outcome = jump,
            isClockAnchorValid = false,
            hasActiveUtterance = true,
        )
        assertEquals(JumpDirection.BACKWARD, eval.jumpDirection)

        nowMs += 3_000L
        val confirm = sm.processRecognitionResult(confirmedResult(83.0), 3.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, confirm.status)
        assertEquals(83.0, confirm.estimatedMovieSec!!, 0.01)
    }

    // PRUEBA 10: Cambio de lockedRefId -> NO aceptar recuperación automática
    @Test
    fun p10_differentLockedRefId_neverAutoRecoversToOtherContent() {
        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        sm.processRecognitionResult(confirmedResult(60.0, metaMain), 0.0)

        nowMs += 3_000L
        sm.processRecognitionResult(insufficientAudioResult(), 3.0)

        nowMs += 3_000L
        val other = sm.processRecognitionResult(confirmedResult(400.0, metaOtherContent), 3.0)
        assertEquals(AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO, other.status)
        assertFalse(other.adNarrationAllowed)
        assertEquals(metaMain.referenceId, sm.lockedRefId)
    }

    // PRUEBA 11: EDICION_DIFERENTE -> mantiene selección explícita
    @Test
    fun p11_differentEditionOfSameWork_requiresExplicitSelection() {
        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        sm.processRecognitionResult(confirmedResult(60.0, metaMain), 0.0)

        nowMs += 3_000L
        val diffEd = sm.processRecognitionResult(confirmedResult(65.0, metaOtherEdition), 3.0)
        assertEquals(AcousticSyncStatus.EDICION_DIFERENTE, diffEd.status)
        assertFalse(diffEd.adNarrationAllowed)
        assertEquals(metaMain.referenceId, sm.lockedRefId)
    }

    // PRUEBA 12 y 13: Recuperación con segmentos vencidos (omitidos) y segmento vigente (evaluado de inmediato sin esperar 200 ms)
    @Test
    fun p12_p13_recoverySkipsExpiredAndImmediatelyEvaluatesEligibleSegment() {
        val segments = listOf(
            ScriptSegment(type = "ad", startSec = 10.0, endSec = 12.0, text = "Segmento vencido."),
            ScriptSegment(type = "ad", startSec = 66.1, endSec = 68.0, text = "Segmento vigente inmediato."),
        )
        val delivered = mutableListOf<Int>()
        var reliable = false
        val sink = object : PlaybackSyncSink {
            override fun onClockStateChanged(playing: Boolean) {
                reliable = playing
            }

            override fun onClockTimeUpdate(positionSec: Float) {
                if (!reliable) return
                segments.forEachIndexed { idx, seg ->
                    if (positionSec + 0.30 >= seg.startSec) {
                        val dec = ExternalScreenExtendedAdPolicy.evaluateSegmentDelivery(seg, positionSec.toDouble(), 1.0f, true)
                        if (dec.shouldDeliver) delivered.add(idx)
                    }
                }
            }

            override fun onClockSessionReset(targetSec: Double) = Unit
        }

        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        val clock = AcousticPlaybackClock(monotonicTimeMsProvider = { nowMs })
        val coordinator = PlaybackSessionCoordinator(sink)
        val act = coordinator.activateSession(clock, sourceKey = "external:p12_13")

        sm.processRecognitionResult(confirmedResult(60.0), 0.0)
        nowMs += 3_000L
        clock.onAcousticOutcome(sm.processRecognitionResult(insufficientAudioResult(), 3.0))
        nowMs += 3_000L
        val rec = sm.processRecognitionResult(confirmedResult(66.0), 3.0)
        clock.onAcousticOutcome(rec)
        // Evaluación inmediata en el mismo frame (sin esperar bucle 200 ms)
        coordinator.dispatchTick(act.sessionId)

        assertEquals("Solo debe entregarse el segmento vigente (1), omitiendo el vencido (0)", listOf(1), delivered)
    }

    // PRUEBA 14: Recuperación durante una utterance anterior -> política 16E.2.2 sin duplicados ni callbacks obsoletos
    @Test
    fun p14_recoveryDuringActiveUtterance_preservesContinuityWithoutDuplicates() {
        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        val tracker = ExternalUtteranceTracker(monotonicTimeMsProvider = { nowMs })

        sm.processRecognitionResult(confirmedResult(60.0), 0.0)
        val u0 = tracker.prepareUtterance(0, 3.0)
        tracker.onSpeakDispatchResult(u0, true)

        nowMs += 3_000L
        val dip = sm.processRecognitionResult(insufficientAudioResult(), 3.0)
        val dipDecision = ExternalTtsContinuityEvaluator.evaluate(
            ExternalConfirmationState.SINCRONIZACION_CONFIRMADA,
            dip,
            isClockAnchorValid = true,
            hasActiveUtterance = tracker.hasActiveUtterance,
        )
        assertTrue(dipDecision.allowCurrentUtteranceToFinish)
        assertFalse(dipDecision.shouldStopCurrentUtteranceImmediately)

        // Utterance termina limpiamente antes de recuperar
        assertTrue(tracker.onUtteranceDone(u0.utteranceId))
        assertTrue(0 in tracker.completedSegmentIndices)

        nowMs += 3_000L
        val rec = sm.processRecognitionResult(confirmedResult(66.0), 3.0)
        val recDecision = ExternalTtsContinuityEvaluator.evaluate(
            dipDecision.confirmationState,
            rec,
            isClockAnchorValid = true,
            hasActiveUtterance = tracker.hasActiveUtterance,
        )
        assertEquals(ExternalConfirmationState.SINCRONIZACION_CONFIRMADA, recDecision.confirmationState)
        assertTrue(recDecision.allowStartingNewUtterances)
        assertTrue(recDecision.shouldInvalidateScheduleAndRealign)
    }

    // PRUEBA 15: Cambio de sesión durante recuperación -> callbacks antiguos no alteran sesión nueva
    @Test
    fun p15_sessionSwitchDuringRecovery_invalidatesOldCallbacks() {
        var nowMs = 1_000L
        val tracker = ExternalUtteranceTracker(monotonicTimeMsProvider = { nowMs })
        val oldU = tracker.prepareUtterance(1, 2.5)
        tracker.onSpeakDispatchResult(oldU, true)

        val sink = object : PlaybackSyncSink {
            val times = mutableListOf<Float>()
            override fun onClockStateChanged(playing: Boolean) = Unit
            override fun onClockTimeUpdate(positionSec: Float) {
                times.add(positionSec)
            }

            override fun onClockSessionReset(targetSec: Double) = Unit
        }
        val coordinator = PlaybackSessionCoordinator(sink)
        val act1 = coordinator.activateSession(AcousticPlaybackClock(monotonicTimeMsProvider = { nowMs }), sourceKey = "ext:1")
        val act2 = coordinator.activateSession(AcousticPlaybackClock(monotonicTimeMsProvider = { nowMs }), sourceKey = "ext:2")
        tracker.onSessionChanged(clearCompleted = false)

        assertNotEquals(act1.sessionId, act2.sessionId)
        assertFalse(tracker.onUtteranceDone(oldU.utteranceId))
        assertEquals(null, coordinator.dispatchTick(act1.sessionId))
        assertTrue(sink.times.isEmpty())
    }

    // PRUEBA 16: AD + doblaje con colisión de segmentos conserva política actual
    @Test
    fun p16_adAndDubCollision_preservesNonDestructiveCollisionPolicy() {
        val segs = listOf(
            ScriptSegment(type = "dialogue", startSec = 10.0, endSec = 13.0, text = "Diálogo principal."),
            ScriptSegment(type = "ad", startSec = 11.0, endSec = 12.5, text = "AD colisionante."),
            ScriptSegment(type = "ad", startSec = 16.0, endSec = 18.0, text = "AD libre."),
        )
        val plan = ExternalScreenExtendedAdPolicy.buildPlayableSegments(segs, ExternalAudioModality.AD_Y_DOBLAJE)
        assertEquals(2, plan.playableSegments.size)
        assertEquals(1, plan.omittedCollisionCount)
    }

    // PRUEBA 17: Repetir secuencias de pausa, silencio y microcaída en distintos órdenes sin estado obsoleto
    @Test
    fun p17_repeatedPauseSilenceMicroOutageSequences_leaveNoStaleTemporalState() {
        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        sm.processRecognitionResult(confirmedResult(20.0), 0.0)

        // Secuencia 1: microcaída -> recuperación
        nowMs += 3_000L
        sm.processRecognitionResult(insufficientAudioResult(), 3.0)
        nowMs += 3_000L
        assertEquals(AcousticSyncStatus.SINCRONIZADO, sm.processRecognitionResult(confirmedResult(26.0), 3.0).status)

        // Secuencia 2: pausa 2 ventanas -> recuperación
        nowMs += 3_000L
        sm.processRecognitionResult(silenceResult(), 3.0)
        nowMs += 3_000L
        assertEquals(AcousticSyncStatus.SILENCIO_PROBABLE, sm.processRecognitionResult(silenceResult(), 3.0).status)
        nowMs += 15_000L
        val recPause = sm.processRecognitionResult(confirmedResult(28.0), 3.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, recPause.status)
        assertEquals(28.0, recPause.estimatedMovieSec!!, 0.01)

        // Secuencia 3: contenido no identificado -> recuperación
        nowMs += 3_000L
        sm.processRecognitionResult(insufficientAudioResult(), 3.0)
        nowMs += 3_000L
        assertEquals(AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO, sm.processRecognitionResult(insufficientAudioResult(), 3.0).status)
        nowMs += 20_000L
        val recUnid = sm.processRecognitionResult(confirmedResult(90.0), 3.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, recUnid.status)
        assertEquals(90.0, recUnid.estimatedMovieSec!!, 0.01)
    }

    // PRUEBA 18: Recuperación tras interrupción prolongada (5 minutos) sin avance artificial del reloj
    @Test
    fun p18_prolongedInterruption5Minutes_reanchorsWithoutArtificialAdvance() {
        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        val clock = AcousticPlaybackClock(monotonicTimeMsProvider = { nowMs })

        clock.onAcousticOutcome(sm.processRecognitionResult(confirmedResult(300.0), 0.0))
        nowMs += 3_000L
        clock.onAcousticOutcome(sm.processRecognitionResult(silenceResult(), 3.0))
        nowMs += 3_000L
        clock.onAcousticOutcome(sm.processRecognitionResult(silenceResult(), 3.0))

        // 5 minutos de pausa real: el reloj no debe avanzar ni 1 ms durante la pausa
        val frozenAtPauseStart = clock.currentPositionMs
        nowMs += 300_000L
        assertFalse(clock.isAdvancing)
        assertEquals(frozenAtPauseStart, clock.currentPositionMs)

        val rec = sm.processRecognitionResult(confirmedResult(305.0), 3.0)
        clock.onAcousticOutcome(rec)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, rec.status)
        assertTrue(clock.isAdvancing)
        assertEquals(305_000L, clock.currentPositionMs)
    }

    // PRUEBA 19: Cambio de escena normal dentro del mismo contenido -> no es cambio de edición ni seek
    @Test
    fun p19_normalSceneChangeWithinSameEpisode_staysSynchronizedContinuously() {
        var nowMs = 1_000L
        val sm = AcousticSyncStateMachine(FingerprintMatcher(), monotonicTimeMsProvider = { nowMs })
        sm.processRecognitionResult(confirmedResult(120.0), 0.0)

        nowMs += 3_000L
        val nextScene = sm.processRecognitionResult(confirmedResult(123.1), 3.0)
        assertEquals(AcousticSyncStatus.SINCRONIZADO, nextScene.status)
        assertTrue(nextScene.adNarrationAllowed)
        assertFalse(nextScene.recoveredFromInterruption)
    }

    // PRUEBA 20: Desconexión y reconexión Bluetooth -> mantiene pausa explícita y reanudación controlada
    @Test
    fun p20_bluetoothDisconnectAndReconnect_preservesExplicitPausePolicy() {
        val pauseDec = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.SINCRONIZACION_CONFIRMADA,
            outcome = com.animedubad.player.acoustic.SyncTickOutcome(
                status = AcousticSyncStatus.INACTIVO,
                activeReferenceId = null,
                activeMetadata = null,
                estimatedMovieSec = 70.0,
                driftSec = 0.0,
                adNarrationAllowed = false,
                note = "bt_disconnected",
            ),
            isClockAnchorValid = false,
            hasActiveUtterance = true,
            explicitPauseOrStop = true,
        )
        assertEquals(ExternalConfirmationState.INACTIVO, pauseDec.confirmationState)
        assertTrue(pauseDec.shouldStopCurrentUtteranceImmediately)
        assertFalse(pauseDec.allowStartingNewUtterances)
    }
}
