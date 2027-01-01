package com.animedubad.player.ui

import android.app.Activity
import android.content.Intent
import android.media.MediaMetadata
import android.media.session.MediaSession
import android.media.session.PlaybackState
import android.net.Uri
import android.os.SystemClock
import android.view.WindowManager
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.clickable
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.FormatListBulleted
import androidx.compose.material.icons.automirrored.filled.OpenInNew
import androidx.compose.material.icons.filled.CloudDownload
import androidx.compose.material.icons.filled.ContentCopy
import androidx.compose.material.icons.filled.Description
import androidx.compose.material.icons.filled.ExpandLess
import androidx.compose.material.icons.filled.ExpandMore
import androidx.compose.material.icons.filled.FolderOpen
import androidx.compose.material.icons.filled.Forward10
import androidx.compose.material.icons.filled.Headphones
import androidx.compose.material.icons.filled.Pause
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material.icons.filled.RecordVoiceOver
import androidx.compose.material.icons.filled.Replay
import androidx.compose.material.icons.filled.Replay10
import androidx.compose.material.icons.filled.Tune
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.stateDescription
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.media3.common.MediaItem
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.ui.PlayerView
import com.animedubad.player.data.ExtendedAdPlaybackPolicy
import com.animedubad.player.data.InstalledOverlayPackage
import com.animedubad.player.player.AudioPlaybackService
import com.animedubad.player.player.BackgroundAudioMode
import com.animedubad.player.player.EmbeddedYouTubePlaybackClock
import com.animedubad.player.player.ExoPlayerPlaybackClock
import com.animedubad.player.player.ManualAudioOnlyPlaybackClock
import com.animedubad.player.player.OverlaySyncController
import com.animedubad.player.player.PlaybackSessionCoordinator
import com.animedubad.player.player.PlaybackSyncMode
import com.animedubad.player.player.YouTubePlaybackState
import com.animedubad.player.ui.theme.BgDeepNight
import com.animedubad.player.ui.theme.BorderSubtle
import com.animedubad.player.ui.theme.LavenderPrimary
import com.animedubad.player.ui.theme.OnLavenderDark
import com.animedubad.player.ui.theme.SurfaceCard
import com.animedubad.player.ui.theme.SurfaceCardElevated
import com.animedubad.player.ui.theme.TextPrimary
import com.animedubad.player.ui.theme.TextSecondary
import com.pierfrancescosoffritti.androidyoutubeplayer.core.player.PlayerConstants
import com.pierfrancescosoffritti.androidyoutubeplayer.core.player.YouTubePlayer
import com.pierfrancescosoffritti.androidyoutubeplayer.core.player.listeners.AbstractYouTubePlayerListener
import com.pierfrancescosoffritti.androidyoutubeplayer.core.player.options.IFramePlayerOptions
import com.pierfrancescosoffritti.androidyoutubeplayer.core.player.views.YouTubePlayerView
import kotlinx.coroutines.delay

/**
 * Política de pantalla encendida:
 * - Solo mantiene la pantalla activa mientras se reproduce video visible en primer plano.
 * - Libera la pantalla al pausar, en modo Solo Audio / AD, al salir del reproductor o en segundo plano.
 */
object ScreenAwakePolicy {
    fun shouldKeepScreenOn(
        hasVisibleVideo: Boolean,
        isPlaying: Boolean,
        isAudioOnlyMode: Boolean,
        isAppInForeground: Boolean,
    ): Boolean = hasVisibleVideo && isPlaying && !isAudioOnlyMode && isAppInForeground
}

