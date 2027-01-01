package com.animedubad.player.player

import androidx.media3.exoplayer.ExoPlayer
import com.animedubad.player.acoustic.AcousticSyncStatus
import com.animedubad.player.acoustic.SyncTickOutcome

/**
 * Modos formales de sincronización de reloj de reproducción en SonorAD.
 * Solo un modo puede gobernar una sesión activa a la vez.
 */
enum class PlaybackSyncMode {
    LOCAL_EXOPLAYER,
    EMBEDDED_YOUTUBE,
    MANUAL_AUDIO_ONLY,
    EXTERNAL_ACOUSTIC,
}

/**
 * Nivel de confianza de la posición temporal entregada por un PlaybackClock.
 */
enum class ClockPositionConfidence {
    /** Posición exacta leída directamente del motor de reproducción local (ExoPlayer / audioPlayer). */
    EXACT,

    /** Posición estimada por callbacks externos (YouTube IFrame) o avance monotónico local (TTS independiente). */
    ESTIMATED,

    /** Reloj no disponible, no implementado o liberado. */
    UNAVAILABLE,
}

/**
 * Estado formal de reproducción reportado por el reloj activo.
 */
enum class ClockPlaybackState {
    IDLE,
    PLAYING,
    PAUSED,
    UNAVAILABLE,
}

/**
 * Instantánea inmutable del estado temporal de un PlaybackClock.
 */
data class PlaybackClockSnapshot(
    val positionMs: Long,
    val playbackState: ClockPlaybackState,
    val isAdvancing: Boolean,
    val canSeek: Boolean,
    val canControlPlaybackPause: Boolean,
    val mode: PlaybackSyncMode,
    val confidence: ClockPositionConfidence,
    val statusReason: String? = null,
) {
    val positionSec: Float
        get() = (positionMs.coerceAtLeast(0L) / 1000f)

    val isOperational: Boolean
        get() = confidence != ClockPositionConfidence.UNAVAILABLE &&
            playbackState != ClockPlaybackState.UNAVAILABLE
}

/**
 * Contrato formal de fuente de reloj para una sesión de reproducción.
 * Ninguna sesión puede tener más de un PlaybackClock activo simultáneamente.
 */
interface PlaybackClock {
    val mode: PlaybackSyncMode
    val currentPositionMs: Long
    val playbackState: ClockPlaybackState
    val isAdvancing: Boolean
    val canSeek: Boolean
    val canControlPlaybackPause: Boolean
    val positionConfidence: ClockPositionConfidence
    val isOperational: Boolean

    fun snapshot(): PlaybackClockSnapshot
    fun seekTo(positionMs: Long): Boolean
    fun setPlaying(playing: Boolean): Boolean
    fun resetToStart()
    fun release()
}

/**
 * Adaptador de reloj exclusivo para reproducción local con ExoPlayer.
 * Lee directamente la posición y estado del reproductor sin crear un segundo reloj artificial.
 */
