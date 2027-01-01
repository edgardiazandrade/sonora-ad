package com.animedubad.player.player

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import android.speech.tts.Voice
import androidx.media3.common.MediaItem
import androidx.media3.exoplayer.ExoPlayer
import com.animedubad.player.acoustic.AcousticClockEventType
import com.animedubad.player.acoustic.DualClockDiagnosticRecord
import com.animedubad.player.acoustic.DualClockDiagnosticsLog
import com.animedubad.player.acoustic.DualClockTtsPermissions
import com.animedubad.player.acoustic.ExternalUtteranceTracker
import com.animedubad.player.acoustic.ReadyCueDispatch
import com.animedubad.player.acoustic.TimelineCueScheduler
import com.animedubad.player.acoustic.TtsContinuityDecision
import com.animedubad.player.data.DuckingRegion
import com.animedubad.player.data.ExtendedAdPlaybackPolicy
import com.animedubad.player.data.InstalledOverlayPackage
import com.animedubad.player.data.ScriptSegment
import java.util.Locale
import kotlin.math.abs

enum class BackgroundAudioMode(val labelEs: String) {
    AUTO_DUCKING("Ducking automático"),
    LOW_BACKGROUND("Fondo bajo constante"),
    VOICE_ONLY("Solo voz (video silenciado)"),
}

data class DeviceVoiceOption(
    val name: String,
    val label: String,
    val localeTag: String = "es",
    val qualityLabel: String = "Normal",
    val isNetworkRequired: Boolean = false,
    val engineLabel: String = "TTS del dispositivo",
)

data class TtsVoiceCandidate(
    val name: String,
    val localeLanguage: String,
    val localeCountry: String,
    val quality: Int,
    val latency: Int,
    val isNetworkRequired: Boolean,
)

data class TtsEngineSelection(
    val packageName: String?,
    val label: String,
    val isGoogleEngine: Boolean,
    val notice: String?,
)

data class VoiceDefaultPlan(
    val adVoice: String,
    val maleVoice: String,
    val femaleVoice: String,
    val extraVoice: String,
)

data class TtsCatalogSnapshot(
    val engine: TtsEngineSelection,
    val voices: List<DeviceVoiceOption>,
    val defaults: VoiceDefaultPlan,
)

/**
 * Selector oficial de motor y voces Android TTS basado exclusivamente en
 * android.speech.tts.TextToSpeech (getEngines, getVoices, setVoice) y
 * android.speech.tts.Voice (getQuality, getLatency, isNetworkConnectionRequired).
 * No modifica el motor global del sistema ni la voz de TalkBack.
 */
object AndroidTtsVoiceSelector {
    const val GOOGLE_TTS_PACKAGE = "com.google.android.tts"

    fun selectPreferredEngine(installedEngines: List<Pair<String, String>>): TtsEngineSelection {
        val google = installedEngines.firstOrNull { it.first.equals(GOOGLE_TTS_PACKAGE, ignoreCase = true) }
        if (google != null) {
            return TtsEngineSelection(
                packageName = google.first,
                label = google.second.ifBlank { "Servicios de voz de Google" },
                isGoogleEngine = true,
                notice = null,
            )
        }
        val fallback = installedEngines.firstOrNull()
        return if (fallback != null) {
            TtsEngineSelection(
                packageName = fallback.first,
                label = fallback.second.ifBlank { fallback.first },
                isGoogleEngine = false,
                notice = "Servicios de voz de Google no está instalado. Se usará ${fallback.second.ifBlank { fallback.first }}. " +
                    "Puedes instalar 'Servicios de voz de Google' desde Play Store para obtener más voces en español de México.",
            )
        } else {
            TtsEngineSelection(
                packageName = null,
                label = "Motor TTS del sistema",
                isGoogleEngine = false,
                notice = "No se detectaron motores TTS adicionales; se usará el motor predeterminado del sistema.",
            )
        }
    }

    fun qualityLabel(quality: Int): String = when {
        quality >= Voice.QUALITY_VERY_HIGH -> "Muy alta"
        quality >= Voice.QUALITY_HIGH -> "Alta"
        quality >= Voice.QUALITY_NORMAL -> "Normal"
        quality >= Voice.QUALITY_LOW -> "Baja"
        else -> "Muy baja"
    }

    fun scoreVoice(candidate: TtsVoiceCandidate): Int {
        if (!candidate.localeLanguage.equals("es", ignoreCase = true)) return Int.MIN_VALUE
        var score = 0
        score += when (candidate.localeCountry.uppercase()) {
            "MX" -> 100
            "US", "419" -> 80
            "ES" -> 60
            else -> 30
        }
        score += when {
            candidate.quality >= Voice.QUALITY_VERY_HIGH -> 50
            candidate.quality >= Voice.QUALITY_HIGH -> 40
            candidate.quality >= Voice.QUALITY_NORMAL -> 25
            candidate.quality >= Voice.QUALITY_LOW -> 10
            else -> 0
        }
        // Preferir voces descargadas (offline) cuando tienen calidad equivalente
        if (!candidate.isNetworkRequired) {
            score += 20
        }
        score += when {
            candidate.latency <= Voice.LATENCY_VERY_LOW -> 15
            candidate.latency <= Voice.LATENCY_LOW -> 12
            candidate.latency <= Voice.LATENCY_NORMAL -> 8
            else -> 2
        }
        return score
    }

    fun selectDefaultVoices(candidates: List<TtsVoiceCandidate>): VoiceDefaultPlan {
        val spanish = candidates.filter { it.localeLanguage.equals("es", ignoreCase = true) }
        if (spanish.isEmpty()) {
            return VoiceDefaultPlan("", "", "", "")
        }
        val ranked = spanish.sortedWith(
            compareByDescending<TtsVoiceCandidate> { scoreVoice(it) }
                .thenBy { it.isNetworkRequired }
                .thenBy { it.latency }
                .thenBy { it.name },
        )
        // Asignación dinámica sobre voces realmente instaladas (sin inventar nombres fijos)
        val adVoice = ranked.first().name
        val maleVoice = ranked.firstOrNull { it.name != adVoice }?.name ?: adVoice
        val femaleVoice = ranked.firstOrNull { it.name != adVoice && it.name != maleVoice }?.name
            ?: ranked.firstOrNull { it.name != adVoice }?.name
            ?: adVoice
        val used = setOf(adVoice, maleVoice, femaleVoice)
        val extraVoice = ranked.firstOrNull { it.name !in used }?.name
            ?: ranked.last().name
        return VoiceDefaultPlan(
            adVoice = adVoice,
            maleVoice = maleVoice,
            femaleVoice = femaleVoice,
            extraVoice = extraVoice,
        )
    }
}

/**
 * Cálculo puro y seguro de velocidad TTS (sin lanzar IllegalArgumentException cuando
 * la velocidad base supera 1.55x o se combinan multiplicadores emocionales).
 */
object TtsRateCalculator {
    const val MIN_RATE = 0.75f
    const val MAX_RATE = 2.0f
    const val DEFAULT_FIT_CAP = 1.55f

    data class RateDecision(
        val speechRate: Float,
        val shouldPauseForExtendedAd: Boolean,
    )

