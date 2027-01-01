package com.animedubad.player.acoustic

import com.animedubad.player.data.ScriptSegment
import com.animedubad.player.player.ExternalAudioModality
import com.animedubad.player.player.ExternalScreenExtendedAdPolicy
import com.animedubad.player.player.TtsRateCalculator

/**
 * Estados explícitos del ciclo de vida de cada segmento del guion.
 * Reglas:
 * - speak() == SUCCESS -> QUEUED (NUNCA COMPLETED).
 * - onStart válido -> PLAYING.
 * - Solo un onDone válido -> COMPLETED.
 * - onError -> nunca marca COMPLETED.
 */
enum class CuePlaybackState {
    PENDING,
    READY,
    QUEUED,
    PLAYING,
    COMPLETED,
    INTERRUPTED,
    SKIPPED,
    INVALIDATED,
}

enum class CueDiagnosticEventType {
    SEGMENT_SELECTED,
    SEGMENT_QUEUED,
    SEGMENT_STARTED,
    SEGMENT_COMPLETED,
    SEGMENT_INTERRUPTED,
    SEGMENT_SKIPPED,
    SEGMENT_REACTIVATED,
    SEGMENT_INVALIDATED,
    SEGMENT_RETRY,
}

data class CueDiagnosticRecord(
    val monotonicTimestampMs: Long,
    val eventType: CueDiagnosticEventType,
    val segmentId: String,
    val contentId: String,
    val sessionId: Long,
    val segmentType: String,
    val principalPositionMs: Long,
    val startTimeMs: Long,
    val endTimeMs: Long,
    val previousState: CuePlaybackState,
    val newState: CuePlaybackState,
    val utteranceId: String?,
    val reason: String,
    val speakResult: String? = null,
    val callbackReceived: String? = null,
    val actualStartTimestampMs: Long? = null,
    val completionTimestampMs: Long? = null,
)

/**
 * Registro inmutable de historial de reproducciones completadas (separado de la elegibilidad actual).
 */
data class CueCompletionHistoryEntry(
    val segmentId: String,
    val sessionId: Long,
    val generation: Long,
    val utteranceId: String,
    val completedAtMonotonicMs: Long,
)

/**
 * Modelo de vinculación estable entre un segmento del guion y su estado de programación/utterance.
 */
data class TimelineCue(
    val segmentId: String,
    val contentId: String,
    val sessionId: Long,
    val segmentType: String, // "ad" o "dialogue"
    val startTimeMs: Long,
    val endTimeMs: Long,
    val text: String,
    val scriptSegment: ScriptSegment,
    var utteranceId: String? = null,
    var generation: Long = 1L,
    var playbackState: CuePlaybackState = CuePlaybackState.PENDING,
    var attemptCount: Int = 0,
    var lastAttemptTimestampMs: Long? = null,
    var actualStartTimestampMs: Long? = null,
    var completionTimestampMs: Long? = null,
    var completedCount: Int = 0,
)

/**
 * Solicitud validada y lista para enviarse al motor TextToSpeech (máximo 1 activa a la vez).
 */
data class ReadyCueDispatch(
    val cue: TimelineCue,
    val utteranceId: String,
    val generation: Long,
    val speechRate: Float,
    val estimatedSpeechSec: Double,
    val watchdogTimeoutMs: Long,
)

/**
 * Programador lógico determinista (Timeline Cue Scheduler) — Fase 16E.2.6.
 *
 * - Consulta exclusivamente la posición y estado del Reloj Principal (nunca posiciones acústicas provisionales).
 * - Mantiene la cola lógica en SonorAD con máximo UNA utterance activa en TextToSpeech.
 * - Separa historial de reproducción (playbackHistory / completedCount) de elegibilidad actual (playbackState).
 * - Permite reactivar segmentos elegibles tras un retroceso confirmado sin duplicarlos en avance continuo.
 * - Nunca marca segmentos futuros como consumidos durante una pausa.
 */