class ExoPlayerPlaybackClock(
    private val positionProviderMs: () -> Long,
    private val playingProvider: () -> Boolean,
    private val onSeekPlayerMs: (Long) -> Unit,
    private val onSetPlayerPlaying: (Boolean) -> Unit,
    val sourceKey: String = "",
) : PlaybackClock {

    constructor(player: ExoPlayer, sourceKey: String = "") : this(
        positionProviderMs = { player.currentPosition.coerceAtLeast(0L) },
        playingProvider = { player.isPlaying },
        onSeekPlayerMs = { ms -> player.seekTo(ms.coerceAtLeast(0L)) },
        onSetPlayerPlaying = { play -> if (play) player.play() else player.pause() },
        sourceKey = sourceKey.ifBlank { "exoplayer@${System.identityHashCode(player)}" },
    )

    @Volatile
    private var released: Boolean = false

    @Volatile
    private var lastKnownPositionMs: Long = 0L

    override val mode: PlaybackSyncMode = PlaybackSyncMode.LOCAL_EXOPLAYER

    override val currentPositionMs: Long
        get() {
            if (released) return lastKnownPositionMs
            val pos = runCatching { positionProviderMs().coerceAtLeast(0L) }.getOrDefault(lastKnownPositionMs)
            lastKnownPositionMs = pos
            return pos
        }

    override val playbackState: ClockPlaybackState
        get() {
            if (released) return ClockPlaybackState.UNAVAILABLE
            val playing = runCatching { playingProvider() }.getOrDefault(false)
            return if (playing) ClockPlaybackState.PLAYING else ClockPlaybackState.PAUSED
        }

    override val isAdvancing: Boolean
        get() = !released && runCatching { playingProvider() }.getOrDefault(false)

    override val canSeek: Boolean
        get() = !released

    override val canControlPlaybackPause: Boolean
        get() = !released

    override val positionConfidence: ClockPositionConfidence
        get() = if (released) ClockPositionConfidence.UNAVAILABLE else ClockPositionConfidence.EXACT

    override val isOperational: Boolean
        get() = !released

    override fun snapshot(): PlaybackClockSnapshot {
        val pos = currentPositionMs
        val state = playbackState
        val advancing = state == ClockPlaybackState.PLAYING
        return PlaybackClockSnapshot(
            positionMs = pos,
            playbackState = state,
            isAdvancing = advancing,
            canSeek = canSeek,
            canControlPlaybackPause = canControlPlaybackPause,
            mode = mode,
            confidence = positionConfidence,
            statusReason = if (released) "Reloj ExoPlayer liberado." else null,
        )
    }

    override fun seekTo(positionMs: Long): Boolean {
        if (released) return false
        val safeMs = positionMs.coerceAtLeast(0L)
        lastKnownPositionMs = safeMs
        onSeekPlayerMs(safeMs)
        return true
    }

    override fun setPlaying(playing: Boolean): Boolean {
        if (released) return false
        onSetPlayerPlaying(playing)
        return true
    }

    override fun resetToStart() {
        if (released) return
        lastKnownPositionMs = 0L
        onSeekPlayerMs(0L)
    }

    override fun release() {
        released = true
    }
}

/**
 * Estados reales del reproductor embebido de YouTube (correspondencia 1:1 con PlayerConstants.PlayerState).
 */
enum class YouTubePlaybackState {
    UNKNOWN,
    UNSTARTED,
    ENDED,
    PLAYING,
    PAUSED,
    BUFFERING,
    VIDEO_CUED,
}

/**
 * Resultado de procesar un callback onStateChange de YouTubePlayer.
 */
data class YouTubeStateTransition(
    val accepted: Boolean,
    val effectivePlaying: Boolean,
    val confirmedState: YouTubePlaybackState,
)

/**
 * Adaptador de reloj para YouTube embebido (YouTubePlayerView).
 * Mantiene coherencia entre:
 * - El estado real confirmado por YouTubePlayer (PLAYING, PAUSED, BUFFERING, ENDED, etc.).
 * - Las órdenes Play/Pausa enviadas desde la UI de SonorAD o Bluetooth.
 * - La protección contra callbacks tardíos y transiciones BUFFERING sin bloquear el botón.
 */
