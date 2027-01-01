package com.animedubad.player.acoustic

import com.animedubad.player.player.ClockPlaybackState
import com.animedubad.player.player.ClockPositionConfidence
import com.animedubad.player.player.PlaybackClock
import com.animedubad.player.player.PlaybackClockSnapshot
import com.animedubad.player.player.PlaybackSyncMode
import kotlin.math.abs

enum class EventApplicationStatus {
    APPLIED_CONFIRMED,
    IGNORED_PROVISIONAL,
    IGNORED_DUPLICATE,
    REJECTED_WRONG_SESSION,
    REJECTED_STALE_SEQUENCE,
    REJECTED_EXPIRED,
    REJECTED_INVALID_POSITION,
    REJECTED_INCOMPATIBLE_REFERENCE,
    REJECTED_RELEASED,
}

data class EventApplicationResult(
    val status: EventApplicationStatus,
    val principalPositionSec: Double,
    val principalIsAdvancing: Boolean,
    val ttsPermissions: DualClockTtsPermissions,
    val shouldRealignSegments: Boolean = false,
    val shouldResetSessionContext: Boolean = false,
)

/**
 * RELOJ PRINCIPAL — ContinuousPlaybackClock (Fase 16E.2.5)
 *
 * Única fuente temporal que consulta el motor de AD y Dub durante pantalla externa:
 * - Prioriza la CONTINUIDAD de reproducción.
 * - Avanza continuamente mediante ancla monotónica mientras no exista una interrupción CONFIRMADA.
 * - NUNCA se detiene, ni cambia de referencia, ni corta TTS ante eventos provisionales
 *   (POSSIBLE_PAUSE, POSSIBLE_SIGNAL_LOSS, POSSIBLE_SEEK_*, POSSIBLE_CONTENT_CHANGE, etc.).
 * - Valida estrictamente sessionId, sequenceNumber, idempotencia (eventId), expiración y referencia.
 */
