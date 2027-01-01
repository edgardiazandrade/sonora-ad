package com.animedubad.player

import com.animedubad.player.acoustic.AcousticSyncStatus
import com.animedubad.player.acoustic.ExternalConfirmationState
import com.animedubad.player.acoustic.ExternalTtsContinuityEvaluator
import com.animedubad.player.acoustic.ExternalUtteranceTracker
import com.animedubad.player.acoustic.JumpDirection
import com.animedubad.player.acoustic.ReferenceMetadata
import com.animedubad.player.acoustic.SyncTickOutcome
import com.animedubad.player.data.ScriptSegment
import com.animedubad.player.player.AcousticPlaybackClock
import com.animedubad.player.player.ExternalScreenExtendedAdPolicy
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Suite determinista de Fase 16E.2.2:
 * Valida política de confirmación (pausa, salto, cambio de contenido, recuperación),
 * separación de decisiones TTS (terminar utterance actual vs iniciar nuevas),
 * rastreo de utteranceId por generación y watchdog acotado (sin sleeps).
 */
class ExternalTtsContinuityTests {

    private val sampleMeta = ReferenceMetadata(
        contentId = "KJsTVZJwRMY",
        title = "Dimash Ep 1",
        edition = "YouTube Original",
        referenceId = "KJsTVZJwRMY_v1",
        durationSec = 1034.0,
    )

    private fun outcome(
        status: AcousticSyncStatus,
        posSec: Double? = 60.0,
        driftSec: Double = 0.0,
        allowed: Boolean = status == AcousticSyncStatus.SINCRONIZADO,
        recovered: Boolean = false,
    ) = SyncTickOutcome(
        status = status,
        activeReferenceId = sampleMeta.referenceId,
        activeMetadata = sampleMeta,
        estimatedMovieSec = posSec,
        driftSec = driftSec,
        adNarrationAllowed = allowed,
        recoveredFromUnidentified = recovered,
        note = status.wireValue,
    )