class EmbeddedYouTubePlaybackClock(
    initialPositionMs: Long = 0L,
    private val onSeekYouTubeSec: (Float) -> Unit = {},
    private val onSetYouTubePlaying: (Boolean) -> Unit = {},
    val videoId: String = "",
    private val monotonicTimeMsProvider: () -> Long = { System.nanoTime() / 1_000_000L },
    private val staleCallbackWindowMs: Long = 350L,
) : PlaybackClock {

    @Volatile
    private var released: Boolean = false

    @Volatile
    private var trackedPositionMs: Long = initialPositionMs.coerceAtLeast(0L)

    @Volatile
    private var trackedState: ClockPlaybackState = ClockPlaybackState.IDLE

    @Volatile
    private var confirmedPlayerState: YouTubePlaybackState = YouTubePlaybackState.UNKNOWN

    @Volatile
    private var pendingDesiredPlaying: Boolean? = null

    @Volatile
    private var pendingCommandAtMs: Long = 0L

    override val mode: PlaybackSyncMode = PlaybackSyncMode.EMBEDDED_YOUTUBE

    override val currentPositionMs: Long
        get() = trackedPositionMs

    override val playbackState: ClockPlaybackState
        get() = if (released) ClockPlaybackState.UNAVAILABLE else trackedState

    override val isAdvancing: Boolean
        get() = !released && trackedState == ClockPlaybackState.PLAYING

    override val canSeek: Boolean
        get() = !released

    override val canControlPlaybackPause: Boolean
        get() = !released

    override val positionConfidence: ClockPositionConfidence
        get() = if (released) ClockPositionConfidence.UNAVAILABLE else ClockPositionConfidence.ESTIMATED

    override val isOperational: Boolean
        get() = !released

    val lastConfirmedPlayerState: YouTubePlaybackState
        get() = confirmedPlayerState

    /**
     * Determina el siguiente estado objetivo para una alternancia Play/Pausa
     * usando el estado más reciente confirmado o la orden en curso, nunca un estado visual obsoleto.
     */
    fun computeNextTogglePlaying(): Boolean {
        val pending = pendingDesiredPlaying
        if (pending != null) {
            return !pending
        }
        return when (confirmedPlayerState) {
            YouTubePlaybackState.PLAYING -> false
            YouTubePlaybackState.BUFFERING -> trackedState != ClockPlaybackState.PLAYING
            YouTubePlaybackState.PAUSED,
            YouTubePlaybackState.ENDED,
            YouTubePlaybackState.VIDEO_CUED,
            YouTubePlaybackState.UNSTARTED,
            YouTubePlaybackState.UNKNOWN -> trackedState != ClockPlaybackState.PLAYING
        }
    }

    fun onPlayerSecondReported(second: Float) {
        if (released) return
        trackedPositionMs = (second.coerceAtLeast(0f) * 1000f).toLong()
    }

    /**
     * Procesa un callback real onStateChange(state) de YouTubePlayer.
     * - Protege contra callbacks tardíos contradictorios inmediatamente posteriores a una orden Play/Pausa.
     * - No interpreta BUFFERING como una pausa solicitada por el usuario.
     */
    fun onPlayerStateChanged(state: YouTubePlaybackState): YouTubeStateTransition {
        if (released) {
            return YouTubeStateTransition(
                accepted = false,
                effectivePlaying = false,
                confirmedState = confirmedPlayerState,
            )
        }

        val nowMs = monotonicTimeMsProvider()
        val pending = pendingDesiredPlaying
        val withinStaleWindow = pending != null && (nowMs - pendingCommandAtMs) in 0L..staleCallbackWindowMs

        return when (state) {
            YouTubePlaybackState.PLAYING -> {
                if (pending == false && withinStaleWindow) {
                    // Callback tardío de PLAYING previo a una orden reciente de Pause
                    YouTubeStateTransition(
                        accepted = false,
                        effectivePlaying = false,
                        confirmedState = confirmedPlayerState,
                    )
                } else {
                    confirmedPlayerState = YouTubePlaybackState.PLAYING
                    pendingDesiredPlaying = null
                    trackedState = ClockPlaybackState.PLAYING
                    YouTubeStateTransition(
                        accepted = true,
                        effectivePlaying = true,
                        confirmedState = confirmedPlayerState,
                    )
                }
            }

            YouTubePlaybackState.PAUSED -> {
                if (pending == true && withinStaleWindow) {
                    // Callback tardío de PAUSED previo a una orden reciente de Play
                    YouTubeStateTransition(
                        accepted = false,
                        effectivePlaying = true,
                        confirmedState = confirmedPlayerState,
                    )
                } else {
                    confirmedPlayerState = YouTubePlaybackState.PAUSED
                    pendingDesiredPlaying = null
                    trackedState = ClockPlaybackState.PAUSED
                    YouTubeStateTransition(
                        accepted = true,
                        effectivePlaying = false,
                        confirmedState = confirmedPlayerState,
                    )
                }
            }

            YouTubePlaybackState.BUFFERING -> {
                confirmedPlayerState = YouTubePlaybackState.BUFFERING
                // BUFFERING es transitorio: conservar la intención de reproducción activa sin forzar pausa
                val keepPlaying = pending ?: (trackedState == ClockPlaybackState.PLAYING)
                trackedState = if (keepPlaying) ClockPlaybackState.PLAYING else ClockPlaybackState.PAUSED
                YouTubeStateTransition(
                    accepted = true,
                    effectivePlaying = keepPlaying,
                    confirmedState = confirmedPlayerState,
                )
            }

            YouTubePlaybackState.ENDED -> {
                confirmedPlayerState = YouTubePlaybackState.ENDED
                pendingDesiredPlaying = null
                trackedState = ClockPlaybackState.PAUSED
                YouTubeStateTransition(
                    accepted = true,
                    effectivePlaying = false,
                    confirmedState = confirmedPlayerState,
                )
            }

            YouTubePlaybackState.UNSTARTED,
            YouTubePlaybackState.VIDEO_CUED,
            YouTubePlaybackState.UNKNOWN -> {
                confirmedPlayerState = state
                if (pending == true && withinStaleWindow) {
                    YouTubeStateTransition(
                        accepted = false,
                        effectivePlaying = true,
                        confirmedState = confirmedPlayerState,
                    )
                } else {
                    if (pending == false) {
                        pendingDesiredPlaying = null
                    }
                    trackedState = ClockPlaybackState.PAUSED
                    YouTubeStateTransition(
                        accepted = true,
                        effectivePlaying = false,
                        confirmedState = confirmedPlayerState,
                    )
                }
            }
        }
    }

    fun onPlayerStateReported(playing: Boolean) {
        onPlayerStateChanged(if (playing) YouTubePlaybackState.PLAYING else YouTubePlaybackState.PAUSED)
    }

    override fun snapshot(): PlaybackClockSnapshot = PlaybackClockSnapshot(
        positionMs = currentPositionMs,
        playbackState = playbackState,
        isAdvancing = isAdvancing,
        canSeek = canSeek,
        canControlPlaybackPause = canControlPlaybackPause,
        mode = mode,
        confidence = positionConfidence,
        statusReason = if (released) "Reloj YouTube liberado." else null,
    )

    override fun seekTo(positionMs: Long): Boolean {
        if (released) return false
        val safeMs = positionMs.coerceAtLeast(0L)
        trackedPositionMs = safeMs
        onSeekYouTubeSec(safeMs / 1000f)
        return true
    }

    override fun setPlaying(playing: Boolean): Boolean {
        if (released) return false
        pendingDesiredPlaying = playing
        pendingCommandAtMs = monotonicTimeMsProvider()
        trackedState = if (playing) ClockPlaybackState.PLAYING else ClockPlaybackState.PAUSED
        onSetYouTubePlaying(playing)
        return true
    }

    override fun resetToStart() {
        if (released) return
        trackedPositionMs = 0L
        onSeekYouTubeSec(0f)
    }

    override fun release() {
        released = true
        pendingDesiredPlaying = null
        trackedState = ClockPlaybackState.UNAVAILABLE
    }
}

