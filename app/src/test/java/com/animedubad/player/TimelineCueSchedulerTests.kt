package com.animedubad.player

import com.animedubad.player.acoustic.CueDiagnosticEventType
import com.animedubad.player.acoustic.CuePlaybackState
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
import java.util.concurrent.Callable
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong

class TimelineCueSchedulerTests {

    private fun sampleScript(): List<ScriptSegment> = listOf(
        ScriptSegment(
            type = "ad",
            startSec = 5.0,
            endSec = 7.5,
            text = "El cantante sube al escenario iluminado.",
        ),
        ScriptSegment(
            type = "dialogue",
            startSec = 12.0,
            endSec = 14.5,
            text = "Buenas noches a todos.",
            voiceProfile = "male_young",
        ),
        ScriptSegment(
            type = "ad",
            startSec = 25.0,
            endSec = 27.5,
            text = "El público aplaude de pie.",
        ),
        ScriptSegment(
            type = "dialogue",
            startSec = 40.0,
            endSec = 42.5,
            text = "Comencemos esta canción.",
            voiceProfile = "male_young",
        ),
    )

    // =========================================================================
    // GRUPO A — Reproducción normal
    // =========================================================================

    @Test
    fun A1_normalPlayback_executesInOrderWithoutDuplicatesAndNeverDispatchesFuture() {
        val clock = AtomicLong(1_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript(
            newContentId = "KJsTVZJwRMY",
            newSessionId = 1L,
            segments = sampleScript(),
            newModality = ExternalAudioModality.AD_Y_DOBLAJE,
        )

        // Antes del primer segmento (2.0 s) -> nada se programa anticipadamente
        assertNull(scheduler.evaluateTick(2_000L, isPrincipalAdvancing = true, allowNewUtteranceToStart = true, baseSpeechRate = 1.0f))
        assertTrue(scheduler.cuesSnapshot().all { it.playbackState == CuePlaybackState.PENDING })

        // A los 4.8 s (dentro de lookahead 300ms de 5.0s) -> selecciona segmento 0 (AD)
        val d0 = scheduler.evaluateTick(4_800L, isPrincipalAdvancing = true, allowNewUtteranceToStart = true, baseSpeechRate = 1.0f)
        assertNotNull(d0)
        assertEquals("ad", d0!!.cue.segmentType)
        assertEquals(5_000L, d0.cue.startTimeMs)

        scheduler.onSpeakResult(d0.utteranceId, acceptedByTts = true)
        assertTrue(scheduler.onUtteranceStart(d0.utteranceId))
        clock.addAndGet(1_500L)
        assertTrue(scheduler.onUtteranceDone(d0.utteranceId))

        // Tick siguiente en 6.5s -> no duplica segmento 0, y segmento 1 (12.0s) sigue PENDING
        assertNull(scheduler.evaluateTick(6_500L, isPrincipalAdvancing = true, allowNewUtteranceToStart = true, baseSpeechRate = 1.0f))
        assertEquals(CuePlaybackState.COMPLETED, scheduler.cuesSnapshot()[0].playbackState)
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[1].playbackState)

        // A los 12.0s -> selecciona segmento 1 (dialogue)
        val d1 = scheduler.evaluateTick(12_000L, isPrincipalAdvancing = true, allowNewUtteranceToStart = true, baseSpeechRate = 1.0f)
        assertNotNull(d1)
        assertEquals("dialogue", d1!!.cue.segmentType)
        assertEquals(12_000L, d1.cue.startTimeMs)
        scheduler.onSpeakResult(d1.utteranceId, acceptedByTts = true)
        assertTrue(scheduler.onUtteranceStart(d1.utteranceId))
        assertTrue(scheduler.onUtteranceDone(d1.utteranceId))
        assertEquals(2, scheduler.historySnapshot().size)
    }