class ContinuousPlaybackClock(
    val sessionId: Long,
    initialReferenceId: String? = null,
    private val monotonicTimeMsProvider: () -> Long = { System.nanoTime() / 1_000_000L },
    val diagnostics: DualClockDiagnosticsLog = DualClockDiagnosticsLog(),
) : PlaybackClock {

    private val lock = Any()

    @Volatile
    private var released: Boolean = false

    private var anchorPositionSec: Double = 0.0
    private var anchorMonotonicMs: Long = monotonicTimeMsProvider()
    private var playingContinuous: Boolean = false
    private var activeReferenceId: String? = initialReferenceId
    private var lastConfirmedEvent: AcousticClockEvent? = null
    private var lastAppliedSequenceNumber: Long = 0L
    private val appliedEventIds = LinkedHashSet<String>()
    private var currentPermissions: DualClockTtsPermissions = DualClockTtsPermissions(
        allowCurrentUtteranceToFinish = true,
        allowNewUtteranceToStart = false,
    )

    override val mode: PlaybackSyncMode = PlaybackSyncMode.EXTERNAL_ACOUSTIC
    override val canSeek: Boolean = false
    override val canControlPlaybackPause: Boolean = false

    val currentReferenceId: String?
        get() = synchronized(lock) { activeReferenceId }

    val latestConfirmedEvent: AcousticClockEvent?
        get() = synchronized(lock) { lastConfirmedEvent }

    val currentTtsPermissions: DualClockTtsPermissions
        get() = synchronized(lock) { currentPermissions }

    private fun computePositionSecLocked(nowMs: Long): Double {
        if (!playingContinuous) return anchorPositionSec.coerceAtLeast(0.0)
        val elapsedSec = ((nowMs - anchorMonotonicMs).coerceAtLeast(0L)) / 1000.0
        return (anchorPositionSec + elapsedSec).coerceAtLeast(0.0)
    }

    override val currentPositionMs: Long
        get() = synchronized(lock) {
            (computePositionSecLocked(monotonicTimeMsProvider()) * 1000.0).toLong().coerceAtLeast(0L)
        }

    override val isAdvancing: Boolean
        get() = synchronized(lock) { !released && playingContinuous }

    override val playbackState: ClockPlaybackState
        get() = synchronized(lock) {
            when {
                released -> ClockPlaybackState.UNAVAILABLE
                playingContinuous -> ClockPlaybackState.PLAYING
                lastConfirmedEvent == null -> ClockPlaybackState.IDLE
                else -> ClockPlaybackState.PAUSED
            }
        }

    override val positionConfidence: ClockPositionConfidence
        get() = synchronized(lock) {
            if (released) ClockPositionConfidence.UNAVAILABLE else ClockPositionConfidence.ESTIMATED
        }

    override val isOperational: Boolean
        get() = !released

    /**
     * Aplica un evento proveniente del Reloj Secundario.
     * Solo los eventos CONFIRMADOS válidos alteran la línea temporal principal.
     * Los eventos provisionales se registran para diagnóstico pero JAMÁS detienen el reloj ni el TTS.
     */
    fun applyEvent(event: AcousticClockEvent, observerStateLabel: String = "observer"): EventApplicationResult {
        val nowMs = monotonicTimeMsProvider()
        val result: EventApplicationResult = synchronized(lock) {
            val currentPos = computePositionSecLocked(nowMs)
            if (released) {
                return@synchronized EventApplicationResult(
                    status = EventApplicationStatus.REJECTED_RELEASED,
                    principalPositionSec = currentPos,
                    principalIsAdvancing = false,
                    ttsPermissions = currentPermissions,
                )
            }
            if (event.sessionId != sessionId) {
                return@synchronized EventApplicationResult(
                    status = EventApplicationStatus.REJECTED_WRONG_SESSION,
                    principalPositionSec = currentPos,
                    principalIsAdvancing = playingContinuous,
                    ttsPermissions = currentPermissions,
                )
            }
            if (event.eventId in appliedEventIds) {
                return@synchronized EventApplicationResult(
                    status = EventApplicationStatus.IGNORED_DUPLICATE,
                    principalPositionSec = currentPos,
                    principalIsAdvancing = playingContinuous,
                    ttsPermissions = currentPermissions,
                )
            }
            if (event.sequenceNumber <= lastAppliedSequenceNumber) {
                return@synchronized EventApplicationResult(
                    status = EventApplicationStatus.REJECTED_STALE_SEQUENCE,
                    principalPositionSec = currentPos,
                    principalIsAdvancing = playingContinuous,
                    ttsPermissions = currentPermissions,
                )
            }
            if (event.candidatePositionSec.isNaN() || event.candidatePositionSec.isInfinite() || event.candidatePositionSec < 0.0) {
                return@synchronized EventApplicationResult(
                    status = EventApplicationStatus.REJECTED_INVALID_POSITION,
                    principalPositionSec = currentPos,
                    principalIsAdvancing = playingContinuous,
                    ttsPermissions = currentPermissions,
                )
            }
            if (event.expirationTimestamp > 0L && nowMs > event.expirationTimestamp) {
                return@synchronized EventApplicationResult(
                    status = EventApplicationStatus.REJECTED_EXPIRED,
                    principalPositionSec = currentPos,
                    principalIsAdvancing = playingContinuous,
                    ttsPermissions = currentPermissions,
                )
            }

            // REGLA FUNDAMENTAL: Los marcadores provisionales o rechazados/expirados
            // NO modifican el reloj principal ni detienen AD/Dub.
            if (!event.eventType.isConfirmed) {
                return@synchronized EventApplicationResult(
                    status = EventApplicationStatus.IGNORED_PROVISIONAL,
                    principalPositionSec = currentPos,
                    principalIsAdvancing = playingContinuous,
                    ttsPermissions = currentPermissions,
                )
            }

            // Validar compatibilidad de referencia en eventos que exigen misma obra
            val requiresSameReference = event.eventType == AcousticClockEventType.CONFIRMED_SEEK_FORWARD ||
                event.eventType == AcousticClockEventType.CONFIRMED_SEEK_BACKWARD
            if (requiresSameReference && activeReferenceId != null &&
                event.candidateReferenceId != null &&
                event.candidateReferenceId != activeReferenceId
            ) {
                return@synchronized EventApplicationResult(
                    status = EventApplicationStatus.REJECTED_INCOMPATIBLE_REFERENCE,
                    principalPositionSec = currentPos,
                    principalIsAdvancing = playingContinuous,
                    ttsPermissions = currentPermissions,
                )
            }

            appliedEventIds.add(event.eventId)
            if (appliedEventIds.size > 512) {
                val first = appliedEventIds.first()
                appliedEventIds.remove(first)
            }
            lastAppliedSequenceNumber = event.sequenceNumber
            lastConfirmedEvent = event

            when (event.eventType) {
                AcousticClockEventType.CONFIRMED_PAUSE -> {
                    // Conservar la posición del instante real de la pausa; permitir terminar frase actual; impedir nuevas
                    anchorPositionSec = event.previousPositionSec.coerceAtLeast(0.0)
                    anchorMonotonicMs = nowMs
                    playingContinuous = false
                    currentPermissions = DualClockTtsPermissions(
                        allowCurrentUtteranceToFinish = true,
                        allowNewUtteranceToStart = false,
                    )
                    EventApplicationResult(
                        status = EventApplicationStatus.APPLIED_CONFIRMED,
                        principalPositionSec = anchorPositionSec,
                        principalIsAdvancing = false,
                        ttsPermissions = currentPermissions,
                    )
                }

                AcousticClockEventType.CONFIRMED_SEEK_FORWARD,
                AcousticClockEventType.CONFIRMED_SEEK_BACKWARD -> {
                    anchorPositionSec = event.candidatePositionSec
                    anchorMonotonicMs = nowMs
                    playingContinuous = true
                    currentPermissions = DualClockTtsPermissions(
                        allowCurrentUtteranceToFinish = false,
                        allowNewUtteranceToStart = true,
                        stopReason = "confirmed_seek_${event.eventType.name.lowercase()}",
                        stopCallerMethod = "ContinuousPlaybackClock.applyEvent",
                    )
                    EventApplicationResult(
                        status = EventApplicationStatus.APPLIED_CONFIRMED,
                        principalPositionSec = anchorPositionSec,
                        principalIsAdvancing = true,
                        ttsPermissions = currentPermissions,
                        shouldRealignSegments = true,
                    )
                }

                AcousticClockEventType.CONFIRMED_CONTENT_CHANGE,
                AcousticClockEventType.CONFIRMED_EDITION_CHANGE -> {
                    activeReferenceId = event.candidateReferenceId
                    anchorPositionSec = event.candidatePositionSec
                    anchorMonotonicMs = nowMs
                    playingContinuous = false
                    currentPermissions = DualClockTtsPermissions(
                        allowCurrentUtteranceToFinish = false,
                        allowNewUtteranceToStart = false,
                        stopReason = "confirmed_${event.eventType.name.lowercase()}",
                        stopCallerMethod = "ContinuousPlaybackClock.applyEvent",
                    )
                    EventApplicationResult(
                        status = EventApplicationStatus.APPLIED_CONFIRMED,
                        principalPositionSec = anchorPositionSec,
                        principalIsAdvancing = false,
                        ttsPermissions = currentPermissions,
                        shouldRealignSegments = true,
                        shouldResetSessionContext = true,
                    )
                }

                AcousticClockEventType.CONFIRMED_RECOVERY -> {
                    val wasPausedOrUnstarted = !playingContinuous
                    val refChanged = activeReferenceId != null &&
                        event.candidateReferenceId != null &&
                        activeReferenceId != event.candidateReferenceId

                    if (activeReferenceId == null && event.candidateReferenceId != null) {
                        activeReferenceId = event.candidateReferenceId
                    } else if (refChanged) {
                        activeReferenceId = event.candidateReferenceId
                    }

                    val driftFromPrincipal = abs(event.candidatePositionSec - currentPos)
                    val shouldReanchor = wasPausedOrUnstarted || refChanged || driftFromPrincipal > 0.35
                    if (shouldReanchor) {
                        anchorPositionSec = event.candidatePositionSec
                        anchorMonotonicMs = nowMs
                    }
                    playingContinuous = true
                    currentPermissions = DualClockTtsPermissions(
                        allowCurrentUtteranceToFinish = !refChanged,
                        allowNewUtteranceToStart = true,
                        stopReason = if (refChanged) "confirmed_recovery_new_reference" else null,
                        stopCallerMethod = if (refChanged) "ContinuousPlaybackClock.applyEvent" else null,
                    )
                    EventApplicationResult(
                        status = EventApplicationStatus.APPLIED_CONFIRMED,
                        principalPositionSec = computePositionSecLocked(nowMs),
                        principalIsAdvancing = true,
                        ttsPermissions = currentPermissions,
                        shouldRealignSegments = wasPausedOrUnstarted || refChanged || driftFromPrincipal > 1.5,
                        shouldResetSessionContext = refChanged,
                    )
                }

                else -> EventApplicationResult(
                    status = EventApplicationStatus.IGNORED_PROVISIONAL,
                    principalPositionSec = currentPos,
                    principalIsAdvancing = playingContinuous,
                    ttsPermissions = currentPermissions,
                )
            }
        }

        diagnostics.record(
            DualClockDiagnosticRecord(
                monotonicTimestampMs = nowMs,
                sessionId = sessionId,
                eventId = event.eventId,
                principalClockState = if (result.principalIsAdvancing) "PLAYING" else "PAUSED",
                observerClockState = observerStateLabel,
                principalPositionSec = result.principalPositionSec,
                candidateAcousticPositionSec = event.candidatePositionSec,
                eventType = event.eventType.name,
                decisionStatus = result.status.name,
                stopReason = result.ttsPermissions.stopReason,
                stopCallerMethod = result.ttsPermissions.stopCallerMethod,
                allowCurrentUtteranceToFinish = result.ttsPermissions.allowCurrentUtteranceToFinish,
                allowNewUtteranceToStart = result.ttsPermissions.allowNewUtteranceToStart,
            )
        )
        return result
    }

    override fun snapshot(): PlaybackClockSnapshot = synchronized(lock) {
        val nowMs = monotonicTimeMsProvider()
        val posMs = (computePositionSecLocked(nowMs) * 1000.0).toLong().coerceAtLeast(0L)
        PlaybackClockSnapshot(
            positionMs = posMs,
            playbackState = playbackState,
            isAdvancing = !released && playingContinuous,
            canSeek = false,
            canControlPlaybackPause = false,
            mode = PlaybackSyncMode.EXTERNAL_ACOUSTIC,
            confidence = positionConfidence,
            statusReason = lastConfirmedEvent?.confirmationEvidence ?: "Reloj principal continuo",
        )
    }

    override fun seekTo(positionMs: Long): Boolean = false

    override fun setPlaying(playing: Boolean): Boolean = false

    override fun resetToStart() {
        synchronized(lock) {
            anchorPositionSec = 0.0
            anchorMonotonicMs = monotonicTimeMsProvider()
            playingContinuous = false
            lastConfirmedEvent = null
            currentPermissions = DualClockTtsPermissions(
                allowCurrentUtteranceToFinish = false,
                allowNewUtteranceToStart = false,
                stopReason = "reset_to_start",
                stopCallerMethod = "ContinuousPlaybackClock.resetToStart",
            )
        }
    }

    override fun release() {
        synchronized(lock) {
            released = true
            playingContinuous = false
            currentPermissions = DualClockTtsPermissions(
                allowCurrentUtteranceToFinish = false,
                allowNewUtteranceToStart = false,
                stopReason = "clock_released",
                stopCallerMethod = "ContinuousPlaybackClock.release",
            )
        }
    }
}