    // 1. Matching confirmado y reproducción normal
    @Test
    fun confirmedMatching_allowsCurrentAndNewUtterances() {
        val dec = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.BUSCANDO,
            outcome = outcome(AcousticSyncStatus.SINCRONIZADO, posSec = 30.0),
            isClockAnchorValid = true,
            hasActiveUtterance = false,
        )
        assertEquals(ExternalConfirmationState.SINCRONIZACION_CONFIRMADA, dec.confirmationState)
        assertTrue(dec.allowCurrentUtteranceToFinish)
        assertTrue(dec.allowStartingNewUtterances)
        assertFalse(dec.shouldStopCurrentUtteranceImmediately)
        assertFalse(dec.shouldFreezeClock)
        assertEquals(ExternalTtsContinuityEvaluator.MSG_SYNCED, dec.uiStatusMessageEs)
    }

    // 2. Primera ventana insuficiente durante TTS: NO corta frase actual, NO inicia nuevas
    @Test
    fun firstInsufficientWindowDuringTts_letsCurrentFinishWithoutStartingNew() {
        val dec = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.SINCRONIZACION_CONFIRMADA,
            outcome = outcome(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, posSec = 60.0, allowed = false),
            isClockAnchorValid = true,
            hasActiveUtterance = true,
        )
        assertEquals(ExternalConfirmationState.SOSPECHA_TRANSITORIA, dec.confirmationState)
        assertTrue("Debe permitir terminar la frase TTS en curso", dec.allowCurrentUtteranceToFinish)
        assertFalse("No debe iniciar nuevas frases sin evidencia confiable", dec.allowStartingNewUtterances)
        assertFalse("No debe cortar abruptamente el TTS actual", dec.shouldStopCurrentUtteranceImmediately)
        assertEquals(ExternalTtsContinuityEvaluator.MSG_WEAK_SIGNAL, dec.uiStatusMessageEs)
        assertNull("No debe saturar TalkBack en pérdida transitoria", dec.accessibleAnnouncementEs)
    }

    // 3. Primera ventana insuficiente sin TTS activo
    @Test
    fun firstInsufficientWindowWithoutActiveTts_blocksNewWithoutStopping() {
        val dec = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.SINCRONIZACION_CONFIRMADA,
            outcome = outcome(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, posSec = 60.0, allowed = false),
            isClockAnchorValid = true,
            hasActiveUtterance = false,
        )
        assertEquals(ExternalConfirmationState.SOSPECHA_TRANSITORIA, dec.confirmationState)
        assertFalse(dec.allowStartingNewUtterances)
        assertFalse(dec.shouldStopCurrentUtteranceImmediately)
        assertEquals(ExternalTtsContinuityEvaluator.MSG_WEAK_SIGNAL, dec.uiStatusMessageEs)
    }

    // 4 y 5. Recuperación antes de vencer el reloj (4.5 s) vs vencimiento estricto (> 4.5 s)
    @Test
    fun clockValidity4500ms_recoversWithinWindowAndFreezesOnExpiry() {
        var nowMs = 10_000L
        val clock = AcousticPlaybackClock(monotonicTimeMsProvider = { nowMs })
        clock.onAcousticOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, posSec = 100.0))
        assertTrue(clock.isAdvancing)

        // 3.0 s después (dentro de 4.5 s) -> reloj sigue válido
        nowMs += 3_000L
        assertTrue(clock.isAdvancing)
        assertEquals(103_000L, clock.currentPositionMs)

        // 2.0 s más (5.0 s total > 4.5 s) -> vence validez estricta
        nowMs += 2_000L
        assertFalse("Tras superar 4.5 s sin nueva evidencia, el reloj no debe avanzar", clock.isAdvancing)

        val expired = ExternalTtsContinuityEvaluator.onClockValidityExpired(
            hasActiveUtterance = true,
            utteranceExceededSafetyLimit = false,
        )
        assertEquals(ExternalConfirmationState.SOSPECHA_TRANSITORIA, expired.confirmationState)
        assertTrue(expired.allowCurrentUtteranceToFinish)
        assertFalse(expired.allowStartingNewUtterances)
        assertTrue(expired.shouldFreezeClock)
    }

    // 6. Dos ventanas de silencio probable -> PAUSA_CONFIRMADA
    @Test
    fun sustainedSilence_confirmsPauseFreezesClockAndBlocksNewUtterances() {
        val dec = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.SOSPECHA_TRANSITORIA,
            outcome = outcome(AcousticSyncStatus.SILENCIO_PROBABLE, posSec = 75.0, allowed = false),
            isClockAnchorValid = false,
            hasActiveUtterance = true,
            utteranceExceededSafetyLimit = false,
        )
        assertEquals(ExternalConfirmationState.PAUSA_CONFIRMADA, dec.confirmationState)
        assertTrue(dec.shouldFreezeClock)
        assertFalse(dec.allowStartingNewUtterances)
        assertTrue("Si no excede límite de seguridad, concluye limpiamente la frase actual", dec.allowCurrentUtteranceToFinish)
        assertEquals(ExternalTtsContinuityEvaluator.MSG_PAUSED, dec.uiStatusMessageEs)
        assertEquals(ExternalTtsContinuityEvaluator.MSG_PAUSED, dec.accessibleAnnouncementEs)
    }

    // 7 y 8. Dos ventanas de contenido no identificado mientras TTS habla -> detiene inmediatamente
    @Test
    fun confirmedUnidentifiedContentWhileTtsSpeaking_stopsImmediatelyAndFreezesClock() {
        val dec = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.SOSPECHA_TRANSITORIA,
            outcome = outcome(AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO, posSec = 90.0, allowed = false),
            isClockAnchorValid = false,
            hasActiveUtterance = true,
        )
        assertEquals(ExternalConfirmationState.CONTENIDO_NO_IDENTIFICADO_CONFIRMADO, dec.confirmationState)
        assertTrue(dec.shouldFreezeClock)
        assertFalse(dec.allowStartingNewUtterances)
        assertFalse("Ante cambio de contenido/anuncio confirmado no debe seguir describiendo el video anterior", dec.allowCurrentUtteranceToFinish)
        assertTrue(dec.shouldStopCurrentUtteranceImmediately)
        assertTrue(dec.shouldInvalidateScheduleAndRealign)
        assertEquals(ExternalTtsContinuityEvaluator.MSG_UNIDENTIFIED, dec.uiStatusMessageEs)
    }

    // 9 y 10. Salto temporal hacia delante y hacia atrás
    @Test
    fun temporalJumpForwardAndBackward_detectsDirectionStopsStaleUtteranceAndRealigns() {
        val fwd = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.SINCRONIZACION_CONFIRMADA,
            outcome = outcome(AcousticSyncStatus.SALTO_TEMPORAL, posSec = 180.0, driftSec = +65.0, allowed = false),
            isClockAnchorValid = false,
            hasActiveUtterance = true,
        )
        assertEquals(ExternalConfirmationState.SALTO_TEMPORAL_CONFIRMADO, fwd.confirmationState)
        assertEquals(JumpDirection.FORWARD, fwd.jumpDirection)
        assertTrue(fwd.shouldStopCurrentUtteranceImmediately)
        assertTrue(fwd.shouldInvalidateScheduleAndRealign)
        assertEquals(ExternalTtsContinuityEvaluator.MSG_JUMP, fwd.uiStatusMessageEs)

        val bwd = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.SINCRONIZACION_CONFIRMADA,
            outcome = outcome(AcousticSyncStatus.SALTO_TEMPORAL, posSec = 40.0, driftSec = -50.0, allowed = false),
            isClockAnchorValid = false,
            hasActiveUtterance = true,
        )
        assertEquals(ExternalConfirmationState.SALTO_TEMPORAL_CONFIRMADO, bwd.confirmationState)
        assertEquals(JumpDirection.BACKWARD, bwd.jumpDirection)
        assertTrue(bwd.shouldStopCurrentUtteranceImmediately)
    }

    // 11. Cambio normal de escena sin pérdida de identidad mantiene continuidad
    @Test
    fun normalSceneChangeWithinSameEpisode_keepsContinuousPlaybackWithoutInterrupting() {
        val dec = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.SINCRONIZACION_CONFIRMADA,
            outcome = outcome(AcousticSyncStatus.SINCRONIZADO, posSec = 123.0, driftSec = 0.2),
            isClockAnchorValid = true,
            hasActiveUtterance = true,
        )
        assertEquals(ExternalConfirmationState.SINCRONIZACION_CONFIRMADA, dec.confirmationState)
        assertTrue(dec.allowCurrentUtteranceToFinish)
        assertTrue(dec.allowStartingNewUtterances)
        assertFalse(dec.shouldStopCurrentUtteranceImmediately)
        assertFalse(dec.shouldInvalidateScheduleAndRealign)
        assertNull("Sin transición de estado no debe anunciar nada", dec.accessibleAnnouncementEs)
    }

    // 12. Recuperación después de contenido no identificado
    @Test
    fun recoveryAfterUnidentifiedContent_realignsAndAnnouncesRecovery() {
        val dec = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.CONTENIDO_NO_IDENTIFICADO_CONFIRMADO,
            outcome = outcome(AcousticSyncStatus.SINCRONIZADO, posSec = 210.0, recovered = true),
            isClockAnchorValid = true,
            hasActiveUtterance = false,
        )
        assertEquals(ExternalConfirmationState.RECUPERACION_CONFIRMADA, dec.confirmationState)
        assertTrue(dec.allowStartingNewUtterances)
        assertTrue(dec.shouldInvalidateScheduleAndRealign)
        assertEquals(ExternalTtsContinuityEvaluator.MSG_RECOVERED, dec.uiStatusMessageEs)
        assertEquals(ExternalTtsContinuityEvaluator.MSG_RECOVERED, dec.accessibleAnnouncementEs)
    }

    // 13, 14 y 15. Segmento terminado no se repite, segmento vencido no se reproduce, sin ráfaga acumulada
    @Test
    fun completedAndExpiredSegments_areNeverReplayedOrAccumulated() {
        var nowMs = 1_000L
        val tracker = ExternalUtteranceTracker(monotonicTimeMsProvider = { nowMs })
        val u0 = tracker.prepareUtterance(segmentIndex = 0, estimatedSpeechSec = 2.0)
        tracker.onSpeakDispatchResult(u0, acceptedByTts = true)
        assertTrue(tracker.onUtteranceStart(u0.utteranceId))
        assertTrue(tracker.onUtteranceDone(u0.utteranceId))
        assertTrue("El segmento 0 completado debe quedar registrado", 0 in tracker.completedSegmentIndices)
        assertFalse(tracker.hasActiveUtterance)

        // Segmentos vencidos tras recuperar en t = 40.0 s no se entregan
        val expiredSeg1 = ScriptSegment(type = "ad", startSec = 15.0, endSec = 17.0, text = "Escena vencida 1.")
        val expiredSeg2 = ScriptSegment(type = "dialogue", startSec = 25.0, endSec = 27.0, text = "Diálogo vencido 2.")
        val currentSeg3 = ScriptSegment(type = "ad", startSec = 40.2, endSec = 42.0, text = "Escena actual.")

        assertFalse(ExternalScreenExtendedAdPolicy.evaluateSegmentDelivery(expiredSeg1, 40.0, 1.0f, true).shouldDeliver)
        assertFalse(ExternalScreenExtendedAdPolicy.evaluateSegmentDelivery(expiredSeg2, 40.0, 1.0f, true).shouldDeliver)
        assertTrue(ExternalScreenExtendedAdPolicy.evaluateSegmentDelivery(currentSeg3, 40.0, 1.0f, true).shouldDeliver)
    }

    // 16. Callback TTS tardío de una sesión anterior descartado
    @Test
    fun lateTtsCallbackFromPreviousSession_isStrictlyIgnored() {
        var nowMs = 5_000L
        val tracker = ExternalUtteranceTracker(monotonicTimeMsProvider = { nowMs })
        val oldUtterance = tracker.prepareUtterance(segmentIndex = 2, estimatedSpeechSec = 3.0)
        tracker.onSpeakDispatchResult(oldUtterance, acceptedByTts = true)

        // Cambio de sesión
        tracker.onSessionChanged(clearCompleted = false)
        assertNotEquals(oldUtterance.sessionGeneration, tracker.currentSessionGeneration)

        val newUtterance = tracker.prepareUtterance(segmentIndex = 5, estimatedSpeechSec = 3.0)
        tracker.onSpeakDispatchResult(newUtterance, acceptedByTts = true)

        // Callback tardío de la sesión vieja NO debe alterar la utterance activa ni marcar completado el 2
        assertFalse(tracker.onUtteranceDone(oldUtterance.utteranceId))
        assertFalse(tracker.onUtteranceError(oldUtterance.utteranceId))
        assertTrue(tracker.hasActiveUtterance)
        assertEquals(newUtterance.utteranceId, tracker.activeUtterance?.utteranceId)
        assertFalse(2 in tracker.completedSegmentIndices)
    }

    // 17 y 18. Error TTS durante ventana de gracia y watchdog determinista de utterance bloqueada
    @Test
    fun ttsErrorAndWatchdogTimeout_clearActiveUtteranceDeterministically() {
        var nowMs = 20_000L
        val tracker = ExternalUtteranceTracker(monotonicTimeMsProvider = { nowMs })

        // Error TTS limpia estado sin marcar segmento como completado
        val uErr = tracker.prepareUtterance(segmentIndex = 1, estimatedSpeechSec = 2.0)
        tracker.onSpeakDispatchResult(uErr, acceptedByTts = true)
        assertTrue(tracker.onUtteranceError(uErr.utteranceId))
        assertFalse(tracker.hasActiveUtterance)
        assertFalse("Un segmento con error TTS no debe marcarse como completado", 1 in tracker.completedSegmentIndices)

        // Watchdog acotado para utterance bloqueada
        val uStuck = tracker.prepareUtterance(segmentIndex = 3, estimatedSpeechSec = 2.0) // maxDuration = 6000 ms
        tracker.onSpeakDispatchResult(uStuck, acceptedByTts = true)
        assertFalse(tracker.isWatchdogExpired())
        nowMs += uStuck.maxDurationMs + 100L
        assertTrue("El watchdog debe detectar una utterance bloqueada", tracker.isWatchdogExpired())
        assertTrue(tracker.onWatchdogTriggered())
        assertFalse(tracker.hasActiveUtterance)
    }

    // 19. Detención manual de sincronización
    @Test
    fun manualStop_stopsCurrentUtteranceImmediatelyAndFreezesClock() {
        val dec = ExternalTtsContinuityEvaluator.evaluate(
            previousState = ExternalConfirmationState.SINCRONIZACION_CONFIRMADA,
            outcome = outcome(AcousticSyncStatus.INACTIVO, posSec = 88.0, allowed = false),
            isClockAnchorValid = false,
            hasActiveUtterance = true,
            explicitPauseOrStop = true,
        )
        assertEquals(ExternalConfirmationState.INACTIVO, dec.confirmationState)
        assertFalse(dec.allowCurrentUtteranceToFinish)
        assertFalse(dec.allowStartingNewUtterances)
        assertTrue(dec.shouldStopCurrentUtteranceImmediately)
        assertTrue(dec.shouldFreezeClock)
    }
}
