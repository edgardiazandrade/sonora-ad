package com.animedubad.player.acoustic

/**
 * Estados conceptuales de confirmación para continuidad controlada de AD y doblaje
 * en Pantalla Externa (Fase 16E.2.2).
 * Opera encima de los resultados de AcousticSyncStateMachine sin modificar el matcher ni sus umbrales.
 */
enum class ExternalConfirmationState {
    INACTIVO,
    BUSCANDO,
    SINCRONIZACION_CONFIRMADA,
    SOSPECHA_TRANSITORIA,
    PAUSA_CONFIRMADA,
    CONTENIDO_NO_IDENTIFICADO_CONFIRMADO,
    SALTO_TEMPORAL_CONFIRMADO,
    RECUPERACION_CONFIRMADA,
    ERROR_CAPTURA,
}

enum class JumpDirection {
    NONE,
    FORWARD,
    BACKWARD,
}

/**
 * Decisión explícita de continuidad TTS que separa:
 * 1) [allowCurrentUtteranceToFinish]: si una frase ya iniciada puede terminar naturalmente.
 * 2) [allowStartingNewUtterances]: si se autoriza iniciar nuevos segmentos AD/doblaje.
 *
 * Nunca se resuelve ambas decisiones con un único booleano.
 */
data class TtsContinuityDecision(
    val confirmationState: ExternalConfirmationState,
    val allowCurrentUtteranceToFinish: Boolean,
    val allowStartingNewUtterances: Boolean,
    val shouldStopCurrentUtteranceImmediately: Boolean,
    val shouldFreezeClock: Boolean,
    val shouldInvalidateScheduleAndRealign: Boolean,
    val jumpDirection: JumpDirection = JumpDirection.NONE,
    val uiStatusMessageEs: String,
    val accessibleAnnouncementEs: String? = null,
)

/**
 * Evaluador puro y determinista de la política de continuidad TTS en pantalla externa:
 * - Primera ventana COINCIDENCIA_INSUFICIENTE (SOSPECHA_TRANSITORIA):
 *     NO corta la frase TTS en curso; NO inicia nuevas frases; respeta la vigencia de 4.5 s del reloj.
 * - Segunda ventana de silencio (PAUSA_CONFIRMADA):
 *     congela el reloj, impide nuevas frases y deja concluir la frase actual solo si no excede el límite de seguridad.
 * - Contenido no identificado confirmado (anuncio, cambio de canal u otro video):
 *     congela el reloj, impide nuevas frases y detiene inmediatamente TTS si describía el contenido anterior.
 * - Salto temporal (adelante o atrás):
 *     detiene la frase descontextualizada, invalida la programación anterior y realinea al confirmar.
 * - Recuperación confirmada:
 *     reancla reloj, descarta segmentos vencidos y reanuda sin ráfagas acumuladas.
 */
object ExternalTtsContinuityEvaluator {

    const val MSG_WEAK_SIGNAL = "Señal acústica débil. Confirmando sincronización."
    const val MSG_PAUSED = "Reproducción suspendida. Audiodescripción y doblaje pausados."
    const val MSG_UNIDENTIFIED = "Contenido no identificado. Audiodescripción y doblaje suspendidos."
    const val MSG_JUMP = "Salto detectado. Reajustando sincronización."
    const val MSG_RECOVERED = "Contenido reconocido nuevamente. Sincronización activa."
    const val MSG_SYNCED = "Sincronización activa."
    const val MSG_SEARCHING = "Buscando contenido en el audio del televisor..."
    const val MSG_STOPPED = "Sincronización detenida."