    @Test
    fun A2_speakSuccessMarksQueuedNeverCompleted_onlyValidOnDoneMarksCompleted() {
        val clock = AtomicLong(1_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, sampleScript(), ExternalAudioModality.AD_Y_DOBLAJE)

        val d0 = scheduler.evaluateTick(5_000L, isPrincipalAdvancing = true, allowNewUtteranceToStart = true, baseSpeechRate = 1.0f)!!
        assertEquals(CuePlaybackState.READY, scheduler.cuesSnapshot()[0].playbackState)

        // speak() == SUCCESS -> QUEUED, NUNCA COMPLETED
        scheduler.onSpeakResult(d0.utteranceId, acceptedByTts = true)
        assertEquals(CuePlaybackState.QUEUED, scheduler.cuesSnapshot()[0].playbackState)
        assertEquals(0, scheduler.cuesSnapshot()[0].completedCount)
        assertTrue(scheduler.historySnapshot().isEmpty())

        // onStart -> PLAYING, todavía NO COMPLETED
        assertTrue(scheduler.onUtteranceStart(d0.utteranceId))
        assertEquals(CuePlaybackState.PLAYING, scheduler.cuesSnapshot()[0].playbackState)
        assertEquals(0, scheduler.cuesSnapshot()[0].completedCount)

        // Solo onDone válido -> COMPLETED
        clock.addAndGet(1_200L)
        assertTrue(scheduler.onUtteranceDone(d0.utteranceId))
        assertEquals(CuePlaybackState.COMPLETED, scheduler.cuesSnapshot()[0].playbackState)
        assertEquals(1, scheduler.cuesSnapshot()[0].completedCount)
        assertEquals(1, scheduler.historySnapshot().size)
    }

    // =========================================================================
    // GRUPO B — Pausa y reanudación
    // =========================================================================