/**
 * RELOJ SECUNDARIO — AcousticObserverClock (Fase 16E.2.5)
 *
 * Responsable de observar el motor acústico, crear marcadores provisionales,
 * confirmar o descartar eventos y emitir [AcousticClockEvent] inmutables.
 * NUNCA controla directamente el TTS ni detiene el reloj principal por una sospecha.
 */
class AcousticObserverClock(
    val sessionId: Long,
    private val monotonicTimeMsProvider: () -> Long = { System.nanoTime() / 1_000_000L },
    private val provisionalMarkerTtlMs: Long = DEFAULT_MARKER_TTL_MS,
) {
    companion object {
        const val DEFAULT_MARKER_TTL_MS = 12_000L
        const val CONFIRMED_EVENT_TTL_MS = 10_000L
        const val CONFIRMED_SEEK_DELTA_THRESHOLD_SEC = 1.5
    }

    data class ProvisionalMarker(
        val markerType: AcousticClockEventType,
        val createdAtMs: Long,
        val expirationTimestamp: Long,
        val principalPosAtDetectionSec: Double,
        val candidatePosSec: Double,
        val candidateRefId: String?,
    )

    private var sequenceCounter: Long = 0L
    var activeMarker: ProvisionalMarker? = null
        private set
    var lastObservedMonotonicMs: Long = 0L
        private set
    var lastObservedPositionSec: Double? = null
        private set
    var lastObservedReferenceId: String? = null
        private set
    var lastObservedEdition: String? = null
        private set
    var lastConfidence: MatchConfidence = MatchConfidence.INSUFFICIENT
        private set
    var hasEmittedInitialLock: Boolean = false
        private set

    private fun nextEvent(
        type: AcousticClockEventType,
        nowMs: Long,
        prevRef: String?,
        candRef: String?,
        prevPosSec: Double,
        candPosSec: Double,
        confidence: MatchConfidence,
        evidence: String,
        ttlMs: Long = CONFIRMED_EVENT_TTL_MS,
    ): AcousticClockEvent {
        sequenceCounter += 1L
        return AcousticClockEvent(
            eventId = "evt_s${sessionId}_#${sequenceCounter}_${type.name}",
            sessionId = sessionId,
            sequenceNumber = sequenceCounter,
            eventType = type,
            monotonicTimestamp = nowMs,
            previousReferenceId = prevRef,
            candidateReferenceId = candRef,
            previousPositionSec = prevPosSec.coerceAtLeast(0.0),
            candidatePositionSec = candPosSec.coerceAtLeast(0.0),
            confidence = confidence,
            confirmationEvidence = evidence,
            expirationTimestamp = nowMs + ttlMs,
        )
    }

    /**
     * Comprueba si un marcador provisional expiró sin confirmación.
     * Si expira, emite EVENT_EXPIRED y lo descarta sin detener el reloj principal.
     */
    fun checkMarkerExpiration(principalPositionSec: Double): AcousticClockEvent? {
        val marker = activeMarker ?: return null
        val nowMs = monotonicTimeMsProvider()
        if (nowMs <= marker.expirationTimestamp) return null
        activeMarker = null
        return nextEvent(
            type = AcousticClockEventType.EVENT_EXPIRED,
            nowMs = nowMs,
            prevRef = lastObservedReferenceId,
            candRef = marker.candidateRefId,
            prevPosSec = principalPositionSec,
            candPosSec = marker.candidatePosSec,
            confidence = lastConfidence,
            evidence = "Marcador provisional ${marker.markerType.name} expirado sin confirmación.",
        )
    }

    /**
     * Evalúa el resultado de una ventana acústica de 6 s y devuelve los eventos a enviar
     * al Reloj Principal (provisionales para diagnóstico o confirmados para aplicar).
     */
    fun observeOutcome(
        outcome: SyncTickOutcome,
        confidence: MatchConfidence,
        principalPositionSec: Double,
        principalReferenceId: String?,
    ): List<AcousticClockEvent> {
        val nowMs = monotonicTimeMsProvider()
        lastObservedMonotonicMs = nowMs
        lastConfidence = confidence
        outcome.estimatedMovieSec?.let { lastObservedPositionSec = it }
        outcome.activeReferenceId?.let { lastObservedReferenceId = it }
        outcome.activeMetadata?.edition?.let { lastObservedEdition = it }

        val events = mutableListOf<AcousticClockEvent>()
        checkMarkerExpiration(principalPositionSec)?.let { events.add(it) }

        val candPos = (outcome.estimatedMovieSec ?: principalPositionSec).coerceAtLeast(0.0)
        val candRef = outcome.activeReferenceId ?: principalReferenceId

        when (outcome.status) {
            AcousticSyncStatus.SINCRONIZADO -> {
                val prevMarker = activeMarker
                activeMarker = null

                if (!hasEmittedInitialLock) {
                    hasEmittedInitialLock = true
                    events.add(
                        nextEvent(
                            type = AcousticClockEventType.CONFIRMED_RECOVERY,
                            nowMs = nowMs,
                            prevRef = principalReferenceId,
                            candRef = candRef,
                            prevPosSec = principalPositionSec,
                            candPosSec = candPos,
                            confidence = confidence,
                            evidence = "Enganche inicial confirmado.",
                        )
                    )
                    return events
                }

                val hasValidConfirmedPosition = (confidence == MatchConfidence.CONFIRMED && outcome.estimatedMovieSec != null)
                val sameReference = (principalReferenceId == null || candRef == null || candRef == principalReferenceId)
                val deltaFromPrincipal = candPos - principalPositionSec
                fun classifyConfirmedSyncEvent(): AcousticClockEventType {
                    if (!hasValidConfirmedPosition || !sameReference) {
                        return AcousticClockEventType.CONFIRMED_RECOVERY
                    }
                    return when {
                        deltaFromPrincipal < -CONFIRMED_SEEK_DELTA_THRESHOLD_SEC -> AcousticClockEventType.CONFIRMED_SEEK_BACKWARD
                        deltaFromPrincipal > CONFIRMED_SEEK_DELTA_THRESHOLD_SEC -> AcousticClockEventType.CONFIRMED_SEEK_FORWARD
                        else -> AcousticClockEventType.CONFIRMED_RECOVERY
                    }
                }

                when (prevMarker?.markerType) {
                    AcousticClockEventType.POSSIBLE_SEEK_FORWARD -> {
                        events.add(
                            nextEvent(
                                type = AcousticClockEventType.CONFIRMED_SEEK_FORWARD,
                                nowMs = nowMs,
                                prevRef = principalReferenceId,
                                candRef = candRef,
                                prevPosSec = principalPositionSec,
                                candPosSec = candPos,
                                confidence = confidence,
                                evidence = "Salto hacia adelante confirmado tras segunda ventana coherente.",
                            )
                        )
                    }

                    AcousticClockEventType.POSSIBLE_SEEK_BACKWARD -> {
                        events.add(
                            nextEvent(
                                type = AcousticClockEventType.CONFIRMED_SEEK_BACKWARD,
                                nowMs = nowMs,
                                prevRef = principalReferenceId,
                                candRef = candRef,
                                prevPosSec = principalPositionSec,
                                candPosSec = candPos,
                                confidence = confidence,
                                evidence = "Retroceso confirmado tras segunda ventana coherente.",
                            )
                        )
                    }

                    AcousticClockEventType.POSSIBLE_PAUSE,
                    AcousticClockEventType.POSSIBLE_SIGNAL_LOSS,
                    AcousticClockEventType.POSSIBLE_CONTENT_CHANGE -> {
                        val resolvedType = classifyConfirmedSyncEvent()
                        events.add(
                            nextEvent(
                                type = AcousticClockEventType.EVENT_REJECTED,
                                nowMs = nowMs,
                                prevRef = principalReferenceId,
                                candRef = candRef,
                                prevPosSec = principalPositionSec,
                                candPosSec = candPos,
                                confidence = confidence,
                                evidence = "Sospecha ${prevMarker.markerType.name} descartada al confirmar contenido.",
                            )
                        )
                        events.add(
                            nextEvent(
                                type = resolvedType,
                                nowMs = nowMs,
                                prevRef = principalReferenceId,
                                candRef = candRef,
                                prevPosSec = principalPositionSec,
                                candPosSec = candPos,
                                confidence = confidence,
                                evidence = when (resolvedType) {
                                    AcousticClockEventType.CONFIRMED_SEEK_BACKWARD ->
                                        "Retroceso confirmado tras interrupción (delta=${"%.2f".format(deltaFromPrincipal)} s)."
                                    AcousticClockEventType.CONFIRMED_SEEK_FORWARD ->
                                        "Adelanto confirmado tras interrupción (delta=${"%.2f".format(deltaFromPrincipal)} s)."
                                    else ->
                                        "Recuperación confirmada en misma referencia."
                                },
                            )
                        )
                    }

                    else -> {
                        // Seguimiento continuo normal, recuperación sin marcador o tras marcador expirado
                        if (outcome.recoveredFromInterruption || outcome.recoveredFromUnidentified ||
                            abs(deltaFromPrincipal) > 0.35
                        ) {
                            val resolvedType = classifyConfirmedSyncEvent()
                            events.add(
                                nextEvent(
                                    type = resolvedType,
                                    nowMs = nowMs,
                                    prevRef = principalReferenceId,
                                    candRef = candRef,
                                    prevPosSec = principalPositionSec,
                                    candPosSec = candPos,
                                    confidence = confidence,
                                    evidence = when (resolvedType) {
                                        AcousticClockEventType.CONFIRMED_SEEK_BACKWARD ->
                                            "Retroceso confirmado sin marcador previo (delta=${"%.2f".format(deltaFromPrincipal)} s)."
                                        AcousticClockEventType.CONFIRMED_SEEK_FORWARD ->
                                            "Adelanto confirmado sin marcador previo (delta=${"%.2f".format(deltaFromPrincipal)} s)."
                                        else ->
                                            "Ajuste continuo confirmado."
                                    },
                                )
                            )
                        }
                    }
                }
            }

            AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE -> {
                val isSilenceHint = outcome.note.contains("silencio", ignoreCase = true) ||
                    confidence == MatchConfidence.INSUFFICIENT
                val markerType = if (isSilenceHint) {
                    AcousticClockEventType.POSSIBLE_PAUSE
                } else {
                    AcousticClockEventType.POSSIBLE_SIGNAL_LOSS
                }
                if (activeMarker == null) {
                    activeMarker = ProvisionalMarker(
                        markerType = markerType,
                        createdAtMs = nowMs,
                        expirationTimestamp = nowMs + provisionalMarkerTtlMs,
                        principalPosAtDetectionSec = principalPositionSec,
                        candidatePosSec = candPos,
                        candidateRefId = candRef,
                    )
                }
                events.add(
                    nextEvent(
                        type = markerType,
                        nowMs = nowMs,
                        prevRef = principalReferenceId,
                        candRef = candRef,
                        prevPosSec = principalPositionSec,
                        candPosSec = candPos,
                        confidence = confidence,
                        evidence = "Detección provisional: ${outcome.note}",
                    )
                )
            }

            AcousticSyncStatus.SILENCIO_PROBABLE -> {
                // Low RMS cannot distinguish an intentional soundtrack silence from a TV pause.
                // Even repeated silent windows are provisional; never freeze the principal clock.
                if (activeMarker?.markerType != AcousticClockEventType.POSSIBLE_PAUSE) {
                    activeMarker = ProvisionalMarker(
                        markerType = AcousticClockEventType.POSSIBLE_PAUSE,
                        createdAtMs = nowMs,
                        expirationTimestamp = nowMs + provisionalMarkerTtlMs,
                        principalPosAtDetectionSec = principalPositionSec,
                        candidatePosSec = candPos,
                        candidateRefId = candRef,
                    )
                }
                events.add(
                    nextEvent(
                        type = AcousticClockEventType.POSSIBLE_PAUSE,
                        nowMs = nowMs,
                        prevRef = principalReferenceId,
                        candRef = candRef,
                        prevPosSec = principalPositionSec,
                        candPosSec = candPos,
                        confidence = confidence,
                        evidence = "Silencio ambiental probable; no confirma una pausa de la TV.",
                    )
                )
            }

            AcousticSyncStatus.SALTO_TEMPORAL -> {
                // 1ª ventana de salto -> marcador provisional; NO detiene el reloj principal
                val seekType = if (outcome.driftSec >= 0.0) {
                    AcousticClockEventType.POSSIBLE_SEEK_FORWARD
                } else {
                    AcousticClockEventType.POSSIBLE_SEEK_BACKWARD
                }
                activeMarker = ProvisionalMarker(
                    markerType = seekType,
                    createdAtMs = nowMs,
                    expirationTimestamp = nowMs + provisionalMarkerTtlMs,
                    principalPosAtDetectionSec = principalPositionSec,
                    candidatePosSec = candPos,
                    candidateRefId = candRef,
                )
                events.add(
                    nextEvent(
                        type = seekType,
                        nowMs = nowMs,
                        prevRef = principalReferenceId,
                        candRef = candRef,
                        prevPosSec = principalPositionSec,
                        candPosSec = candPos,
                        confidence = confidence,
                        evidence = "Posible salto detectado (drift=${outcome.driftSec} s); esperando confirmación.",
                    )
                )
            }

            AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO -> {
                // Distinguir cambio a otro contenido conocido (CONFIRMED_CONTENT_CHANGE)
                // de contenido desconocido / no indexado (POSSIBLE_CONTENT_CHANGE: sigue investigando sin detener reloj principal)
                val matchedDifferentKnownWork = outcome.note.contains("otro contenido distinto", ignoreCase = true)
                if (matchedDifferentKnownWork) {
                    activeMarker = null
                    events.add(
                        nextEvent(
                            type = AcousticClockEventType.CONFIRMED_CONTENT_CHANGE,
                            nowMs = nowMs,
                            prevRef = principalReferenceId,
                            candRef = null,
                            prevPosSec = principalPositionSec,
                            candPosSec = 0.0,
                            confidence = confidence,
                            evidence = "Cambio de contenido confirmado hacia otra obra distinta.",
                        )
                    )
                } else {
                    if (activeMarker?.markerType != AcousticClockEventType.POSSIBLE_CONTENT_CHANGE) {
                        activeMarker = ProvisionalMarker(
                            markerType = AcousticClockEventType.POSSIBLE_CONTENT_CHANGE,
                            createdAtMs = nowMs,
                            expirationTimestamp = nowMs + provisionalMarkerTtlMs,
                            principalPosAtDetectionSec = principalPositionSec,
                            candidatePosSec = candPos,
                            candidateRefId = null,
                        )
                    }
                    events.add(
                        nextEvent(
                            type = AcousticClockEventType.POSSIBLE_CONTENT_CHANGE,
                            nowMs = nowMs,
                            prevRef = principalReferenceId,
                            candRef = null,
                            prevPosSec = principalPositionSec,
                            candPosSec = candPos,
                            confidence = confidence,
                            evidence = "Contenido desconocido en investigación (sin etiquetar como anuncio).",
                        )
                    )
                }
            }

            AcousticSyncStatus.EDICION_DIFERENTE -> {
                val candEditionRef = outcome.ambiguousEditions.firstOrNull()?.referenceId
                activeMarker = ProvisionalMarker(
                    markerType = AcousticClockEventType.POSSIBLE_EDITION_CHANGE,
                    createdAtMs = nowMs,
                    expirationTimestamp = nowMs + provisionalMarkerTtlMs,
                    principalPosAtDetectionSec = principalPositionSec,
                    candidatePosSec = candPos,
                    candidateRefId = candEditionRef,
                )
                events.add(
                    nextEvent(
                        type = AcousticClockEventType.POSSIBLE_EDITION_CHANGE,
                        nowMs = nowMs,
                        prevRef = principalReferenceId,
                        candRef = candEditionRef,
                        prevPosSec = principalPositionSec,
                        candPosSec = candPos,
                        confidence = confidence,
                        evidence = "Posible edición diferente; requiere confirmación del usuario.",
                    )
                )
            }

            AcousticSyncStatus.ESCUCHANDO,
            AcousticSyncStatus.INACTIVO,
            AcousticSyncStatus.ERROR_CAPTURA -> Unit
        }
        return events
    }

    /**
     * Emite confirmación explícita cuando el usuario selecciona otra edición.
     */
    fun confirmUserEditionSelection(
        newReferenceId: String,
        principalPositionSec: Double,
        principalReferenceId: String?,
    ): AcousticClockEvent {
        val nowMs = monotonicTimeMsProvider()
        activeMarker = null
        return nextEvent(
            type = AcousticClockEventType.CONFIRMED_EDITION_CHANGE,
            nowMs = nowMs,
            prevRef = principalReferenceId,
            candRef = newReferenceId,
            prevPosSec = principalPositionSec,
            candPosSec = principalPositionSec,
            confidence = MatchConfidence.CONFIRMED,
            evidence = "Edición seleccionada explícitamente por el usuario: $newReferenceId.",
        )
    }

    fun reset() {
        activeMarker = null
        hasEmittedInitialLock = false
        lastObservedPositionSec = null
        lastObservedReferenceId = null
        lastObservedEdition = null
    }
}
