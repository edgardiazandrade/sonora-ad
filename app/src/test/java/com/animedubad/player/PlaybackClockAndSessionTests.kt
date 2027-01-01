package com.animedubad.player

import com.animedubad.player.data.ScriptSegment
import com.animedubad.player.player.ClockPlaybackState
import com.animedubad.player.player.ClockPositionConfidence
import com.animedubad.player.player.EmbeddedYouTubePlaybackClock
import com.animedubad.player.player.ExoPlayerPlaybackClock
import com.animedubad.player.player.ExtendedAdCoordinator
import com.animedubad.player.player.ExternalAcousticPlaybackClock
import com.animedubad.player.player.ManualAudioOnlyPlaybackClock
import com.animedubad.player.player.PlaybackSessionCoordinator
import com.animedubad.player.player.PlaybackSyncMode
import com.animedubad.player.player.PlaybackSyncSink
import com.animedubad.player.player.YouTubePlaybackState
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Pruebas unitarias de Fase 16E.1:
 * Valida la arquitectura de reloj único por sesión (PlaybackClock + PlaybackSessionCoordinator),
 * la corrección del doble reloj local/solo audio y la conservación de AD extendida local.
 */
class PlaybackClockAndSessionTests {

    private class FakeExoSource(
        var positionMs: Long = 0L,
        var playing: Boolean = false,
    ) {
        val seekCalls = mutableListOf<Long>()
        val playingCalls = mutableListOf<Boolean>()

        fun toClock(sourceKey: String): ExoPlayerPlaybackClock = ExoPlayerPlaybackClock(
            positionProviderMs = { positionMs },
            playingProvider = { playing },
            onSeekPlayerMs = { ms ->
                positionMs = ms
                seekCalls.add(ms)
            },
            onSetPlayerPlaying = { p ->
                playing = p
                playingCalls.add(p)
            },
            sourceKey = sourceKey,
        )
    }

    private class RecordingSink(
        private val segments: List<ScriptSegment> = emptyList(),
        private val extendedAdEnabled: Boolean = false,
        private val onRequestVideoPause: () -> Unit = {},
    ) : PlaybackSyncSink {
        val stateEvents = mutableListOf<Boolean>()
        val timeEvents = mutableListOf<Float>()
        val resetEvents = mutableListOf<Double>()
        val spokenSegmentIndices = mutableListOf<Int>()
        val extendedCoordinator = ExtendedAdCoordinator()
        var isPlaying: Boolean = false
            private set

        override fun onClockStateChanged(playing: Boolean) {
            isPlaying = playing
            stateEvents.add(playing)
        }

        override fun onClockTimeUpdate(positionSec: Float) {
            timeEvents.add(positionSec)
            if (segments.isEmpty()) return
            val effectiveSec = positionSec.toDouble()
            if (kotlin.math.abs(effectiveSec - extendedCoordinator.lastEffectiveSec) > 1.8) {
                extendedCoordinator.onSeek(effectiveSec, segments)
            }
            extendedCoordinator.lastEffectiveSec = effectiveSec
            if (!isPlaying) return

            val triggerSec = effectiveSec + 0.30
            for (i in segments.indices) {
                if (i in extendedCoordinator.spokenIndices) continue
                val seg = segments[i]
                val windowEnd = maxOf(seg.endSec, seg.startSec + 1.5) + 0.8
                if (triggerSec >= seg.startSec && effectiveSec <= windowEnd) {
                    val decision = extendedCoordinator.evaluateTrigger(
                        index = i,
                        seg = seg,
                        allSegments = segments,
                        baseSpeechRate = 1.0f,
                        extendedAdEnabled = extendedAdEnabled,
                    )
                    if (decision.shouldSpeak) {
                        spokenSegmentIndices.add(i)
                        if (decision.shouldPauseVideo) {
                            onRequestVideoPause()
                        }
                    }
                    break
                } else if (effectiveSec > windowEnd) {
                    extendedCoordinator.spokenIndices.add(i)
                }
            }
        }

        override fun onClockSessionReset(targetSec: Double) {
            resetEvents.add(targetSec)
            if (segments.isNotEmpty()) {
                extendedCoordinator.onSeek(targetSec, segments)
            }
        }
    }