/**
 * Adaptador de reloj independiente para modo Solo Audio.
 * - Usa la posición real de audioPlayer cuando hay pista pre-renderizada (.opus/.m4a).
 * - En guiones TTS independientes avanza mediante reloj monotónico sin depender del reproductor de video local.
 */
class ManualAudioOnlyPlaybackClock(
    initialPositionMs: Long = 0L,
    private val audioPlayerPositionProviderMs: () -> Long? = { null },
    private val onSeekAudioPlayerMs: (Long) -> Unit = {},
    private val monotonicTimeMsProvider: () -> Long = { System.nanoTime() / 1_000_000L },
) : PlaybackClock {

    @Volatile
    private var released: Boolean = false

    @Volatile
    private var trackedPositionMs: Long = initialPositionMs.coerceAtLeast(0L)

    @Volatile
    private var playing: Boolean = false

    @Volatile
    private var lastMonotonicAnchorMs: Long = monotonicTimeMsProvider()

    override val mode: PlaybackSyncMode = PlaybackSyncMode.MANUAL_AUDIO_ONLY

    private fun readRealAudioPlayerMs(): Long? {
        if (released) return null
        return runCatching { audioPlayerPositionProviderMs()?.coerceAtLeast(0L) }.getOrNull()
    }

    override val currentPositionMs: Long
        get() {
            if (released) return trackedPositionMs
            val realAudioMs = readRealAudioPlayerMs()
            if (realAudioMs != null) {
                trackedPositionMs = realAudioMs
                return realAudioMs
            }
            return trackedPositionMs
        }

    override val playbackState: ClockPlaybackState
        get() = when {
            released -> ClockPlaybackState.UNAVAILABLE
            playing -> ClockPlaybackState.PLAYING
            else -> ClockPlaybackState.PAUSED
        }

    override val isAdvancing: Boolean
        get() = !released && playing

    override val canSeek: Boolean
        get() = !released

    override val canControlPlaybackPause: Boolean
        get() = !released

    override val positionConfidence: ClockPositionConfidence
        get() = when {
            released -> ClockPositionConfidence.UNAVAILABLE
            readRealAudioPlayerMs() != null -> ClockPositionConfidence.EXACT
            else -> ClockPositionConfidence.ESTIMATED
        }

    override val isOperational: Boolean
        get() = !released

    /**
     * Avanza un paso temporal en modo Solo Audio:
     * - Si hay audioPlayer real, sincroniza directamente desde su posición.
     * - Si es guion TTS sin pista pre-renderizada, acumula el delta monotónico acotado (0..1000 ms).
     */
    fun advanceStep(): Long {
        if (released) return trackedPositionMs
        val realAudioMs = readRealAudioPlayerMs()
        if (realAudioMs != null) {
            trackedPositionMs = realAudioMs
            lastMonotonicAnchorMs = monotonicTimeMsProvider()
            return realAudioMs
        }
        val nowMs = monotonicTimeMsProvider()
        if (playing) {
            val deltaMs = (nowMs - lastMonotonicAnchorMs).coerceIn(0L, 1000L)
            trackedPositionMs += deltaMs
        }
        lastMonotonicAnchorMs = nowMs
        return trackedPositionMs
    }

    override fun snapshot(): PlaybackClockSnapshot {
        val pos = currentPositionMs
        return PlaybackClockSnapshot(
            positionMs = pos,
            playbackState = playbackState,
            isAdvancing = isAdvancing,
            canSeek = canSeek,
            canControlPlaybackPause = canControlPlaybackPause,
            mode = mode,
            confidence = positionConfidence,
            statusReason = if (released) "Reloj Solo Audio liberado." else null,
        )
    }

    override fun seekTo(positionMs: Long): Boolean {
        if (released) return false
        val safeMs = positionMs.coerceAtLeast(0L)
        trackedPositionMs = safeMs
        lastMonotonicAnchorMs = monotonicTimeMsProvider()
        onSeekAudioPlayerMs(safeMs)
        return true
    }

    override fun setPlaying(playing: Boolean): Boolean {
        if (released) return false
        this.playing = playing
        lastMonotonicAnchorMs = monotonicTimeMsProvider()
        return true
    }

    override fun resetToStart() {
        if (released) return
        trackedPositionMs = 0L
        lastMonotonicAnchorMs = monotonicTimeMsProvider()
        onSeekAudioPlayerMs(0L)
    }

    override fun release() {
        released = true
        playing = false
    }
}