    fun evaluate(
        previousState: ExternalConfirmationState,
        outcome: SyncTickOutcome,
        isClockAnchorValid: Boolean,
        hasActiveUtterance: Boolean,
        utteranceExceededSafetyLimit: Boolean = false,
        explicitPauseOrStop: Boolean = false,
    ): TtsContinuityDecision {
        if (explicitPauseOrStop) {
            return TtsContinuityDecision(
                confirmationState = ExternalConfirmationState.INACTIVO,
                allowCurrentUtteranceToFinish = false,
                allowStartingNewUtterances = false,
                shouldStopCurrentUtteranceImmediately = true,
                shouldFreezeClock = true,
                shouldInvalidateScheduleAndRealign = true,
                uiStatusMessageEs = MSG_STOPPED,
                accessibleAnnouncementEs = MSG_STOPPED,
            )
        }

        return when (outcome.status) {
            AcousticSyncStatus.SINCRONIZADO -> {
                val cameFromInterruption = outcome.recoveredFromUnidentified ||
                    previousState == ExternalConfirmationState.CONTENIDO_NO_IDENTIFICADO_CONFIRMADO ||
                    previousState == ExternalConfirmationState.PAUSA_CONFIRMADA ||
                    previousState == ExternalConfirmationState.SALTO_TEMPORAL_CONFIRMADO

                if (cameFromInterruption) {
                    TtsContinuityDecision(
                        confirmationState = ExternalConfirmationState.RECUPERACION_CONFIRMADA,
                        allowCurrentUtteranceToFinish = true,
                        allowStartingNewUtterances = true,
                        shouldStopCurrentUtteranceImmediately = false,
                        shouldFreezeClock = false,
                        shouldInvalidateScheduleAndRealign = true,
                        uiStatusMessageEs = MSG_RECOVERED,
                        accessibleAnnouncementEs = MSG_RECOVERED,
                    )
                } else {
                    val isFirstLock = previousState == ExternalConfirmationState.INACTIVO ||
                        previousState == ExternalConfirmationState.BUSCANDO
                    TtsContinuityDecision(
                        confirmationState = ExternalConfirmationState.SINCRONIZACION_CONFIRMADA,
                        allowCurrentUtteranceToFinish = true,
                        allowStartingNewUtterances = true,
                        shouldStopCurrentUtteranceImmediately = false,
                        shouldFreezeClock = false,
                        shouldInvalidateScheduleAndRealign = isFirstLock || outcome.recoveredFromInterruption,
                        uiStatusMessageEs = MSG_SYNCED,
                        accessibleAnnouncementEs = if (isFirstLock) "Contenido identificado. Sincronización activa." else null,
                    )
                }
            }

            AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE -> {
                // Primera pérdida transitoria: NO cortar la utterance actual si está dentro del límite de seguridad,
                // pero NO iniciar nuevas narraciones sin evidencia acústica confiable.
                val allowFinish = hasActiveUtterance && !utteranceExceededSafetyLimit
                TtsContinuityDecision(
                    confirmationState = ExternalConfirmationState.SOSPECHA_TRANSITORIA,
                    allowCurrentUtteranceToFinish = allowFinish,
                    allowStartingNewUtterances = false,
                    shouldStopCurrentUtteranceImmediately = hasActiveUtterance && utteranceExceededSafetyLimit,
                    shouldFreezeClock = !isClockAnchorValid,
                    shouldInvalidateScheduleAndRealign = false,
                    uiStatusMessageEs = MSG_WEAK_SIGNAL,
                    accessibleAnnouncementEs = null, // No saturar TalkBack ante pérdida transitoria
                )
            }

            AcousticSyncStatus.SILENCIO_PROBABLE -> {
                // Pausa/silencio sostenido (2 ventanas consecutivas con RMS < umbral):
                // congelar reloj, no iniciar nuevos segmentos, permitir cierre limpio si no excede límite.
                val allowFinish = hasActiveUtterance && !utteranceExceededSafetyLimit
                val changed = previousState != ExternalConfirmationState.PAUSA_CONFIRMADA
                TtsContinuityDecision(
                    confirmationState = ExternalConfirmationState.PAUSA_CONFIRMADA,
                    allowCurrentUtteranceToFinish = allowFinish,
                    allowStartingNewUtterances = false,
                    shouldStopCurrentUtteranceImmediately = hasActiveUtterance && utteranceExceededSafetyLimit,
                    shouldFreezeClock = true,
                    shouldInvalidateScheduleAndRealign = false,
                    uiStatusMessageEs = MSG_PAUSED,
                    accessibleAnnouncementEs = if (changed) MSG_PAUSED else null,
                )
            }

            AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO,
            AcousticSyncStatus.EDICION_DIFERENTE -> {
                // Cambio de contenido / anuncio confirmado (2 ventanas sin coincidencia con energía):
                // detener inmediatamente TTS para no describir el episodio anterior sobre otro contenido.
                val changed = previousState != ExternalConfirmationState.CONTENIDO_NO_IDENTIFICADO_CONFIRMADO
                TtsContinuityDecision(
                    confirmationState = ExternalConfirmationState.CONTENIDO_NO_IDENTIFICADO_CONFIRMADO,
                    allowCurrentUtteranceToFinish = false,
                    allowStartingNewUtterances = false,
                    shouldStopCurrentUtteranceImmediately = true,
                    shouldFreezeClock = true,
                    shouldInvalidateScheduleAndRealign = true,
                    uiStatusMessageEs = if (outcome.status == AcousticSyncStatus.EDICION_DIFERENTE) {
                        "Se detectaron varias ediciones. Selecciona cuál estás viendo."
                    } else {
                        MSG_UNIDENTIFIED
                    },
                    accessibleAnnouncementEs = if (changed) MSG_UNIDENTIFIED else null,
                )
            }

            AcousticSyncStatus.SALTO_TEMPORAL -> {
                val direction = when {
                    outcome.driftSec > 0.0 -> JumpDirection.FORWARD
                    outcome.driftSec < 0.0 -> JumpDirection.BACKWARD
                    else -> JumpDirection.NONE
                }
                val changed = previousState != ExternalConfirmationState.SALTO_TEMPORAL_CONFIRMADO
                TtsContinuityDecision(
                    confirmationState = ExternalConfirmationState.SALTO_TEMPORAL_CONFIRMADO,
                    allowCurrentUtteranceToFinish = false,
                    allowStartingNewUtterances = false,
                    shouldStopCurrentUtteranceImmediately = true,
                    shouldFreezeClock = true,
                    shouldInvalidateScheduleAndRealign = true,
                    jumpDirection = direction,
                    uiStatusMessageEs = MSG_JUMP,
                    accessibleAnnouncementEs = if (changed) MSG_JUMP else null,
                )
            }

            AcousticSyncStatus.ESCUCHANDO -> TtsContinuityDecision(
                confirmationState = ExternalConfirmationState.BUSCANDO,
                allowCurrentUtteranceToFinish = false,
                allowStartingNewUtterances = false,
                shouldStopCurrentUtteranceImmediately = false,
                shouldFreezeClock = true,
                shouldInvalidateScheduleAndRealign = false,
                uiStatusMessageEs = MSG_SEARCHING,
                accessibleAnnouncementEs = null,
            )

            AcousticSyncStatus.ERROR_CAPTURA -> TtsContinuityDecision(
                confirmationState = ExternalConfirmationState.ERROR_CAPTURA,
                allowCurrentUtteranceToFinish = false,
                allowStartingNewUtterances = false,
                shouldStopCurrentUtteranceImmediately = true,
                shouldFreezeClock = true,
                shouldInvalidateScheduleAndRealign = true,
                uiStatusMessageEs = outcome.note.ifBlank { "Error de captura de micrófono." },
                accessibleAnnouncementEs = "Micrófono desconectado",
            )

            AcousticSyncStatus.INACTIVO -> TtsContinuityDecision(
                confirmationState = ExternalConfirmationState.INACTIVO,
                allowCurrentUtteranceToFinish = false,
                allowStartingNewUtterances = false,
                shouldStopCurrentUtteranceImmediately = true,
                shouldFreezeClock = true,
                shouldInvalidateScheduleAndRealign = true,
                uiStatusMessageEs = MSG_STOPPED,
                accessibleAnnouncementEs = null,
            )
        }
    }