@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
@Composable
fun PlayerScreen(
    youtubeVideoId: String?,
    localVideoUri: Uri?,
    overlayPackage: InstalledOverlayPackage?,
    preferredMode: String = "both",
    initialPositionSec: Float = 0f,
    adVoiceName: String = "",
    maleVoiceName: String = "",
    femaleVoiceName: String = "",
    extraVoiceName: String = "",
    ttsBaseSpeed: Float = 1.05f,
    initialExtendedAd: Boolean = false,
    isFetchingFromServer: Boolean,
    serverProgressMessage: String?,
    onSavePosition: (Float) -> Unit,
    onToggleExtendedAd: (Boolean) -> Unit,
    onBack: () -> Unit,
    onAttachOverlayFolder: () -> Unit,
    onFetchOrGenerateFromServer: (videoId: String, mode: String) -> Unit,
    onRelinkLocalVideo: (() -> Unit)? = null,
) {
    val context = LocalContext.current
    val clipboardManager = LocalClipboardManager.current
    val lifecycleOwner = LocalLifecycleOwner.current
    var copyFeedback by remember { mutableStateOf<String?>(null) }

    var ytPlayerRef by remember { mutableStateOf<YouTubePlayer?>(null) }
    var ytPlayerError by remember { mutableStateOf<String?>(null) }
    var localPlayerError by remember { mutableStateOf<String?>(null) }
    var manualAudioOnlyMode by remember { mutableStateOf(youtubeVideoId == null && localVideoUri == null) }
    var isAppInForeground by remember { mutableStateOf(true) }
    var isPlaying by remember { mutableStateOf(false) }
    var currentSecond by remember { mutableFloatStateOf(initialPositionSec) }
    var extendedAdEnabled by remember { mutableStateOf(initialExtendedAd) }
    var resumeBanner by remember {
        mutableStateOf(
            if (initialPositionSec >= 5f) {
                val m = (initialPositionSec / 60).toInt()
                val s = (initialPositionSec % 60).toInt()
                "Continuando desde %02d:%02d".format(m, s)
            } else {
                null
            }
        )
    }

    fun defaultTrackFor(pkg: InstalledOverlayPackage?): String {
        if (pkg == null) return "original"
        if (pkg.manifest.segments.isNotEmpty() && pkg.manifest.tracks.isEmpty()) {
            return when (preferredMode) {
                "ad" -> "tts_ad"
                "dub" -> "tts_dub"
                else -> "tts_dub_ad"
            }
        }
        return pkg.manifest.defaultTrack
    }

    var selectedTrack by remember(overlayPackage, preferredMode) {
        mutableStateOf(defaultTrackFor(overlayPackage))
    }
    var offsetMs by remember { mutableLongStateOf(0L) }
    var bgMode by remember { mutableStateOf(BackgroundAudioMode.AUTO_DUCKING) }

    var summaryExpanded by remember { mutableStateOf(true) }
    var syncExpanded by remember { mutableStateOf(false) }
    var scenesExpanded by remember { mutableStateOf(false) }

    val localVideoPlayer = remember(localVideoUri) {
        if (localVideoUri != null) {
            ExoPlayer.Builder(context).build().apply {
                setMediaItem(MediaItem.fromUri(localVideoUri))
                prepare()
                if (initialPositionSec >= 1f) {
                    seekTo((initialPositionSec * 1000f).toLong())
                }
                playWhenReady = true
            }
        } else {
            null
        }
    }

    val latestLocalPlayer by rememberUpdatedState(localVideoPlayer)
    val latestYtPlayer by rememberUpdatedState(ytPlayerRef)
    val latestManualAudioOnlyMode by rememberUpdatedState(manualAudioOnlyMode)
    var activeSessionId by remember { mutableLongStateOf(0L) }
    var localSessionId by remember { mutableLongStateOf(0L) }
    var youtubeSessionId by remember { mutableLongStateOf(0L) }
    val latestActiveSessionId by rememberUpdatedState(activeSessionId)
    val latestLocalSessionId by rememberUpdatedState(localSessionId)
    val latestYoutubeSessionId by rememberUpdatedState(youtubeSessionId)
    var coordinatorRef by remember { mutableStateOf<PlaybackSessionCoordinator?>(null) }

    val syncController = remember {
        OverlaySyncController(
            context = context,
            onVideoVolumeChange = { volumePercent ->
                latestYtPlayer?.setVolume(volumePercent)
                latestLocalPlayer?.volume = volumePercent / 100f
            },
            onRequestVideoPause = {
                val handled = coordinatorRef?.setPlaying(latestActiveSessionId, false) == true
                if (latestManualAudioOnlyMode || (handled && latestYoutubeSessionId != 0L)) {
                    isPlaying = false
                }
                if (!handled && !latestManualAudioOnlyMode) {
                    latestYtPlayer?.pause()
                    latestLocalPlayer?.pause()
                }
            },
            onRequestVideoResume = {
                val handled = coordinatorRef?.setPlaying(latestActiveSessionId, true) == true
                if (latestManualAudioOnlyMode || (handled && latestYoutubeSessionId != 0L)) {
                    isPlaying = true
                }
                if (!handled && !latestManualAudioOnlyMode) {
                    latestYtPlayer?.play()
                    latestLocalPlayer?.play()
                }
            },
        )
    }

    val sessionCoordinator = remember(syncController) {
        PlaybackSessionCoordinator(syncController).also { coordinatorRef = it }
    }

    LaunchedEffect(adVoiceName, maleVoiceName, femaleVoiceName, extraVoiceName, ttsBaseSpeed, extendedAdEnabled) {
        syncController.configureDeviceTts(
            adVoice = adVoiceName,
            maleVoice = maleVoiceName,
            femaleVoice = femaleVoiceName,
            extraVoice = extraVoiceName,
            speed = ttsBaseSpeed,
            extendedAd = extendedAdEnabled,
        )
    }

    LaunchedEffect(overlayPackage, preferredMode) {
        val defKey = defaultTrackFor(overlayPackage)
        selectedTrack = defKey
        syncController.loadPackage(overlayPackage, defKey)
    }

    // Guardar progreso periódicamente ("Continuar viendo")
    LaunchedEffect(Unit) {
        while (true) {
            delay(4000L)
            if (currentSecond >= 2f) {
                onSavePosition(currentSecond)
            }
        }
    }

    // Coordinación única de reloj de sesión:
    // Garantiza que nunca existan dos fuentes de tiempo activas simultáneamente
    // (corrige la superposición entre ExoPlayer local y modo Solo Audio).
    val activeSyncMode = when {
        manualAudioOnlyMode -> PlaybackSyncMode.MANUAL_AUDIO_ONLY
        localVideoPlayer != null -> PlaybackSyncMode.LOCAL_EXOPLAYER
        youtubeVideoId != null -> PlaybackSyncMode.EMBEDDED_YOUTUBE
        else -> PlaybackSyncMode.MANUAL_AUDIO_ONLY
    }

    LaunchedEffect(activeSyncMode, localVideoPlayer, localVideoUri, youtubeVideoId, selectedTrack) {
        when (activeSyncMode) {
            PlaybackSyncMode.LOCAL_EXOPLAYER -> {
                val player = localVideoPlayer ?: return@LaunchedEffect
                val sourceKey = "local:${localVideoUri?.toString().orEmpty()}@${System.identityHashCode(player)}"
                val clock = ExoPlayerPlaybackClock(player = player, sourceKey = sourceKey)
                val activation = sessionCoordinator.activateSession(
                    clock = clock,
                    sourceKey = sourceKey,
                    preservePositionMs = player.currentPosition.coerceAtLeast(0L),
                )
                if (!activation.accepted) return@LaunchedEffect
                activeSessionId = activation.sessionId
                localSessionId = activation.sessionId
                youtubeSessionId = 0L

                while (true) {
                    val snap = sessionCoordinator.dispatchTick(activation.sessionId) ?: break
                    currentSecond = snap.positionSec
                    isPlaying = snap.isAdvancing
                    delay(200L)
                }
            }

            PlaybackSyncMode.EMBEDDED_YOUTUBE -> {
                val sourceKey = "youtube:${youtubeVideoId.orEmpty()}"
                val clock = EmbeddedYouTubePlaybackClock(
                    initialPositionMs = (currentSecond * 1000f).toLong().coerceAtLeast(0L),
                    onSeekYouTubeSec = { sec -> latestYtPlayer?.seekTo(sec) },
                    onSetYouTubePlaying = { play ->
                        if (play) latestYtPlayer?.play() else latestYtPlayer?.pause()
                    },
                    videoId = youtubeVideoId.orEmpty(),
                    monotonicTimeMsProvider = { SystemClock.elapsedRealtime() },
                )
                val activation = sessionCoordinator.activateSession(
                    clock = clock,
                    sourceKey = sourceKey,
                    preservePositionMs = (currentSecond * 1000f).toLong().coerceAtLeast(0L),
                )
                if (!activation.accepted) return@LaunchedEffect
                activeSessionId = activation.sessionId
                youtubeSessionId = activation.sessionId
                localSessionId = 0L
            }

            PlaybackSyncMode.MANUAL_AUDIO_ONLY -> {
                // Asegurar que ningún reproductor de video siga corriendo en segundo plano
                localVideoPlayer?.pause()
                latestYtPlayer?.pause()

                val useRealAudioClock = !selectedTrack.startsWith("tts_") && selectedTrack != "original"
                val startMs = (currentSecond * 1000f).toLong().coerceAtLeast(0L)
                val clock = ManualAudioOnlyPlaybackClock(
                    initialPositionMs = startMs,
                    audioPlayerPositionProviderMs = {
                        if (useRealAudioClock) syncController.audioPlayer.currentPosition.coerceAtLeast(0L) else null
                    },
                    onSeekAudioPlayerMs = { ms ->
                        if (useRealAudioClock) syncController.audioPlayer.seekTo(ms)
                    },
                    monotonicTimeMsProvider = { SystemClock.elapsedRealtime() },
                )
                clock.setPlaying(isPlaying)
                val activation = sessionCoordinator.activateSession(
                    clock = clock,
                    sourceKey = "manual_audio:$selectedTrack",
                    preservePositionMs = startMs,
                )
                if (!activation.accepted) return@LaunchedEffect
                activeSessionId = activation.sessionId
                localSessionId = 0L
                youtubeSessionId = 0L
                sessionCoordinator.dispatchReportedState(activation.sessionId, isPlaying)

                while (true) {
                    if (clock.isAdvancing) {
                        val snap = sessionCoordinator.dispatchTick(activation.sessionId) ?: break
                        currentSecond = snap.positionSec
                    }
                    delay(200L)
                }
            }

            PlaybackSyncMode.EXTERNAL_ACOUSTIC -> {
                // Reservado arquitectónicamente (Fase 16E.1 no activa captura acústica)
            }
        }
    }

    fun seekToSecond(targetSec: Float) {
        val safeSec = targetSec.coerceAtLeast(0f)
        currentSecond = safeSec
        sessionCoordinator.seekTo(activeSessionId, (safeSec * 1000f).toLong())
        onSavePosition(safeSec)
    }

    fun togglePlayPause() {
        if (activeSyncMode == PlaybackSyncMode.EMBEDDED_YOUTUBE) {
            val appliedPlaying = sessionCoordinator.togglePlayPause(activeSessionId)
            if (appliedPlaying != null) {
                isPlaying = appliedPlaying
            }
            return
        }
        val nextPlaying = !isPlaying
        if (manualAudioOnlyMode) {
            isPlaying = nextPlaying
        }
        sessionCoordinator.setPlaying(activeSessionId, nextPlaying)
    }

    fun requestExplicitPlaying(playing: Boolean) {
        if (activeSyncMode == PlaybackSyncMode.EMBEDDED_YOUTUBE) {
            if (sessionCoordinator.setPlaying(activeSessionId, playing)) {
                isPlaying = playing
            }
            return
        }
        if (manualAudioOnlyMode) {
            isPlaying = playing
        }
        sessionCoordinator.setPlaying(activeSessionId, playing)
    }

    fun restartFromBeginning() {
        resumeBanner = null
        currentSecond = 0f
        sessionCoordinator.restartFromBeginning(activeSessionId)
        onSavePosition(0f)
        if (!isPlaying) {
            togglePlayPause()
        }
    }

    // Mejora 3: MediaSession nativa para audífonos Bluetooth y controles de pantalla de bloqueo
    val mediaSession = remember {
        MediaSession(context, "AudioDubAD_PlayerSession").apply {
            setCallback(object : MediaSession.Callback() {
                override fun onPlay() {
                    if (latestYoutubeSessionId != 0L) {
                        requestExplicitPlaying(true)
                    } else if (!isPlaying) {
                        togglePlayPause()
                    }
                }

                override fun onPause() {
                    if (latestYoutubeSessionId != 0L) {
                        requestExplicitPlaying(false)
                    } else if (isPlaying) {
                        togglePlayPause()
                    }
                }

                override fun onRewind() {
                    seekToSecond(currentSecond - 10f)
                }

                override fun onFastForward() {
                    seekToSecond(currentSecond + 10f)
                }

                override fun onSeekTo(pos: Long) {
                    seekToSecond(pos / 1000f)
                }
            })
            isActive = true
        }
    }

    LaunchedEffect(overlayPackage, youtubeVideoId, isPlaying, currentSecond) {
        val titleText = overlayPackage?.manifest?.title ?: (youtubeVideoId ?: "Sonora AD")
        mediaSession.setMetadata(
            MediaMetadata.Builder()
                .putString(MediaMetadata.METADATA_KEY_TITLE, titleText)
                .putString(MediaMetadata.METADATA_KEY_ARTIST, "Sonora AD")
                .build()
        )
        val stateCode = if (isPlaying) PlaybackState.STATE_PLAYING else PlaybackState.STATE_PAUSED
        val actions = PlaybackState.ACTION_PLAY or
            PlaybackState.ACTION_PAUSE or
            PlaybackState.ACTION_PLAY_PAUSE or
            PlaybackState.ACTION_REWIND or
            PlaybackState.ACTION_FAST_FORWARD or
            PlaybackState.ACTION_SEEK_TO
        mediaSession.setPlaybackState(
            PlaybackState.Builder()
                .setActions(actions)
                .setState(stateCode, (currentSecond * 1000f).toLong(), if (isPlaying) 1f else 0f)
                .build()
        )
    }

    DisposableEffect(localVideoPlayer) {
        localPlayerError = null
        val listener = object : Player.Listener {
            override fun onIsPlayingChanged(playingNow: Boolean) {
                val sid = latestLocalSessionId
                if (sid != 0L && sessionCoordinator.dispatchReportedState(sid, playingNow)) {
                    isPlaying = playingNow
                }
            }

            override fun onPlayerError(error: PlaybackException) {
                val sid = latestLocalSessionId
                isPlaying = false
                if (sid != 0L) {
                    sessionCoordinator.dispatchReportedState(sid, false)
                } else {
                    syncController.onVideoStateChanged(false)
                }
                localPlayerError = "No se pudo abrir el video original. Puede haber sido movido, eliminado o perdió permisos de lectura. " +
                    "Tus audios y guion siguen guardados; usa 'Volver a vincular video'."
            }
        }
        localVideoPlayer?.addListener(listener)
        onDispose {
            localVideoPlayer?.removeListener(listener)
            localVideoPlayer?.release()
        }
    }

    val hasVisibleVideo = (youtubeVideoId != null || localVideoUri != null) && !manualAudioOnlyMode
    val keepScreenOn = ScreenAwakePolicy.shouldKeepScreenOn(
        hasVisibleVideo = hasVisibleVideo,
        isPlaying = isPlaying,
        isAudioOnlyMode = manualAudioOnlyMode,
        isAppInForeground = isAppInForeground,
    )

    // Mantener pantalla encendida SOLO mientras se reproduce video en primer plano (sin WakeLock permanente)
    DisposableEffect(keepScreenOn) {
        val window = (context as? Activity)?.window
        if (keepScreenOn) {
            window?.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        } else {
            window?.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
        onDispose {
            window?.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
    }

    // Ciclo de vida: en video pausa al pasar a segundo plano; en Solo Audio / AD continúa con pantalla apagada
    DisposableEffect(lifecycleOwner, manualAudioOnlyMode, localVideoPlayer, ytPlayerRef) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_START, Lifecycle.Event.ON_RESUME -> {
                    isAppInForeground = true
                }
                Lifecycle.Event.ON_STOP -> {
                    isAppInForeground = false
                    if (!manualAudioOnlyMode && isPlaying) {
                        if (latestYoutubeSessionId != 0L) {
                            if (sessionCoordinator.setPlaying(latestYoutubeSessionId, false)) {
                                isPlaying = false
                            } else {
                                ytPlayerRef?.pause()
                            }
                        } else {
                            ytPlayerRef?.pause()
                            localVideoPlayer?.pause()
                        }
                    }
                }
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose {
            lifecycleOwner.lifecycle.removeObserver(observer)
        }
    }

    // Solicitar AudioFocus al reproducir y vincular servicio en primer plano solo para Solo Audio / AD
    LaunchedEffect(manualAudioOnlyMode, isPlaying, overlayPackage, youtubeVideoId) {
        val titleText = overlayPackage?.manifest?.title ?: (youtubeVideoId ?: "Sonora AD")
        if (isPlaying) {
            syncController.requestAudioFocusForPlayback()
        }
        if (manualAudioOnlyMode && isPlaying) {
            AudioPlaybackService.activeMediaToken = mediaSession.sessionToken
            AudioPlaybackService.onTogglePlayPause = { togglePlayPause() }
            AudioPlaybackService.onRewind10 = { seekToSecond(currentSecond - 10f) }
            AudioPlaybackService.onForward10 = { seekToSecond(currentSecond + 10f) }
            AudioPlaybackService.onStopPlayback = {
                isPlaying = false
                if (!sessionCoordinator.setPlaying(latestActiveSessionId, false)) {
                    syncController.onVideoStateChanged(false)
                }
                syncController.abandonAudioFocus()
            }
            AudioPlaybackService.startOrUpdate(context, titleText, isPlaying = true)
        } else if (manualAudioOnlyMode && !isPlaying) {
            AudioPlaybackService.stop(context)
        } else {
            AudioPlaybackService.stop(context)
        }
    }

    DisposableEffect(Unit) {
        onDispose {
            onSavePosition(currentSecond)
            AudioPlaybackService.onTogglePlayPause = null
            AudioPlaybackService.onRewind10 = null
            AudioPlaybackService.onForward10 = null
            AudioPlaybackService.onStopPlayback = null
            AudioPlaybackService.activeMediaToken = null
            AudioPlaybackService.stop(context)
            mediaSession.isActive = false
            mediaSession.release()
            sessionCoordinator.release()
            syncController.release()
        }
    }

    val availableTracks = remember(overlayPackage) {
        buildList {
            add("original")
            val segs = overlayPackage?.manifest?.segments.orEmpty()
            val hasAd = segs.any { it.type == "ad" }
            val hasDub = segs.any { it.type == "dialogue" }
            if (hasAd) add("tts_ad")
            if (hasAd && hasDub) add("tts_dub_ad")
            if (hasDub) add("tts_dub")
            overlayPackage?.manifest?.tracks?.keys?.forEach { add(it) }
        }
    }

    val segments = overlayPackage?.manifest?.segments.orEmpty()
    val summaryText = remember(overlayPackage) {
        val raw = overlayPackage?.manifest?.summary?.trim().orEmpty()
        if (raw.isNotBlank()) {
            raw
        } else if (segments.isNotEmpty()) {
            segments.filter { it.type == "ad" }.take(2).joinToString(" ") { it.text }
                .ifBlank { "Guion disponible con ${segments.size} segmentos." }
        } else {
            ""
        }
    }

    Scaffold(
        containerColor = BgDeepNight,
        topBar = {
            TopAppBar(
                colors = TopAppBarDefaults.topAppBarColors(containerColor = BgDeepNight),
                title = {
                    Text(
                        text = overlayPackage?.manifest?.title ?: (youtubeVideoId ?: "Video local"),
                        maxLines = 1,
                        modifier = Modifier.semantics { heading() },
                    )
                },
                navigationIcon = {
                    IconButton(
                        onClick = onBack,
                        modifier = Modifier.semantics { contentDescription = "Volver a la pantalla anterior" },
                    ) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = null)
                    }
                },
            )
        },
    ) { innerPadding ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(innerPadding),
        ) {
            // Reproductor fijo fuera del LazyColumn (oculto si el usuario activó modo solo-audio)
            if (youtubeVideoId != null && !manualAudioOnlyMode) {
                AndroidView(
                    modifier = Modifier
                        .fillMaxWidth()
                        .aspectRatio(16f / 9f),
                    factory = { ctx ->
                        YouTubePlayerView(ctx).apply {
                            enableAutomaticInitialization = false
                            lifecycleOwner.lifecycle.addObserver(this)
                            val options = IFramePlayerOptions.Builder(ctx)
                                .controls(1)
                                .rel(0)
                                .langPref("es")
                                .build()
                            initialize(
                                object : AbstractYouTubePlayerListener() {
                                    override fun onReady(youTubePlayer: YouTubePlayer) {
                                        ytPlayerRef = youTubePlayer
                                        ytPlayerError = null
                                        youTubePlayer.loadVideo(youtubeVideoId, initialPositionSec)
                                    }

                                    override fun onCurrentSecond(youTubePlayer: YouTubePlayer, second: Float) {
                                        val sid = latestYoutubeSessionId
                                        if (sid != 0L && sessionCoordinator.dispatchReportedTime(sid, (second * 1000f).toLong())) {
                                            currentSecond = second
                                        }
                                    }

                                    override fun onStateChange(
                                        youTubePlayer: YouTubePlayer,
                                        state: PlayerConstants.PlayerState,
                                    ) {
                                        val sid = latestYoutubeSessionId
                                        if (sid == 0L) return
                                        val mapped = when (state) {
                                            PlayerConstants.PlayerState.PLAYING -> YouTubePlaybackState.PLAYING
                                            PlayerConstants.PlayerState.PAUSED -> YouTubePlaybackState.PAUSED
                                            PlayerConstants.PlayerState.BUFFERING -> YouTubePlaybackState.BUFFERING
                                            PlayerConstants.PlayerState.ENDED -> YouTubePlaybackState.ENDED
                                            PlayerConstants.PlayerState.UNSTARTED -> YouTubePlaybackState.UNSTARTED
                                            PlayerConstants.PlayerState.VIDEO_CUED -> YouTubePlaybackState.VIDEO_CUED
                                            PlayerConstants.PlayerState.UNKNOWN -> YouTubePlaybackState.UNKNOWN
                                        }
                                        val effectivePlaying = sessionCoordinator.dispatchReportedYouTubeState(sid, mapped)
                                        if (effectivePlaying != null) {
                                            isPlaying = effectivePlaying
                                        }
                                    }

                                    override fun onError(
                                        youTubePlayer: YouTubePlayer,
                                        error: PlayerConstants.PlayerError,
                                    ) {
                                        ytPlayerError = when (error) {
                                            PlayerConstants.PlayerError.VIDEO_NOT_PLAYABLE_IN_EMBEDDED_PLAYER ->
                                                "El creador bloqueó el reproductor embebido (Error 150/101). Usa los botones de respaldo abajo."
                                            PlayerConstants.PlayerError.VIDEO_NOT_FOUND ->
                                                "Video de YouTube no encontrado o privado."
                                            PlayerConstants.PlayerError.INVALID_PARAMETER_IN_REQUEST ->
                                                "ID de video de YouTube inválido."
                                            else ->
                                                "Error del reproductor de YouTube: ${error.name}."
                                        }
                                    }
                                },
                                options,
                            )
                        }
                    },
                )
            } else if (localVideoPlayer != null && !manualAudioOnlyMode) {
                AndroidView(
                    modifier = Modifier
                        .fillMaxWidth()
                        .aspectRatio(16f / 9f),
                    factory = { ctx ->
                        PlayerView(ctx).apply {
                            player = localVideoPlayer
                            useController = false
                        }
                    },
                    update = { view ->
                        if (view.player !== localVideoPlayer) {
                            view.player = localVideoPlayer
                        }
                    },
                )
            }

            LazyColumn(
                modifier = Modifier
                    .fillMaxWidth()
                    .weight(1f)
                    .padding(horizontal = 16.dp, vertical = 12.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                if (!resumeBanner.isNullOrBlank()) {
                    item {
                        Surface(
                            shape = RoundedCornerShape(14.dp),
                            color = SurfaceCardElevated,
                            border = BorderStroke(1.dp, BorderSubtle),
                            modifier = Modifier
                                .fillMaxWidth()
                                .semantics { liveRegion = LiveRegionMode.Polite },
                        ) {
                            Text(
                                text = resumeBanner ?: "",
                                style = MaterialTheme.typography.bodySmall,
                                color = LavenderPrimary,
                                modifier = Modifier.padding(10.dp),
                            )
                        }
                    }
                }

                if (!localPlayerError.isNullOrBlank()) {
                    item {
                        Card(
                            shape = RoundedCornerShape(16.dp),
                            colors = CardDefaults.cardColors(containerColor = SurfaceCardElevated),
                            border = BorderStroke(1.dp, LavenderPrimary),
                            modifier = Modifier
                                .fillMaxWidth()
                                .semantics { liveRegion = LiveRegionMode.Polite },
                        ) {
                            Column(
                                modifier = Modifier.padding(14.dp),
                                verticalArrangement = Arrangement.spacedBy(10.dp),
                            ) {
                                Text(
                                    text = "Video original no disponible",
                                    style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.Bold),
                                    color = LavenderPrimary,
                                    modifier = Modifier.semantics { heading() },
                                )
                                Text(
                                    text = localPlayerError.orEmpty(),
                                    style = MaterialTheme.typography.bodySmall,
                                    color = TextPrimary,
                                )
                                if (onRelinkLocalVideo != null) {
                                    Button(
                                        onClick = onRelinkLocalVideo,
                                        shape = RoundedCornerShape(22.dp),
                                        colors = ButtonDefaults.buttonColors(
                                            containerColor = LavenderPrimary,
                                            contentColor = OnLavenderDark,
                                        ),
                                        modifier = Modifier.fillMaxWidth(),
                                    ) {
                                        Text("Volver a vincular video", fontWeight = FontWeight.Bold)
                                    }
                                }
                                if (overlayPackage != null && (overlayPackage.manifest.segments.isNotEmpty() || overlayPackage.manifest.tracks.isNotEmpty())) {
                                    OutlinedButton(
                                        onClick = {
                                            manualAudioOnlyMode = true
                                            localPlayerError = null
                                            isPlaying = true
                                        },
                                        shape = RoundedCornerShape(22.dp),
                                        modifier = Modifier.fillMaxWidth(),
                                    ) {
                                        Text("Reproducir solo audio / guion", color = TextPrimary)
                                    }
                                }
                            }
                        }
                    }
                }

                // Mejora 5: Respaldo inteligente para Error 150/101 de YouTube embebido
                if (!ytPlayerError.isNullOrBlank() || manualAudioOnlyMode) {
                    item {
                        Card(
                            shape = RoundedCornerShape(18.dp),
                            colors = CardDefaults.cardColors(containerColor = SurfaceCardElevated),
                            border = BorderStroke(1.dp, BorderSubtle),
                            modifier = Modifier
                                .fillMaxWidth()
                                .semantics { liveRegion = LiveRegionMode.Polite },
                        ) {
                            Column(
                                modifier = Modifier.padding(14.dp),
                                verticalArrangement = Arrangement.spacedBy(8.dp),
                            ) {
                                Text(
                                    text = if (manualAudioOnlyMode) {
                                        val m = (currentSecond / 60).toInt()
                                        val s = (currentSecond % 60).toInt()
                                        val isPreRenderedAudio = !selectedTrack.startsWith("tts_") && selectedTrack != "original"
                                        if (isPreRenderedAudio) {
                                            "Modo solo audio (%02d:%02d) — posición real de pista de audio. Sin sincronización automática con la app externa de YouTube.".format(m, s)
                                        } else {
                                            "Modo solo audio independiente (%02d:%02d) — YouTube externo no permite leer su posición; el guion avanza de forma independiente.".format(m, s)
                                        }
                                    } else {
                                        ytPlayerError ?: ""
                                    },
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = TextPrimary,
                                )
                                if (youtubeVideoId != null) {
                                    Row(
                                        modifier = Modifier.fillMaxWidth(),
                                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                                    ) {
                                        OutlinedButton(
                                            onClick = {
                                                val intent = Intent(
                                                    Intent.ACTION_VIEW,
                                                    Uri.parse("https://www.youtube.com/watch?v=$youtubeVideoId"),
                                                ).apply {
                                                    addFlags(
                                                        Intent.FLAG_ACTIVITY_NEW_TASK or
                                                            Intent.FLAG_ACTIVITY_LAUNCH_ADJACENT
                                                    )
                                                }
                                                runCatching { context.startActivity(intent) }
                                            },
                                            shape = RoundedCornerShape(16.dp),
                                            border = BorderStroke(1.dp, BorderSubtle),
                                            modifier = Modifier
                                                .weight(1f)
                                                .height(46.dp),
                                        ) {
                                            Icon(Icons.AutoMirrored.Filled.OpenInNew, contentDescription = null)
                                            Spacer(Modifier.width(6.dp))
                                            Text("YouTube")
                                        }
                                        Button(
                                            onClick = {
                                                manualAudioOnlyMode = !manualAudioOnlyMode
                                                if (manualAudioOnlyMode) {
                                                    isPlaying = true
                                                }
                                            },
                                            shape = RoundedCornerShape(16.dp),
                                            colors = ButtonDefaults.buttonColors(
                                                containerColor = LavenderPrimary,
                                                contentColor = OnLavenderDark,
                                            ),
                                            modifier = Modifier
                                                .weight(1f)
                                                .height(46.dp),
                                        ) {
                                            Icon(Icons.Default.Headphones, contentDescription = null)
                                            Spacer(Modifier.width(6.dp))
                                            Text(if (manualAudioOnlyMode) "Ver video" else "Solo audio")
                                        }
                                    }
                                }
                            }
                        }
                    }
                }

                // Controles principales de transporte
                item {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        OutlinedButton(
                            onClick = { seekToSecond(currentSecond - 10f) },
                            shape = RoundedCornerShape(24.dp),
                            border = BorderStroke(1.dp, BorderSubtle),
                            modifier = Modifier
                                .weight(1f)
                                .height(52.dp)
                                .semantics { contentDescription = "Retroceder 10 segundos" },
                        ) {
                            Icon(Icons.Default.Replay10, contentDescription = null)
                        }
                        Button(
                            onClick = { togglePlayPause() },
                            shape = RoundedCornerShape(26.dp),
                            colors = ButtonDefaults.buttonColors(
                                containerColor = LavenderPrimary,
                                contentColor = OnLavenderDark,
                            ),
                            modifier = Modifier
                                .weight(1.5f)
                                .height(52.dp),
                        ) {
                            Icon(
                                if (isPlaying) Icons.Default.Pause else Icons.Default.PlayArrow,
                                contentDescription = null,
                            )
                            Text(
                                text = if (isPlaying) " Pausar" else " Reproducir",
                                fontWeight = FontWeight.Bold,
                            )
                        }
                        OutlinedButton(
                            onClick = { seekToSecond(currentSecond + 10f) },
                            shape = RoundedCornerShape(24.dp),
                            border = BorderStroke(1.dp, BorderSubtle),
                            modifier = Modifier
                                .weight(1f)
                                .height(52.dp)
                                .semantics { contentDescription = "Adelantar 10 segundos" },
                        ) {
                            Icon(Icons.Default.Forward10, contentDescription = null)
                        }
                    }
                    Spacer(Modifier.height(8.dp))
                    OutlinedButton(
                        onClick = { restartFromBeginning() },
                        shape = RoundedCornerShape(22.dp),
                        border = BorderStroke(1.dp, BorderSubtle),
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(48.dp),
                    ) {
                        Icon(Icons.Default.Replay, contentDescription = null)
                        Spacer(Modifier.width(8.dp))
                        Text("Iniciar desde el principio", color = TextPrimary)
                    }
                }

                // Selector limpio de pista de audio
                item {
                    Card(
                        shape = RoundedCornerShape(20.dp),
                        colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                        border = BorderStroke(1.dp, BorderSubtle),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Column(
                            modifier = Modifier.padding(14.dp),
                            verticalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            Text(
                                text = "Pista de audio",
                                style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.SemiBold),
                                color = TextPrimary,
                                modifier = Modifier.semantics { heading() },
                            )
                            FlowRow(
                                horizontalArrangement = Arrangement.spacedBy(8.dp),
                                verticalArrangement = Arrangement.spacedBy(6.dp),
                            ) {
                                availableTracks.forEach { key ->
                                    FilterChip(
                                        selected = selectedTrack == key,
                                        onClick = {
                                            selectedTrack = key
                                            syncController.selectTrack(key)
                                        },
                                        label = { Text(trackDisplayName(key)) },
                                    )
                                }
                            }
                            if (!serverProgressMessage.isNullOrBlank()) {
                                Text(
                                    text = serverProgressMessage,
                                    style = MaterialTheme.typography.bodySmall,
                                    color = TextSecondary,
                                    modifier = Modifier.semantics { liveRegion = LiveRegionMode.Polite },
                                )
                            }
                            if (overlayPackage == null) {
                                if (youtubeVideoId != null) {
                                    Button(
                                        onClick = { onFetchOrGenerateFromServer(youtubeVideoId, preferredMode) },
                                        enabled = !isFetchingFromServer,
                                        shape = RoundedCornerShape(22.dp),
                                        colors = ButtonDefaults.buttonColors(
                                            containerColor = LavenderPrimary,
                                            contentColor = OnLavenderDark,
                                        ),
                                        modifier = Modifier
                                            .fillMaxWidth()
                                            .height(48.dp),
                                    ) {
                                        Icon(Icons.Default.CloudDownload, contentDescription = null)
                                        Spacer(Modifier.width(8.dp))
                                        Text(
                                            if (isFetchingFromServer) "Procesando..." else "Generar AD/Doblaje gratis",
                                            fontWeight = FontWeight.SemiBold,
                                        )
                                    }
                                }
                                OutlinedButton(
                                    onClick = onAttachOverlayFolder,
                                    shape = RoundedCornerShape(20.dp),
                                    border = BorderStroke(1.dp, BorderSubtle),
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .height(46.dp),
                                ) {
                                    Icon(Icons.Default.FolderOpen, contentDescription = null)
                                    Spacer(Modifier.width(8.dp))
                                    Text("Cargar guion local")
                                }
                            }
                        }
                    }
                }

                // Contexto y resumen corto del video (desplegable)
                if (summaryText.isNotBlank()) {
                    item {
                        CollapsibleSectionCard(
                            title = "Contexto y resumen",
                            subtitle = "Resumen breve del video",
                            icon = Icons.Default.Description,
                            expanded = summaryExpanded,
                            onToggle = { summaryExpanded = !summaryExpanded },
                        ) {
                            Text(
                                text = summaryText,
                                style = MaterialTheme.typography.bodyMedium,
                                color = TextPrimary,
                            )
                            Spacer(Modifier.height(10.dp))
                            OutlinedButton(
                                onClick = { syncController.speakSummaryNow(summaryText) },
                                shape = RoundedCornerShape(20.dp),
                                border = BorderStroke(1.dp, BorderSubtle),
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .height(46.dp),
                            ) {
                                Icon(Icons.Default.RecordVoiceOver, contentDescription = null)
                                Spacer(Modifier.width(8.dp))
                                Text("Escuchar resumen")
                            }
                        }
                    }
                }

                // Sincronización + Modo AD Extendida (desplegable)
                item {
                    CollapsibleSectionCard(
                        title = "Sincronización",
                        subtitle = "Desfase: ${if (offsetMs >= 0) "+$offsetMs" else "$offsetMs"} ms • ${if (extendedAdEnabled) "AD extendida activa" else bgMode.labelEs}",
                        icon = Icons.Default.Tune,
                        expanded = syncExpanded,
                        onToggle = { syncExpanded = !syncExpanded },
                    ) {
                        // Interruptor accesible de Modo AD Extendida (un solo foco TalkBack, sin acciones duplicadas)
                        val normalOmittedCount = remember(segments, selectedTrack) {
                            ExtendedAdPlaybackPolicy.selectPlayableSegments(
                                originalSegments = segments,
                                trackKey = selectedTrack,
                                extendedAdEnabled = false,
                            ).omittedAdCount
                        }
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .toggleable(
                                    value = extendedAdEnabled,
                                    role = Role.Switch,
                                    onValueChange = {
                                        extendedAdEnabled = it
                                        onToggleExtendedAd(it)
                                    },
                                )
                                .padding(vertical = 8.dp),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.SpaceBetween,
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                Text(
                                    text = "Audiodescripción extendida",
                                    style = MaterialTheme.typography.titleSmall,
                                    color = TextPrimary,
                                )
                                Text(
                                    text = "Pausa el video cuando una descripción es larga para narrar todos los detalles sin cortar",
                                    style = MaterialTheme.typography.bodySmall,
                                    color = TextSecondary,
                                )
                            }
                            Spacer(Modifier.width(8.dp))
                            Switch(
                                checked = extendedAdEnabled,
                                onCheckedChange = null,
                            )
                        }
                        if (!extendedAdEnabled && segments.any { it.type == "ad" }) {
                            Surface(
                                shape = RoundedCornerShape(12.dp),
                                color = SurfaceCardElevated,
                                border = BorderStroke(1.dp, BorderSubtle),
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .semantics { liveRegion = LiveRegionMode.Polite },
                            ) {
                                Text(
                                    text = buildString {
                                        append("Modo AD normal activo: algunas descripciones largas o que coinciden con diálogos pueden omitirse")
                                        if (normalOmittedCount > 0) {
                                            append(" ($normalOmittedCount en este contenido)")
                                        }
                                        append(". Tus segmentos siguen guardados y puedes activar AD extendida en cualquier momento sin volver a procesar.")
                                    },
                                    style = MaterialTheme.typography.bodySmall,
                                    color = TextSecondary,
                                    modifier = Modifier.padding(10.dp),
                                )
                            }
                        }

                        Spacer(Modifier.height(10.dp))
                        Text(
                            text = "Desfase actual: ${if (offsetMs >= 0) "+$offsetMs" else "$offsetMs"} ms",
                            style = MaterialTheme.typography.bodyMedium,
                            color = TextPrimary,
                            modifier = Modifier.semantics { liveRegion = LiveRegionMode.Polite },
                        )
                        Spacer(Modifier.height(8.dp))
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            OutlinedButton(
                                onClick = {
                                    offsetMs -= 100L
                                    syncController.setOffsetMs(offsetMs)
                                },
                                shape = RoundedCornerShape(18.dp),
                                border = BorderStroke(1.dp, BorderSubtle),
                                modifier = Modifier
                                    .weight(1f)
                                    .height(46.dp)
                                    .clearAndSetSemantics {
                                        role = Role.Button
                                        contentDescription = "Atrasar audio 100 milisegundos"
                                    },
                            ) {
                                Text("-100 ms")
                            }
                            OutlinedButton(
                                onClick = {
                                    offsetMs = 0L
                                    syncController.setOffsetMs(0L)
                                },
                                shape = RoundedCornerShape(18.dp),
                                border = BorderStroke(1.dp, BorderSubtle),
                                modifier = Modifier
                                    .weight(1f)
                                    .height(46.dp)
                                    .clearAndSetSemantics {
                                        role = Role.Button
                                        contentDescription = "Reiniciar sincronización a 0 milisegundos"
                                    },
                            ) {
                                Text("0 ms")
                            }
                            OutlinedButton(
                                onClick = {
                                    offsetMs += 100L
                                    syncController.setOffsetMs(offsetMs)
                                },
                                shape = RoundedCornerShape(18.dp),
                                border = BorderStroke(1.dp, BorderSubtle),
                                modifier = Modifier
                                    .weight(1f)
                                    .height(46.dp)
                                    .clearAndSetSemantics {
                                        role = Role.Button
                                        contentDescription = "Adelantar audio 100 milisegundos"
                                    },
                            ) {
                                Text("+100 ms")
                            }
                        }
                        Spacer(Modifier.height(12.dp))
                        Text(
                            text = "Audio original de fondo",
                            style = MaterialTheme.typography.labelLarge,
                            color = TextSecondary,
                        )
                        Spacer(Modifier.height(6.dp))
                        FlowRow(
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                            verticalArrangement = Arrangement.spacedBy(6.dp),
                        ) {
                            BackgroundAudioMode.entries.forEach { mode ->
                                FilterChip(
                                    selected = bgMode == mode,
                                    onClick = {
                                        bgMode = mode
                                        syncController.setBackgroundMode(mode)
                                    },
                                    label = { Text(mode.labelEs) },
                                )
                            }
                        }
                    }
                }

                // Escenas y guion (desplegable)
                if (segments.isNotEmpty()) {
                    item {
                        CollapsibleSectionCard(
                            title = "Escenas y guion (${segments.size})",
                            subtitle = "Toca una escena para saltar a ese minuto",
                            icon = Icons.AutoMirrored.Filled.FormatListBulleted,
                            expanded = scenesExpanded,
                            onToggle = { scenesExpanded = !scenesExpanded },
                        ) {
                            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                                // Opción 4: Copiar guion completo SIN minutos y CON etiquetas de quién habla
                                OutlinedButton(
                                    onClick = {
                                        val formatted = segments.joinToString("\n") { seg ->
                                            val label = if (seg.type == "ad") {
                                                "Audiodescripción"
                                            } else {
                                                seg.characterName.ifBlank { "Diálogo" }
                                            }
                                            "[$label]: ${seg.text.trim()}"
                                        }
                                        clipboardManager.setText(AnnotatedString(formatted))
                                        copyFeedback = "Guion copiado al portapapeles sin marcas de tiempo (${segments.size} líneas)."
                                    },
                                    shape = RoundedCornerShape(18.dp),
                                    border = BorderStroke(1.dp, BorderSubtle),
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .height(48.dp),
                                ) {
                                    Icon(Icons.Default.ContentCopy, contentDescription = null)
                                    Spacer(Modifier.width(8.dp))
                                    Text("Copiar guion (sin minutos)")
                                }
                                if (!copyFeedback.isNullOrBlank()) {
                                    Text(
                                        text = copyFeedback ?: "",
                                        style = MaterialTheme.typography.bodySmall,
                                        color = LavenderPrimary,
                                        modifier = Modifier.semantics { liveRegion = LiveRegionMode.Polite },
                                    )
                                }
                                segments.forEach { seg ->
                                    val min = (seg.startSec / 60).toInt()
                                    val sec = (seg.startSec % 60).toInt()
                                    val timeLabel = "%02d:%02d".format(min, sec)
                                    val roleLabel = if (seg.type == "ad") "Audiodescripción" else seg.characterName.ifBlank { "Diálogo" }
                                    Surface(
                                        onClick = { seekToSecond(seg.startSec.toFloat()) },
                                        shape = RoundedCornerShape(14.dp),
                                        color = SurfaceCardElevated,
                                        border = BorderStroke(1.dp, BorderSubtle),
                                        modifier = Modifier
                                            .fillMaxWidth()
                                            .clearAndSetSemantics {
                                                role = Role.Button
                                                contentDescription = "Saltar al minuto $timeLabel. $roleLabel: ${seg.text}"
                                            },
                                    ) {
                                        Column(modifier = Modifier.padding(12.dp)) {
                                            Text(
                                                text = "$timeLabel • $roleLabel",
                                                style = MaterialTheme.typography.labelMedium,
                                                color = LavenderPrimary,
                                            )
                                            Text(
                                                text = seg.text,
                                                style = MaterialTheme.typography.bodyMedium,
                                                color = TextPrimary,
                                            )
                                        }
                                    }
                                }
                            }
                        }
                    }
                }

                item { Spacer(Modifier.height(24.dp)) }
            }
        }
    }
}