/**
 * Reloj acústico operativo para Pantalla Externa (Fase 16E.2):
 * - Utiliza ancla monotónica actualizada únicamente con evidencia acústica confiable.
 * - Limita la interpolación temporal a un máximo estricto de 4.5 s sin nueva evidencia válida.
 * - Ante pérdida de confianza, silencio probable o CONTENIDO_NO_IDENTIFICADO (anuncios/cambios de canal),
 *   congela la posición y suspende la entrega de segmentos sin avanzar el guion.
 */
class AcousticPlaybackClock(
    private val monotonicTimeMsProvider: () -> Long = { System.nanoTime() / 1_000_000L },
    val maxInterpolationValidityMs: Long = DEFAULT_MAX_INTERPOLATION_VALIDITY_MS,
) : PlaybackClock {

    companion object {
        const val DEFAULT_MAX_INTERPOLATION_VALIDITY_MS = 4_500L
    }

    @Volatile
    private var released: Boolean = false

    @Volatile
    private var anchorMovieMs: Long = 0L

    @Volatile
    private var anchorMonotonicMs: Long = 0L

    @Volatile
    private var hasValidAnchor: Boolean = false

    @Volatile
    private var frozenPositionMs: Long = 0L

    @Volatile
    private var syncStatus: AcousticSyncStatus = AcousticSyncStatus.ESCUCHANDO

    @Volatile
    private var narrationAllowed: Boolean = false

    @Volatile
    private var lastNote: String = "Escuchando audio ambiental..."

    override val mode: PlaybackSyncMode = PlaybackSyncMode.EXTERNAL_ACOUSTIC
    override val canSeek: Boolean = false
    override val canControlPlaybackPause: Boolean = false

    val currentAcousticStatus: AcousticSyncStatus
        get() = if (released) AcousticSyncStatus.INACTIVO else syncStatus

    private fun isAnchorFresh(nowMs: Long): Boolean {
        if (!hasValidAnchor || !narrationAllowed) return false
        val elapsed = nowMs - anchorMonotonicMs
        return elapsed in 0L..maxInterpolationValidityMs
    }

    override val currentPositionMs: Long
        get() {
            if (released) return frozenPositionMs
            val nowMs = monotonicTimeMsProvider()
            if (isAnchorFresh(nowMs)) {
                val interpolated = (anchorMovieMs + (nowMs - anchorMonotonicMs)).coerceAtLeast(0L)
                frozenPositionMs = interpolated
                return interpolated
            }
            return frozenPositionMs
        }

    override val isAdvancing: Boolean
        get() = !released && isAnchorFresh(monotonicTimeMsProvider())

    override val playbackState: ClockPlaybackState
        get() = when {
            released -> ClockPlaybackState.UNAVAILABLE
            isAdvancing -> ClockPlaybackState.PLAYING
            syncStatus == AcousticSyncStatus.ESCUCHANDO || syncStatus == AcousticSyncStatus.INACTIVO ->
                ClockPlaybackState.IDLE
            else -> ClockPlaybackState.PAUSED
        }

    override val positionConfidence: ClockPositionConfidence
        get() = when {
            released -> ClockPositionConfidence.UNAVAILABLE
            isAdvancing -> ClockPositionConfidence.ESTIMATED
            else -> ClockPositionConfidence.UNAVAILABLE
        }

    override val isOperational: Boolean
        get() = !released

    /**
     * Aplica el resultado de una ventana acústica de 6 s procedente de AcousticSyncStateMachine.
     * Solo actualiza el ancla monotónica cuando adNarrationAllowed == true y existe posición estimada.
     */
    fun onAcousticOutcome(outcome: SyncTickOutcome): PlaybackClockSnapshot {
        if (released) return snapshot()
        val nowMs = monotonicTimeMsProvider()
        syncStatus = outcome.status
        lastNote = outcome.note

        if (outcome.adNarrationAllowed && outcome.estimatedMovieSec != null) {
            val movieMs = (outcome.estimatedMovieSec * 1000.0).toLong().coerceAtLeast(0L)
            anchorMovieMs = movieMs
            anchorMonotonicMs = nowMs
            frozenPositionMs = movieMs
            hasValidAnchor = true
            narrationAllowed = true
        } else {
            // Congelar posición inmediatamente y suspender entrega de nuevos segmentos
            if (isAnchorFresh(nowMs)) {
                frozenPositionMs = (anchorMovieMs + (nowMs - anchorMonotonicMs)).coerceAtLeast(0L)
            } else if (outcome.estimatedMovieSec != null && !hasValidAnchor) {
                frozenPositionMs = (outcome.estimatedMovieSec * 1000.0).toLong().coerceAtLeast(0L)
            }
            narrationAllowed = false
        }
        return snapshot()
    }

    fun onCaptureError(message: String) {
        if (released) return
        syncStatus = AcousticSyncStatus.ERROR_CAPTURA
        narrationAllowed = false
        lastNote = message
    }

    override fun snapshot(): PlaybackClockSnapshot {
        val pos = currentPositionMs
        val advancing = isAdvancing
        val state = playbackState
        val conf = if (released) {
            ClockPositionConfidence.UNAVAILABLE
        } else {
            // Mientras el reloj esté activo/operativo en sesión, reporta ESTIMATED en sincronización
            // y conserva operational=true para que PlaybackSessionCoordinator gestione la sesión.
            ClockPositionConfidence.ESTIMATED
        }
        return PlaybackClockSnapshot(
            positionMs = pos,
            playbackState = state,
            isAdvancing = advancing,
            canSeek = false,
            canControlPlaybackPause = false,
            mode = PlaybackSyncMode.EXTERNAL_ACOUSTIC,
            confidence = conf,
            statusReason = lastNote,
        )
    }

    override fun seekTo(positionMs: Long): Boolean = false

    override fun setPlaying(playing: Boolean): Boolean = false

    override fun resetToStart() {
        hasValidAnchor = false
        narrationAllowed = false
        anchorMovieMs = 0L
        frozenPositionMs = 0L
        syncStatus = AcousticSyncStatus.ESCUCHANDO
    }

    override fun release() {
        released = true
        hasValidAnchor = false
        narrationAllowed = false
        syncStatus = AcousticSyncStatus.INACTIVO
    }
}