    /**
     * Evalúa el vencimiento estricto de validez del reloj acústico (4.5 s sin evidencia nueva).
     */
    fun onClockValidityExpired(
        hasActiveUtterance: Boolean,
        utteranceExceededSafetyLimit: Boolean,
    ): TtsContinuityDecision {
        val allowFinish = hasActiveUtterance && !utteranceExceededSafetyLimit
        return TtsContinuityDecision(
            confirmationState = ExternalConfirmationState.SOSPECHA_TRANSITORIA,
            allowCurrentUtteranceToFinish = allowFinish,
            allowStartingNewUtterances = false,
            shouldStopCurrentUtteranceImmediately = hasActiveUtterance && utteranceExceededSafetyLimit,
            shouldFreezeClock = true,
            shouldInvalidateScheduleAndRealign = false,
            uiStatusMessageEs = MSG_WEAK_SIGNAL,
            accessibleAnnouncementEs = null,
        )
    }
}

/**
 * Rastreador determinista del ciclo de vida de utterances TTS en pantalla externa:
 * - Genera utteranceIds únicos con generación de sesión ("ext_s{gen}_seg_{idx}_{seq}").
 * - Descarta callbacks onStart/onDone/onError tardíos de sesiones o utterances anteriores.
 * - Solo marca un segmento como consumido cuando se confirma inicio/aceptación del motor TTS.
 * - Implementa watchdog acotado para detectar utterances bloqueadas sin depender de sleeps.
 */
