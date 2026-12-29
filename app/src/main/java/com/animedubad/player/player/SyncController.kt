package com.animedubad.player.player

import android.content.Context
import android.media.AudioAttributes
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import android.speech.tts.Voice
import androidx.media3.common.MediaItem
import androidx.media3.exoplayer.ExoPlayer
import com.animedubad.player.data.DuckingRegion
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
)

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
) {
    val audioPlayer: ExoPlayer = ExoPlayer.Builder(context).build()

    private val mainHandler = Handler(Looper.getMainLooper())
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
    private var pausedByExtendedAd: Boolean = false

    private var currentPackage: InstalledOverlayPackage? = null
    private var activeTrackKey: String = "original"
    private var activeDuckingRegions: List<DuckingRegion> = emptyList()
    private var activeSegments: List<ScriptSegment> = emptyList()
    private val spokenIndices = mutableSetOf<Int>()
    private var lastEffectiveSec: Double = 0.0

    private var backgroundMode: BackgroundAudioMode = BackgroundAudioMode.AUTO_DUCKING
    private var offsetMs: Long = 0L
    private var lastAppliedVideoVolume: Int = 100
    private var isVideoPlaying: Boolean = false
    private var lastVideoPosMs: Long = 0L

    init {
        deviceTts = TextToSpeech(context.applicationContext) { status ->
            if (status == TextToSpeech.SUCCESS) {
                val tts = deviceTts ?: return@TextToSpeech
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
                    tts.setLanguage(Locale("es", "ES"))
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
                        ttsSpeakingNow = true
                        updateDucking(lastEffectiveSec)
                    }

                    override fun onDone(utteranceId: String?) {
                        ttsSpeakingNow = false
                        updateDucking(lastEffectiveSec)
                        if (pausedByExtendedAd && utteranceId?.startsWith("ext_ad_") == true) {
                            pausedByExtendedAd = false
                            mainHandler.post { onRequestVideoResume() }
                        }
                    }

                    @Deprecated("Deprecated in Java")
                    override fun onError(utteranceId: String?) {
                        ttsSpeakingNow = false
                        updateDucking(lastEffectiveSec)
                        if (pausedByExtendedAd) {
                            pausedByExtendedAd = false
                            mainHandler.post { onRequestVideoResume() }
                        }
                    }
                })
                ttsReady = true
            }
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
        adVoiceName = adVoice
        maleVoiceName = maleVoice
        femaleVoiceName = femaleVoice
        extraVoiceName = extraVoice
        baseSpeechRate = speed.coerceIn(0.75f, 1.8f)
        extendedAdEnabled = extendedAd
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
        spokenIndices.clear()

        val pkg = currentPackage
        if (trackKey == "original" || pkg == null) {
            audioPlayer.pause()
            audioPlayer.clearMediaItems()
            activeDuckingRegions = emptyList()
            activeSegments = emptyList()
            applyVideoVolume(100)
            return
        }

        if (isDeviceTtsTrack(trackKey)) {
            audioPlayer.pause()
            audioPlayer.clearMediaItems()
            activeDuckingRegions = emptyList()
            activeSegments = pkg.manifest.segments
                .filter { seg ->
                    when (trackKey) {
                        "tts_ad" -> seg.type == "ad"
                        "tts_dub" -> seg.type == "dialogue"
                        else -> true
                    }
                }
                .sortedBy { it.startSec }
            updateDucking(lastVideoPosMs / 1000.0)
            return
        }

        activeSegments = emptyList()
        val audioFile = pkg.audioFileFor(trackKey)
        if (audioFile == null) {
            audioPlayer.pause()
            audioPlayer.clearMediaItems()
            activeDuckingRegions = emptyList()
            applyVideoVolume(100)
            return
        }

        activeDuckingRegions = pkg.manifest.duckingForTrack(trackKey)
        audioPlayer.setMediaItem(MediaItem.fromUri(Uri.fromFile(audioFile)))
        audioPlayer.prepare()
        val targetMs = (lastVideoPosMs + offsetMs).coerceAtLeast(0L)
        audioPlayer.seekTo(targetMs)
        audioPlayer.playWhenReady = isVideoPlaying
        updateDucking(lastVideoPosMs / 1000.0)
    }

    fun setOffsetMs(newOffsetMs: Long) {
        offsetMs = newOffsetMs.coerceIn(-5000L, 5000L)
        if (isDeviceTtsTrack(activeTrackKey)) {
            spokenIndices.clear()
        } else if (activeTrackKey != "original") {
            val targetMs = (lastVideoPosMs + offsetMs).coerceAtLeast(0L)
            audioPlayer.seekTo(targetMs)
        }
    }

    fun setBackgroundMode(mode: BackgroundAudioMode) {
        backgroundMode = mode
        updateDucking(lastEffectiveSec)
    }

    fun onVideoStateChanged(playing: Boolean) {
        isVideoPlaying = playing
        if (activeTrackKey == "original") {
            audioPlayer.playWhenReady = false
            stopDeviceTts()
            return
        }
        if (isDeviceTtsTrack(activeTrackKey)) {
            audioPlayer.playWhenReady = false
            // Si pausó el usuario manualmente (no por AD Extendida), detener TTS
            if (!playing && !pausedByExtendedAd) {
                stopDeviceTts()
            }
            return
        }
        audioPlayer.playWhenReady = playing
        if (playing) {
            val targetMs = (lastVideoPosMs + offsetMs).coerceAtLeast(0L)
            if (abs(audioPlayer.currentPosition - targetMs) > 180L) {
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

        lastEffectiveSec = effectiveSec
        val expectedAudioMs = (videoPosMs + offsetMs).coerceAtLeast(0L)
        val driftMs = abs(audioPlayer.currentPosition - expectedAudioMs)
        if (driftMs > 180L) {
            audioPlayer.seekTo(expectedAudioMs)
        }
        updateDucking(currentSecond.toDouble())
    }

    private fun handleDeviceTtsTick(effectiveSec: Double) {
        if (abs(effectiveSec - lastEffectiveSec) > 1.8) {
            stopDeviceTts()
            spokenIndices.removeAll { idx ->
                val seg = activeSegments.getOrNull(idx)
                seg != null && seg.startSec >= effectiveSec - 0.5
            }
        }
        lastEffectiveSec = effectiveSec

        if (!isVideoPlaying || !ttsReady || activeSegments.isEmpty()) return

        // Anticipación de 0.30s para compensar latencia de arranque del motor TTS de Android
        val triggerSec = effectiveSec + 0.30
        for (i in activeSegments.indices) {
            if (i in spokenIndices) continue
            val seg = activeSegments[i]
            val windowEnd = maxOf(seg.endSec, seg.startSec + 1.5) + 0.8
            if (triggerSec >= seg.startSec && effectiveSec <= windowEnd) {
                spokenIndices.add(i)
                speakSegmentWithDeviceTts(seg, i)
                break
            } else if (effectiveSec > windowEnd) {
                spokenIndices.add(i)
            }
        }
    }

    private fun speakSegmentWithDeviceTts(seg: ScriptSegment, index: Int) {
        val tts = deviceTts ?: return
        val text = seg.text.trim()
        if (text.isBlank()) return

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
        val shouldPauseForExtendedAd = rateDecision.shouldPauseForExtendedAd
        val rate = rateDecision.speechRate

        currentTtsDuckVolume = if (isAd) 20 else 12
        tts.setPitch(pitch)
        tts.setSpeechRate(rate)

        val utteranceId = if (shouldPauseForExtendedAd) {
            pausedByExtendedAd = true
            mainHandler.post { onRequestVideoPause() }
            "ext_ad_$index"
        } else {
            "seg_$index"
        }
        // Si ya está hablando una AD en curso y llega otro segmento muy pegado, encolar en vez de cortar la frase
        val queueMode = if (ttsSpeakingNow && !isAd) TextToSpeech.QUEUE_ADD else TextToSpeech.QUEUE_FLUSH
        tts.speak(text, queueMode, null, utteranceId)
    }

    private fun stopDeviceTts() {
        pausedByExtendedAd = false
        deviceTts?.stop()
        ttsSpeakingNow = false
        updateDucking(lastEffectiveSec)
    }

    private fun updateDucking(currentSec: Double) {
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
     * Elige automáticamente las mejores voces TTS en español instaladas en el teléfono
     * (priorizando es-MX / es-US, offline/local y alta calidad) diferenciando Narrador AD,
     * Masculina, Femenina y Extras.
     */
    private fun selectBestDefaultSpanishVoices(spanishVoices: List<Voice>) {
        if (spanishVoices.isEmpty()) return

        fun scoreBase(v: Voice): Int {
            var s = 0
            val country = v.locale.country.uppercase()
            if (country == "MX") s += 50
            else if (country == "US" || country == "419") s += 45
            else if (country == "ES") s += 20
            if (!v.isNetworkConnectionRequired) s += 30
            s += (v.quality / 20)
            return s
        }

        val ranked = spanishVoices.sortedByDescending { scoreBase(it) }
        val maleHints = listOf("-esd-", "-esf-", "-eed-", "-eef-", "male", "jorge", "carlos", "diego", "juan", "enrique")
        val femaleHints = listOf("-sfb-", "-esc-", "-eea-", "-ana-", "-eec-", "female", "paulina", "monica", "lucia", "angelica", "marisol")

        fun matchesAny(v: Voice, hints: List<String>): Boolean {
            val n = v.name.lowercase()
            return hints.any { n.contains(it) }
        }

        val malePool = ranked.filter { matchesAny(it, maleHints) }
        val femalePool = ranked.filter { matchesAny(it, femaleHints) }

        // 1. Narrador AD: preferir voz masculina clara/grave (es-us-x-esd-local) o la mejor disponible
        autoAdVoice = malePool.firstOrNull { it.name.lowercase().contains("-esd-") }
            ?: malePool.firstOrNull()
            ?: ranked.firstOrNull()

        // 2. Masculina: distinta a la de AD si hay más de una masculina
        autoMaleVoice = malePool.firstOrNull { it.name != autoAdVoice?.name }
            ?: malePool.firstOrNull()
            ?: ranked.firstOrNull { it.name != autoAdVoice?.name }
            ?: ranked.firstOrNull()

        // 3. Femenina: mejor voz femenina LatAm (es-us-x-sfb-local)
        autoFemaleVoice = femalePool.firstOrNull { it.name.lowercase().contains("-sfb-") }
            ?: femalePool.firstOrNull()
            ?: ranked.firstOrNull { it.name != autoAdVoice?.name && it.name != autoMaleVoice?.name }
            ?: ranked.firstOrNull()

        // 4. Extras: voz distinta a las anteriores si existe
        val usedNames = setOfNotNull(autoAdVoice?.name, autoMaleVoice?.name, autoFemaleVoice?.name)
        autoExtraVoice = ranked.firstOrNull { it.name !in usedNames }
            ?: femalePool.lastOrNull()
            ?: autoMaleVoice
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
        pausedByExtendedAd = false
        deviceTts?.stop()
        deviceTts?.shutdown()
        deviceTts = null
        audioPlayer.release()
    }
}

/**
 * Consulta las voces en español instaladas en el motor TTS del teléfono (TalkBack / Google / Vocalizer).
 */
fun loadInstalledSpanishVoices(
    context: Context,
    onResult: (List<DeviceVoiceOption>) -> Unit,
) {
    var tempTts: TextToSpeech? = null
    tempTts = TextToSpeech(context.applicationContext) { status ->
        val options = if (status == TextToSpeech.SUCCESS) {
            runCatching {
                tempTts?.voices
                    ?.filter { it.locale.language.equals("es", ignoreCase = true) }
                    ?.sortedBy { it.name }
                    ?.mapIndexed { idx, v ->
                        val country = v.locale.country.ifBlank { "ES" }
                        val shortName = v.name.substringAfterLast("-").take(14)
                        val offlineTag = if (v.isNetworkConnectionRequired) "red" else "offline"
                        DeviceVoiceOption(
                            name = v.name,
                            label = "Voz ${idx + 1} ($country • $shortName • $offlineTag)",
                        )
                    }
                    .orEmpty()
            }.getOrDefault(emptyList())
        } else {
            emptyList()
        }
        Handler(Looper.getMainLooper()).post { onResult(options) }
        tempTts?.shutdown()
    }
}
