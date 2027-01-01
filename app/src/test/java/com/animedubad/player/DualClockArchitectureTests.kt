package com.animedubad.player

import com.animedubad.player.acoustic.AcousticClockEvent
import com.animedubad.player.acoustic.AcousticClockEventType
import com.animedubad.player.acoustic.AcousticObserverClock
import com.animedubad.player.acoustic.AcousticSyncStatus
import com.animedubad.player.acoustic.ContinuousPlaybackClock
import com.animedubad.player.acoustic.DualClockDiagnosticsLog
import com.animedubad.player.acoustic.EventApplicationStatus
import com.animedubad.player.acoustic.ExternalUtteranceTracker
import com.animedubad.player.acoustic.MatchConfidence
import com.animedubad.player.acoustic.ReferenceMetadata
import com.animedubad.player.acoustic.SyncTickOutcome
import com.animedubad.player.player.PlaybackSessionCoordinator
import com.animedubad.player.player.PlaybackSyncSink
import com.animedubad.player.player.PlayerThreadGuard
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

/**
 * Suite determinista de Fase 16E.2.5:
 * Valida la arquitectura de Doble Reloj (ContinuousPlaybackClock + AcousticObserverClock),
 * protocolo de eventos tipados/inmutables, continuidad TTS (H1, H2, H3) y diagnóstico.
 */
class DualClockArchitectureTests {

    private val metaEp1 = ReferenceMetadata(
        contentId = "KJsTVZJwRMY",
        title = "Dimash Ep 1",
        edition = "YouTube Original",
        referenceId = "ref_ep1",
        durationSec = 1034.0,
    )

    private fun outcome(
        status: AcousticSyncStatus,
        posSec: Double? = 60.0,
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

    // H1-1, H1-2, H1-3 y H2-14: Principal avanza durante sospecha, ventana insuficiente y desconocida; 0 stops en eventos provisionales
    @Test
    fun h1_principalClockContinuesAdvancingAcrossAllProvisionalDetections() {
        var nowMs = 1_000L
        val diag = DualClockDiagnosticsLog()
        val principal = ContinuousPlaybackClock(sessionId = 1L, monotonicTimeMsProvider = { nowMs }, diagnostics = diag)
        val observer = AcousticObserverClock(sessionId = 1L, monotonicTimeMsProvider = { nowMs })

        // Enganche inicial en 30.0 s
        val initEvents = observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 30.0), MatchConfidence.CONFIRMED, 0.0, null)
        assertEquals(1, initEvents.size)
        val r0 = principal.applyEvent(initEvents.first())
        assertEquals(EventApplicationStatus.APPLIED_CONFIRMED, r0.status)
        assertTrue(principal.isAdvancing)

        // 3 s después: 1 ventana insuficiente (POSSIBLE_PAUSE / POSSIBLE_SIGNAL_LOSS)
        nowMs += 3_000L
        val dipEvents = observer.observeOutcome(outcome(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, 30.0), MatchConfidence.INSUFFICIENT, 33.0, "ref_ep1")
        assertTrue(dipEvents.all { it.eventType.isProvisional })
        dipEvents.forEach { evt ->
            val res = principal.applyEvent(evt)
            assertEquals(EventApplicationStatus.IGNORED_PROVISIONAL, res.status)
            assertTrue("El reloj principal NO debe detenerse ante sospecha", res.principalIsAdvancing)
            assertTrue("Frase actual debe continuar", res.ttsPermissions.allowCurrentUtteranceToFinish)
            assertTrue("Nuevas frases permitidas mientras principal avanza", res.ttsPermissions.allowNewUtteranceToStart)
        }

        // 2 s después: reloj principal sigue avanzando continuamente (35.0 s)
        nowMs += 2_000L
        assertEquals(35_000L, principal.currentPositionMs)
        assertTrue(principal.isAdvancing)

