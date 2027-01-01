package com.animedubad.player.acoustic

/**
 * Tipos de eventos del protocolo de comunicación entre:
 * - Reloj Secundario (AcousticObserverClock) -> observa, marca, confirma o descarta.
 * - Reloj Principal (ContinuousPlaybackClock) -> solo reacciona a eventos confirmados válidos.
 */
enum class AcousticClockEventType(
    val isConfirmed: Boolean,
    val isProvisional: Boolean,
) {
    POSSIBLE_PAUSE(isConfirmed = false, isProvisional = true),
    CONFIRMED_PAUSE(isConfirmed = true, isProvisional = false),
    POSSIBLE_SEEK_FORWARD(isConfirmed = false, isProvisional = true),
    CONFIRMED_SEEK_FORWARD(isConfirmed = true, isProvisional = false),
    POSSIBLE_SEEK_BACKWARD(isConfirmed = false, isProvisional = true),
    CONFIRMED_SEEK_BACKWARD(isConfirmed = true, isProvisional = false),
    POSSIBLE_CONTENT_CHANGE(isConfirmed = false, isProvisional = true),
    CONFIRMED_CONTENT_CHANGE(isConfirmed = true, isProvisional = false),
    POSSIBLE_EDITION_CHANGE(isConfirmed = false, isProvisional = true),
    CONFIRMED_EDITION_CHANGE(isConfirmed = true, isProvisional = false),
    POSSIBLE_SIGNAL_LOSS(isConfirmed = false, isProvisional = true),
    CONFIRMED_RECOVERY(isConfirmed = true, isProvisional = false),
    EVENT_REJECTED(isConfirmed = false, isProvisional = false),
    EVENT_EXPIRED(isConfirmed = false, isProvisional = false),
}

/**
 * Evento tipado e inmutable emitido por el Reloj Secundario hacia el Reloj Principal.
 */
data class AcousticClockEvent(
    val eventId: String,
    val sessionId: Long,
    val sequenceNumber: Long,
    val eventType: AcousticClockEventType,
    val monotonicTimestamp: Long,
    val previousReferenceId: String?,
    val candidateReferenceId: String?,
    val previousPositionSec: Double,
    val candidatePositionSec: Double,
    val confidence: MatchConfidence,
    val confirmationEvidence: String,
    val expirationTimestamp: Long,
)

/**
 * Permisos explícitos y separados para continuidad TTS (AD y Dub):
 * - [allowCurrentUtteranceToFinish]: si una frase ya iniciada puede concluir naturalmente.
 * - [allowNewUtteranceToStart]: si se permite iniciar nuevas frases del guion.
 */
data class DualClockTtsPermissions(
    val allowCurrentUtteranceToFinish: Boolean,
    val allowNewUtteranceToStart: Boolean,
    val stopReason: String? = null,
    val stopCallerMethod: String? = null,
)

/**
 * Registro de diagnóstico de bajo costo (sin audio PCM ni datos personales) para reconstruir
 * exactamente el motivo de cualquier transición o detención de TTS.
 */
data class DualClockDiagnosticRecord(
    val monotonicTimestampMs: Long,
    val sessionId: Long,
    val eventId: String?,
    val principalClockState: String,
    val observerClockState: String,
    val principalPositionSec: Double,
    val candidateAcousticPositionSec: Double?,
    val eventType: String?,
    val decisionStatus: String,
    val utteranceId: String? = null,
    val utteranceState: String? = null,
    val stopReason: String? = null,
    val stopCallerMethod: String? = null,
    val callbackReceived: String? = null,
    val allowCurrentUtteranceToFinish: Boolean,
    val allowNewUtteranceToStart: Boolean,
)

/**
 * Buffer circular ligero en RAM de los últimos eventos de diagnóstico (máximo 120 registros).
 * Nunca escribe en disco ni registra audio ni datos personales.
 */
class DualClockDiagnosticsLog(
    private val maxEntries: Int = 120,
) {
    private val lock = Any()
    private val entries = ArrayDeque<DualClockDiagnosticRecord>(maxEntries)

    fun record(entry: DualClockDiagnosticRecord) {
        synchronized(lock) {
            if (entries.size >= maxEntries) {
                entries.removeFirst()
            }
            entries.addLast(entry)
        }
    }

    fun snapshot(): List<DualClockDiagnosticRecord> = synchronized(lock) { entries.toList() }

    fun clear() {
        synchronized(lock) { entries.clear() }
    }
}