    fun computeSafeSpeechRate(
        baseSpeechRate: Float,
        emotion: String,
        isAd: Boolean,
        extendedAdEnabled: Boolean,
        availSec: Double,
        wordCount: Int,
    ): RateDecision {
        val safeBase = baseSpeechRate.coerceIn(MIN_RATE, MAX_RATE)
        val emotionRateBoost = when (emotion.lowercase()) {
            "excited", "angry" -> 1.05f
            "cheerful" -> 1.03f
            else -> 1.0f
        }
        val effectiveBaseRate = (safeBase * emotionRateBoost).coerceIn(MIN_RATE, MAX_RATE)
        val safeAvailSec = availSec.coerceAtLeast(1.2)
        val safeWords = wordCount.coerceAtLeast(1)
        val estimatedSec = safeWords / (2.7 * effectiveBaseRate)

        val shouldPauseForExtendedAd = isAd && extendedAdEnabled && estimatedSec > (safeAvailSec + 0.4)
        if (shouldPauseForExtendedAd) {
            return RateDecision(speechRate = effectiveBaseRate, shouldPauseForExtendedAd = true)
        }

        val upperBound = maxOf(effectiveBaseRate, DEFAULT_FIT_CAP).coerceAtMost(MAX_RATE)
        val rawBoost = if (estimatedSec > safeAvailSec) {
            (effectiveBaseRate * (estimatedSec / safeAvailSec)).toFloat()
        } else {
            effectiveBaseRate
        }
        val speedBoost = rawBoost.coerceIn(effectiveBaseRate, upperBound)
        val finalRate = if (isAd) maxOf(effectiveBaseRate, speedBoost) else speedBoost
        return RateDecision(
            speechRate = finalRate.coerceIn(MIN_RATE, MAX_RATE),
            shouldPauseForExtendedAd = false,
        )
    }
}

/**
 * Máquina de estados determinista para Audiodescripción Extendida:
 * - Detecta colisiones AD vs diálogo y descripciones largas que requieren pausa.
 * - Evita pausas duplicadas, bucles pausa/reanudación, reproducción repetida y pausas infinitas.
 * - Recupera el flujo ante errores/timeout de TTS, seeks o cambio de modalidad en vivo.
 */
class ExtendedAdCoordinator {
    data class TriggerDecision(
        val shouldSpeak: Boolean,
        val shouldPauseVideo: Boolean,
        val speechRate: Float,
        val estimatedDurationSec: Double,
    )

    val spokenIndices: MutableSet<Int> = mutableSetOf()
    var pausedForSegmentIndex: Int? = null
        private set
    var lastEffectiveSec: Double = 0.0

    fun adOverlapsDialogue(adSeg: ScriptSegment, allSegments: List<ScriptSegment>): Boolean {
        if (adSeg.type != "ad") return false
        val adEnd = maxOf(adSeg.startSec + 0.3, adSeg.endSec)
        return allSegments.any { other ->
            if (other.type != "dialogue") return@any false
            val dEnd = maxOf(other.startSec + 0.3, other.endSec)
            adSeg.startSec < (dEnd - 0.15) && adEnd > (other.startSec + 0.15)
        }
    }

    fun evaluateTrigger(
        index: Int,
        seg: ScriptSegment,
        allSegments: List<ScriptSegment>,
        baseSpeechRate: Float,
        extendedAdEnabled: Boolean,
    ): TriggerDecision {
        val text = seg.text.trim()
        if (text.isBlank() || index in spokenIndices) {
            return TriggerDecision(
                shouldSpeak = false,
                shouldPauseVideo = false,
                speechRate = baseSpeechRate.coerceIn(TtsRateCalculator.MIN_RATE, TtsRateCalculator.MAX_RATE),
                estimatedDurationSec = 0.0,
            )
        }
        val isAd = seg.type == "ad"
        val availSec = (seg.endSec - seg.startSec).coerceAtLeast(1.2)
        val words = text.split(Regex("\\s+")).size
        val rateDecision = TtsRateCalculator.computeSafeSpeechRate(
            baseSpeechRate = baseSpeechRate,
            emotion = seg.emotion,
            isAd = isAd,
            extendedAdEnabled = extendedAdEnabled,
            availSec = availSec,
            wordCount = words,
        )
        val overlapsDialogue = isAd && adOverlapsDialogue(seg, allSegments)
        val shouldPause = isAd &&
            extendedAdEnabled &&
            (rateDecision.shouldPauseForExtendedAd || overlapsDialogue) &&
            pausedForSegmentIndex != index

        spokenIndices.add(index)
        if (shouldPause) {
            pausedForSegmentIndex = index
        }
        val estSec = words / (2.7 * rateDecision.speechRate.coerceAtLeast(0.75f))
        return TriggerDecision(
            shouldSpeak = true,
            shouldPauseVideo = shouldPause,
            speechRate = rateDecision.speechRate,
            estimatedDurationSec = estSec,
        )
    }

    fun onTtsCompleted(segmentIndex: Int?): Boolean {
        val pausedIdx = pausedForSegmentIndex ?: return false
        if (segmentIndex != null && segmentIndex != pausedIdx) return false
        pausedForSegmentIndex = null
        return true
    }

    fun onTtsErrorOrTimeout(): Boolean {
        if (pausedForSegmentIndex == null) return false
        pausedForSegmentIndex = null
        return true
    }

    fun onSeek(targetSec: Double, activeSegments: List<ScriptSegment>): Boolean {
        val wasPaused = pausedForSegmentIndex != null
        pausedForSegmentIndex = null
        lastEffectiveSec = targetSec.coerceAtLeast(0.0)
        spokenIndices.clear()
        if (lastEffectiveSec > 0.5) {
            activeSegments.forEachIndexed { idx, seg ->
                val windowEnd = maxOf(seg.endSec, seg.startSec + 1.5)
                if (windowEnd < lastEffectiveSec - 0.5) {
                    spokenIndices.add(idx)
                }
            }
        }
        return wasPaused
    }

    fun onModeToggled(currentSec: Double, newActiveSegments: List<ScriptSegment>): Boolean {
        val wasPaused = pausedForSegmentIndex != null
        pausedForSegmentIndex = null
        spokenIndices.clear()
        if (currentSec > 0.5) {
            newActiveSegments.forEachIndexed { idx, seg ->
                val windowEnd = maxOf(seg.endSec, seg.startSec + 1.5)
                if (windowEnd < currentSec - 0.5) {
                    spokenIndices.add(idx)
                }
            }
        }
        return wasPaused
    }

    fun reset() {
        pausedForSegmentIndex = null
        spokenIndices.clear()
        lastEffectiveSec = 0.0
    }
}

/**
 * Sincroniza:
 * 1) El motor TTS nativo ilimitado de Android (mismo motor de TalkBack) con voces separadas
 *    para AD vs Doblaje, velocidad configurable y Modo AD Extendida (pausa/reanuda video), O
 * 2) Una pista pre-generada (.opus/.m4a) reproducida en ExoPlayer.
 */
