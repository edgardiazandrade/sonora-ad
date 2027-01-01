package com.animedubad.player

import com.animedubad.player.acoustic.AcousticClockEventType
import com.animedubad.player.acoustic.AcousticObserverClock
import com.animedubad.player.acoustic.AcousticSyncStatus
import com.animedubad.player.acoustic.ContinuousPlaybackClock
import com.animedubad.player.acoustic.CuePlaybackState
import com.animedubad.player.acoustic.EventApplicationStatus
import com.animedubad.player.acoustic.MatchConfidence
import com.animedubad.player.acoustic.ReferenceMetadata
import com.animedubad.player.acoustic.SyncTickOutcome
import com.animedubad.player.acoustic.TimelineCueScheduler
import com.animedubad.player.data.ScriptSegment
import com.animedubad.player.player.ExternalAudioModality
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.atomic.AtomicLong

/**
 * Suite obligatoria de Fase 16E.2.8:
 * Valida la clasificación de CONFIRMED_SEEK_BACKWARD / CONFIRMED_SEEK_FORWARD / CONFIRMED_RECOVERY
 * en AcousticObserverClock y la reactivación determinista de cues (AD y doblaje) en TimelineCueScheduler.
 */
class BackwardSeekReactivationTests {

    private val metaEp1 = ReferenceMetadata(
        contentId = "KJsTVZJwRMY",
        title = "Dimash Ep 1",
        edition = "YouTube Original",
        referenceId = "ref_ep1",
        durationSec = 1034.0,
    )

    private fun outcome(
        status: AcousticSyncStatus,
        posSec: Double?,
        driftSec: Double = 0.0,
        refId: String? = metaEp1.referenceId,
        note: String = status.wireValue,
        recovered: Boolean = false,
    ) = SyncTickOutcome(
        status = status,
        activeReferenceId = refId,
        activeMetadata = if (refId == metaEp1.referenceId) metaEp1 else null,
        estimatedMovieSec = posSec,
        driftSec = driftSec,
        adNarrationAllowed = status == AcousticSyncStatus.SINCRONIZADO,
        recoveredFromInterruption = recovered,
        note = note,
    )

    private fun script100to140(): List<ScriptSegment> = listOf(
        ScriptSegment(type = "ad", startSec = 20.0, endSec = 22.5, text = "Introducción temprana del episodio."),
        ScriptSegment(type = "ad", startSec = 110.0, endSec = 112.5, text = "La cámara enfoca al público en silencio."),
        ScriptSegment(type = "dialogue", startSec = 120.0, endSec = 122.5, text = "Esta canción significa mucho para mí.", voiceProfile = "male_young"),
        ScriptSegment(type = "ad", startSec = 135.0, endSec = 137.5, text = "Las luces del escenario se atenúan."),
    )

    private fun speakComplete(scheduler: TimelineCueScheduler, posMs: Long, clock: AtomicLong): String {
        val dispatch = scheduler.evaluateTick(posMs, isPrincipalAdvancing = true, allowNewUtteranceToStart = true, baseSpeechRate = 1.0f)
        assertNotNull("Se esperaba despacho en ${posMs}ms", dispatch)
        scheduler.onSpeakResult(dispatch!!.utteranceId, acceptedByTts = true)
        assertTrue(scheduler.onUtteranceStart(dispatch.utteranceId))
        clock.addAndGet(1_000L)
        assertTrue(scheduler.onUtteranceDone(dispatch.utteranceId))
        return dispatch.utteranceId
    }

    // F1: Secuencia obligatoria 100 -> 110 (AD) -> 120 (Dub) -> 130 -> interrupción -> 100 -> 110 -> 120 -> 130
    @Test
    fun f1_fullPipeline_rewindFrom130To100ViaInterruption_reactivatesAd110AndDub120() {
        val clock = AtomicLong(1_000L)
        val principal = ContinuousPlaybackClock(sessionId = 1L, monotonicTimeMsProvider = { clock.get() })
        val observer = AcousticObserverClock(sessionId = 1L, monotonicTimeMsProvider = { clock.get() })
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, script100to140(), ExternalAudioModality.AD_Y_DOBLAJE)