/**
 * Estructura arquitectónica reservada (stub no operativo conservado para pruebas de rechazo explícito).
 */
class ExternalAcousticPlaybackClock : PlaybackClock {

    companion object {
        const val UNAVAILABLE_REASON =
            "Modo de sincronización acústica externa no disponible en esta fase (pendiente de implementación)."
    }

    override val mode: PlaybackSyncMode = PlaybackSyncMode.EXTERNAL_ACOUSTIC
    override val currentPositionMs: Long = 0L
    override val playbackState: ClockPlaybackState = ClockPlaybackState.UNAVAILABLE
    override val isAdvancing: Boolean = false
    override val canSeek: Boolean = false
    override val canControlPlaybackPause: Boolean = false
    override val positionConfidence: ClockPositionConfidence = ClockPositionConfidence.UNAVAILABLE
    override val isOperational: Boolean = false

    override fun snapshot(): PlaybackClockSnapshot = PlaybackClockSnapshot(
        positionMs = 0L,
        playbackState = ClockPlaybackState.UNAVAILABLE,
        isAdvancing = false,
        canSeek = false,
        canControlPlaybackPause = false,
        mode = PlaybackSyncMode.EXTERNAL_ACOUSTIC,
        confidence = ClockPositionConfidence.UNAVAILABLE,
        statusReason = UNAVAILABLE_REASON,
    )

    override fun seekTo(positionMs: Long): Boolean = false

    override fun setPlaying(playing: Boolean): Boolean = false

    override fun resetToStart() {
        // No operativo en Fase 16E.1
    }

    override fun release() {
        // No operativo en Fase 16E.1
    }
}