class OverlaySyncController(
    context: Context,
    private val onVideoVolumeChange: (Int) -> Unit,
    private val onRequestVideoPause: () -> Unit = {},
    private val onRequestVideoResume: () -> Unit = {},
) : PlaybackSyncSink {
    val audioPlayer: ExoPlayer = ExoPlayer.Builder(context).build()

    private val mainHandler = Handler(Looper.getMainLooper())
    private val audioPlayerHandler = Handler(audioPlayer.applicationLooper)
    private val audioManager = context.applicationContext.getSystemService(Context.AUDIO_SERVICE) as? AudioManager

    private fun runOnAudioPlayerThread(action: () -> Unit) {
        if (Looper.myLooper() == audioPlayer.applicationLooper) {
            action()
        } else {
            audioPlayerHandler.post(action)
        }
    }
    private var hasAudioFocus: Boolean = false
    private var pausedByTransientFocusLoss: Boolean = false
    private val audioFocusListener = AudioManager.OnAudioFocusChangeListener { focusChange ->
        when (focusChange) {
            AudioManager.AUDIOFOCUS_LOSS -> {
                hasAudioFocus = false
                pausedByTransientFocusLoss = false
                mainHandler.post { onRequestVideoPause() }
            }
            AudioManager.AUDIOFOCUS_LOSS_TRANSIENT -> {
                if (isVideoPlaying) {
                    pausedByTransientFocusLoss = true
                    mainHandler.post { onRequestVideoPause() }
                }
            }
            AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK -> {
                audioPlayer.volume = 0.25f
            }
            AudioManager.AUDIOFOCUS_GAIN -> {
                hasAudioFocus = true
                audioPlayer.volume = 1.0f
                if (pausedByTransientFocusLoss) {
                    pausedByTransientFocusLoss = false
                    mainHandler.post { onRequestVideoResume() }
                }
            }
        }
    }
    private val audioFocusRequest: AudioFocusRequest = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
        .setAudioAttributes(
            AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_MEDIA)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                .build()
        )
        .setWillPauseWhenDucked(false)
        .setOnAudioFocusChangeListener(audioFocusListener, mainHandler)
        .build()

    fun requestAudioFocusForPlayback(): Boolean {
        if (hasAudioFocus) return true
        val res = runCatching { audioManager?.requestAudioFocus(audioFocusRequest) }.getOrNull()
        hasAudioFocus = (res == AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
        return hasAudioFocus
    }

    fun abandonAudioFocus() {
        if (!hasAudioFocus) return
        runCatching { audioManager?.abandonAudioFocusRequest(audioFocusRequest) }
        hasAudioFocus = false
        pausedByTransientFocusLoss = false
    }

    private var deviceTts: TextToSpeech? = null
    private var ttsReady: Boolean = false
    private var ttsSpeakingNow: Boolean = false
    private var currentTtsDuckVolume: Int = 20

    // 4 voces independientes del dispositivo (Narrador AD, Masculina, Femenina, Extras) y Modo AD Extendida
    private var availableVoicesByName: Map<String, Voice> = emptyMap()
    private var autoAdVoice: Voice? = null
    private var autoMaleVoice: Voice? = null
    private var autoFemaleVoice: Voice? = null
    private var autoExtraVoice: Voice? = null
    private var adVoiceName: String = ""
    private var maleVoiceName: String = ""
    private var femaleVoiceName: String = ""
    private var extraVoiceName: String = ""
    private var baseSpeechRate: Float = 1.05f
    private var extendedAdEnabled: Boolean = false
    private val extendedCoordinator = ExtendedAdCoordinator()
    private var extendedAdWatchdog: Runnable? = null

    private var currentPackage: InstalledOverlayPackage? = null
    private var activeTrackKey: String = "original"
    private var activeDuckingRegions: List<DuckingRegion> = emptyList()
    private var activeSegments: List<ScriptSegment> = emptyList()

    private var backgroundMode: BackgroundAudioMode = BackgroundAudioMode.AUTO_DUCKING
    private var offsetMs: Long = 0L
    private var lastAppliedVideoVolume: Int = 100
    private var isVideoPlaying: Boolean = false
    private var lastVideoPosMs: Long = 0L
    var externalScreenMode: Boolean = false
    private var allowExternalNewUtterances: Boolean = false
    private var externalSessionId: Long = 1L
    val externalCueScheduler = TimelineCueScheduler(
        monotonicTimeMsProvider = { SystemClock.elapsedRealtime() },
    )
    private val externalUtteranceTracker = ExternalUtteranceTracker(
        monotonicTimeMsProvider = { SystemClock.elapsedRealtime() },
    )
    private var externalUtteranceWatchdog: Runnable? = null

    val hasActiveExternalUtterance: Boolean
        get() = externalCueScheduler.hasActiveUtterance

    val isExternalUtteranceWatchdogExpired: Boolean
        get() = externalUtteranceTracker.isWatchdogExpired()

    fun setExternalSessionId(sessionId: Long) {
        externalSessionId = sessionId.coerceAtLeast(1L)
        val pkg = currentPackage
        if (externalScreenMode && pkg != null && isDeviceTtsTrack(activeTrackKey)) {
            val modality = when (activeTrackKey) {
                "tts_ad" -> ExternalAudioModality.SOLO_AD
                "tts_dub" -> ExternalAudioModality.SOLO_DOBLAJE
                else -> ExternalAudioModality.AD_Y_DOBLAJE
            }
            externalCueScheduler.loadScript(
                newContentId = pkg.manifest.videoId,
                newSessionId = externalSessionId,
                segments = pkg.manifest.segments,
                newModality = modality,
                preserveExistingIfSameContent = true,
            )
        }
    }

    private fun cancelExternalUtteranceWatchdog() {
        externalUtteranceWatchdog?.let { mainHandler.removeCallbacks(it) }
        externalUtteranceWatchdog = null
    }

    private fun scheduleExternalUtteranceWatchdog(maxDurationMs: Long, utteranceId: String) {
        cancelExternalUtteranceWatchdog()
        val playingTimeoutTask = Runnable {
            if (externalCueScheduler.checkWatchdog(utteranceId)) {
                ttsSpeakingNow = false
                deviceTts?.stop()
                handleDeviceTtsTick(lastVideoPosMs / 1000.0)
            }
        }
        val startTimeoutTask = Runnable {
            if (externalCueScheduler.checkWatchdog(utteranceId)) {
                ttsSpeakingNow = false
                deviceTts?.stop()
                handleDeviceTtsTick(lastVideoPosMs / 1000.0)
            } else if (externalCueScheduler.activeUtteranceId == utteranceId) {
                val remaining = (maxDurationMs - TimelineCueScheduler.START_TIMEOUT_MS).coerceAtLeast(1_000L)
                externalUtteranceWatchdog = playingTimeoutTask
                mainHandler.postDelayed(playingTimeoutTask, remaining)
            }
        }
        externalUtteranceWatchdog = startTimeoutTask
        mainHandler.postDelayed(startTimeoutTask, TimelineCueScheduler.START_TIMEOUT_MS + 50L)
    }

    /**
     * Aplica la decisión explícita de continuidad TTS en modo Pantalla Externa:
     * separa conservar la utterance en curso de autorizar nuevas utterances.
     */
    fun applyExternalContinuityDecision(decision: TtsContinuityDecision, currentPositionSec: Double) {
        if (!externalScreenMode) return
        allowExternalNewUtterances = decision.allowStartingNewUtterances
        isVideoPlaying = decision.allowStartingNewUtterances

        if (decision.shouldStopCurrentUtteranceImmediately) {
            cancelExternalUtteranceWatchdog()
            externalUtteranceTracker.onStopped()
            stopDeviceTts()
        }

        if (decision.shouldInvalidateScheduleAndRealign) {
            val safeSec = currentPositionSec.coerceAtLeast(0.0)
            lastVideoPosMs = (safeSec * 1000.0).toLong()
            extendedCoordinator.onSeek(safeSec, activeSegments)
            extendedCoordinator.spokenIndices.addAll(externalUtteranceTracker.completedSegmentIndices)
        }
    }

    /**
     * Aplica los permisos explícitos emitidos por el Reloj Principal (ContinuousPlaybackClock)
     * tras un evento CONFIRMADO, registrando diagnóstico de bajo costo ante cualquier stop().
     */
    fun applyDualClockPermissions(
        permissions: DualClockTtsPermissions,
        currentPositionSec: Double,
        shouldRealignSegments: Boolean,
        shouldResetSessionContext: Boolean,
        diagnostics: DualClockDiagnosticsLog? = null,
        sessionId: Long = 0L,
        eventId: String? = null,
        eventType: AcousticClockEventType? = null,
    ) {
        if (!externalScreenMode) return
        allowExternalNewUtterances = permissions.allowNewUtteranceToStart
        isVideoPlaying = permissions.allowNewUtteranceToStart

        val safeSec = currentPositionSec.coerceAtLeast(0.0)
        val safePosMs = (safeSec * 1000.0).toLong()
        val activeUIdBeforeAction = externalCueScheduler.activeUtteranceId
        val hadActiveBeforeAction = externalCueScheduler.hasActiveUtterance

        when (eventType) {
            AcousticClockEventType.CONFIRMED_PAUSE -> {
                externalCueScheduler.onPauseConfirmed(
                    principalPosMs = safePosMs,
                    allowCurrentUtteranceToFinish = permissions.allowCurrentUtteranceToFinish,
                )
            }
            AcousticClockEventType.CONFIRMED_SEEK_FORWARD -> {
                externalCueScheduler.onSeekConfirmed(newPrincipalPosMs = safePosMs, isBackward = false)
            }
            AcousticClockEventType.CONFIRMED_SEEK_BACKWARD -> {
                externalCueScheduler.onSeekConfirmed(newPrincipalPosMs = safePosMs, isBackward = true)
            }
            AcousticClockEventType.CONFIRMED_CONTENT_CHANGE,
            AcousticClockEventType.CONFIRMED_EDITION_CHANGE -> {
                externalCueScheduler.invalidateAll(eventType.name.lowercase())
            }
            AcousticClockEventType.CONFIRMED_RECOVERY -> {
                externalCueScheduler.onResumeOrRecovery(principalPosMs = safePosMs)
            }
            else -> {
                if (shouldResetSessionContext) {
                    externalCueScheduler.invalidateAll(permissions.stopReason ?: "session_reset")
                } else if (!permissions.allowCurrentUtteranceToFinish) {
                    externalCueScheduler.onPauseConfirmed(
                        principalPosMs = safePosMs,
                        allowCurrentUtteranceToFinish = false,
                    )
                }
            }
        }

        val schedulerCancelledActive = hadActiveBeforeAction && !externalCueScheduler.hasActiveUtterance
        if (!permissions.allowCurrentUtteranceToFinish || schedulerCancelledActive) {
            cancelExternalUtteranceWatchdog()
            externalUtteranceTracker.onStopped()
            stopDeviceTts()
            diagnostics?.record(
                DualClockDiagnosticRecord(
                    monotonicTimestampMs = SystemClock.elapsedRealtime(),
                    sessionId = sessionId,
                    eventId = eventId,
                    principalClockState = if (permissions.allowNewUtteranceToStart) "PLAYING" else "PAUSED",
                    observerClockState = "confirmed_action",
                    principalPositionSec = currentPositionSec,
                    candidateAcousticPositionSec = currentPositionSec,
                    eventType = "TTS_STOPPED_BY_CONFIRMED_EVENT",
                    decisionStatus = "STOP_EXECUTED",
                    utteranceId = activeUIdBeforeAction,
                    utteranceState = "STOPPED",
                    stopReason = permissions.stopReason ?: "confirmed_event",
                    stopCallerMethod = permissions.stopCallerMethod ?: "OverlaySyncController.applyDualClockPermissions",
                    allowCurrentUtteranceToFinish = false,
                    allowNewUtteranceToStart = permissions.allowNewUtteranceToStart,
                )
            )
        }

        if (shouldRealignSegments || shouldResetSessionContext || eventType != null) {
            lastVideoPosMs = safePosMs
            extendedCoordinator.lastEffectiveSec = safeSec
        }
    }

    init {
        val preferredEnginePkg = detectPreferredTtsEngine(context.applicationContext).packageName
        val onInitListener = TextToSpeech.OnInitListener { status ->
            if (status == TextToSpeech.SUCCESS) {
                val tts = deviceTts ?: return@OnInitListener
                // Atributos de accesibilidad para coexistencia limpia con TalkBack
                runCatching {
                    tts.setAudioAttributes(
                        AudioAttributes.Builder()
                            .setUsage(AudioAttributes.USAGE_ASSISTANCE_ACCESSIBILITY)
                            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                            .build()
                    )
                }
                val mx = Locale("es", "MX")
                val res = tts.setLanguage(mx)
                if (res == TextToSpeech.LANG_MISSING_DATA || res == TextToSpeech.LANG_NOT_SUPPORTED) {
                    tts.setLanguage(Locale("es", "US"))
                }
                availableVoicesByName = runCatching {
                    tts.voices
                        ?.filter { it.locale.language.equals("es", ignoreCase = true) }
                        ?.associateBy { it.name }
                        .orEmpty()
                }.getOrDefault(emptyMap())
                selectBestDefaultSpanishVoices(availableVoicesByName.values.toList())

                tts.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
                    override fun onStart(utteranceId: String?) {
                        if (externalScreenMode && utteranceId?.startsWith("cue_s") == true) {
                            if (!externalCueScheduler.onUtteranceStart(utteranceId)) return
                            ttsSpeakingNow = true
                            return
                        }
                        if (externalScreenMode && utteranceId?.startsWith("ext_s") == true) {
                            if (!externalUtteranceTracker.onUtteranceStart(utteranceId)) return
                        }
                        ttsSpeakingNow = true
                        updateDucking(extendedCoordinator.lastEffectiveSec)
                    }

                    override fun onDone(utteranceId: String?) {
                        if (externalScreenMode && utteranceId?.startsWith("cue_s") == true) {
                            if (!externalCueScheduler.onUtteranceDone(utteranceId)) return
                            cancelExternalUtteranceWatchdog()
                            ttsSpeakingNow = false
                            mainHandler.post { handleDeviceTtsTick(lastVideoPosMs / 1000.0) }
                            return
                        }
                        if (externalScreenMode && utteranceId?.startsWith("ext_s") == true) {
                            if (!externalUtteranceTracker.onUtteranceDone(utteranceId)) return
                            cancelExternalUtteranceWatchdog()
                            ttsSpeakingNow = false
                            return
                        }
                        ttsSpeakingNow = false
                        updateDucking(extendedCoordinator.lastEffectiveSec)
                        if (utteranceId?.startsWith("ext_ad_") == true) {
                            val idx = utteranceId.removePrefix("ext_ad_").toIntOrNull()
                            cancelExtendedAdWatchdog()
                            if (extendedCoordinator.onTtsCompleted(idx)) {
                                mainHandler.post { onRequestVideoResume() }
                            }
                        }
                    }

                    @Deprecated("Deprecated in Java")
                    override fun onError(utteranceId: String?) {
                        handleExternalOrLocalTtsError(utteranceId, recoverable = true)
                    }

                    override fun onError(utteranceId: String?, errorCode: Int) {
                        val recoverable = errorCode != TextToSpeech.ERROR_INVALID_REQUEST &&
                            errorCode != TextToSpeech.ERROR_NOT_INSTALLED_YET
                        handleExternalOrLocalTtsError(utteranceId, recoverable = recoverable)
                    }

                    private fun handleExternalOrLocalTtsError(utteranceId: String?, recoverable: Boolean) {
                        if (externalScreenMode && utteranceId?.startsWith("cue_s") == true) {
                            if (!externalCueScheduler.onUtteranceError(utteranceId, recoverable = recoverable)) return
                            cancelExternalUtteranceWatchdog()
                            ttsSpeakingNow = false
                            mainHandler.post { handleDeviceTtsTick(lastVideoPosMs / 1000.0) }
                            return
                        }
                        if (externalScreenMode && utteranceId?.startsWith("ext_s") == true) {
                            if (!externalUtteranceTracker.onUtteranceError(utteranceId)) return
                            cancelExternalUtteranceWatchdog()
                            ttsSpeakingNow = false
                            return
                        }
                        ttsSpeakingNow = false
                        updateDucking(extendedCoordinator.lastEffectiveSec)
                        cancelExtendedAdWatchdog()
                        if (extendedCoordinator.onTtsErrorOrTimeout()) {
                            mainHandler.post { onRequestVideoResume() }
                        }
                    }
                })
                ttsReady = true
            }
        }
        deviceTts = if (preferredEnginePkg != null) {
            TextToSpeech(context.applicationContext, onInitListener, preferredEnginePkg)
        } else {
            TextToSpeech(context.applicationContext, onInitListener)
        }
    }

    fun configureDeviceTts(
        adVoice: String,
        maleVoice: String,
        femaleVoice: String,
        extraVoice: String,
        speed: Float,
        extendedAd: Boolean,
    ) {
        val extendedChanged = (extendedAdEnabled != extendedAd)
        adVoiceName = adVoice
        maleVoiceName = maleVoice
        femaleVoiceName = femaleVoice
        extraVoiceName = extraVoice
        baseSpeechRate = speed.coerceIn(0.75f, 1.8f)
        extendedAdEnabled = extendedAd
        if (extendedChanged && isDeviceTtsTrack(activeTrackKey)) {
            rebuildActiveSegmentsForCurrentTrack(preservePositionSec = extendedCoordinator.lastEffectiveSec)
        }
    }

    private fun cancelExtendedAdWatchdog() {
        extendedAdWatchdog?.let { mainHandler.removeCallbacks(it) }
        extendedAdWatchdog = null
    }

    private fun scheduleExtendedAdWatchdog(estimatedSec: Double) {
        cancelExtendedAdWatchdog()
        val timeoutMs = ((estimatedSec + 8.0) * 1000.0).toLong().coerceIn(6_000L, 45_000L)
        val task = Runnable {
            if (extendedCoordinator.onTtsErrorOrTimeout()) {
                ttsSpeakingNow = false
                updateDucking(extendedCoordinator.lastEffectiveSec)
                onRequestVideoResume()
            }
        }
        extendedAdWatchdog = task
        mainHandler.postDelayed(task, timeoutMs)
    }

    private fun rebuildActiveSegmentsForCurrentTrack(preservePositionSec: Double? = null) {
        val pkg = currentPackage ?: return
        if (externalScreenMode) {
            val modality = when (activeTrackKey) {
                "tts_ad" -> ExternalAudioModality.SOLO_AD
                "tts_dub" -> ExternalAudioModality.SOLO_DOBLAJE
                else -> ExternalAudioModality.AD_Y_DOBLAJE
            }
            externalCueScheduler.loadScript(
                newContentId = pkg.manifest.videoId,
                newSessionId = externalSessionId,
                segments = pkg.manifest.segments,
                newModality = modality,
                preserveExistingIfSameContent = true,
            )
            activeSegments = externalCueScheduler.cuesSnapshot().map { it.scriptSegment }
            extendedCoordinator.lastEffectiveSec = preservePositionSec ?: 0.0
            return
        }
        val filtered = ExtendedAdPlaybackPolicy.selectPlayableSegments(
            originalSegments = pkg.manifest.segments,
            trackKey = activeTrackKey,
            extendedAdEnabled = extendedAdEnabled,
        )
        activeSegments = filtered.playableSegments
        val wasPaused = extendedCoordinator.onModeToggled(
            currentSec = preservePositionSec ?: 0.0,
            newActiveSegments = activeSegments,
        )
        if (wasPaused && !extendedAdEnabled) {
            cancelExtendedAdWatchdog()
            mainHandler.post { onRequestVideoResume() }
        }
    }

    fun restartFromBeginning() {
        stopDeviceTts()
        extendedCoordinator.reset()
        lastVideoPosMs = 0L
        if (!isDeviceTtsTrack(activeTrackKey) && activeTrackKey != "original") {
            runOnAudioPlayerThread { audioPlayer.seekTo(0L) }
        }
        updateDucking(0.0)
    }

    private fun isDeviceTtsTrack(trackKey: String): Boolean = trackKey.startsWith("tts_")

    fun loadPackage(pkg: InstalledOverlayPackage?, initialTrack: String? = null) {
        currentPackage = pkg
        if (pkg == null) {
            selectTrack("original")
            return
        }
        val preferred = initialTrack ?: pkg.manifest.defaultTrack
        val validTrack = when {
            isDeviceTtsTrack(preferred) && pkg.manifest.segments.isNotEmpty() -> preferred
            pkg.audioFileFor(preferred) != null -> preferred
            pkg.manifest.segments.isNotEmpty() -> "tts_dub_ad"
            else -> "original"
        }
        selectTrack(validTrack)
    }

    fun selectTrack(trackKey: String) {
        activeTrackKey = trackKey
        stopDeviceTts()
        extendedCoordinator.reset()

        val pkg = currentPackage
        if (trackKey == "original" || pkg == null) {
            runOnAudioPlayerThread {
                audioPlayer.pause()
                audioPlayer.clearMediaItems()
            }
            activeDuckingRegions = emptyList()
            activeSegments = emptyList()
            applyVideoVolume(100)
            return
        }

        if (isDeviceTtsTrack(trackKey)) {
            runOnAudioPlayerThread {
                audioPlayer.pause()
                audioPlayer.clearMediaItems()
            }
            activeDuckingRegions = emptyList()
            rebuildActiveSegmentsForCurrentTrack(preservePositionSec = lastVideoPosMs / 1000.0)
            updateDucking(lastVideoPosMs / 1000.0)
            return
        }

        activeSegments = emptyList()
        val audioFile = pkg.audioFileFor(trackKey)
        if (audioFile == null) {
            runOnAudioPlayerThread {
                audioPlayer.pause()
                audioPlayer.clearMediaItems()
            }
            activeDuckingRegions = emptyList()
            applyVideoVolume(100)
            return
        }

        activeDuckingRegions = pkg.manifest.duckingForTrack(trackKey)
        val targetMs = (lastVideoPosMs + offsetMs).coerceAtLeast(0L)
        val playingNow = isVideoPlaying
        runOnAudioPlayerThread {
            audioPlayer.setMediaItem(MediaItem.fromUri(Uri.fromFile(audioFile)))
            audioPlayer.prepare()
            audioPlayer.seekTo(targetMs)
            audioPlayer.playWhenReady = playingNow
        }
        updateDucking(lastVideoPosMs / 1000.0)
    }

    fun setOffsetMs(newOffsetMs: Long) {
        offsetMs = newOffsetMs.coerceIn(-5000L, 5000L)
        if (isDeviceTtsTrack(activeTrackKey)) {
            extendedCoordinator.onSeek(extendedCoordinator.lastEffectiveSec, activeSegments)
        } else if (activeTrackKey != "original") {
            val targetMs = (lastVideoPosMs + offsetMs).coerceAtLeast(0L)
            runOnAudioPlayerThread { audioPlayer.seekTo(targetMs) }
        }
    }

    fun setBackgroundMode(mode: BackgroundAudioMode) {
        backgroundMode = mode
        updateDucking(extendedCoordinator.lastEffectiveSec)
    }

    override fun onClockStateChanged(playing: Boolean) {
        onVideoStateChanged(playing)
    }

    override fun onClockTimeUpdate(positionSec: Float) {
        onVideoTimeUpdate(positionSec)
    }

    override fun onClockSessionReset(targetSec: Double) {
        val safeSec = targetSec.coerceAtLeast(0.0)
        val safeMs = (safeSec * 1000.0).toLong()
        if (externalScreenMode) {
            cancelExternalUtteranceWatchdog()
            allowExternalNewUtterances = false
            externalCueScheduler.onPauseConfirmed(
                principalPosMs = safeMs,
                allowCurrentUtteranceToFinish = false,
            )
            stopDeviceTts()
            lastVideoPosMs = safeMs
            extendedCoordinator.lastEffectiveSec = safeSec
            return
        }
        stopDeviceTts()
        lastVideoPosMs = safeMs
        if (isDeviceTtsTrack(activeTrackKey)) {
            extendedCoordinator.onSeek(safeSec, activeSegments)
            if (externalScreenMode) {
                extendedCoordinator.spokenIndices.addAll(externalUtteranceTracker.completedSegmentIndices)
            }
        } else if (activeTrackKey != "original") {
            val targetMs = (safeMs + offsetMs).coerceAtLeast(0L)
            runOnAudioPlayerThread { audioPlayer.seekTo(targetMs) }
        }
        updateDucking(safeSec)
    }

    fun onVideoStateChanged(playing: Boolean) {
        isVideoPlaying = playing
        if (activeTrackKey == "original") {
            runOnAudioPlayerThread { audioPlayer.playWhenReady = false }
            stopDeviceTts()
            return
        }
        if (isDeviceTtsTrack(activeTrackKey)) {
            if (externalScreenMode) {
                // En pantalla externa, la continuidad/parada de la utterance en curso se decide
                // exclusivamente mediante applyExternalContinuityDecision(), no por !playing genérico.
                if (!playing) {
                    allowExternalNewUtterances = false
                }
                return
            }
            runOnAudioPlayerThread { audioPlayer.playWhenReady = false }
            // Si pausó el usuario manualmente (no por AD Extendida), detener TTS
            if (!playing && extendedCoordinator.pausedForSegmentIndex == null) {
                stopDeviceTts()
            }
            return
        }
        val targetMs = (lastVideoPosMs + offsetMs).coerceAtLeast(0L)
        runOnAudioPlayerThread {
            audioPlayer.playWhenReady = playing
            if (playing && abs(audioPlayer.currentPosition - targetMs) > 180L) {
                audioPlayer.seekTo(targetMs)
            }
        }
    }

    fun onVideoTimeUpdate(currentSecond: Float) {
        val videoPosMs = (currentSecond * 1000f).toLong().coerceAtLeast(0L)
        lastVideoPosMs = videoPosMs

        if (activeTrackKey == "original") return

        val effectiveSec = ((videoPosMs + offsetMs).coerceAtLeast(0L)) / 1000.0

        if (isDeviceTtsTrack(activeTrackKey)) {
            handleDeviceTtsTick(effectiveSec)
            return
        }

        extendedCoordinator.lastEffectiveSec = effectiveSec
        val expectedAudioMs = (videoPosMs + offsetMs).coerceAtLeast(0L)
        runOnAudioPlayerThread {
            val driftMs = abs(audioPlayer.currentPosition - expectedAudioMs)
            if (driftMs > 180L) {
                audioPlayer.seekTo(expectedAudioMs)
            }
        }
        updateDucking(currentSecond.toDouble())
    }

    private fun handleDeviceTtsTick(effectiveSec: Double) {
        if (externalScreenMode) {
            extendedCoordinator.lastEffectiveSec = effectiveSec
            if (!ttsReady) return
            val dispatch = externalCueScheduler.evaluateTick(
                principalPosMs = (effectiveSec * 1000.0).toLong(),
                isPrincipalAdvancing = isVideoPlaying,
                allowNewUtteranceToStart = allowExternalNewUtterances,
                baseSpeechRate = baseSpeechRate,
            )
            if (dispatch != null) {
                speakExternalCueDispatch(dispatch)
            }
            return
        }

        if (abs(effectiveSec - extendedCoordinator.lastEffectiveSec) > 1.8) {
            stopDeviceTts()
            extendedCoordinator.onSeek(effectiveSec, activeSegments)
        }
        extendedCoordinator.lastEffectiveSec = effectiveSec

        if (!isVideoPlaying || !ttsReady || activeSegments.isEmpty()) return

        // Anticipación de 0.30s para compensar latencia de arranque del motor TTS de Android
        val triggerSec = effectiveSec + 0.30
        for (i in activeSegments.indices) {
            if (i in extendedCoordinator.spokenIndices) continue
            val seg = activeSegments[i]
            val windowEnd = maxOf(seg.endSec, seg.startSec + 1.5) + 0.8
            if (triggerSec >= seg.startSec && effectiveSec <= windowEnd) {
                speakSegmentWithDeviceTts(seg, i)
                break
            } else if (effectiveSec > windowEnd) {
                extendedCoordinator.spokenIndices.add(i)
            }
        }
    }

    private fun configureTtsVoiceAndPitch(tts: TextToSpeech, seg: ScriptSegment, speechRate: Float) {
        val isAd = seg.type == "ad"
        val chosenVoiceName = when {
            isAd -> adVoiceName
            seg.voiceProfile.startsWith("male_") -> maleVoiceName
            seg.voiceProfile.startsWith("female_") -> femaleVoiceName
            else -> extraVoiceName.ifBlank { maleVoiceName.ifBlank { femaleVoiceName } }
        }
        val autoFallbackVoice = when {
            isAd -> autoAdVoice
            seg.voiceProfile.startsWith("male_") -> autoMaleVoice
            seg.voiceProfile.startsWith("female_") -> autoFemaleVoice
            else -> autoExtraVoice ?: autoMaleVoice ?: autoFemaleVoice
        }
        val voiceObj = availableVoicesByName[chosenVoiceName] ?: autoFallbackVoice
        if (voiceObj != null) {
            runCatching { tts.voice = voiceObj }
        }

        val basePitch = when {
            isAd -> 0.88f
            seg.voiceProfile.startsWith("male_") -> 0.92f
            seg.voiceProfile.startsWith("female_") -> 1.08f
            else -> 1.02f
        }
        val emotionPitchDelta = when (seg.emotion.lowercase()) {
            "excited", "cheerful" -> +0.06f
            "angry" -> +0.03f
            "sad", "whispering" -> -0.05f
            else -> 0.0f
        }
        val thoughtDelta = if (!isAd && seg.isThought) -0.04f else 0.0f
        val pitch = (basePitch + emotionPitchDelta + thoughtDelta).coerceIn(0.75f, 1.30f)

        currentTtsDuckVolume = if (isAd) 20 else 12
        tts.setPitch(pitch)
        tts.setSpeechRate(speechRate)
    }

    private fun speakExternalCueDispatch(dispatch: ReadyCueDispatch) {
        val tts = deviceTts ?: run {
            externalCueScheduler.onSpeakResult(dispatch.utteranceId, acceptedByTts = false)
            return
        }
        configureTtsVoiceAndPitch(tts, dispatch.cue.scriptSegment, dispatch.speechRate)
        // QUEUE_FLUSH seguro: TimelineCueScheduler garantiza máximo 1 utterance activa a la vez
        val speakRes = runCatching {
            tts.speak(dispatch.cue.text, TextToSpeech.QUEUE_FLUSH, null, dispatch.utteranceId)
        }.getOrDefault(TextToSpeech.ERROR)
        val accepted = (speakRes == TextToSpeech.SUCCESS)
        externalCueScheduler.onSpeakResult(dispatch.utteranceId, acceptedByTts = accepted)
        if (accepted) {
            scheduleExternalUtteranceWatchdog(
                maxDurationMs = dispatch.watchdogTimeoutMs,
                utteranceId = dispatch.utteranceId,
            )
        }
    }

    private fun speakSegmentWithDeviceTts(seg: ScriptSegment, index: Int) {
        val tts = deviceTts ?: return
        val text = seg.text.trim()
        if (text.isBlank()) return

        val effectiveSpeechRate: Float
        val shouldPauseVideo: Boolean
        val estimatedDurationSec: Double
        var preparedExternalUtterance: ExternalUtteranceTracker.ActiveUtterance? = null
        if (externalScreenMode) {
            if (!allowExternalNewUtterances) return
            if (index in externalUtteranceTracker.completedSegmentIndices) return
            val nextStart = activeSegments.getOrNull(index + 1)?.startSec
            val extDecision = ExternalScreenExtendedAdPolicy.evaluateSegmentDelivery(
                seg = seg,
                currentSec = extendedCoordinator.lastEffectiveSec,
                baseSpeechRate = baseSpeechRate,
                isAcousticSyncReliable = allowExternalNewUtterances,
                nextSegmentStartSec = nextStart,
            )
            if (!extDecision.shouldDeliver) {
                if (extDecision.skipReason == "expired_segment") {
                    extendedCoordinator.spokenIndices.add(index)
                }
                return
            }
            effectiveSpeechRate = extDecision.speechRate
            shouldPauseVideo = false
            val words = text.split(Regex("\\s+")).size.coerceAtLeast(1)
            estimatedDurationSec = words / (2.7 * effectiveSpeechRate.coerceAtLeast(0.75f))
            preparedExternalUtterance = externalUtteranceTracker.prepareUtterance(index, estimatedDurationSec)
        } else {
            val allManifestSegments = currentPackage?.manifest?.segments ?: activeSegments
            val decision = extendedCoordinator.evaluateTrigger(
                index = index,
                seg = seg,
                allSegments = allManifestSegments,
                baseSpeechRate = baseSpeechRate,
                extendedAdEnabled = extendedAdEnabled,
            )
            if (!decision.shouldSpeak) return
            effectiveSpeechRate = decision.speechRate
            shouldPauseVideo = decision.shouldPauseVideo
            estimatedDurationSec = decision.estimatedDurationSec
        }

        val isAd = seg.type == "ad"
        val chosenVoiceName = when {
            isAd -> adVoiceName
            seg.voiceProfile.startsWith("male_") -> maleVoiceName
            seg.voiceProfile.startsWith("female_") -> femaleVoiceName
            else -> extraVoiceName.ifBlank { maleVoiceName.ifBlank { femaleVoiceName } }
        }
        val autoFallbackVoice = when {
            isAd -> autoAdVoice
            seg.voiceProfile.startsWith("male_") -> autoMaleVoice
            seg.voiceProfile.startsWith("female_") -> autoFemaleVoice
            else -> autoExtraVoice ?: autoMaleVoice ?: autoFemaleVoice
        }
        val voiceObj = availableVoicesByName[chosenVoiceName] ?: autoFallbackVoice
        if (voiceObj != null) {
            runCatching { tts.voice = voiceObj }
        }

        // Diferenciar prosodia por tipo (AD vs Doblaje), género (male/female), emoción y pensamiento
        val basePitch = when {
            isAd -> 0.88f
            seg.voiceProfile.startsWith("male_") -> 0.92f
            seg.voiceProfile.startsWith("female_") -> 1.08f
            else -> 1.02f
        }
        val emotionPitchDelta = when (seg.emotion.lowercase()) {
            "excited", "cheerful" -> +0.06f
            "angry" -> +0.03f
            "sad", "whispering" -> -0.05f
            else -> 0.0f
        }
        val thoughtDelta = if (!isAd && seg.isThought) -0.04f else 0.0f
        val pitch = (basePitch + emotionPitchDelta + thoughtDelta).coerceIn(0.75f, 1.30f)

        currentTtsDuckVolume = if (isAd) 20 else 12
        tts.setPitch(pitch)
        tts.setSpeechRate(effectiveSpeechRate)

        val utteranceId = when {
            preparedExternalUtterance != null -> preparedExternalUtterance.utteranceId
            shouldPauseVideo -> {
                mainHandler.post { onRequestVideoPause() }
                scheduleExtendedAdWatchdog(estimatedDurationSec)
                "ext_ad_$index"
            }
            else -> "seg_$index"
        }
        val queueMode = when {
            externalScreenMode && ttsSpeakingNow -> TextToSpeech.QUEUE_ADD
            ttsSpeakingNow && !isAd -> TextToSpeech.QUEUE_ADD
            else -> TextToSpeech.QUEUE_FLUSH
        }
        val speakRes = runCatching { tts.speak(text, queueMode, null, utteranceId) }.getOrDefault(TextToSpeech.ERROR)
        if (preparedExternalUtterance != null) {
            val accepted = (speakRes == TextToSpeech.SUCCESS)
            externalUtteranceTracker.onSpeakDispatchResult(preparedExternalUtterance, accepted)
            if (accepted) {
                extendedCoordinator.spokenIndices.add(index)
                scheduleExternalUtteranceWatchdog(
                    maxDurationMs = preparedExternalUtterance.maxDurationMs,
                    utteranceId = preparedExternalUtterance.utteranceId,
                )
            }
        }
        if (speakRes == TextToSpeech.ERROR && shouldPauseVideo) {
            cancelExtendedAdWatchdog()
            if (extendedCoordinator.onTtsErrorOrTimeout()) {
                mainHandler.post { onRequestVideoResume() }
            }
        }
    }

    private fun stopDeviceTts() {
        cancelExtendedAdWatchdog()
        extendedCoordinator.onTtsErrorOrTimeout()
        deviceTts?.stop()
        ttsSpeakingNow = false
        updateDucking(extendedCoordinator.lastEffectiveSec)
    }

    private fun updateDucking(currentSec: Double) {
        if (externalScreenMode) return
        if (activeTrackKey == "original") {
            applyVideoVolume(100)
            return
        }
        val desiredVol = when (backgroundMode) {
            BackgroundAudioMode.VOICE_ONLY -> 0
            BackgroundAudioMode.LOW_BACKGROUND -> 25
            BackgroundAudioMode.AUTO_DUCKING -> {
                if (isDeviceTtsTrack(activeTrackKey)) {
                    if (ttsSpeakingNow) currentTtsDuckVolume else 100
                } else {
                    val active = activeDuckingRegions.firstOrNull {
                        currentSec >= it.start && currentSec <= it.end
                    }
                    if (active != null) {
                        (active.targetVolume * 100f).toInt().coerceIn(5, 100)
                    } else {
                        100
                    }
                }
            }
        }
        applyVideoVolume(desiredVol)
    }

    private fun applyVideoVolume(volumePercent: Int) {
        if (volumePercent != lastAppliedVideoVolume) {
            lastAppliedVideoVolume = volumePercent
            mainHandler.post { onVideoVolumeChange(volumePercent) }
        }
    }

    /**
     * Selecciona automáticamente las mejores voces TTS en español realmente instaladas
     * usando AndroidTtsVoiceSelector (es-MX > es-US > es-ES, calidad, offline y latencia).
     */
    private fun selectBestDefaultSpanishVoices(spanishVoices: List<Voice>) {
        if (spanishVoices.isEmpty()) return
        val candidates = spanishVoices.map { v ->
            TtsVoiceCandidate(
                name = v.name,
                localeLanguage = v.locale.language,
                localeCountry = v.locale.country,
                quality = v.quality,
                latency = v.latency,
                isNetworkRequired = v.isNetworkConnectionRequired,
            )
        }
        val plan = AndroidTtsVoiceSelector.selectDefaultVoices(candidates)
        val byName = spanishVoices.associateBy { it.name }
        autoAdVoice = byName[plan.adVoice] ?: spanishVoices.first()
        autoMaleVoice = byName[plan.maleVoice] ?: autoAdVoice
        autoFemaleVoice = byName[plan.femaleVoice] ?: autoAdVoice
        autoExtraVoice = byName[plan.extraVoice] ?: autoAdVoice
    }

    fun speakSummaryNow(summaryText: String) {
        val tts = deviceTts ?: return
        val clean = summaryText.trim()
        if (!ttsReady || clean.isBlank()) return
        (availableVoicesByName[adVoiceName] ?: autoAdVoice)?.let { runCatching { tts.voice = it } }
        tts.setPitch(0.95f)
        tts.setSpeechRate(baseSpeechRate)
        tts.speak(clean, TextToSpeech.QUEUE_FLUSH, null, "summary_readout")
    }

    fun release() {
        cancelExtendedAdWatchdog()
        cancelExternalUtteranceWatchdog()
        externalCueScheduler.invalidateAll("controller_released")
        externalUtteranceTracker.onSessionChanged(clearCompleted = true)
        extendedCoordinator.reset()
        abandonAudioFocus()
        deviceTts?.stop()
        deviceTts?.shutdown()
        deviceTts = null
        runOnAudioPlayerThread { audioPlayer.release() }
    }
}

