package com.animedubad.player.player

/**
 * Receptor desacoplado de eventos de reloj para sincronizar audio accesible (TTS o pista .opus/.m4a).
 */
interface PlaybackSyncSink {
    fun onClockStateChanged(playing: Boolean)
    fun onClockTimeUpdate(positionSec: Float)
    fun onClockSessionReset(targetSec: Double)
}

/**
 * Resultado explícito de intentar activar una sesión de reloj en PlaybackSessionCoordinator.
 */
data class SessionActivationResult(
    val accepted: Boolean,
    val sessionId: Long,
    val mode: PlaybackSyncMode?,
    val snapshot: PlaybackClockSnapshot?,
    val rejectionReason: String? = null,
)

/**
 * Validador puro de pertenencia de hilo para operaciones sobre reproductores Media3/ExoPlayer.
 */
object PlayerThreadGuard {
    fun assertOwnerThread(ownerThreadId: Long, currentThreadId: Long = Thread.currentThread().id) {
        if (currentThreadId != ownerThreadId) {
            throw IllegalStateException(
                "Player is accessed on the wrong thread. Current thread id=$currentThreadId, expected=$ownerThreadId"
            )
        }
    }

    fun dispatchToOwner(
        ownerThreadId: Long,
        postToOwner: (() -> Unit) -> Unit,
        currentThreadId: Long = Thread.currentThread().id,
        block: () -> Unit,
    ) {
        if (currentThreadId == ownerThreadId) {
            block()
        } else {
            postToOwner(block)
        }
    }
}

/**
 * Coordinador de sesiones de reproducción que garantiza:
 * 1. Exactamente un PlaybackClock activo por sesión.
 * 2. Liberación inmediata del reloj anterior al cambiar de modo, URI o instancia.
 * 3. Invalidación estricta de callbacks tardíos mediante generación (sessionId).
 * 4. Rechazo explícito de relojes no operativos (ej. EXTERNAL_ACOUSTIC sin implementar).
 * 5. Prevención de actualizaciones duplicadas y narraciones repetidas al cambiar de modo.
 * 6. Despacho seguro al hilo propietario del sink/reproductor cuando se configura [sinkDispatcher],
 *    revalidando [sessionId] antes de ejecutar para impedir callbacks tras release() o cambio de sesión.
 *
 * Nunca mantiene bloqueos durante callbacks externos hacia el sink o el reproductor.
 */