@Composable
private fun CollapsibleSectionCard(
    title: String,
    subtitle: String,
    icon: ImageVector,
    expanded: Boolean,
    onToggle: () -> Unit,
    content: @Composable () -> Unit,
) {
    Card(
        shape = RoundedCornerShape(20.dp),
        colors = CardDefaults.cardColors(containerColor = SurfaceCard),
        border = BorderStroke(1.dp, BorderSubtle),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(modifier = Modifier.fillMaxWidth()) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clickable(onClick = onToggle)
                    .padding(14.dp)
                    .clearAndSetSemantics {
                        role = Role.Button
                        stateDescription = if (expanded) "Expandido" else "Contraído"
                        contentDescription = "$title. $subtitle"
                    },
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Icon(imageVector = icon, contentDescription = null, tint = LavenderPrimary)
                Spacer(Modifier.width(12.dp))
                Column(modifier = Modifier.weight(1f)) {
                    Text(
                        text = title,
                        style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.SemiBold),
                        color = TextPrimary,
                    )
                    Text(
                        text = subtitle,
                        style = MaterialTheme.typography.bodySmall,
                        color = TextSecondary,
                    )
                }
                Icon(
                    imageVector = if (expanded) Icons.Default.ExpandLess else Icons.Default.ExpandMore,
                    contentDescription = null,
                    tint = LavenderPrimary,
                )
            }
            AnimatedVisibility(visible = expanded) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(start = 14.dp, end = 14.dp, bottom = 14.dp),
                ) {
                    content()
                }
            }
        }
    }
}