    // 1. Solo un reloj activo
    @Test
    fun onlyOneClockActivePerSession() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)

        val exo1 = FakeExoSource(positionMs = 1_000L, playing = true).toClock("local:1")
        val exo2 = FakeExoSource(positionMs = 2_000L, playing = true).toClock("local:2")

        val act1 = coordinator.activateSession(exo1, sourceKey = "local:1")
        assertTrue(act1.accepted)
        assertTrue(exo1.isOperational)
        assertEquals(PlaybackSyncMode.LOCAL_EXOPLAYER, coordinator.currentMode)

        val act2 = coordinator.activateSession(exo2, sourceKey = "local:2")
        assertTrue(act2.accepted)
        assertNotEquals(act1.sessionId, act2.sessionId)
        assertFalse("El reloj anterior debe liberarse automáticamente", exo1.isOperational)
        assertEquals(ClockPositionConfidence.UNAVAILABLE, exo1.positionConfidence)
        assertTrue(exo2.isOperational)
        assertNull("Tick de sesión anterior debe ser ignorado", coordinator.dispatchTick(act1.sessionId))
        assertNotNull("Tick de sesión activa debe procesarse", coordinator.dispatchTick(act2.sessionId))
    }

    // 2. Cambio LOCAL_EXOPLAYER a MANUAL_AUDIO_ONLY
    @Test
    fun switchFromLocalExoPlayerToManualAudioOnly_stopsLocalClockUpdates() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)

        val exoSource = FakeExoSource(positionMs = 12_000L, playing = true)
        val exoClock = exoSource.toClock("local:videoA")
        val localAct = coordinator.activateSession(exoClock, sourceKey = "local:videoA")
        assertNotNull(coordinator.dispatchTick(localAct.sessionId))
        assertEquals(12.0f, sink.timeEvents.last(), 0.01f)

        var audioPlayerPosMs = 12_000L
        val manualClock = ManualAudioOnlyPlaybackClock(
            initialPositionMs = 12_000L,
            audioPlayerPositionProviderMs = { audioPlayerPosMs },
        ).apply { setPlaying(true) }

        val manualAct = coordinator.activateSession(manualClock, sourceKey = "manual_audio:dub_ad", preservePositionMs = 12_000L)
        assertTrue(manualAct.accepted)
        assertEquals(PlaybackSyncMode.MANUAL_AUDIO_ONLY, coordinator.currentMode)
        assertFalse(exoClock.isOperational)

        // Simular que el ExoPlayer local antiguo intentara emitir ticks tardíos
        exoSource.positionMs = 99_000L
        assertNull(coordinator.dispatchTick(localAct.sessionId))
        assertFalse(coordinator.dispatchReportedState(localAct.sessionId, false))

        // Solo el reloj manual avanza la posición
        audioPlayerPosMs = 13_500L
        val snap = coordinator.dispatchTick(manualAct.sessionId)
        assertNotNull(snap)
        assertEquals(13_500L, snap!!.positionMs)
        assertEquals(ClockPositionConfidence.EXACT, snap.confidence)
        assertEquals(13.5f, sink.timeEvents.last(), 0.01f)
    }

    // 3. Cambio MANUAL_AUDIO_ONLY a LOCAL_EXOPLAYER
    @Test
    fun switchFromManualAudioOnlyToLocalExoPlayer_releasesManualClock() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)

        var fakeWallMs = 1_000L
        val manualClock = ManualAudioOnlyPlaybackClock(
            initialPositionMs = 5_000L,
            monotonicTimeMsProvider = { fakeWallMs },
        ).apply { setPlaying(true) }

        val manualAct = coordinator.activateSession(manualClock, sourceKey = "manual_audio:tts_ad")
        fakeWallMs += 400L
        val snap1 = coordinator.dispatchTick(manualAct.sessionId)
        assertEquals(5_400L, snap1!!.positionMs)

        val exoSource = FakeExoSource(positionMs = 5_400L, playing = true)
        val exoClock = exoSource.toClock("local:videoA")
        val localAct = coordinator.activateSession(exoClock, sourceKey = "local:videoA", preservePositionMs = 5_400L)
        assertTrue(localAct.accepted)
        assertEquals(PlaybackSyncMode.LOCAL_EXOPLAYER, coordinator.currentMode)
        assertFalse(manualClock.isOperational)

        fakeWallMs += 800L
        assertNull(coordinator.dispatchTick(manualAct.sessionId))

        exoSource.positionMs = 6_200L
        val snap2 = coordinator.dispatchTick(localAct.sessionId)
        assertEquals(6_200L, snap2!!.positionMs)
        assertEquals(6.2f, sink.timeEvents.last(), 0.01f)
    }

    // 4. Cambio a EMBEDDED_YOUTUBE
    @Test
    fun switchToEmbeddedYouTube_usesPushCallbacksCoherently() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)

        val ytSeeks = mutableListOf<Float>()
        val ytPlayStates = mutableListOf<Boolean>()
        val ytClock = EmbeddedYouTubePlaybackClock(
            initialPositionMs = 0L,
            onSeekYouTubeSec = { ytSeeks.add(it) },
            onSetYouTubePlaying = { ytPlayStates.add(it) },
            videoId = "KJsTVZJwRMY",
        )

        val ytAct = coordinator.activateSession(ytClock, sourceKey = "youtube:KJsTVZJwRMY")
        assertTrue(ytAct.accepted)
        assertEquals(PlaybackSyncMode.EMBEDDED_YOUTUBE, coordinator.currentMode)
        assertEquals(ClockPositionConfidence.ESTIMATED, ytClock.positionConfidence)

        assertTrue(coordinator.dispatchReportedState(ytAct.sessionId, true))
        assertTrue(coordinator.dispatchReportedTime(ytAct.sessionId, 4_250L))
        assertEquals(4_250L, ytClock.currentPositionMs)
        assertEquals(ClockPlaybackState.PLAYING, ytClock.playbackState)
        assertEquals(4.25f, sink.timeEvents.last(), 0.01f)

        assertTrue(coordinator.seekTo(ytAct.sessionId, 20_000L))
        assertEquals(listOf(20.0f), ytSeeks)
        assertEquals(20_000L, ytClock.currentPositionMs)
    }

    // 5. Rechazo del modo EXTERNAL_ACOUSTIC no implementado
    @Test
    fun externalAcousticMode_isExplicitlyRejectedWithoutSimulatingPlayback() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)

        val exoClock = FakeExoSource(positionMs = 10_000L, playing = true).toClock("local:1")
        val localAct = coordinator.activateSession(exoClock, sourceKey = "local:1")

        val externalClock = ExternalAcousticPlaybackClock()
        assertFalse(externalClock.isOperational)
        assertFalse(externalClock.canSeek)
        assertFalse(externalClock.canControlPlaybackPause)
        assertEquals(ClockPositionConfidence.UNAVAILABLE, externalClock.positionConfidence)
        assertEquals(ClockPlaybackState.UNAVAILABLE, externalClock.playbackState)
        assertFalse(externalClock.seekTo(5_000L))
        assertFalse(externalClock.setPlaying(true))

        val rejection = coordinator.activateSession(externalClock, sourceKey = "external:tv")
        assertFalse("EXTERNAL_ACOUSTIC no operativo debe ser rechazado", rejection.accepted)
        assertEquals(PlaybackSyncMode.EXTERNAL_ACOUSTIC, rejection.mode)
        assertNotNull(rejection.rejectionReason)
        assertEquals(ClockPositionConfidence.UNAVAILABLE, rejection.snapshot?.confidence)

        // El reloj local vigente no debe haberse destruido por el intento rechazado
        assertEquals(localAct.sessionId, coordinator.currentSessionId)
        assertEquals(PlaybackSyncMode.LOCAL_EXOPLAYER, coordinator.currentMode)
        assertTrue(exoClock.isOperational)
    }

    // 6. Invalidación de callbacks antiguos
    @Test
    fun staleCallbacksFromPreviousSessions_areStrictlyInvalidated() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)

        val ytClock1 = EmbeddedYouTubePlaybackClock(videoId = "vid1")
        val act1 = coordinator.activateSession(ytClock1, sourceKey = "youtube:vid1")
        val ytClock2 = EmbeddedYouTubePlaybackClock(videoId = "vid2")
        val act2 = coordinator.activateSession(ytClock2, sourceKey = "youtube:vid2")

        assertFalse(coordinator.dispatchReportedTime(act1.sessionId, 50_000L))
        assertFalse(coordinator.dispatchReportedState(act1.sessionId, true))
        assertFalse(coordinator.seekTo(act1.sessionId, 10_000L))
        assertFalse(coordinator.setPlaying(act1.sessionId, true))
        assertFalse(coordinator.restartFromBeginning(act1.sessionId))
        assertTrue("No debe haberse entregado ningún tiempo de la sesión antigua", sink.timeEvents.isEmpty())

        assertTrue(coordinator.dispatchReportedTime(act2.sessionId, 3_000L))
        assertEquals(listOf(3.0f), sink.timeEvents)
    }

    // 7. Cambio de instancia ExoPlayer
    @Test
    fun changingExoPlayerInstance_invalidatesOldInstanceAndUsesNewOne() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)

        val instanceA = FakeExoSource(positionMs = 8_000L, playing = true)
        val instanceB = FakeExoSource(positionMs = 1_500L, playing = true)

        val actA = coordinator.activateSession(instanceA.toClock("uri1@A"), sourceKey = "uri1@A")
        assertNotNull(coordinator.dispatchTick(actA.sessionId))

        val actB = coordinator.activateSession(instanceB.toClock("uri1@B"), sourceKey = "uri1@B")
        assertNotEquals(actA.sessionId, actB.sessionId)
        assertEquals("uri1@B", coordinator.currentSourceKey)

        instanceA.positionMs = 95_000L
        assertNull(coordinator.dispatchTick(actA.sessionId))
        assertNotNull(coordinator.dispatchTick(actB.sessionId))
        assertEquals(1.5f, sink.timeEvents.last(), 0.01f)
    }

    // 8. Cambio de URI local
    @Test
    fun changingLocalUri_resetsSessionAndPreventsOldUriBleed() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)

        val video1 = FakeExoSource(positionMs = 40_000L, playing = true)
        val video2 = FakeExoSource(positionMs = 0L, playing = true)

        val act1 = coordinator.activateSession(video1.toClock("content://media/video1.mp4"), sourceKey = "content://media/video1.mp4")
        coordinator.dispatchTick(act1.sessionId)

        val act2 = coordinator.activateSession(video2.toClock("content://media/video2.mp4"), sourceKey = "content://media/video2.mp4", preservePositionMs = 0L)
        assertEquals("content://media/video2.mp4", coordinator.currentSourceKey)
        assertEquals(0.0, sink.resetEvents.last(), 0.01)

        assertNull(coordinator.dispatchTick(act1.sessionId))
        coordinator.dispatchTick(act2.sessionId)
        assertEquals(0.0f, sink.timeEvents.last(), 0.01f)
    }

    // 9 y 10. Seek hacia adelante y hacia atrás
    @Test
    fun seekForwardAndBackward_updatesClockAndSinkImmediately() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)

        val exoSource = FakeExoSource(positionMs = 10_000L, playing = true)
        val act = coordinator.activateSession(exoSource.toClock("local:seek"), sourceKey = "local:seek")

        // Seek adelante (+15 s -> 25 s)
        assertTrue(coordinator.seekTo(act.sessionId, 25_000L))
        assertEquals(25_000L, exoSource.positionMs)
        assertEquals(25.0f, sink.timeEvents.last(), 0.01f)

        // Seek atrás (-20 s -> 5 s)
        assertTrue(coordinator.seekTo(act.sessionId, 5_000L))
        assertEquals(5_000L, exoSource.positionMs)
        assertEquals(5.0f, sink.timeEvents.last(), 0.01f)
        assertEquals(listOf(25_000L, 5_000L), exoSource.seekCalls)
    }

    // 11. Pausa y reanudación
    @Test
    fun pauseAndResume_propagatesConsistentState() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)

        val exoSource = FakeExoSource(positionMs = 15_000L, playing = true)
        val act = coordinator.activateSession(exoSource.toClock("local:pause"), sourceKey = "local:pause")

        coordinator.dispatchTick(act.sessionId)
        assertTrue(sink.isPlaying)

        assertTrue(coordinator.setPlaying(act.sessionId, false))
        assertFalse(exoSource.playing)
        assertFalse(sink.isPlaying)

        assertTrue(coordinator.setPlaying(act.sessionId, true))
        assertTrue(exoSource.playing)
        assertTrue(sink.isPlaying)
        assertEquals(listOf(false, true), exoSource.playingCalls)
    }

    // 12. Reinicio desde el principio
    @Test
    fun restartFromBeginning_resetsPositionAndSpokenSegments() {
        val segments = listOf(
            ScriptSegment(type = "ad", startSec = 1.0, endSec = 3.0, text = "Primera escena."),
            ScriptSegment(type = "ad", startSec = 10.0, endSec = 12.0, text = "Segunda escena."),
        )
        val sink = RecordingSink(segments = segments)
        val coordinator = PlaybackSessionCoordinator(sink)

        val exoSource = FakeExoSource(positionMs = 1_000L, playing = true)
        val act = coordinator.activateSession(exoSource.toClock("local:restart"), sourceKey = "local:restart")
        coordinator.dispatchTick(act.sessionId)
        assertEquals(listOf(0), sink.spokenSegmentIndices)

        assertTrue(coordinator.restartFromBeginning(act.sessionId))
        assertEquals(0L, exoSource.positionMs)
        assertEquals(0.0, sink.resetEvents.last(), 0.01)
        assertTrue("Al reiniciar desde 0 deben liberarse los índices narrados", sink.extendedCoordinator.spokenIndices.isEmpty())

        exoSource.positionMs = 1_000L
        coordinator.dispatchTick(act.sessionId)
        assertEquals(listOf(0, 0), sink.spokenSegmentIndices)
    }

    // 13. Ausencia de actualizaciones duplicadas
    @Test
    fun duplicateTicksWithSamePositionAndState_areDeduplicated() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)

        val exoSource = FakeExoSource(positionMs = 5_000L, playing = false)
        val act = coordinator.activateSession(exoSource.toClock("local:dedup"), sourceKey = "local:dedup")

        // 5 ticks idénticos mientras está pausado en 5_000 ms
        repeat(5) {
            coordinator.dispatchTick(act.sessionId)
        }
        assertEquals("Solo debe emitirse 1 cambio de estado inicial", 1, sink.stateEvents.size)
        assertEquals("Solo debe emitirse 1 actualización de tiempo inicial", 1, sink.timeEvents.size)

        // Al avanzar la posición sí debe emitirse
        exoSource.positionMs = 5_200L
        coordinator.dispatchTick(act.sessionId)
        assertEquals(2, sink.timeEvents.size)
    }

    // 14. Ausencia de segmentos TTS duplicados al cambiar de modo
    @Test
    fun switchingModesMidPlayback_doesNotDuplicateTtsSegments() {
        val segments = listOf(
            ScriptSegment(type = "ad", startSec = 2.0, endSec = 4.0, text = "Escena inicial."),
            ScriptSegment(type = "ad", startSec = 10.0, endSec = 12.0, text = "Escena siguiente."),
        )
        val sink = RecordingSink(segments = segments)
        val coordinator = PlaybackSessionCoordinator(sink)

        val exoSource = FakeExoSource(positionMs = 2_000L, playing = true)
        val localAct = coordinator.activateSession(exoSource.toClock("local:no_dup"), sourceKey = "local:no_dup")
        coordinator.dispatchTick(localAct.sessionId)
        assertEquals(listOf(0), sink.spokenSegmentIndices)

        // Cambiar a Solo Audio en el segundo 6.0 (después de que el segmento 0 ya terminó)
        var audioPosMs = 6_000L
        val manualClock = ManualAudioOnlyPlaybackClock(
            initialPositionMs = 6_000L,
            audioPlayerPositionProviderMs = { audioPosMs },
        ).apply { setPlaying(true) }
        val manualAct = coordinator.activateSession(manualClock, sourceKey = "manual:tts_ad", preservePositionMs = 6_000L)
        coordinator.dispatchTick(manualAct.sessionId)

        // Avanzar hasta el segundo 10.0: debe narrar solo el segmento 1, nunca repetir el 0
        audioPosMs = 10_000L
        coordinator.dispatchTick(manualAct.sessionId)
        assertEquals(listOf(0, 1), sink.spokenSegmentIndices)
    }

    // 15. Conservación de AD extendida local
    @Test
    fun localExtendedAd_continuesPausingAndResumingExoPlayerThroughCoordinator() {
        val longAd = ScriptSegment(
            type = "ad",
            startSec = 5.0,
            endSec = 6.5,
            text = "Una descripción extensa y detallada de todos los elementos visuales presentes en esta escena local.",
        )
        lateinit var coordinator: PlaybackSessionCoordinator
        var activeId = 0L
        val exoSource = FakeExoSource(positionMs = 5_000L, playing = true)
        val sink = RecordingSink(
            segments = listOf(longAd),
            extendedAdEnabled = true,
            onRequestVideoPause = { coordinator.setPlaying(activeId, false) },
        )
        coordinator = PlaybackSessionCoordinator(sink)
        val act = coordinator.activateSession(exoSource.toClock("local:ext_ad"), sourceKey = "local:ext_ad")
        activeId = act.sessionId

        // Al llegar al segundo 5.0, AD extendida debe narrar y pausar ExoPlayer local
        coordinator.dispatchTick(act.sessionId)
        assertEquals(listOf(0), sink.spokenSegmentIndices)
        assertEquals(0, sink.extendedCoordinator.pausedForSegmentIndex)
        assertFalse("ExoPlayer local debe pausarse para AD extendida", exoSource.playing)

        // Al completar TTS, se reanuda ExoPlayer local
        assertTrue(sink.extendedCoordinator.onTtsCompleted(0))
        assertTrue(coordinator.setPlaying(act.sessionId, true))
        assertTrue("ExoPlayer local debe reanudarse tras completar AD extendida", exoSource.playing)
    }

    // =========================================================================
    // FASE 16E.1.2 — Pruebas de control Play/Pausa de YouTube embebido
    // =========================================================================

    // YT-1. Play de YouTube desde estado PAUSED
    @Test
    fun youtubePlayFromPaused_sendsPlayAndSyncsConfirmedState() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)
        val ytCommands = mutableListOf<Boolean>()
        var nowMs = 1_000L
        val clock = EmbeddedYouTubePlaybackClock(
            onSetYouTubePlaying = { ytCommands.add(it) },
            videoId = "yt_play_test",
            monotonicTimeMsProvider = { nowMs },
        )
        val act = coordinator.activateSession(clock, sourceKey = "youtube:yt_play_test")
        var uiPlaying = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PAUSED)!!
        assertFalse(uiPlaying)

        val toggled = coordinator.togglePlayPause(act.sessionId)
        assertEquals(true, toggled)
        uiPlaying = toggled!!
        assertEquals(listOf(true), ytCommands)

        nowMs += 80L
        val confirmed = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING)
        assertEquals(true, confirmed)
        uiPlaying = confirmed!!
        assertTrue(uiPlaying)
        assertEquals(YouTubePlaybackState.PLAYING, clock.lastConfirmedPlayerState)
        assertEquals(ClockPlaybackState.PLAYING, clock.playbackState)
    }

    // YT-2. Pause de YouTube desde estado PLAYING
    @Test
    fun youtubePauseFromPlaying_sendsPauseAndDoesNotLockButton() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)
        val ytCommands = mutableListOf<Boolean>()
        var nowMs = 2_000L
        val clock = EmbeddedYouTubePlaybackClock(
            onSetYouTubePlaying = { ytCommands.add(it) },
            videoId = "yt_pause_test",
            monotonicTimeMsProvider = { nowMs },
        )
        val act = coordinator.activateSession(clock, sourceKey = "youtube:yt_pause_test")
        var uiPlaying = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING)!!
        assertTrue(uiPlaying)

        // Pulsar Pausa en SonorAD
        val toggled = coordinator.togglePlayPause(act.sessionId)
        assertEquals(false, toggled)
        uiPlaying = toggled!!
        assertEquals(listOf(false), ytCommands)

        // Confirmación de PAUSED desde YouTubePlayer (caso exacto que bloqueaba antes el botón)
        nowMs += 100L
        val confirmed = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PAUSED)
        assertEquals(false, confirmed)
        uiPlaying = confirmed!!
        assertFalse(uiPlaying)
        assertEquals(YouTubePlaybackState.PAUSED, clock.lastConfirmedPlayerState)

        // Siguiente toque debe enviar Play (true), nunca repetir Pause
        nowMs += 150L
        val nextToggle = coordinator.togglePlayPause(act.sessionId)
        assertEquals(true, nextToggle)
        assertEquals(listOf(false, true), ytCommands)
    }

    // YT-3 y YT-4. Alternancia repetida Play/Pausa (24 órdenes alternadas)
    @Test
    fun youtubeRepeatedToggle24Times_alternatesCleanlyWithoutLocking() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)
        val ytCommands = mutableListOf<Boolean>()
        var nowMs = 5_000L
        val clock = EmbeddedYouTubePlaybackClock(
            onSetYouTubePlaying = { ytCommands.add(it) },
            videoId = "yt_24_toggles",
            monotonicTimeMsProvider = { nowMs },
        )
        val act = coordinator.activateSession(clock, sourceKey = "youtube:yt_24_toggles")
        var uiPlaying = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING)!!

        for (step in 1..24) {
            val expectedTarget = (step % 2 == 0) // 1->false, 2->true, ..., 24->true
            val toggled = coordinator.togglePlayPause(act.sessionId)
            assertEquals("Paso $step debe alternar a $expectedTarget", expectedTarget, toggled)
            uiPlaying = toggled!!
            nowMs += 120L
            val ytState = if (expectedTarget) YouTubePlaybackState.PLAYING else YouTubePlaybackState.PAUSED
            val confirmed = coordinator.dispatchReportedYouTubeState(act.sessionId, ytState)
            assertEquals("Confirmación en paso $step debe coincidir", expectedTarget, confirmed)
            uiPlaying = confirmed!!
            assertEquals(expectedTarget, uiPlaying)
            assertEquals(ytState, clock.lastConfirmedPlayerState)
        }
        assertEquals(24, ytCommands.size)
        assertTrue(ytCommands.zipWithNext().all { (a, b) -> a != b })
    }

    // YT-5. Callback tardío PAUSED después de orden Play
    @Test
    fun youtubeStalePausedCallbackAfterPlayCommand_isIgnoredAndDoesNotRevertUi() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)
        val ytCommands = mutableListOf<Boolean>()
        var nowMs = 10_000L
        val clock = EmbeddedYouTubePlaybackClock(
            onSetYouTubePlaying = { ytCommands.add(it) },
            videoId = "yt_stale_pause",
            monotonicTimeMsProvider = { nowMs },
        )
        val act = coordinator.activateSession(clock, sourceKey = "youtube:yt_stale_pause")
        coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PAUSED)

        // Usuario pulsa Play
        val toggled = coordinator.togglePlayPause(act.sessionId)
        assertEquals(true, toggled)

        // 50 ms después llega callback tardío PAUSED de antes de la orden
        nowMs += 50L
        val staleResult = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PAUSED)
        assertNull("Callback tardío PAUSED tras Play debe descartarse", staleResult)
        assertEquals(ClockPlaybackState.PLAYING, clock.playbackState)

        // 100 ms después llega confirmación real PLAYING
        nowMs += 100L
        val confirmed = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING)
        assertEquals(true, confirmed)
        assertEquals(YouTubePlaybackState.PLAYING, clock.lastConfirmedPlayerState)
    }

    // YT-6. Callback tardío PLAYING después de orden Pause
    @Test
    fun youtubeStalePlayingCallbackAfterPauseCommand_isIgnoredAndDoesNotRevertUi() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)
        val ytCommands = mutableListOf<Boolean>()
        var nowMs = 12_000L
        val clock = EmbeddedYouTubePlaybackClock(
            onSetYouTubePlaying = { ytCommands.add(it) },
            videoId = "yt_stale_play",
            monotonicTimeMsProvider = { nowMs },
        )
        val act = coordinator.activateSession(clock, sourceKey = "youtube:yt_stale_play")
        coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING)

        // Usuario pulsa Pause
        val toggled = coordinator.togglePlayPause(act.sessionId)
        assertEquals(false, toggled)

        // 60 ms después llega callback tardío PLAYING
        nowMs += 60L
        val staleResult = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING)
        assertNull("Callback tardío PLAYING tras Pause debe descartarse", staleResult)
        assertEquals(ClockPlaybackState.PAUSED, clock.playbackState)

        // 90 ms después llega confirmación real PAUSED
        nowMs += 90L
        val confirmed = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PAUSED)
        assertEquals(false, confirmed)
        assertEquals(YouTubePlaybackState.PAUSED, clock.lastConfirmedPlayerState)
    }

    // YT-7 y YT-8. Estado BUFFERING durante orden Play y recuperación posterior
    @Test
    fun youtubeBufferingDuringPlayAndRecovery_doesNotTreatBufferingAsUserPause() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)
        val ytCommands = mutableListOf<Boolean>()
        var nowMs = 20_000L
        val clock = EmbeddedYouTubePlaybackClock(
            onSetYouTubePlaying = { ytCommands.add(it) },
            videoId = "yt_buffering",
            monotonicTimeMsProvider = { nowMs },
        )
        val act = coordinator.activateSession(clock, sourceKey = "youtube:yt_buffering")
        coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PAUSED)

        // Orden Play -> YouTube entra en BUFFERING antes de PLAYING
        val toggled = coordinator.togglePlayPause(act.sessionId)
        assertEquals(true, toggled)

        nowMs += 100L
        val duringBuffering = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.BUFFERING)
        assertEquals("BUFFERING tras Play no debe marcarse como pausa", true, duringBuffering)
        assertEquals(YouTubePlaybackState.BUFFERING, clock.lastConfirmedPlayerState)
        assertEquals(ClockPlaybackState.PLAYING, clock.playbackState)

        // Recuperación tras BUFFERING -> PLAYING
        nowMs += 500L
        val afterBuffering = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING)
        assertEquals(true, afterBuffering)
        assertEquals(YouTubePlaybackState.PLAYING, clock.lastConfirmedPlayerState)

        // El botón sigue respondiendo correctamente a Pause
        nowMs += 200L
        assertEquals(false, coordinator.togglePlayPause(act.sessionId))
        assertEquals(listOf(true, false), ytCommands)
    }

    // YT-9. Pausa automática y reanudación con el botón de SonorAD
    @Test
    fun youtubeAutomaticPauseAndManualResume_recoversNormalButtonBehavior() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)
        val ytCommands = mutableListOf<Boolean>()
        var nowMs = 30_000L
        val clock = EmbeddedYouTubePlaybackClock(
            onSetYouTubePlaying = { ytCommands.add(it) },
            videoId = "yt_auto_pause",
            monotonicTimeMsProvider = { nowMs },
        )
        val act = coordinator.activateSession(clock, sourceKey = "youtube:yt_auto_pause")
        coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING)

        // Pausa automática (ej. ON_STOP / AudioFocus / AD extendida)
        assertTrue(coordinator.setPlaying(act.sessionId, false))
        nowMs += 100L
        assertEquals(false, coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PAUSED))

        // Usuario pulsa el botón Play de SonorAD tras la pausa automática
        nowMs += 300L
        val resumed = coordinator.togglePlayPause(act.sessionId)
        assertEquals(true, resumed)
        assertEquals(listOf(false, true), ytCommands)

        nowMs += 120L
        assertEquals(true, coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING))
        assertEquals(YouTubePlaybackState.PLAYING, clock.lastConfirmedPlayerState)
    }

    // YT-10. Controles Bluetooth y botón de SonorAD sin estados contradictorios
    @Test
    fun youtubeBluetoothAndSonoradButtonInterleaved_stayConsistent() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)
        val ytCommands = mutableListOf<Boolean>()
        var nowMs = 40_000L
        val clock = EmbeddedYouTubePlaybackClock(
            onSetYouTubePlaying = { ytCommands.add(it) },
            videoId = "yt_bt_ui",
            monotonicTimeMsProvider = { nowMs },
        )
        val act = coordinator.activateSession(clock, sourceKey = "youtube:yt_bt_ui")
        coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING)

        // 1. Bluetooth envía Pause explícito
        assertTrue(coordinator.setPlaying(act.sessionId, false))
        nowMs += 100L
        assertEquals(false, coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PAUSED))

        // 2. Botón de SonorAD debe reanudar (Play)
        nowMs += 200L
        assertEquals(true, coordinator.togglePlayPause(act.sessionId))
        nowMs += 100L
        assertEquals(true, coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING))

        // 3. Botón de SonorAD pausa
        nowMs += 200L
        assertEquals(false, coordinator.togglePlayPause(act.sessionId))
        nowMs += 100L
        assertEquals(false, coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PAUSED))

        // 4. Bluetooth envía Play explícito
        nowMs += 200L
        assertTrue(coordinator.setPlaying(act.sessionId, true))
        nowMs += 100L
        assertEquals(true, coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING))

        assertEquals(listOf(false, true, false, true), ytCommands)
    }

    // YT-11. Cambio de sesión durante reproducción YouTube
    @Test
    fun youtubeSessionSwitch_invalidatesOldYouTubeStateCallbacks() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)
        val clock1 = EmbeddedYouTubePlaybackClock(videoId = "yt_old")
        val act1 = coordinator.activateSession(clock1, sourceKey = "youtube:yt_old")
        assertEquals(true, coordinator.dispatchReportedYouTubeState(act1.sessionId, YouTubePlaybackState.PLAYING))

        val clock2 = EmbeddedYouTubePlaybackClock(videoId = "yt_new")
        val act2 = coordinator.activateSession(clock2, sourceKey = "youtube:yt_new")

        // Callback tardío de la sesión YouTube anterior debe descartarse
        assertNull(coordinator.dispatchReportedYouTubeState(act1.sessionId, YouTubePlaybackState.PAUSED))
        assertNull(coordinator.togglePlayPause(act1.sessionId))

        // Sesión nueva responde normalmente
        assertEquals(true, coordinator.dispatchReportedYouTubeState(act2.sessionId, YouTubePlaybackState.PLAYING))
        assertEquals(false, coordinator.togglePlayPause(act2.sessionId))
    }

    // YT-12. Estado visual coherente con estado confirmado por YouTubePlayer (interacción directa en IFrame)
    @Test
    fun youtubeDirectPlayerControlInteraction_updatesVisualAndCoordinatorStateCoherently() {
        val sink = RecordingSink()
        val coordinator = PlaybackSessionCoordinator(sink)
        val ytCommands = mutableListOf<Boolean>()
        var nowMs = 50_000L
        val clock = EmbeddedYouTubePlaybackClock(
            onSetYouTubePlaying = { ytCommands.add(it) },
            videoId = "yt_direct_touch",
            monotonicTimeMsProvider = { nowMs },
        )
        val act = coordinator.activateSession(clock, sourceKey = "youtube:yt_direct_touch")
        var uiPlaying = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PLAYING)!!
        assertTrue(uiPlaying)

        // Usuario pausa directamente dentro del reproductor YouTube (sin usar botón SonorAD)
        nowMs += 500L
        uiPlaying = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.PAUSED)!!
        assertFalse(uiPlaying)

        // Botón de SonorAD debe saber que está pausado y enviar Play
        nowMs += 200L
        val toggled = coordinator.togglePlayPause(act.sessionId)
        assertEquals(true, toggled)
        assertEquals(listOf(true), ytCommands)

        // Usuario termina el video (ENDED) -> estado visual pasa a pausado y siguiente toque envía Play
        nowMs += 1_000L
        uiPlaying = coordinator.dispatchReportedYouTubeState(act.sessionId, YouTubePlaybackState.ENDED)!!
        assertFalse(uiPlaying)
        assertEquals(true, coordinator.togglePlayPause(act.sessionId))
    }
}