class TimelineCueScheduler(
    private val monotonicTimeMsProvider: () -> Long = { System.nanoTime() / 1_000_000L },
    private val maxDiagnosticEntries: Int = 180,
) {
    companion object {
        const val LOOKAHEAD_MS = 300L
        const val REWIND_REACTIVATE_MARGIN_MS = 500L
        const val BACKWARD_JUMP_THRESHOLD_MS = 500L
        const val MAX_RETRIES_PER_CUE = 2
        const val START_TIMEOUT_MS = 5_000L
        const val MIN_WATCHDOG_MS = 6_000L
        const val MAX_WATCHDOG_MS = 35_000L
        const val WATCHDOG_BUFFER_MS = 5_000L

        fun stableSegmentId(contentId: String, seg: ScriptSegment, ordinal: Int): String {
            val startMs = (seg.startSec.coerceAtLeast(0.0) * 1000.0).toLong()
            val endMs = (seg.endSec.coerceAtLeast(seg.startSec) * 1000.0).toLong()
            val hash = seg.text.trim().hashCode().toUInt().toString(16)
            return "${contentId.trim()}:${seg.type}:$startMs:$endMs:$ordinal:$hash"
        }
    }

    private data class ActiveDispatch(
        val cue: TimelineCue,
        val utteranceId: String,
        val sessionId: Long,
        val generation: Long,
        val dispatchedAtMs: Long,
        val maxDurationMs: Long,
        var started: Boolean = false,
    )

    private val lock = Any()
    private var contentId: String = ""
    private var sessionId: Long = 0L
    private var generation: Long = 1L
    private var utteranceSeq: Long = 0L
    private var lastPrincipalPosMs: Long = 0L
    private var modality: ExternalAudioModality = ExternalAudioModality.AD_Y_DOBLAJE

    private val cues = ArrayList<TimelineCue>()
    private var activeDispatch: ActiveDispatch? = null
    private val completionHistory = ArrayList<CueCompletionHistoryEntry>()
    private val diagnostics = ArrayDeque<CueDiagnosticRecord>(maxDiagnosticEntries)

    val currentSessionId: Long get() = synchronized(lock) { sessionId }
    val currentGeneration: Long get() = synchronized(lock) { generation }
    val currentContentId: String get() = synchronized(lock) { contentId }
    val hasActiveUtterance: Boolean get() = synchronized(lock) { activeDispatch != null }
    val activeUtteranceId: String? get() = synchronized(lock) { activeDispatch?.utteranceId }

    fun cuesSnapshot(): List<TimelineCue> = synchronized(lock) { cues.map { it.copy() } }
    fun historySnapshot(): List<CueCompletionHistoryEntry> = synchronized(lock) { completionHistory.toList() }
    fun diagnosticsSnapshot(): List<CueDiagnosticRecord> = synchronized(lock) { diagnostics.toList() }

    /**
     * Carga un guion en el programador para una sesión y modalidad concretas.
     * Invalida cualquier programación de contenido anterior para evitar contaminación.
     */
    fun loadScript(
        newContentId: String,
        newSessionId: Long,
        segments: List<ScriptSegment>,
        newModality: ExternalAudioModality,
        preserveExistingIfSameContent: Boolean = false,
    ) {
        synchronized(lock) {
            val sameContent = preserveExistingIfSameContent &&
                contentId.equals(newContentId.trim(), ignoreCase = true) &&
                modality == newModality &&
                cues.isNotEmpty()

            if (sameContent) {
                sessionId = newSessionId
                generation += 1L
                activeDispatch = null
                return
            }

            if (cues.isNotEmpty()) {
                val now = monotonicTimeMsProvider()
                cues.forEach { old ->
                    if (old.playbackState != CuePlaybackState.INVALIDATED) {
                        val prev = old.playbackState
                        old.playbackState = CuePlaybackState.INVALIDATED
                        logLocked(
                            now,
                            CueDiagnosticEventType.SEGMENT_INVALIDATED,
                            old,
                            prev,
                            CuePlaybackState.INVALIDATED,
                            "content_or_script_replaced",
                        )
                    }
                }
            }

            contentId = newContentId.trim()
            sessionId = newSessionId
            modality = newModality
            generation += 1L
            activeDispatch = null
            cues.clear()

            val plan = ExternalScreenExtendedAdPolicy.buildPlayableSegments(segments, newModality)
            plan.playableSegments.forEachIndexed { idx, seg ->
                val startMs = (seg.startSec.coerceAtLeast(0.0) * 1000.0).toLong()
                val endMs = (maxOf(seg.endSec, seg.startSec + 0.5) * 1000.0).toLong()
                cues.add(
                    TimelineCue(
                        segmentId = stableSegmentId(contentId, seg, idx),
                        contentId = contentId,
                        sessionId = newSessionId,
                        segmentType = seg.type,
                        startTimeMs = startMs,
                        endTimeMs = endMs,
                        text = seg.text.trim(),
                        scriptSegment = seg,
                        generation = generation,
                        playbackState = CuePlaybackState.PENDING,
                    )
                )
            }
        }
    }

    /**
     * Evalúa el guion contra la posición actual del Reloj Principal.
     * Devuelve como máximo UN [ReadyCueDispatch] cuando:
     * - El reloj principal está avanzando.
     * - Se permiten nuevas utterances.
     * - No hay ninguna utterance activa en el canal TTS.
     * - Existe un segmento PENDING/READY cuyo intervalo corresponde a [principalPosMs].
     */
    fun evaluateTick(
        principalPosMs: Long,
        isPrincipalAdvancing: Boolean,
        allowNewUtteranceToStart: Boolean,
        baseSpeechRate: Float,
    ): ReadyCueDispatch? {
        synchronized(lock) {
            val safePosMs = principalPosMs.coerceAtLeast(0L)
            val previousPosMs = lastPrincipalPosMs
            lastPrincipalPosMs = safePosMs
            val nowMs = monotonicTimeMsProvider()

            // Red de seguridad: detectar retroceso neto del Reloj Principal (> 500 ms) aunque no
            // llegara un evento explícito de seek. Nunca se dispara en avance monotónico normal.
            if (previousPosMs > 0L && safePosMs + BACKWARD_JUMP_THRESHOLD_MS < previousPosMs) {
                reactivateBackwardLocked(
                    nowMs = nowMs,
                    safePosMs = safePosMs,
                    reason = "tick_backward_jump_safety_net",
                    incrementGenerationAndCancelActive = true,
                )
            }

            // No enviar ni consumir segmentos si el reloj principal está detenido o no permite nuevas frases
            if (!isPrincipalAdvancing || !allowNewUtteranceToStart || cues.isEmpty()) {
                return null
            }

            // Cola lógica controlada: máximo 1 utterance activa en TextToSpeech a la vez
            if (activeDispatch != null) {
                return null
            }

            val currentSec = safePosMs / 1000.0
            val triggerMs = safePosMs + LOOKAHEAD_MS

            for (i in cues.indices) {
                val cue = cues[i]
                if (cue.playbackState != CuePlaybackState.PENDING && cue.playbackState != CuePlaybackState.READY) {
                    continue
                }
                if (cue.text.isBlank()) {
                    transitionLocked(nowMs, cue, CuePlaybackState.SKIPPED, CueDiagnosticEventType.SEGMENT_SKIPPED, "empty_text")
                    continue
                }

                val maxLateMs = if (cue.segmentType == "ad") {
                    (ExternalScreenExtendedAdPolicy.MAX_AD_LATE_SEC * 1000.0).toLong()
                } else {
                    (ExternalScreenExtendedAdPolicy.MAX_DIALOGUE_LATE_SEC * 1000.0).toLong()
                }

                // Segmento ya vencido -> marcar SKIPPED sin reproducir en ráfaga
                if (safePosMs > cue.startTimeMs + maxLateMs) {
                    transitionLocked(nowMs, cue, CuePlaybackState.SKIPPED, CueDiagnosticEventType.SEGMENT_SKIPPED, "expired_segment")
                    continue
                }

                // Segmento futuro -> todavía no corresponde (nunca programar anticipadamente)
                if (triggerMs < cue.startTimeMs) {
                    break
                }

                // Dentro de ventana elegible: validar política externa de AD/Dub
                val nextStartSec = cues.getOrNull(i + 1)?.let { it.startTimeMs / 1000.0 }
                val policyDecision = ExternalScreenExtendedAdPolicy.evaluateSegmentDelivery(
                    seg = cue.scriptSegment,
                    currentSec = currentSec,
                    baseSpeechRate = baseSpeechRate,
                    isAcousticSyncReliable = true,
                    nextSegmentStartSec = nextStartSec,
                )
                if (!policyDecision.shouldDeliver) {
                    transitionLocked(
                        nowMs,
                        cue,
                        CuePlaybackState.SKIPPED,
                        CueDiagnosticEventType.SEGMENT_SKIPPED,
                        policyDecision.skipReason ?: "policy_skipped",
                    )
                    continue
                }

                // Seleccionar como READY y preparar solicitud única
                transitionLocked(nowMs, cue, CuePlaybackState.READY, CueDiagnosticEventType.SEGMENT_SELECTED, "within_window")

                utteranceSeq += 1L
                val uId = "cue_s${sessionId}_g${generation}_#${utteranceSeq}"
                val words = cue.text.split(Regex("\\s+")).size.coerceAtLeast(1)
                val safeRate = policyDecision.speechRate.coerceIn(TtsRateCalculator.MIN_RATE, TtsRateCalculator.MAX_RATE)
                val estSec = words / (2.7 * safeRate)
                val watchdogMs = ((estSec * 2000.0).toLong() + WATCHDOG_BUFFER_MS).coerceIn(MIN_WATCHDOG_MS, MAX_WATCHDOG_MS)

                cue.utteranceId = uId
                cue.generation = generation
                cue.attemptCount += 1
                cue.lastAttemptTimestampMs = nowMs

                activeDispatch = ActiveDispatch(
                    cue = cue,
                    utteranceId = uId,
                    sessionId = sessionId,
                    generation = generation,
                    dispatchedAtMs = nowMs,
                    maxDurationMs = watchdogMs,
                    started = false,
                )
                return ReadyCueDispatch(
                    cue = cue,
                    utteranceId = uId,
                    generation = generation,
                    speechRate = safeRate,
                    estimatedSpeechSec = estSec,
                    watchdogTimeoutMs = watchdogMs,
                )
            }
            return null
        }
    }

    /**
     * Registra el resultado de TextToSpeech.speak():
     * - SUCCESS -> QUEUED (NUNCA COMPLETED).
     * - ERROR -> libera canal y reintenta si procede, sin marcar COMPLETED.
     */
    fun onSpeakResult(utteranceId: String, acceptedByTts: Boolean) {
        synchronized(lock) {
            val active = activeDispatch ?: return
            if (active.utteranceId != utteranceId) return
            val nowMs = monotonicTimeMsProvider()
            val cue = active.cue

            if (acceptedByTts) {
                transitionLocked(
                    nowMs,
                    cue,
                    CuePlaybackState.QUEUED,
                    CueDiagnosticEventType.SEGMENT_QUEUED,
                    "tts_speak_success",
                    speakResult = "SUCCESS",
                )
            } else {
                activeDispatch = null
                if (cue.attemptCount < MAX_RETRIES_PER_CUE) {
                    transitionLocked(
                        nowMs,
                        cue,
                        CuePlaybackState.PENDING,
                        CueDiagnosticEventType.SEGMENT_RETRY,
                        "tts_speak_error_retry",
                        speakResult = "ERROR",
                    )
                } else {
                    transitionLocked(
                        nowMs,
                        cue,
                        CuePlaybackState.INTERRUPTED,
                        CueDiagnosticEventType.SEGMENT_INTERRUPTED,
                        "tts_speak_error_max_retries",
                        speakResult = "ERROR",
                    )
                }
            }
        }
    }

    /**
     * Callback onStart: pasa QUEUED -> PLAYING solo si coincide utteranceId, sesión y generación.
     */
    fun onUtteranceStart(utteranceId: String?): Boolean {
        synchronized(lock) {
            val active = activeDispatch ?: return false
            if (utteranceId == null || active.utteranceId != utteranceId) return false
            if (active.sessionId != sessionId || active.generation != generation) return false
            val nowMs = monotonicTimeMsProvider()
            active.started = true
            active.cue.actualStartTimestampMs = nowMs
            transitionLocked(
                nowMs,
                active.cue,
                CuePlaybackState.PLAYING,
                CueDiagnosticEventType.SEGMENT_STARTED,
                "tts_on_start",
                callbackReceived = "onStart",
            )
            return true
        }
    }

    /**
     * Callback onDone: ÚNICA transición válida a COMPLETED.
     * Libera el canal y devuelve true para que el caller dispare un nuevo tick inmediato.
     */
    fun onUtteranceDone(utteranceId: String?): Boolean {
        synchronized(lock) {
            val active = activeDispatch ?: return false
            if (utteranceId == null || active.utteranceId != utteranceId) return false
            if (active.sessionId != sessionId || active.generation != generation) return false
            val nowMs = monotonicTimeMsProvider()
            val cue = active.cue
            activeDispatch = null

            if (cue.playbackState == CuePlaybackState.COMPLETED) {
                return false
            }
            cue.completionTimestampMs = nowMs
            cue.completedCount += 1
            completionHistory.add(
                CueCompletionHistoryEntry(
                    segmentId = cue.segmentId,
                    sessionId = sessionId,
                    generation = generation,
                    utteranceId = utteranceId,
                    completedAtMonotonicMs = nowMs,
                )
            )
            transitionLocked(
                nowMs,
                cue,
                CuePlaybackState.COMPLETED,
                CueDiagnosticEventType.SEGMENT_COMPLETED,
                "tts_on_done",
                callbackReceived = "onDone",
            )
            return true
        }
    }

    /**
     * Callback onError: NUNCA marca COMPLETED. Libera el canal y decide reintento acotado o INTERRUPTED.
     */
    fun onUtteranceError(utteranceId: String?, recoverable: Boolean = true): Boolean {
        synchronized(lock) {
            val active = activeDispatch ?: return false
            if (utteranceId != null && active.utteranceId != utteranceId) return false
            if (active.sessionId != sessionId || active.generation != generation) return false
            val nowMs = monotonicTimeMsProvider()
            val cue = active.cue
            activeDispatch = null

            val maxLateMs = if (cue.segmentType == "ad") {
                (ExternalScreenExtendedAdPolicy.MAX_AD_LATE_SEC * 1000.0).toLong()
            } else {
                (ExternalScreenExtendedAdPolicy.MAX_DIALOGUE_LATE_SEC * 1000.0).toLong()
            }
            val stillInWindow = lastPrincipalPosMs <= cue.startTimeMs + maxLateMs
            if (recoverable && cue.attemptCount < MAX_RETRIES_PER_CUE && stillInWindow) {
                transitionLocked(
                    nowMs,
                    cue,
                    CuePlaybackState.PENDING,
                    CueDiagnosticEventType.SEGMENT_RETRY,
                    "tts_on_error_recoverable",
                    callbackReceived = "onError",
                )
            } else {
                transitionLocked(
                    nowMs,
                    cue,
                    CuePlaybackState.INTERRUPTED,
                    CueDiagnosticEventType.SEGMENT_INTERRUPTED,
                    if (recoverable) "tts_on_error_out_of_window_or_max_retries" else "tts_on_error_non_recoverable",
                    callbackReceived = "onError",
                )
            }
            return true
        }
    }

    /**
     * Comprueba si la utterance activa superó el watchdog (distingue bloqueo antes de onStart vs frase lenta).
     */
    fun checkWatchdog(expectedUtteranceId: String? = null): Boolean {
        synchronized(lock) {
            val active = activeDispatch ?: return false
            if (expectedUtteranceId != null && active.utteranceId != expectedUtteranceId) return false
            val nowMs = monotonicTimeMsProvider()
            val elapsed = nowMs - active.dispatchedAtMs
            val expired = if (active.started) {
                elapsed > active.maxDurationMs
            } else {
                elapsed > START_TIMEOUT_MS
            }
            if (!expired) return false

            activeDispatch = null
            transitionLocked(
                nowMs,
                active.cue,
                CuePlaybackState.INTERRUPTED,
                CueDiagnosticEventType.SEGMENT_INTERRUPTED,
                if (active.started) "watchdog_playing_timeout" else "watchdog_never_started",
            )
            return true
        }
    }

    /**
     * Pausa confirmada:
     * - Conserva todos los segmentos futuros en PENDING (nunca los marca consumidos).
     * - Si una solicitud estaba en QUEUED (sin onStart), la revierte a PENDING e invalida su utteranceId.
     * - Si estaba en PLAYING y no se permite terminar, la marca INTERRUPTED.
     */
    fun onPauseConfirmed(principalPosMs: Long, allowCurrentUtteranceToFinish: Boolean) {
        synchronized(lock) {
            lastPrincipalPosMs = principalPosMs.coerceAtLeast(0L)
            val nowMs = monotonicTimeMsProvider()
            val active = activeDispatch ?: return

            if (!active.started && active.cue.playbackState == CuePlaybackState.QUEUED) {
                generation += 1L
                activeDispatch = null
                transitionLocked(
                    nowMs,
                    active.cue,
                    CuePlaybackState.PENDING,
                    CueDiagnosticEventType.SEGMENT_REACTIVATED,
                    "pause_cancelled_unstarted_queued_cue",
                )
            } else if (!allowCurrentUtteranceToFinish) {
                generation += 1L
                activeDispatch = null
                transitionLocked(
                    nowMs,
                    active.cue,
                    CuePlaybackState.INTERRUPTED,
                    CueDiagnosticEventType.SEGMENT_INTERRUPTED,
                    "pause_stopped_active_cue",
                )
            }
        }
    }

    /**
     * Reanudación tras pausa o recuperación del micrófono:
     * - Conserva la posición anterior antes de sobrescribir [lastPrincipalPosMs].
     * - Si la nueva posición retrocedió más de [BACKWARD_JUMP_THRESHOLD_MS], ejecuta la reactivación
     *   hacia atrás incrementando generación e invalidando utterances obsoletas.
     * - Si no hubo retroceso, reevalúa alrededor de [principalPosMs] sin borrar el historial completado.
     */
    fun onResumeOrRecovery(principalPosMs: Long) {
        synchronized(lock) {
            val safePosMs = principalPosMs.coerceAtLeast(0L)
            val previousPosMs = lastPrincipalPosMs
            lastPrincipalPosMs = safePosMs
            val nowMs = monotonicTimeMsProvider()

            if (previousPosMs > 0L && safePosMs + BACKWARD_JUMP_THRESHOLD_MS < previousPosMs) {
                reactivateBackwardLocked(
                    nowMs = nowMs,
                    safePosMs = safePosMs,
                    reason = "recovery_backward_jump_detected",
                    incrementGenerationAndCancelActive = true,
                )
                return
            }

            // Si había una solicitud QUEUED que nunca arrancó, limpiarla antes de reevaluar
            activeDispatch?.let { active ->
                if (!active.started) {
                    generation += 1L
                    activeDispatch = null
                    transitionLocked(
                        nowMs,
                        active.cue,
                        CuePlaybackState.PENDING,
                        CueDiagnosticEventType.SEGMENT_REACTIVATED,
                        "recovery_cleared_unstarted_queued",
                    )
                }
            }

            for (cue in cues) {
                val maxLateMs = if (cue.segmentType == "ad") {
                    (ExternalScreenExtendedAdPolicy.MAX_AD_LATE_SEC * 1000.0).toLong()
                } else {
                    (ExternalScreenExtendedAdPolicy.MAX_DIALOGUE_LATE_SEC * 1000.0).toLong()
                }
                if (cue.playbackState == CuePlaybackState.PENDING && safePosMs > cue.startTimeMs + maxLateMs) {
                    transitionLocked(nowMs, cue, CuePlaybackState.SKIPPED, CueDiagnosticEventType.SEGMENT_SKIPPED, "expired_on_recovery")
                } else if (cue.playbackState == CuePlaybackState.INTERRUPTED && safePosMs <= cue.startTimeMs + maxLateMs) {
                    // Segmento interrumpido cuyo intervalo sigue vigente -> reactivable
                    cue.generation = generation
                    transitionLocked(nowMs, cue, CuePlaybackState.PENDING, CueDiagnosticEventType.SEGMENT_REACTIVATED, "interrupted_still_eligible")
                }
            }
        }
    }

    /**
     * Seek confirmado (adelante o atrás):
     * - Incrementa generación para invalidar cualquier callback antiguo.
     * - En seek adelante: marca vencidos como SKIPPED sin ráfagas.
     * - En seek atrás (o si la posición nueva retrocedió más de [BACKWARD_JUMP_THRESHOLD_MS]):
     *   reactiva a PENDING los segmentos elegibles de esa región (AD y Dub) conservando intacto
     *   el historial de reproducciones completadas.
     */
    fun onSeekConfirmed(newPrincipalPosMs: Long, isBackward: Boolean) {
        synchronized(lock) {
            val safePosMs = newPrincipalPosMs.coerceAtLeast(0L)
            val previousPosMs = lastPrincipalPosMs
            lastPrincipalPosMs = safePosMs
            val nowMs = monotonicTimeMsProvider()
            val effectiveBackward = isBackward ||
                (previousPosMs > 0L && safePosMs + BACKWARD_JUMP_THRESHOLD_MS < previousPosMs)

            generation += 1L

            activeDispatch?.let { active ->
                activeDispatch = null
                val targetState = if (active.started) CuePlaybackState.INTERRUPTED else CuePlaybackState.PENDING
                val evtType = if (active.started) CueDiagnosticEventType.SEGMENT_INTERRUPTED else CueDiagnosticEventType.SEGMENT_INVALIDATED
                active.cue.generation = generation
                transitionLocked(nowMs, active.cue, targetState, evtType, if (effectiveBackward) "seek_backward" else "seek_forward")
            }

            if (effectiveBackward) {
                reactivateBackwardLocked(
                    nowMs = nowMs,
                    safePosMs = safePosMs,
                    reason = "seek_backward_reactivated",
                    incrementGenerationAndCancelActive = false,
                )
            } else {
                for (cue in cues) {
                    val maxLateMs = if (cue.segmentType == "ad") {
                        (ExternalScreenExtendedAdPolicy.MAX_AD_LATE_SEC * 1000.0).toLong()
                    } else {
                        (ExternalScreenExtendedAdPolicy.MAX_DIALOGUE_LATE_SEC * 1000.0).toLong()
                    }
                    // Seek adelante: omitir los vencidos, mantener futuros en PENDING
                    if (cue.playbackState == CuePlaybackState.PENDING && safePosMs > cue.startTimeMs + maxLateMs) {
                        transitionLocked(nowMs, cue, CuePlaybackState.SKIPPED, CueDiagnosticEventType.SEGMENT_SKIPPED, "seek_forward_expired")
                    }
                }
            }
        }
    }

    /**
     * Reactiva únicamente los cues elegibles desde [safePosMs] en adelante (COMPLETED, SKIPPED o INTERRUPTED),
     * conservando intactos [completionHistory], [TimelineCue.completedCount] y [TimelineCue.segmentId].
     */
    private fun reactivateBackwardLocked(
        nowMs: Long,
        safePosMs: Long,
        reason: String,
        incrementGenerationAndCancelActive: Boolean,
    ) {
        if (incrementGenerationAndCancelActive) {
            generation += 1L
            activeDispatch?.let { active ->
                activeDispatch = null
                val targetState = if (active.started) CuePlaybackState.INTERRUPTED else CuePlaybackState.PENDING
                val evtType = if (active.started) CueDiagnosticEventType.SEGMENT_INTERRUPTED else CueDiagnosticEventType.SEGMENT_INVALIDATED
                active.cue.generation = generation
                transitionLocked(nowMs, active.cue, targetState, evtType, reason)
            }
        }

        for (cue in cues) {
            val maxLateMs = if (cue.segmentType == "ad") {
                (ExternalScreenExtendedAdPolicy.MAX_AD_LATE_SEC * 1000.0).toLong()
            } else {
                (ExternalScreenExtendedAdPolicy.MAX_DIALOGUE_LATE_SEC * 1000.0).toLong()
            }
            if (cue.startTimeMs + maxLateMs >= safePosMs - REWIND_REACTIVATE_MARGIN_MS) {
                if (cue.playbackState == CuePlaybackState.COMPLETED ||
                    cue.playbackState == CuePlaybackState.SKIPPED ||
                    cue.playbackState == CuePlaybackState.INTERRUPTED
                ) {
                    cue.attemptCount = 0
                    cue.utteranceId = null
                    cue.generation = generation
                    transitionLocked(
                        nowMs,
                        cue,
                        CuePlaybackState.PENDING,
                        CueDiagnosticEventType.SEGMENT_REACTIVATED,
                        reason,
                    )
                }
            }
        }
    }

    /**
     * Invalida toda la programación activa (cambio de contenido confirmado o cierre de sesión).
     */
    fun invalidateAll(reason: String) {
        synchronized(lock) {
            val nowMs = monotonicTimeMsProvider()
            generation += 1L
            activeDispatch = null
            for (cue in cues) {
                if (cue.playbackState != CuePlaybackState.INVALIDATED) {
                    transitionLocked(nowMs, cue, CuePlaybackState.INVALIDATED, CueDiagnosticEventType.SEGMENT_INVALIDATED, reason)
                }
            }
        }
    }

    private fun transitionLocked(
        nowMs: Long,
        cue: TimelineCue,
        newState: CuePlaybackState,
        eventType: CueDiagnosticEventType,
        reason: String,
        speakResult: String? = null,
        callbackReceived: String? = null,
    ) {
        val prev = cue.playbackState
        cue.playbackState = newState
        logLocked(nowMs, eventType, cue, prev, newState, reason, speakResult, callbackReceived)
    }

    private fun logLocked(
        nowMs: Long,
        eventType: CueDiagnosticEventType,
        cue: TimelineCue,
        prevState: CuePlaybackState,
        newState: CuePlaybackState,
        reason: String,
        speakResult: String? = null,
        callbackReceived: String? = null,
    ) {
        if (diagnostics.size >= maxDiagnosticEntries) {
            diagnostics.removeFirst()
        }
        diagnostics.addLast(
            CueDiagnosticRecord(
                monotonicTimestampMs = nowMs,
                eventType = eventType,
                segmentId = cue.segmentId,
                contentId = cue.contentId,
                sessionId = sessionId,
                segmentType = cue.segmentType,
                principalPositionMs = lastPrincipalPosMs,
                startTimeMs = cue.startTimeMs,
                endTimeMs = cue.endTimeMs,
                previousState = prevState,
                newState = newState,
                utteranceId = cue.utteranceId,
                reason = reason,
                speakResult = speakResult,
                callbackReceived = callbackReceived,
                actualStartTimestampMs = cue.actualStartTimestampMs,
                completionTimestampMs = cue.completionTimestampMs,
            )
        )
    }
}