        // Contenido desconocido en investigación (no confirmado como otro contenido conocido)
        val unkEvents = observer.observeOutcome(outcome(AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO, 35.0), MatchConfidence.UNKNOWN, 35.0, "ref_ep1")
        unkEvents.forEach { evt ->
            val res = principal.applyEvent(evt)
            assertEquals(EventApplicationStatus.IGNORED_PROVISIONAL, res.status)
            assertTrue(principal.isAdvancing)
            assertTrue(res.ttsPermissions.allowCurrentUtteranceToFinish)
        }
        assertTrue("Ningún evento provisional debe registrar stopReason", diag.snapshot().none { it.stopReason != null })
    }

    // H1-4 y H1-5: Marcador provisional rechazado y marcador provisional vencido (EVENT_REJECTED / EVENT_EXPIRED)
    @Test
    fun h1_provisionalMarkerRejectedAndExpired_keepPrincipalContinuous() {
        var nowMs = 1_000L
        val principal = ContinuousPlaybackClock(sessionId = 1L, monotonicTimeMsProvider = { nowMs })
        val observer = AcousticObserverClock(sessionId = 1L, monotonicTimeMsProvider = { nowMs }, provisionalMarkerTtlMs = 6_000L)

        observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 10.0), MatchConfidence.CONFIRMED, 0.0, null)
            .forEach { principal.applyEvent(it) }

        // Marcador provisional -> descartado al confirmar contenido (EVENT_REJECTED + CONFIRMED_RECOVERY)
        nowMs += 3_000L
        observer.observeOutcome(outcome(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, 10.0), MatchConfidence.INSUFFICIENT, 13.0, "ref_ep1")
            .forEach { principal.applyEvent(it) }
        assertNotNull(observer.activeMarker)

        nowMs += 3_000L
        val recEvents = observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 16.0, recovered = true), MatchConfidence.CONFIRMED, 16.0, "ref_ep1")
        assertTrue(recEvents.any { it.eventType == AcousticClockEventType.EVENT_REJECTED })
        assertTrue(recEvents.any { it.eventType == AcousticClockEventType.CONFIRMED_RECOVERY })
        recEvents.forEach { principal.applyEvent(it) }
        assertTrue(principal.isAdvancing)

        // Nuevo marcador provisional que expira sin confirmación -> EVENT_EXPIRED
        nowMs += 3_000L
        observer.observeOutcome(outcome(AcousticSyncStatus.SALTO_TEMPORAL, 90.0, driftSec = +70.0), MatchConfidence.CONFIRMED, 19.0, "ref_ep1")
            .forEach { principal.applyEvent(it) }
        assertNotNull(observer.activeMarker)
        assertTrue(principal.isAdvancing)

        nowMs += 7_000L
        val expEvt = observer.checkMarkerExpiration(26.0)
        assertNotNull(expEvt)
        assertEquals(AcousticClockEventType.EVENT_EXPIRED, expEvt!!.eventType)
        val expRes = principal.applyEvent(expEvt)
        assertEquals(EventApplicationStatus.IGNORED_PROVISIONAL, expRes.status)
        assertTrue("Tras expirar marcador, el principal sigue continuo", principal.isAdvancing)
    }

    // H1-6 y H2-3: Confirmación de pausa detiene avance principal, deja terminar frase actual e impide nuevas
    @Test
    fun h1_h2_confirmedPause_stopsPrincipalAllowsCurrentFinishBlocksNew() {
        var nowMs = 1_000L
        val principal = ContinuousPlaybackClock(sessionId = 1L, monotonicTimeMsProvider = { nowMs })
        val observer = AcousticObserverClock(sessionId = 1L, monotonicTimeMsProvider = { nowMs })

        observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 50.0), MatchConfidence.CONFIRMED, 0.0, null)
            .forEach { principal.applyEvent(it) }

        // 1ª ventana silencio -> provisional (principal sigue)
        nowMs += 3_000L
        observer.observeOutcome(outcome(AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE, 50.0), MatchConfidence.INSUFFICIENT, 53.0, "ref_ep1")
            .forEach { principal.applyEvent(it) }
        assertTrue(principal.isAdvancing)

        // Explicitly confirmed pause remains supported by the principal protocol.
        nowMs += 3_000L
        val possible = observer.observeOutcome(outcome(AcousticSyncStatus.SILENCIO_PROBABLE, 50.0), MatchConfidence.INSUFFICIENT, 56.0, "ref_ep1").last()
        assertEquals(AcousticClockEventType.POSSIBLE_PAUSE, possible.eventType)
        val pauseRes = principal.applyEvent(possible.copy(
            eventType = AcousticClockEventType.CONFIRMED_PAUSE,
            previousPositionSec = 53.0,
            candidatePositionSec = 53.0,
            confirmationEvidence = "Explicit pause confirmation for protocol test",
        ))
        assertEquals(EventApplicationStatus.APPLIED_CONFIRMED, pauseRes.status)
        assertFalse(principal.isAdvancing)
        assertEquals(53.0, pauseRes.principalPositionSec, 0.01)
        assertTrue(pauseRes.ttsPermissions.allowCurrentUtteranceToFinish)
        assertFalse(pauseRes.ttsPermissions.allowNewUtteranceToStart)
    }

    @Test
    fun sustainedSilenceNeverFreezesPrincipalOrBlocksNewCues() {
        var nowMs = 1_000L
        val principal = ContinuousPlaybackClock(sessionId = 1L, monotonicTimeMsProvider = { nowMs })
        val observer = AcousticObserverClock(sessionId = 1L, monotonicTimeMsProvider = { nowMs })
        // Silence before initial lock must not start narration.
        observer.observeOutcome(outcome(AcousticSyncStatus.SILENCIO_PROBABLE, null), MatchConfidence.INSUFFICIENT, 0.0, null)
            .forEach { principal.applyEvent(it) }
        assertFalse(principal.isAdvancing)
        assertFalse(principal.currentTtsPermissions.allowNewUtteranceToStart)
        observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 50.0), MatchConfidence.CONFIRMED, 0.0, null)
            .forEach { principal.applyEvent(it) }
        repeat(12) { i ->
            nowMs += 3_000L
            val pos = 50.0 + (i + 1) * 3
            val events = observer.observeOutcome(outcome(AcousticSyncStatus.SILENCIO_PROBABLE, 50.0), MatchConfidence.INSUFFICIENT, pos, "ref_ep1")
            assertTrue(events.none { it.eventType.isConfirmed })
            events.forEach { event ->
                val r = principal.applyEvent(event)
                assertEquals(EventApplicationStatus.IGNORED_PROVISIONAL, r.status)
                assertTrue(r.principalIsAdvancing)
                assertTrue(r.ttsPermissions.allowCurrentUtteranceToFinish)
                assertTrue(r.ttsPermissions.allowNewUtteranceToStart)
            }
            assertEquals((pos * 1000).toLong(), principal.currentPositionMs)
        }
        // Audio comes back at the expected position: do not stop or replay cues.
        val events = observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 86.0, recovered = true), MatchConfidence.CONFIRMED, 86.0, "ref_ep1")
        events.forEach {
            val r = principal.applyEvent(it)
            assertTrue(r.principalIsAdvancing)
            assertTrue(r.ttsPermissions.allowNewUtteranceToStart)
            assertFalse(r.shouldRealignSegments)
            assertFalse(r.shouldResetSessionContext)
        }
        assertEquals(86_000L, principal.currentPositionMs)
    }

    // H1-7, H1-8 y H2-11: Confirmación de adelanto y retroceso
    @Test
    fun h1_h2_confirmedSeekForwardAndBackward_reanchorAndStopOutOfContextPhrase() {
        var nowMs = 1_000L
        val principal = ContinuousPlaybackClock(sessionId = 1L, monotonicTimeMsProvider = { nowMs })
        val observer = AcousticObserverClock(sessionId = 1L, monotonicTimeMsProvider = { nowMs })

        observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 40.0), MatchConfidence.CONFIRMED, 0.0, null)
            .forEach { principal.applyEvent(it) }

        // 1ª ventana salto adelante -> POSSIBLE_SEEK_FORWARD (NO detiene principal)
        nowMs += 3_000L
        val pFwd = observer.observeOutcome(outcome(AcousticSyncStatus.SALTO_TEMPORAL, 140.0, driftSec = +97.0), MatchConfidence.CONFIRMED, 43.0, "ref_ep1")
        assertEquals(AcousticClockEventType.POSSIBLE_SEEK_FORWARD, pFwd.last().eventType)
        principal.applyEvent(pFwd.last())
        assertEquals(43_000L, principal.currentPositionMs)

        // 2ª ventana confirma salto -> CONFIRMED_SEEK_FORWARD
        nowMs += 3_000L
        val cFwd = observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 143.0, recovered = true), MatchConfidence.CONFIRMED, 46.0, "ref_ep1")
        assertEquals(AcousticClockEventType.CONFIRMED_SEEK_FORWARD, cFwd.last().eventType)
        val fwdRes = principal.applyEvent(cFwd.last())
        assertEquals(143.0, fwdRes.principalPositionSec, 0.01)
        assertFalse("Salto confirmado cancela frase anterior descontextualizada", fwdRes.ttsPermissions.allowCurrentUtteranceToFinish)
        assertTrue(fwdRes.shouldRealignSegments)

        // Retroceso confirmado
        nowMs += 3_000L
        observer.observeOutcome(outcome(AcousticSyncStatus.SALTO_TEMPORAL, 20.0, driftSec = -126.0), MatchConfidence.CONFIRMED, 146.0, "ref_ep1")
            .forEach { principal.applyEvent(it) }
        nowMs += 3_000L
        val cBwd = observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 23.0, recovered = true), MatchConfidence.CONFIRMED, 149.0, "ref_ep1")
        assertEquals(AcousticClockEventType.CONFIRMED_SEEK_BACKWARD, cBwd.last().eventType)
        val bwdRes = principal.applyEvent(cBwd.last())
        assertEquals(23.0, bwdRes.principalPositionSec, 0.01)
    }

    // H1-9 y H2-10: Cambio de contenido confirmado invalida obra anterior
    @Test
    fun h1_h2_confirmedContentChange_invalidatesOldContentAndResetsContext() {
        var nowMs = 1_000L
        val principal = ContinuousPlaybackClock(sessionId = 1L, monotonicTimeMsProvider = { nowMs })
        val observer = AcousticObserverClock(sessionId = 1L, monotonicTimeMsProvider = { nowMs })

        observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 70.0), MatchConfidence.CONFIRMED, 0.0, null)
            .forEach { principal.applyEvent(it) }

        nowMs += 3_000L
        val changeEvts = observer.observeOutcome(
            outcome(AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO, 73.0, note = "El audio coincide con otro contenido distinto al bloqueado."),
            MatchConfidence.CONFIRMED,
            73.0,
            "ref_ep1",
        )
        assertEquals(AcousticClockEventType.CONFIRMED_CONTENT_CHANGE, changeEvts.last().eventType)
        val res = principal.applyEvent(changeEvts.last())
        assertEquals(EventApplicationStatus.APPLIED_CONFIRMED, res.status)
        assertFalse(res.ttsPermissions.allowCurrentUtteranceToFinish)
        assertFalse(res.ttsPermissions.allowNewUtteranceToStart)
        assertTrue(res.shouldResetSessionContext)
    }

    // H1-11, H1-12 y H1-13: Evento duplicado (idempotente), atrasado (secuencia obsoleta) y de sesión anterior
    @Test
    fun h1_rejectsDuplicateStaleSequenceAndWrongSessionEvents() {
        var nowMs = 1_000L
        val principal = ContinuousPlaybackClock(sessionId = 5L, monotonicTimeMsProvider = { nowMs })

        val validEvt = AcousticClockEvent(
            eventId = "evt_5_1",
            sessionId = 5L,
            sequenceNumber = 2L,
            eventType = AcousticClockEventType.CONFIRMED_RECOVERY,
            monotonicTimestamp = nowMs,
            previousReferenceId = null,
            candidateReferenceId = "ref_ep1",
            previousPositionSec = 0.0,
            candidatePositionSec = 25.0,
            confidence = MatchConfidence.CONFIRMED,
            confirmationEvidence = "init",
            expirationTimestamp = nowMs + 10_000L,
        )
        assertEquals(EventApplicationStatus.APPLIED_CONFIRMED, principal.applyEvent(validEvt).status)

        // Duplicado exacto -> idempotente
        assertEquals(EventApplicationStatus.IGNORED_DUPLICATE, principal.applyEvent(validEvt).status)

        // Secuencia atrasada (1 <= 2) -> rechazado
        val staleSeq = validEvt.copy(eventId = "evt_5_stale", sequenceNumber = 1L)
        assertEquals(EventApplicationStatus.REJECTED_STALE_SEQUENCE, principal.applyEvent(staleSeq).status)

        // Sesión anterior (sessionId = 4 != 5) -> rechazado
        val oldSession = validEvt.copy(eventId = "evt_4_old", sessionId = 4L, sequenceNumber = 99L)
        assertEquals(EventApplicationStatus.REJECTED_WRONG_SESSION, principal.applyEvent(oldSession).status)
    }

    // H2-5, H2-6, H2-7, H2-8 y H2-9: Watchdog frase lenta vs bloqueada y callbacks TTS atrasados
    @Test
    fun h2_watchdogDistinguishesSlowStartedUtteranceFromBlockedNeverStarted() {
        var nowMs = 10_000L
        val tracker = ExternalUtteranceTracker(monotonicTimeMsProvider = { nowMs })

        // Frase lenta que SÍ inició (onStart recibido): estimada 10 s -> margen 25 s
        val slow = tracker.prepareUtterance(0, estimatedSpeechSec = 10.0)
        tracker.onSpeakDispatchResult(slow, true)
        assertTrue(tracker.onUtteranceStart(slow.utteranceId))
        nowMs += 18_000L
        assertFalse("Frase lenta activa dentro del margen generoso NO debe cortarse", tracker.isWatchdogExpired())
        assertTrue(tracker.onUtteranceDone(slow.utteranceId))

        // Frase bloqueada que NUNCA recibió onStart -> expira tras START_TIMEOUT_MS*2 (10 s)
        val stuck = tracker.prepareUtterance(1, estimatedSpeechSec = 10.0)
        tracker.onSpeakDispatchResult(stuck, true)
        nowMs += 11_000L
        assertTrue("Frase que nunca inició debe expirar por watchdog", tracker.isWatchdogExpired())
        assertTrue(tracker.onWatchdogTriggered())

        // Callback onError / onDone atrasado de utterance anterior -> descartado
        assertFalse(tracker.onUtteranceError(slow.utteranceId))
        assertFalse(tracker.onUtteranceDone(stuck.utteranceId))
    }

    // H3: Concurrencia (procesamiento en DefaultDispatcher, entrega a hilo propietario, cierre durante callbacks)
    @Test
    fun h3_concurrentObserverAndPrincipal_deliverStrictlyOnOwnerThread() = runBlocking {
        val ownerExec = Executors.newSingleThreadExecutor { r -> Thread(r, "DualClockMain") }
        try {
            val ownerTid = AtomicLong(-1L)
            val initLatch = CountDownLatch(1)
            ownerExec.execute {
                ownerTid.set(Thread.currentThread().id)
                initLatch.countDown()
            }
            assertTrue(initLatch.await(3, TimeUnit.SECONDS))

            val violations = AtomicInteger(0)
            val updatesLatch = CountDownLatch(1)
            val sink = object : PlaybackSyncSink {
                override fun onClockStateChanged(playing: Boolean) {
                    try {
                        PlayerThreadGuard.assertOwnerThread(ownerTid.get())
                    } catch (_: Throwable) {
                        violations.incrementAndGet()
                    }
                }

                override fun onClockTimeUpdate(positionSec: Float) {
                    try {
                        PlayerThreadGuard.assertOwnerThread(ownerTid.get())
                        if (positionSec >= 40f) updatesLatch.countDown()
                    } catch (_: Throwable) {
                        violations.incrementAndGet()
                    }
                }

                override fun onClockSessionReset(targetSec: Double) {
                    try {
                        PlayerThreadGuard.assertOwnerThread(ownerTid.get())
                    } catch (_: Throwable) {
                        violations.incrementAndGet()
                    }
                }
            }

            val coordinator = PlaybackSessionCoordinator(sink, sinkDispatcher = { ownerExec.execute(it) })
            val principal = ContinuousPlaybackClock(sessionId = 1L)
            val observer = AcousticObserverClock(sessionId = 1L)
            val act = coordinator.activateSession(principal, sourceKey = "external:dual_thread")
            assertTrue(act.accepted)

            withContext(Dispatchers.Default) {
                val evts = observer.observeOutcome(outcome(AcousticSyncStatus.SINCRONIZADO, 42.0), MatchConfidence.CONFIRMED, 0.0, null)
                evts.forEach { principal.applyEvent(it) }
                coordinator.dispatchTick(act.sessionId)
            }

            assertTrue(updatesLatch.await(3, TimeUnit.SECONDS))
            assertEquals("Cero accesos fuera del hilo propietario", 0, violations.get())
            coordinator.release()
            assertFalse(principal.isOperational)
        } finally {
            ownerExec.shutdownNow()
        }
    }
}