/**
 * Detecta el motor TTS preferido (Servicios de voz de Google si está instalado)
 * sin modificar el motor global del sistema ni la configuración de TalkBack.
 */
fun detectPreferredTtsEngine(context: Context): TtsEngineSelection {
    var probe: TextToSpeech? = null
    return try {
        probe = TextToSpeech(context.applicationContext) { }
        val engines = probe.engines.orEmpty().map { it.name to it.label }
        AndroidTtsVoiceSelector.selectPreferredEngine(engines)
    } catch (_: Throwable) {
        AndroidTtsVoiceSelector.selectPreferredEngine(emptyList())
    } finally {
        runCatching { probe?.shutdown() }
    }
}

/**
 * Consulta dinámicamente el motor preferido y las voces reales en español instaladas en el teléfono.
 */
fun loadInstalledSpanishVoicesCatalog(
    context: Context,
    onResult: (TtsCatalogSnapshot) -> Unit,
) {
    val engineSelection = detectPreferredTtsEngine(context)
    var tempTts: TextToSpeech? = null
    val listener = TextToSpeech.OnInitListener { status ->
        val snapshot = if (status == TextToSpeech.SUCCESS) {
            val rawVoices = runCatching {
                tempTts?.voices
                    ?.filter { it.locale.language.equals("es", ignoreCase = true) }
                    .orEmpty()
            }.getOrDefault(emptyList())

            val candidates = rawVoices.map { v ->
                TtsVoiceCandidate(
                    name = v.name,
                    localeLanguage = v.locale.language,
                    localeCountry = v.locale.country,
                    quality = v.quality,
                    latency = v.latency,
                    isNetworkRequired = v.isNetworkConnectionRequired,
                )
            }
            val defaults = AndroidTtsVoiceSelector.selectDefaultVoices(candidates)
            val options = rawVoices
                .sortedByDescending { v ->
                    AndroidTtsVoiceSelector.scoreVoice(
                        TtsVoiceCandidate(
                            name = v.name,
                            localeLanguage = v.locale.language,
                            localeCountry = v.locale.country,
                            quality = v.quality,
                            latency = v.latency,
                            isNetworkRequired = v.isNetworkConnectionRequired,
                        )
                    )
                }
                .mapIndexed { idx, v ->
                    val country = v.locale.country.uppercase().ifBlank { "ES" }
                    val localeTag = "es-$country"
                    val qLabel = AndroidTtsVoiceSelector.qualityLabel(v.quality)
                    val netTag = if (v.isNetworkConnectionRequired) "Requiere Internet" else "Sin conexión"
                    DeviceVoiceOption(
                        name = v.name,
                        label = "Voz ${idx + 1} ($localeTag • Calidad $qLabel • $netTag)",
                        localeTag = localeTag,
                        qualityLabel = qLabel,
                        isNetworkRequired = v.isNetworkConnectionRequired,
                        engineLabel = engineSelection.label,
                    )
                }
            TtsCatalogSnapshot(engine = engineSelection, voices = options, defaults = defaults)
        } else {
            TtsCatalogSnapshot(
                engine = engineSelection,
                voices = emptyList(),
                defaults = VoiceDefaultPlan("", "", "", ""),
            )
        }
        Handler(Looper.getMainLooper()).post { onResult(snapshot) }
        runCatching { tempTts?.shutdown() }
    }
    tempTts = if (engineSelection.packageName != null) {
        TextToSpeech(context.applicationContext, listener, engineSelection.packageName)
    } else {
        TextToSpeech(context.applicationContext, listener)
    }
}

/**
 * Consulta las voces en español instaladas en el motor TTS del teléfono (compatible con pantallas existentes).
 */
fun loadInstalledSpanishVoices(
    context: Context,
    onResult: (List<DeviceVoiceOption>) -> Unit,
) {
    loadInstalledSpanishVoicesCatalog(context) { snapshot ->
        onResult(snapshot.voices)
    }
}