        // Enganche inicial en 100.0 s
        observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 100.0), MatchConfidence.CONFIRMED, 0.0, null)
            .forEach { principal.applyEvent(it) }
        // Avanzar y completar AD (110s) y Dub (120s); el cue de 20s queda SKIPPED
        clock.addAndGet(10_000L)
        val u110First = speakComplete(scheduler, 110_000L, clock)
        clock.addAndGet(9_000L)
        val u120First = speakComplete(scheduler, 120_000L, clock)
        clock.addAndGet(9_000L)
        // Llegamos a ~130s
        assertNull(scheduler.evaluateTick(130_000L, true, true, 1.0f))

        assertEquals(CuePlaybackState.SKIPPED, scheduler.cuesSnapshot()[0].playbackState) // 20s
        assertEquals(CuePlaybackState.COMPLETED, scheduler.cuesSnapshot()[1].playbackState) // 110s AD
        assertEquals(CuePlaybackState.COMPLETED, scheduler.cuesSnapshot()[2].playbackState) // 120s Dub
        assertEquals(1, scheduler.cuesSnapshot()[1].completedCount)
        assertEquals(1, scheduler.cuesSnapshot()[2].completedCount)
        assertEquals(2, scheduler.historySnapshot().size)
        val genBeforeRewind = scheduler.currentGeneration

        // Ventana de transición durante retroceso en TV -> COINCIDENCIA_INSUFICIENTE (POSSIBLE_PAUSE)
        clock.addAndGet(3_000L)
        val dipEvts = observer.observeOutcome(
            outcome(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, 130.0),
            MatchConfidence.INSUFFICIENT,
            principal.currentPositionMs / 1000.0,
            principal.currentReferenceId,
        )
        assertTrue(dipEvts.all { it.eventType.isProvisional })
        dipEvts.forEach { principal.applyEvent(it) }

        // Siguiente ventana ya en 100.0s -> CONFIRMED con recovered=true
        clock.addAndGet(3_000L)
        val rewindEvts = observer.observeOutcome(
            outcome(AcousticSyncStatus.SINCRONIZADO, 100.0, driftSec = -30.0, recovered = true),
            MatchConfidence.CONFIRMED,
            principal.currentPositionMs / 1000.0,
            principal.currentReferenceId,
        )
        assertTrue(rewindEvts.any { it.eventType == AcousticClockEventType.EVENT_REJECTED })
        val seekEvt = rewindEvts.last()
        assertEquals(
            "Debe emitir CONFIRMED_SEEK_BACKWARD al recuperar 30s atrás",
            AcousticClockEventType.CONFIRMED_SEEK_BACKWARD,
            seekEvt.eventType,
        )

        val applyRes = principal.applyEvent(seekEvt)
        assertEquals(EventApplicationStatus.APPLIED_CONFIRMED, applyRes.status)
        assertEquals(100.0, applyRes.principalPositionSec, 0.01)
        assertFalse("Debe cancelar cualquier frase obsoleta de 130s", applyRes.ttsPermissions.allowCurrentUtteranceToFinish)

        // Notificar al TimelineCueScheduler (equivalente a SyncController.applyDualClockPermissions)
        scheduler.onSeekConfirmed(newPrincipalPosMs = (applyRes.principalPositionSec * 1000.0).toLong(), isBackward = true)

        assertTrue("generation debe incrementarse", scheduler.currentGeneration > genBeforeRewind)
        // El cue de 20s NO debe reactivarse indiscriminadamente
        assertEquals(CuePlaybackState.SKIPPED, scheduler.cuesSnapshot()[0].playbackState)
        // Los cues de 110s (AD) y 120s (Dub) SÍ vuelven a PENDING conservando historial
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[1].playbackState)
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[2].playbackState)
        assertEquals(1, scheduler.cuesSnapshot()[1].completedCount)
        assertEquals(1, scheduler.cuesSnapshot()[2].completedCount)
        assertEquals(2, scheduler.historySnapshot().size)

        // Segunda pasada: 100s -> 110s -> 120s -> 130s
        assertNull(scheduler.evaluateTick(100_000L, true, true, 1.0f)) // Sin ráfaga
        val u110Second = speakComplete(scheduler, 110_000L, clock)
        val u120Second = speakComplete(scheduler, 120_000L, clock)
        assertNotEquals(u110First, u110Second)
        assertNotEquals(u120First, u120Second)
        assertEquals(2, scheduler.cuesSnapshot()[1].completedCount)
        assertEquals(2, scheduler.cuesSnapshot()[2].completedCount)
        assertEquals(4, scheduler.historySnapshot().size)

        // En avance normal a 121s y 130s NO se duplican
        assertNull(scheduler.evaluateTick(121_000L, true, true, 1.0f))
        assertNull(scheduler.evaluateTick(130_000L, true, true, 1.0f))
    }

    // F2: Retroceso pequeño de 1 segundo (vía onResumeOrRecovery y vía red de seguridad evaluateTick)
    @Test
    fun f2_smallRewind1Sec_reactivatesEligibleCueWithoutTouchingOldHistory() {
        val clock = AtomicLong(2_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, script100to140(), ExternalAudioModality.AD_Y_DOBLAJE)

        // Completar AD en 110s y avanzar a 111.0s
        speakComplete(scheduler, 110_000L, clock)
        assertNull(scheduler.evaluateTick(111_000L, true, true, 1.0f))
        assertEquals(CuePlaybackState.COMPLETED, scheduler.cuesSnapshot()[1].playbackState)

        // Retroceso pequeño de 1.0s (111.0s -> 110.0s) reportado como onResumeOrRecovery
        scheduler.onResumeOrRecovery(110_000L)
        assertEquals(CuePlaybackState.SKIPPED, scheduler.cuesSnapshot()[0].playbackState) // 20s intacto
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[1].playbackState) // 110s reactivado
        assertEquals(1, scheduler.cuesSnapshot()[1].completedCount)

        // Se vuelve a pronunciar en 110.0s
        speakComplete(scheduler, 110_000L, clock)
        assertEquals(2, scheduler.cuesSnapshot()[1].completedCount)

        // Retroceso pequeño de 1.0s directamente en evaluateTick (red de seguridad > 500ms)
        assertNull(scheduler.evaluateTick(111_200L, true, true, 1.0f))
        val dispatchSafety = scheduler.evaluateTick(110_000L, true, true, 1.0f)
        assertNotNull("Red de seguridad debe reactivar cue tras retroceso neto de 1.2s", dispatchSafety)
        assertEquals(110_000L, dispatchSafety!!.cue.startTimeMs)
    }

    // F3: Retroceso de 30s tras marcador expirado (EVENT_EXPIRED) o sin marcador previo
    @Test
    fun f3_rewind30sAfterExpiredMarker_emitsConfirmedSeekBackward() {
        val clock = AtomicLong(3_000L)
        val principal = ContinuousPlaybackClock(sessionId = 1L, monotonicTimeMsProvider = { clock.get() })
        val observer = AcousticObserverClock(sessionId = 1L, monotonicTimeMsProvider = { clock.get() }, provisionalMarkerTtlMs = 5_000L)

        observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 120.0), MatchConfidence.CONFIRMED, 0.0, null)
            .forEach { principal.applyEvent(it) }

        clock.addAndGet(3_000L)
        observer.observeOutcome(outcome(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, 120.0), MatchConfidence.INSUFFICIENT, 123.0, "ref_ep1")
        clock.addAndGet(6_000L)
        val expired = observer.checkMarkerExpiration(129.0)
        assertNotNull(expired)
        assertEquals(AcousticClockEventType.EVENT_EXPIRED, expired!!.eventType)
        assertNull(observer.activeMarker)

        // Llega CONFIRMED en 99.0s (delta = -30.0s) sin marcador activo
        val evts = observer.observeOutcome(
            outcome(AcousticSyncStatus.SINCRONIZADO, 99.0, driftSec = -30.0, recovered = true),
            MatchConfidence.CONFIRMED,
            129.0,
            "ref_ep1",
        )
        assertEquals(1, evts.size)
        assertEquals(AcousticClockEventType.CONFIRMED_SEEK_BACKWARD, evts.first().eventType)
    }

    // F4: Retroceso después de pausa confirmada (SILENCIO_PROBABLE -> CONFIRMED_PAUSE -> CONFIRMED en 100s)
    @Test
    fun f4_rewindAfterConfirmedPause_emitsSeekBackwardAndReactivatesCues() {
        verifyRewindAfterSilence(explicitPause = true)
    }

    @Test
    fun f4_rewindAfterProbableSilence_emitsSeekBackwardAndReactivatesCues() {
        verifyRewindAfterSilence(explicitPause = false)
    }

    private fun verifyRewindAfterSilence(explicitPause: Boolean) {
        val clock = AtomicLong(4_000L)
        val principal = ContinuousPlaybackClock(sessionId = 1L, monotonicTimeMsProvider = { clock.get() })
        val observer = AcousticObserverClock(sessionId = 1L, monotonicTimeMsProvider = { clock.get() })
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, script100to140(), ExternalAudioModality.AD_Y_DOBLAJE)

        observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 130.0), MatchConfidence.CONFIRMED, 0.0, null)
            .forEach { principal.applyEvent(it) }
        speakComplete(scheduler, 110_000L, clock)
        speakComplete(scheduler, 120_000L, clock)

        // Silence remains provisional. Exercise both silence and an explicitly confirmed pause.
        clock.addAndGet(3_000L)
        observer.observeOutcome(outcome(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, 130.0), MatchConfidence.INSUFFICIENT, 133.0, "ref_ep1")
        clock.addAndGet(3_000L)
        val pauseEvts = observer.observeOutcome(outcome(AcousticSyncStatus.SILENCIO_PROBABLE, 130.0), MatchConfidence.INSUFFICIENT, 136.0, "ref_ep1")
        val possible = pauseEvts.last()
        assertEquals(AcousticClockEventType.POSSIBLE_PAUSE, possible.eventType)
        principal.applyEvent(possible)
        assertTrue(principal.isAdvancing)
        if (explicitPause) {
            principal.applyEvent(possible.copy(
                eventType = AcousticClockEventType.CONFIRMED_PAUSE,
                previousPositionSec = 133.0,
                candidatePositionSec = 133.0,
                confirmationEvidence = "Explicit pause confirmation for protocol test",
            ))
            assertFalse(principal.isAdvancing)
            scheduler.onPauseConfirmed(133_000L, allowCurrentUtteranceToFinish = true)
        }

        // A confirmed backward seek reactivates cues regardless of the preceding silence.
        clock.addAndGet(5_000L)
        val resumeEvts = observer.observeOutcome(
            outcome(AcousticSyncStatus.SINCRONIZADO, 100.0, driftSec = -33.0, recovered = true),
            MatchConfidence.CONFIRMED,
            principal.currentPositionMs / 1000.0,
            "ref_ep1",
        )
        assertEquals(AcousticClockEventType.CONFIRMED_SEEK_BACKWARD, resumeEvts.last().eventType)
        scheduler.onSeekConfirmed(100_000L, isBackward = true)
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[1].playbackState)
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[2].playbackState)
    }

    // F5: Retrocesos consecutivos (130 -> 100 -> 125 -> 100)
    @Test
    fun f5_consecutiveRewinds_preserveHistoryAndIncrementCompletedCount() {
        val clock = AtomicLong(5_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, script100to140(), ExternalAudioModality.AD_Y_DOBLAJE)

        repeat(3) { pass ->
            speakComplete(scheduler, 110_000L, clock)
            speakComplete(scheduler, 120_000L, clock)
            assertEquals(pass + 1, scheduler.cuesSnapshot()[1].completedCount)
            assertEquals(pass + 1, scheduler.cuesSnapshot()[2].completedCount)
            assertEquals((pass + 1) * 2, scheduler.historySnapshot().size)
            if (pass < 2) {
                scheduler.onSeekConfirmed(100_000L, isBackward = true)
            }
        }
    }

    // F6 y F7: Retroceso durante PLAYING y durante QUEUED (sin onStart) + rechazo de callbacks tardíos
    @Test
    fun f6_f7_rewindDuringPlayingAndQueued_invalidatesStaleCallbacksAndReactivates() {
        val clock = AtomicLong(6_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, script100to140(), ExternalAudioModality.AD_Y_DOBLAJE)

        // Caso PLAYING en 120s
        speakComplete(scheduler, 110_000L, clock)
        val playingDispatch = scheduler.evaluateTick(120_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(playingDispatch.utteranceId, true)
        assertTrue(scheduler.onUtteranceStart(playingDispatch.utteranceId))
        val genBeforePlayingRewind = scheduler.currentGeneration

        scheduler.onSeekConfirmed(100_000L, isBackward = true)
        assertTrue(scheduler.currentGeneration > genBeforePlayingRewind)
        assertFalse(scheduler.hasActiveUtterance)
        // Callbacks tardíos de la utterance de 120s NO deben marcar COMPLETED ni mutar estado
        assertFalse(scheduler.onUtteranceDone(playingDispatch.utteranceId))
        assertFalse(scheduler.onUtteranceError(playingDispatch.utteranceId))
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[1].playbackState)
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[2].playbackState)
        assertEquals(0, scheduler.cuesSnapshot()[2].completedCount)

        // Caso QUEUED sin onStart en 110s
        val queuedDispatch = scheduler.evaluateTick(110_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(queuedDispatch.utteranceId, true)
        assertEquals(CuePlaybackState.QUEUED, scheduler.cuesSnapshot()[1].playbackState)
        val genBeforeQueuedRewind = scheduler.currentGeneration

        scheduler.onSeekConfirmed(100_000L, isBackward = true)
        assertTrue(scheduler.currentGeneration > genBeforeQueuedRewind)
        assertFalse(scheduler.onUtteranceStart(queuedDispatch.utteranceId))
        assertFalse(scheduler.onUtteranceDone(queuedDispatch.utteranceId))
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[1].playbackState)
    }

    // F8 y F9: Recuperación tras pérdida acústica sin retroceso (|delta| <= 1.5s) y adelanto tras interrupción (delta > 1.5s)
    @Test
    fun f8_f9_recoveryWithoutSeekAndForwardSeekAfterInterruption() {
        val clock = AtomicLong(7_000L)
        val observer = AcousticObserverClock(sessionId = 1L, monotonicTimeMsProvider = { clock.get() })
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, script100to140(), ExternalAudioModality.AD_Y_DOBLAJE)

        observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 110.0), MatchConfidence.CONFIRMED, 0.0, null)
        speakComplete(scheduler, 110_000L, clock)

        // Pérdida acústica breve y recuperación en la misma zona (delta = -0.8s, |delta| <= 1.5s) -> CONFIRMED_RECOVERY
        clock.addAndGet(3_000L)
        observer.observeOutcome(outcome(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, 110.0), MatchConfidence.INSUFFICIENT, 113.0, "ref_ep1")
        clock.addAndGet(3_000L)
        val recEvts = observer.observeOutcome(
            outcome(AcousticSyncStatus.SINCRONIZADO, 115.2, driftSec = -0.8, recovered = true),
            MatchConfidence.CONFIRMED,
            116.0,
            "ref_ep1",
        )
        assertEquals(AcousticClockEventType.CONFIRMED_RECOVERY, recEvts.last().eventType)

        // Adelanto tras interrupción (delta = +18.0s > 1.5s) -> CONFIRMED_SEEK_FORWARD sin duplicar ni ráfagas
        clock.addAndGet(3_000L)
        observer.observeOutcome(outcome(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, 115.2), MatchConfidence.INSUFFICIENT, 118.2, "ref_ep1")
        clock.addAndGet(3_000L)
        val fwdEvts = observer.observeOutcome(
            outcome(AcousticSyncStatus.SINCRONIZADO, 135.0, driftSec = +13.8, recovered = true),
            MatchConfidence.CONFIRMED,
            121.2,
            "ref_ep1",
        )
        assertEquals(AcousticClockEventType.CONFIRMED_SEEK_FORWARD, fwdEvts.last().eventType)
        scheduler.onSeekConfirmed(135_000L, isBackward = false)
        assertEquals(CuePlaybackState.SKIPPED, scheduler.cuesSnapshot()[2].playbackState) // 120s omitido
        val d135 = scheduler.evaluateTick(135_000L, true, true, 1.0f)
        assertNotNull(d135)
        assertEquals(135_000L, d135!!.cue.startTimeMs)
    }

    // F10: Cambio real de contenido y cambio de edición nunca se confunden con seek
    @Test
    fun f10_contentChangeAndEditionChange_neverClassifiedAsSeek() {
        val clock = AtomicLong(8_000L)
        val observer = AcousticObserverClock(sessionId = 1L, monotonicTimeMsProvider = { clock.get() })

        observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 120.0), MatchConfidence.CONFIRMED, 0.0, null)

        // Cambio real de contenido
        clock.addAndGet(3_000L)
        val contentEvts = observer.observeOutcome(
            outcome(AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO, 10.0, note = "El audio coincide con otro contenido distinto al bloqueado."),
            MatchConfidence.CONFIRMED,
            123.0,
            "ref_ep1",
        )
        assertEquals(AcousticClockEventType.CONFIRMED_CONTENT_CHANGE, contentEvts.last().eventType)

        // Cambio de edición (otra referencia aunque posición sea menor)
        clock.addAndGet(3_000L)
        val edEvts = observer.observeOutcome(
            outcome(AcousticSyncStatus.EDICION_DIFERENTE, 15.0, refId = "ref_ep1_directors_cut"),
            MatchConfidence.NEEDS_EDITION_CONFIRMATION,
            126.0,
            "ref_ep1",
        )
        assertEquals(AcousticClockEventType.POSSIBLE_EDITION_CHANGE, edEvts.last().eventType)

        // Confirmación de otra referencia distinta no se clasifica como seek de la misma obra
        clock.addAndGet(3_000L)
        val diffRefEvts = observer.observeOutcome(
            outcome(AcousticSyncStatus.SINCRONIZADO, 20.0, refId = "ref_other_work", recovered = true),
            MatchConfidence.CONFIRMED,
            129.0,
            "ref_ep1",
        )
        assertNotEquals(AcousticClockEventType.CONFIRMED_SEEK_BACKWARD, diffRefEvts.last().eventType)
        assertEquals(AcousticClockEventType.CONFIRMED_RECOVERY, diffRefEvts.last().eventType)
    }
}