class ExternalUtteranceTracker(
    private val monotonicTimeMsProvider: () -> Long = { System.nanoTime() / 1_000_000L },
) {
    companion object {
        const val MIN_WATCHDOG_MS = 6_000L
        const val MAX_WATCHDOG_MS = 35_000L
        const val WATCHDOG_BUFFER_MS = 5_000L
        const val START_TIMEOUT_MS = 5_000L
    }

    data class ActiveUtterance(
        val utteranceId: String,
        val sessionGeneration: Long,
        val segmentIndex: Int,
        val startedAtMs: Long,
        val maxDurationMs: Long,
        var hasStartedSpeaking: Boolean = false,
    )

    private var sessionGeneration: Long = 1L
    private var sequenceCounter: Long = 0L

    @Volatile
    var activeUtterance: ActiveUtterance? = null
        private set

    val completedSegmentIndices: MutableSet<Int> = mutableSetOf()

    val hasActiveUtterance: Boolean
        get() = activeUtterance != null

    val currentSessionGeneration: Long
        get() = sessionGeneration

    /**
     * Calcula el margen seguro diferenciando frases lentas (doble del estimado + 5 s, hasta 35 s)
     * de frases realmente bloqueadas.
     */
    fun computeWatchdogMs(estimatedSpeechSec: Double): Long {
        val estMs = (estimatedSpeechSec.coerceAtLeast(0.5) * 1000.0).toLong()
        return (estMs * 2L + WATCHDOG_BUFFER_MS).coerceIn(MIN_WATCHDOG_MS, MAX_WATCHDOG_MS)
    }

    fun prepareUtterance(segmentIndex: Int, estimatedSpeechSec: Double): ActiveUtterance {
        sequenceCounter += 1L
        val id = "ext_s${sessionGeneration}_seg_${segmentIndex}_${sequenceCounter}"
        val now = monotonicTimeMsProvider()
        val u = ActiveUtterance(
            utteranceId = id,
            sessionGeneration = sessionGeneration,
            segmentIndex = segmentIndex,
            startedAtMs = now,
            maxDurationMs = computeWatchdogMs(estimatedSpeechSec),
            hasStartedSpeaking = false,
        )
        activeUtterance = u
        return u
    }

    /** Confirma si tts.speak() aceptó la utterance; si falló, la limpia sin marcar el segmento como consumido. */
    fun onSpeakDispatchResult(utterance: ActiveUtterance, acceptedByTts: Boolean) {
        if (!acceptedByTts) {
            if (activeUtterance?.utteranceId == utterance.utteranceId) {
                activeUtterance = null
            }
        }
    }

    /** Procesa onStart: devuelve true solo si corresponde a la utterance y sesión activas. */
    fun onUtteranceStart(utteranceId: String?): Boolean {
        val current = activeUtterance ?: return false
        if (utteranceId != current.utteranceId) return false
        current.hasStartedSpeaking = true
        return true
    }

    /** Procesa onDone: marca el segmento como completado y libera activeUtterance solo si coincide. */
    fun onUtteranceDone(utteranceId: String?): Boolean {
        val current = activeUtterance ?: return false
        if (utteranceId != current.utteranceId) return false
        completedSegmentIndices.add(current.segmentIndex)
        activeUtterance = null
        return true
    }

    /** Procesa onError: limpia activeUtterance solo si coincide, sin dejar estado bloqueado. */
    fun onUtteranceError(utteranceId: String?): Boolean {
        val current = activeUtterance ?: return false
        if (utteranceId != null && utteranceId != current.utteranceId) return false
        activeUtterance = null
        return true
    }

    /**
     * Diferencia frase lenta en curso (hasStartedSpeaking == true -> margen generoso maxDurationMs)
     * de frase bloqueada que nunca inició (hasStartedSpeaking == false -> START_TIMEOUT_MS).
     */
    fun isWatchdogExpired(): Boolean {
        val current = activeUtterance ?: return false
        val elapsed = monotonicTimeMsProvider() - current.startedAtMs
        return if (current.hasStartedSpeaking) {
            elapsed > current.maxDurationMs
        } else {
            elapsed > maxOf(START_TIMEOUT_MS, minOf(current.maxDurationMs, START_TIMEOUT_MS * 2))
        }
    }

    fun onWatchdogTriggered(): Boolean {
        if (activeUtterance == null) return false
        activeUtterance = null
        return true
    }

    fun onStopped() {
        activeUtterance = null
    }

    /** Incrementa generación al cambiar de sesión o detener manualmente, invalidando callbacks tardíos. */
    fun onSessionChanged(clearCompleted: Boolean = false) {
        sessionGeneration += 1L
        activeUtterance = null
        if (clearCompleted) {
            completedSegmentIndices.clear()
        }
    }
}
