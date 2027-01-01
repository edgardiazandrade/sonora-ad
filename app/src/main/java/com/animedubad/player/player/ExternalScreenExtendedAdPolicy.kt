package com.animedubad.player.player

import com.animedubad.player.data.ScriptSegment

/**
 * Modalidades de audio accesible soportadas en modo Pantalla externa.
 */
enum class ExternalAudioModality(val trackKey: String, val labelEs: String) {
    SOLO_AD("tts_ad", "Solo audiodescripción"),
    SOLO_DOBLAJE("tts_dub", "Solo doblaje"),
    AD_Y_DOBLAJE("tts_dub_ad", "AD + doblaje"),
}

/**
 * Política conservadora y no destructiva de AD Extendida y selección de segmentos
 * para Pantalla Externa (televisión / monitor independiente):
 * - NUNCA pausa la televisión ni asume control del reproductor externo.
 * - NUNCA reproduce descripciones ni diálogos vencidos ni acumula cola pendiente.
 * - NUNCA acelera por encima de la velocidad base validada por el usuario (sin boosts 1.45x–1.55x automáticos).
 * - En caso de colisión AD vs diálogo o descripción fuera de contexto, omite de forma no destructiva
 *   conservando intacto el manifest.json original.
 */
object ExternalScreenExtendedAdPolicy {

    const val MAX_AD_LATE_SEC = 1.5
    const val MAX_DIALOGUE_LATE_SEC = 1.2
    const val DIALOGUE_OVERLAP_MARGIN_SEC = 0.15

    const val EXTERNAL_EXTENDED_AD_NOTICE_ES =
        "En pantalla externa SonorAD no puede pausar la televisión. " +
            "Las descripciones que no quepan sin perder contexto se omitirán sin modificar tu guion."

    data class ExternalPlaybackPlan(
        val playableSegments: List<ScriptSegment>,
        val omittedCollisionCount: Int,
    )

    data class SegmentDeliveryDecision(
        val shouldDeliver: Boolean,
        val speechRate: Float,
        val shouldPauseExternalTv: Boolean = false, // Siempre false en pantalla externa
        val skipReason: String? = null,
    )

    fun buildPlayableSegments(
        originalSegments: List<ScriptSegment>,
        modality: ExternalAudioModality,
    ): ExternalPlaybackPlan {
        val sorted = originalSegments.sortedBy { it.startSec }
        val dialogueIntervals = sorted
            .filter { it.type == "dialogue" }
            .map { it.startSec to maxOf(it.startSec + 0.3, it.endSec) }

        val byModality = sorted.filter { seg ->
            when (modality) {
                ExternalAudioModality.SOLO_AD -> seg.type == "ad"
                ExternalAudioModality.SOLO_DOBLAJE -> seg.type == "dialogue"
                ExternalAudioModality.AD_Y_DOBLAJE -> true
            }
        }

        if (modality == ExternalAudioModality.SOLO_DOBLAJE) {
            return ExternalPlaybackPlan(playableSegments = byModality, omittedCollisionCount = 0)
        }

        var omitted = 0
        val kept = byModality.filter { seg ->
            if (seg.type != "ad") return@filter true
            val adEnd = maxOf(seg.startSec + 0.3, seg.endSec)
            val collidesWithDialogue = dialogueIntervals.any { (dStart, dEnd) ->
                seg.startSec < (dEnd - DIALOGUE_OVERLAP_MARGIN_SEC) &&
                    adEnd > (dStart + DIALOGUE_OVERLAP_MARGIN_SEC)
            }
            if (collidesWithDialogue) {
                omitted++
                false
            } else {
                true
            }
        }
        return ExternalPlaybackPlan(playableSegments = kept, omittedCollisionCount = omitted)
    }

    /**
     * Evalúa si un segmento puede entregarse en el instante [currentSec] bajo reloj acústico.
     * Nunca solicita pausar la televisión y nunca acelera artificialmente el TTS.
     */
    fun evaluateSegmentDelivery(
        seg: ScriptSegment,
        currentSec: Double,
        baseSpeechRate: Float,
        isAcousticSyncReliable: Boolean,
        nextSegmentStartSec: Double? = null,
    ): SegmentDeliveryDecision {
        val safeRate = baseSpeechRate.coerceIn(TtsRateCalculator.MIN_RATE, TtsRateCalculator.MAX_RATE)
        if (!isAcousticSyncReliable) {
            return SegmentDeliveryDecision(
                shouldDeliver = false,
                speechRate = safeRate,
                shouldPauseExternalTv = false,
                skipReason = "sync_suspended",
            )
        }
        val text = seg.text.trim()
        if (text.isBlank()) {
            return SegmentDeliveryDecision(
                shouldDeliver = false,
                speechRate = safeRate,
                shouldPauseExternalTv = false,
                skipReason = "empty_text",
            )
        }

        val isAd = seg.type == "ad"
        val maxLate = if (isAd) MAX_AD_LATE_SEC else MAX_DIALOGUE_LATE_SEC
        if (currentSec > seg.startSec + maxLate) {
            return SegmentDeliveryDecision(
                shouldDeliver = false,
                speechRate = safeRate,
                shouldPauseExternalTv = false,
                skipReason = "expired_segment",
            )
        }

        // Si es AD y no cabe en el hueco antes del siguiente segmento sin invadirlo severamente, omitir sin pausar TV
        if (isAd && nextSegmentStartSec != null) {
            val words = text.split(Regex("\\s+")).size.coerceAtLeast(1)
            val estDurationSec = words / (2.7 * safeRate)
            val availableGapSec = (nextSegmentStartSec - maxOf(currentSec, seg.startSec)).coerceAtLeast(0.0)
            if (availableGapSec > 0.0 && estDurationSec > availableGapSec + 1.2) {
                return SegmentDeliveryDecision(
                    shouldDeliver = false,
                    speechRate = safeRate,
                    shouldPauseExternalTv = false,
                    skipReason = "would_overflow_context",
                )
            }
        }

        return SegmentDeliveryDecision(
            shouldDeliver = true,
            speechRate = safeRate,
            shouldPauseExternalTv = false,
        )
    }
}