class PlaybackSessionCoordinator(
    private val sink: PlaybackSyncSink,
    private val sinkDispatcher: ((() -> Unit) -> Unit)? = null,
) {
    private val stateLock = Any()

    private var activeSessionId: Long = 0L
    private var activeClock: PlaybackClock? = null
    private var activeSourceKey: String = ""
    private var lastDispatchedSessionId: Long = -1L
    private var lastDispatchedPlaying: Boolean? = null
    private var lastDispatchedPositionMs: Long = Long.MIN_VALUE

    val currentSessionId: Long
        get() = synchronized(stateLock) { activeSessionId }

    val currentMode: PlaybackSyncMode?
        get() = synchronized(stateLock) { activeClock?.mode }

    val currentSourceKey: String
        get() = synchronized(stateLock) { activeSourceKey }

    val hasActiveClock: Boolean
        get() = synchronized(stateLock) { activeClock != null }

    fun currentSnapshot(): PlaybackClockSnapshot? = synchronized(stateLock) { activeClock }?.snapshot()

    private fun runOnSinkThread(sessionId: Long, action: () -> Unit) {
        val dispatcher = sinkDispatcher
        if (dispatcher == null) {
            if (synchronized(stateLock) { sessionId == activeSessionId && activeClock != null }) {
                action()
            }
        } else {
            dispatcher {
                if (synchronized(stateLock) { sessionId == activeSessionId && activeClock != null }) {
                    action()
                }
            }
        }
    }

    /**
     * Activa un nuevo reloj como fuente única de tiempo.
     * Si el reloj no es operativo (por ejemplo, ExternalAcousticPlaybackClock sin implementación),
     * se rechaza explícitamente sin simular funcionamiento ni reemplazar el reloj vigente.
     */
    fun activateSession(
        clock: PlaybackClock,
        sourceKey: String = "",
        preservePositionMs: Long? = null,
    ): SessionActivationResult {
        val initialSnap = clock.snapshot()
        if (!clock.isOperational || !initialSnap.isOperational) {
            return SessionActivationResult(
                accepted = false,
                sessionId = 0L,
                mode = clock.mode,
                snapshot = initialSnap,
                rejectionReason = initialSnap.statusReason
                    ?: "El modo ${clock.mode.name} no está disponible actualmente.",
            )
        }

        val previousClock: PlaybackClock?
        val newSessionId: Long
        synchronized(stateLock) {
            previousClock = activeClock
            activeSessionId += 1L
            newSessionId = activeSessionId
            activeClock = clock
            activeSourceKey = sourceKey
            lastDispatchedSessionId = -1L
            lastDispatchedPlaying = null
            lastDispatchedPositionMs = Long.MIN_VALUE
        }

        // Liberar reloj anterior fuera del lock para nunca bloquear la interfaz
        if (previousClock !== clock) {
            previousClock?.release()
        }

        val targetResetSec = (preservePositionMs ?: initialSnap.positionMs).coerceAtLeast(0L) / 1000.0
        runOnSinkThread(newSessionId) {
            sink.onClockSessionReset(targetResetSec)
        }

        return SessionActivationResult(
            accepted = true,
            sessionId = newSessionId,
            mode = clock.mode,
            snapshot = clock.snapshot(),
        )
    }

    /**
     * Despacha un tick periódico del reloj activo, ignorando cualquier sesión antigua
     * y evitando envíos redundantes cuando el estado y la posición no cambiaron.
     */
    fun dispatchTick(sessionId: Long): PlaybackClockSnapshot? {
        val clock = synchronized(stateLock) {
            if (sessionId != activeSessionId) return null
            activeClock
        } ?: return null

        if (clock is ManualAudioOnlyPlaybackClock) {
            clock.advanceStep()
        }

        val snap = clock.snapshot()
        if (!snap.isOperational) return null

        val shouldEmitState: Boolean
        val shouldEmitTime: Boolean
        synchronized(stateLock) {
            if (sessionId != activeSessionId) return null
            val sessionChanged = (lastDispatchedSessionId != sessionId)
            val stateChanged = sessionChanged || (lastDispatchedPlaying != snap.isAdvancing)
            val posChanged = sessionChanged || (lastDispatchedPositionMs != snap.positionMs)

            shouldEmitState = stateChanged
            shouldEmitTime = posChanged || (stateChanged && snap.isAdvancing)

            if (shouldEmitState) {
                lastDispatchedPlaying = snap.isAdvancing
            }
            if (shouldEmitTime) {
                lastDispatchedPositionMs = snap.positionMs
            }
            if (shouldEmitState || shouldEmitTime) {
                lastDispatchedSessionId = sessionId
            }
        }

        if (shouldEmitState || shouldEmitTime) {
            runOnSinkThread(sessionId) {
                if (shouldEmitState) {
                    sink.onClockStateChanged(snap.isAdvancing)
                }
                if (shouldEmitTime) {
                    sink.onClockTimeUpdate(snap.positionSec)
                }
            }
        }
        return snap
    }

    /**
     * Recibe un callback de posición procedente de un reproductor push (ej. YouTubePlayer.onCurrentSecond).
     * Si pertenece a una sesión obsoleta, se descarta inmediatamente.
     */
    fun dispatchReportedTime(sessionId: Long, positionMs: Long): Boolean {
        val clock = synchronized(stateLock) {
            if (sessionId != activeSessionId) return false
            activeClock
        } ?: return false

        val safeMs = positionMs.coerceAtLeast(0L)
        if (clock is EmbeddedYouTubePlaybackClock) {
            clock.onPlayerSecondReported(safeMs / 1000f)
        }

        val snap = clock.snapshot()
        if (!snap.isOperational) return false

        val shouldEmitTime = synchronized(stateLock) {
            if (sessionId != activeSessionId) return false
            val changed = (lastDispatchedSessionId != sessionId) || (lastDispatchedPositionMs != safeMs)
            if (changed) {
                lastDispatchedSessionId = sessionId
                lastDispatchedPositionMs = safeMs
            }
            changed
        }

        if (shouldEmitTime) {
            runOnSinkThread(sessionId) {
                sink.onClockTimeUpdate(safeMs / 1000f)
            }
        }
        return shouldEmitTime
    }

    /**
     * Recibe un callback de cambio de estado (reproduciendo/pausado) de la sesión indicada.
     * Descarta callbacks tardíos y cambios duplicados.
     */
    fun dispatchReportedState(sessionId: Long, playing: Boolean): Boolean {
        val clock = synchronized(stateLock) {
            if (sessionId != activeSessionId) return false
            activeClock
        } ?: return false

        if (clock is EmbeddedYouTubePlaybackClock) {
            clock.onPlayerStateReported(playing)
        }

        val shouldEmitState = synchronized(stateLock) {
            if (sessionId != activeSessionId) return false
            val changed = (lastDispatchedSessionId != sessionId) || (lastDispatchedPlaying != playing)
            if (changed) {
                lastDispatchedSessionId = sessionId
                lastDispatchedPlaying = playing
            }
            changed
        }

        if (shouldEmitState) {
            runOnSinkThread(sessionId) {
                sink.onClockStateChanged(playing)
            }
        }
        return shouldEmitState
    }

    /**
     * Ejecuta un seek sobre el reloj activo validando generación y capacidad de seek.
     */
    fun seekTo(sessionId: Long, targetMs: Long): Boolean {
        val clock = synchronized(stateLock) {
            if (sessionId != activeSessionId) return false
            activeClock
        } ?: return false

        if (!clock.isOperational || !clock.canSeek) return false
        val safeMs = targetMs.coerceAtLeast(0L)
        if (!clock.seekTo(safeMs)) return false

        synchronized(stateLock) {
            if (sessionId != activeSessionId) return false
            lastDispatchedSessionId = sessionId
            lastDispatchedPositionMs = safeMs
        }
        runOnSinkThread(sessionId) {
            sink.onClockTimeUpdate(safeMs / 1000f)
        }
        return true
    }

    /**
     * Recibe un callback onStateChange completo de YouTubePlayer y devuelve el estado efectivo
     * (reproduciendo/pausado) cuando el callback es válido para la sesión activa, o null si fue
     * descartado por pertenecer a una sesión anterior o ser un callback tardío contradictorio.
     *
     * Separa la deduplicación del sink de la sincronización del estado visual del botón,
     * evitando que una orden previa de setPlaying() bloquee la confirmación de onStateChange.
     */
    fun dispatchReportedYouTubeState(sessionId: Long, state: YouTubePlaybackState): Boolean? {
        val clock = synchronized(stateLock) {
            if (sessionId != activeSessionId) return null
            activeClock as? EmbeddedYouTubePlaybackClock
        } ?: return null

        val transition = clock.onPlayerStateChanged(state)
        if (!transition.accepted) return null

        val effectivePlaying = transition.effectivePlaying
        val shouldEmitState = synchronized(stateLock) {
            if (sessionId != activeSessionId) return null
            val changed = (lastDispatchedSessionId != sessionId) || (lastDispatchedPlaying != effectivePlaying)
            if (changed) {
                lastDispatchedSessionId = sessionId
                lastDispatchedPlaying = effectivePlaying
            }
            changed
        }

        if (shouldEmitState) {
            runOnSinkThread(sessionId) {
                sink.onClockStateChanged(effectivePlaying)
            }
        }
        return effectivePlaying
    }

    /**
     * Alterna Play/Pausa sobre el reloj activo consultando su estado más reciente (no un estado visual obsoleto).
     * Devuelve el nuevo estado solicitado si la orden se aplicó, o null si la sesión es inválida/no operativa.
     */
    fun togglePlayPause(sessionId: Long): Boolean? {
        val clock = synchronized(stateLock) {
            if (sessionId != activeSessionId) return null
            activeClock
        } ?: return null

        if (!clock.isOperational || !clock.canControlPlaybackPause) return null
        val targetPlaying = when (clock) {
            is EmbeddedYouTubePlaybackClock -> clock.computeNextTogglePlaying()
            else -> !clock.isAdvancing
        }
        return if (setPlaying(sessionId, targetPlaying)) targetPlaying else null
    }

    /**
     * Controla pausa/reanudación sobre el reloj activo validando generación y capacidad.
     */
    fun setPlaying(sessionId: Long, playing: Boolean): Boolean {
        val clock = synchronized(stateLock) {
            if (sessionId != activeSessionId) return false
            activeClock
        } ?: return false

        if (!clock.isOperational || !clock.canControlPlaybackPause) return false
        if (!clock.setPlaying(playing)) return false

        val shouldEmit = synchronized(stateLock) {
            if (sessionId != activeSessionId) return false
            val changed = (lastDispatchedSessionId != sessionId) || (lastDispatchedPlaying != playing)
            if (changed) {
                lastDispatchedSessionId = sessionId
                lastDispatchedPlaying = playing
            }
            changed
        }
        if (shouldEmit) {
            runOnSinkThread(sessionId) {
                sink.onClockStateChanged(playing)
            }
        }
        return true
    }

    /**
     * Reinicia el reloj activo desde 0 ms y restablece el estado de sincronización sin duplicar segmentos.
     */
    fun restartFromBeginning(sessionId: Long): Boolean {
        val clock = synchronized(stateLock) {
            if (sessionId != activeSessionId) return false
            activeClock
        } ?: return false

        if (!clock.isOperational || !clock.canSeek) return false
        clock.resetToStart()

        synchronized(stateLock) {
            if (sessionId != activeSessionId) return false
            lastDispatchedSessionId = sessionId
            lastDispatchedPositionMs = 0L
        }
        runOnSinkThread(sessionId) {
            sink.onClockSessionReset(0.0)
            sink.onClockTimeUpdate(0f)
        }
        return true
    }

    /**
     * Libera el reloj activo e invalida inmediatamente todos los identificadores de sesión anteriores.
     */
    fun release() {
        val clockToRelease: PlaybackClock?
        synchronized(stateLock) {
            activeSessionId += 1L
            clockToRelease = activeClock
            activeClock = null
            activeSourceKey = ""
            lastDispatchedSessionId = -1L
            lastDispatchedPlaying = null
            lastDispatchedPositionMs = Long.MIN_VALUE
        }
        clockToRelease?.release()
    }
}