    @Test
    fun B1_pauseBeforeFutureCue_keepsPendingAndPlaysOnResume() {
        val clock = AtomicLong(2_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, sampleScript(), ExternalAudioModality.AD_Y_DOBLAJE)

        // Pausa confirmada en 10.0s (antes del segmento de 12.0s y 25.0s)
        scheduler.onPauseConfirmed(principalPosMs = 10_000L, allowCurrentUtteranceToFinish = true)
        // Durante la pausa no se despacha nada ni se consumen futuros
        assertNull(scheduler.evaluateTick(10_000L, isPrincipalAdvancing = false, allowNewUtteranceToStart = false, baseSpeechRate = 1.0f))
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[1].playbackState)
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[2].playbackState)

        // Reanudación en 10.5s -> futuros siguen PENDING y al llegar a 12.0s se reproduce el segmento 1
        scheduler.onResumeOrRecovery(principalPosMs = 10_500L)
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[1].playbackState)

        val d1 = scheduler.evaluateTick(12_000L, isPrincipalAdvancing = true, allowNewUtteranceToStart = true, baseSpeechRate = 1.0f)
        assertNotNull(d1)
        assertEquals(12_000L, d1!!.cue.startTimeMs)
    }

    @Test
    fun B2_pauseDuringPlaying_allowsFinishWithoutDuplicate() {
        val clock = AtomicLong(2_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, sampleScript(), ExternalAudioModality.AD_Y_DOBLAJE)

        val d0 = scheduler.evaluateTick(5_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(d0.utteranceId, true)
        assertTrue(scheduler.onUtteranceStart(d0.utteranceId))

        // Pausa confirmada permitiendo terminar frase en curso
        scheduler.onPauseConfirmed(principalPosMs = 5_800L, allowCurrentUtteranceToFinish = true)
        assertEquals(CuePlaybackState.PLAYING, scheduler.cuesSnapshot()[0].playbackState)
        // Termina la frase -> COMPLETED
        assertTrue(scheduler.onUtteranceDone(d0.utteranceId))
        assertEquals(CuePlaybackState.COMPLETED, scheduler.cuesSnapshot()[0].playbackState)

        // Al reanudar en 5.9s no se duplica el segmento 0
        scheduler.onResumeOrRecovery(5_900L)
        assertNull(scheduler.evaluateTick(5_900L, true, true, 1.0f))
    }

    @Test
    fun B3_pauseWhileQueuedWithoutOnStart_revertsToPendingAndIgnoresLateCallback() {
        val clock = AtomicLong(2_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, sampleScript(), ExternalAudioModality.AD_Y_DOBLAJE)

        val d0 = scheduler.evaluateTick(5_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(d0.utteranceId, true)
        assertEquals(CuePlaybackState.QUEUED, scheduler.cuesSnapshot()[0].playbackState)

        // Pausa antes de onStart -> revierte a PENDING e invalida utteranceId previo
        scheduler.onPauseConfirmed(principalPosMs = 5_100L, allowCurrentUtteranceToFinish = true)
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[0].playbackState)
        assertFalse(scheduler.hasActiveUtterance)

        // Callback tardío de la utterance previa debe ignorarse
        assertFalse(scheduler.onUtteranceStart(d0.utteranceId))
        assertFalse(scheduler.onUtteranceDone(d0.utteranceId))
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[0].playbackState)
    }

    // =========================================================================
    // GRUPO C — Salto hacia adelante (seek forward)
    // =========================================================================

    @Test
    fun C1_seekForward_invalidatesOldSkipsExpiredSelectsNewWithoutBurst() {
        val clock = AtomicLong(3_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, sampleScript(), ExternalAudioModality.AD_Y_DOBLAJE)

        // En curso segmento 0 (5.0s)
        val d0 = scheduler.evaluateTick(5_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(d0.utteranceId, true)
        assertTrue(scheduler.onUtteranceStart(d0.utteranceId))

        // Seek adelante confirmado a 25.0s
        scheduler.onSeekConfirmed(newPrincipalPosMs = 25_000L, isBackward = false)
        // Callback antiguo debe ser rechazado
        assertFalse(scheduler.onUtteranceDone(d0.utteranceId))

        val snapAfterSeek = scheduler.cuesSnapshot()
        assertEquals(CuePlaybackState.INTERRUPTED, snapAfterSeek[0].playbackState)
        assertEquals(CuePlaybackState.SKIPPED, snapAfterSeek[1].playbackState)
        assertEquals(CuePlaybackState.PENDING, snapAfterSeek[2].playbackState)
        assertEquals(CuePlaybackState.PENDING, snapAfterSeek[3].playbackState)

        // Solo debe despacharse el segmento de 25.0s (cero ráfaga de 5s o 12s)
        val d2 = scheduler.evaluateTick(25_000L, true, true, 1.0f)
        assertNotNull(d2)
        assertEquals(25_000L, d2!!.cue.startTimeMs)
        assertNotEquals(d0.generation, d2.generation)
    }

    // =========================================================================
    // GRUPO D — Salto hacia atrás (seek backward)
    // =========================================================================

    @Test
    fun D1_seekBackward_reactivatesCompletedAdAndDubPreservingHistoryWithoutForwardDuplicates() {
        val clock = AtomicLong(4_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, sampleScript(), ExternalAudioModality.AD_Y_DOBLAJE)

        // Completar AD (5s) y Dub (12s)
        val d0 = scheduler.evaluateTick(5_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(d0.utteranceId, true)
        scheduler.onUtteranceStart(d0.utteranceId)
        scheduler.onUtteranceDone(d0.utteranceId)

        val d1 = scheduler.evaluateTick(12_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(d1.utteranceId, true)
        scheduler.onUtteranceStart(d1.utteranceId)
        scheduler.onUtteranceDone(d1.utteranceId)
        assertEquals(2, scheduler.historySnapshot().size)

        // Retroceso confirmado a 4.0s -> ambos vuelven a PENDING conservando historial
        scheduler.onSeekConfirmed(newPrincipalPosMs = 4_000L, isBackward = true)
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[0].playbackState)
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[1].playbackState)
        assertEquals(1, scheduler.cuesSnapshot()[0].completedCount)
        assertEquals(2, scheduler.historySnapshot().size)

        // Al avanzar de nuevo por 5.0s y 12.0s se reproducen exactamente 1 vez más
        val d0Again = scheduler.evaluateTick(5_000L, true, true, 1.0f)!!
        assertEquals(5_000L, d0Again.cue.startTimeMs)
        scheduler.onSpeakResult(d0Again.utteranceId, true)
        scheduler.onUtteranceStart(d0Again.utteranceId)
        scheduler.onUtteranceDone(d0Again.utteranceId)
        assertEquals(2, scheduler.cuesSnapshot()[0].completedCount)

        // En avance continuo (5.5s) NO se duplica
        assertNull(scheduler.evaluateTick(5_500L, true, true, 1.0f))

        val d1Again = scheduler.evaluateTick(12_000L, true, true, 1.0f)!!
        assertEquals(12_000L, d1Again.cue.startTimeMs)
        scheduler.onSpeakResult(d1Again.utteranceId, true)
        scheduler.onUtteranceStart(d1Again.utteranceId)
        scheduler.onUtteranceDone(d1Again.utteranceId)
        assertEquals(4, scheduler.historySnapshot().size)
    }

    // =========================================================================
    // GRUPO E — Detención y recuperación del micrófono
    // =========================================================================

    @Test
    fun E1_micStopAndRestartSameContent_preservesScriptHistoryAndPendingCues() {
        val clock = AtomicLong(5_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, sampleScript(), ExternalAudioModality.AD_Y_DOBLAJE)

        // Completar segmento 0 (5s)
        val d0 = scheduler.evaluateTick(5_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(d0.utteranceId, true)
        scheduler.onUtteranceStart(d0.utteranceId)
        scheduler.onUtteranceDone(d0.utteranceId)

        // Detener micrófono en 8.0s y reanudar en sesión 2 con el mismo contenido
        scheduler.onPauseConfirmed(8_000L, allowCurrentUtteranceToFinish = false)
        scheduler.loadScript(
            newContentId = "KJsTVZJwRMY",
            newSessionId = 2L,
            segments = sampleScript(),
            newModality = ExternalAudioModality.AD_Y_DOBLAJE,
            preserveExistingIfSameContent = true,
        )
        scheduler.onResumeOrRecovery(11_800L)

        // Segmento 0 sigue COMPLETED (no se resetea globalmente), segmento 1 sigue PENDING y se dispara en 12s
        assertEquals(CuePlaybackState.COMPLETED, scheduler.cuesSnapshot()[0].playbackState)
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[1].playbackState)
        val d1 = scheduler.evaluateTick(12_000L, true, true, 1.0f)
        assertNotNull(d1)
        assertEquals(12_000L, d1!!.cue.startTimeMs)
        assertTrue(d1.utteranceId.startsWith("cue_s2_"))
    }

    // =========================================================================
    // GRUPO F — Cambio de contenido
    // =========================================================================

    @Test
    fun F1_contentChange_invalidatesOldScriptAndIgnoresStaleCallbacks() {
        val clock = AtomicLong(6_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("VIDEO_A", 1L, sampleScript(), ExternalAudioModality.AD_Y_DOBLAJE)

        val dA = scheduler.evaluateTick(5_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(dA.utteranceId, true)
        scheduler.onUtteranceStart(dA.utteranceId)

        // Cambio confirmado a VIDEO_B
        scheduler.invalidateAll("confirmed_content_change")
        val scriptB = listOf(
            ScriptSegment(type = "ad", startSec = 3.0, endSec = 5.0, text = "Escena inicial de otro video.")
        )
        scheduler.loadScript("VIDEO_B", 2L, scriptB, ExternalAudioModality.AD_Y_DOBLAJE)

        // Callbacks del guion A deben ser ignorados por completo
        assertFalse(scheduler.onUtteranceDone(dA.utteranceId))
        assertFalse(scheduler.onUtteranceError(dA.utteranceId))
        assertEquals("VIDEO_B", scheduler.currentContentId)
        assertEquals(1, scheduler.cuesSnapshot().size)
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[0].playbackState)
    }

    // =========================================================================
    // GRUPO G — Cola de TTS, errores y watchdog
    // =========================================================================

    @Test
    fun G1_singleActiveUtterance_nextDispatchedOnlyAfterOnDone() {
        val clock = AtomicLong(7_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        val closeCues = listOf(
            ScriptSegment(type = "ad", startSec = 5.0, endSec = 6.2, text = "Frase uno."),
            ScriptSegment(type = "dialogue", startSec = 6.5, endSec = 8.0, text = "Frase dos.", voiceProfile = "male_young"),
        )
        scheduler.loadScript("KJsTVZJwRMY", 1L, closeCues, ExternalAudioModality.AD_Y_DOBLAJE)

        val d0 = scheduler.evaluateTick(5_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(d0.utteranceId, true)
        scheduler.onUtteranceStart(d0.utteranceId)

        // Mientras d0 está PLAYING, el tick en 6.4s (dentro de ventana de d1) NO despacha d1 (máximo 1 activa)
        assertNull(scheduler.evaluateTick(6_400L, true, true, 1.0f))

        // Al completarse d0, el siguiente tick despacha d1 inmediatamente
        assertTrue(scheduler.onUtteranceDone(d0.utteranceId))
        val d1 = scheduler.evaluateTick(6_500L, true, true, 1.0f)
        assertNotNull(d1)
        assertEquals("Frase dos.", d1!!.cue.text)
    }

    @Test
    fun G2_onErrorRecoverableAndNonRecoverable_neverMarksCompleted() {
        val clock = AtomicLong(8_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, sampleScript(), ExternalAudioModality.AD_Y_DOBLAJE)

        val d0 = scheduler.evaluateTick(5_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(d0.utteranceId, true)

        // Error recuperable dentro de ventana -> vuelve a PENDING (reintento acotado), NUNCA COMPLETED
        assertTrue(scheduler.onUtteranceError(d0.utteranceId, recoverable = true))
        assertEquals(CuePlaybackState.PENDING, scheduler.cuesSnapshot()[0].playbackState)
        assertEquals(0, scheduler.cuesSnapshot()[0].completedCount)
        assertTrue(scheduler.diagnosticsSnapshot().any { it.eventType == CueDiagnosticEventType.SEGMENT_RETRY })

        // Segundo intento -> error no recuperable -> INTERRUPTED, NUNCA COMPLETED
        val d0Retry = scheduler.evaluateTick(5_200L, true, true, 1.0f)!!
        scheduler.onSpeakResult(d0Retry.utteranceId, true)
        assertTrue(scheduler.onUtteranceError(d0Retry.utteranceId, recoverable = false))
        assertEquals(CuePlaybackState.INTERRUPTED, scheduler.cuesSnapshot()[0].playbackState)
        assertEquals(0, scheduler.cuesSnapshot()[0].completedCount)
    }

    @Test
    fun G3_watchdogDistinguishesNeverStartedVsSlowPlaying() {
        val clock = AtomicLong(10_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, sampleScript(), ExternalAudioModality.AD_Y_DOBLAJE)

        // Caso 1: frase que nunca recibió onStart -> expira tras START_TIMEOUT_MS
        val d0 = scheduler.evaluateTick(5_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(d0.utteranceId, true)
        clock.addAndGet(TimelineCueScheduler.START_TIMEOUT_MS - 500L)
        assertFalse(scheduler.checkWatchdog(d0.utteranceId))
        clock.addAndGet(1_000L)
        assertTrue(scheduler.checkWatchdog(d0.utteranceId))
        assertEquals(CuePlaybackState.INTERRUPTED, scheduler.cuesSnapshot()[0].playbackState)

        // Caso 2: frase que SÍ recibió onStart -> no expira por START_TIMEOUT_MS, respeta watchdogTimeoutMs
        val d1 = scheduler.evaluateTick(12_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(d1.utteranceId, true)
        assertTrue(scheduler.onUtteranceStart(d1.utteranceId))
        clock.addAndGet(TimelineCueScheduler.START_TIMEOUT_MS + 500L)
        assertFalse(scheduler.checkWatchdog(d1.utteranceId))
        clock.addAndGet(d1.watchdogTimeoutMs + 1_000L)
        assertTrue(scheduler.checkWatchdog(d1.utteranceId))
        assertEquals(CuePlaybackState.INTERRUPTED, scheduler.cuesSnapshot()[1].playbackState)
    }

    @Test
    fun G4_duplicateAndOutOfOrderCallbacks_ignoredCleanly() {
        val clock = AtomicLong(12_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.get() })
        scheduler.loadScript("KJsTVZJwRMY", 1L, sampleScript(), ExternalAudioModality.AD_Y_DOBLAJE)

        val d0 = scheduler.evaluateTick(5_000L, true, true, 1.0f)!!
        scheduler.onSpeakResult(d0.utteranceId, true)
        assertTrue(scheduler.onUtteranceStart(d0.utteranceId))
        assertTrue(scheduler.onUtteranceDone(d0.utteranceId))

        // onDone duplicado o callback de utterance inexistente -> ignorados sin lanzar error ni alterar historial
        assertFalse(scheduler.onUtteranceDone(d0.utteranceId))
        assertFalse(scheduler.onUtteranceStart("cue_s999_g999_#999"))
        assertFalse(scheduler.onUtteranceError(d0.utteranceId))
        assertEquals(1, scheduler.historySnapshot().size)
    }

    // =========================================================================
    // GRUPO H — Concurrencia
    // =========================================================================

    @Test
    fun H1_concurrentTicksCallbacksAndSessionSwitch_noCorruptionOrStaleMutation() {
        val clock = AtomicLong(20_000L)
        val scheduler = TimelineCueScheduler(monotonicTimeMsProvider = { clock.addAndGet(5L) })
        scheduler.loadScript("KJsTVZJwRMY", 1L, sampleScript(), ExternalAudioModality.AD_Y_DOBLAJE)

        val pool = Executors.newFixedThreadPool(4)
        try {
            val tasks = (0 until 4).map { worker ->
                Callable {
                    for (step in 0 until 80) {
                        val posMs = (step * 500L) % 45_000L
                        when (worker) {
                            0 -> {
                                val d = scheduler.evaluateTick(posMs, true, true, 1.0f)
                                if (d != null) {
                                    scheduler.onSpeakResult(d.utteranceId, true)
                                    scheduler.onUtteranceStart(d.utteranceId)
                                }
                            }
                            1 -> {
                                val uId = scheduler.activeUtteranceId
                                if (uId != null) {
                                    scheduler.onUtteranceDone(uId)
                                }
                            }
                            2 -> {
                                if (step % 10 == 0) {
                                    scheduler.onSeekConfirmed(posMs, isBackward = (step % 20 == 0))
                                } else {
                                    scheduler.onPauseConfirmed(posMs, allowCurrentUtteranceToFinish = true)
                                    scheduler.onResumeOrRecovery(posMs)
                                }
                            }
                            else -> {
                                if (step == 40) {
                                    scheduler.loadScript(
                                        newContentId = "KJsTVZJwRMY",
                                        newSessionId = 2L,
                                        segments = sampleScript(),
                                        newModality = ExternalAudioModality.AD_Y_DOBLAJE,
                                        preserveExistingIfSameContent = true,
                                    )
                                }
                                scheduler.cuesSnapshot()
                                scheduler.diagnosticsSnapshot()
                            }
                        }
                    }
                    true
                }
            }
            val results = pool.invokeAll(tasks, 15, TimeUnit.SECONDS)
            assertTrue(results.all { it.get() })
            assertEquals("KJsTVZJwRMY", scheduler.currentContentId)
            assertEquals(4, scheduler.cuesSnapshot().size)
        } finally {
            pool.shutdownNow()
        }
    }
}
