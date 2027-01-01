package com.animedubad.player.ui

import android.Manifest
import android.content.pm.PackageManager
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.FolderOpen
import androidx.compose.material.icons.filled.GraphicEq
import androidx.compose.material.icons.filled.Headphones
import androidx.compose.material.icons.filled.Mic
import androidx.compose.material.icons.filled.MicOff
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
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import com.animedubad.player.acoustic.AcousticCapturePipeline
import com.animedubad.player.acoustic.AcousticClockEventType
import com.animedubad.player.acoustic.AcousticIndexRepository
import com.animedubad.player.acoustic.AcousticObserverClock
import com.animedubad.player.acoustic.AcousticSyncService
import com.animedubad.player.acoustic.AcousticSyncStatus
import com.animedubad.player.acoustic.AudioRoutingSnapshot
import com.animedubad.player.acoustic.ContinuousPlaybackClock
import com.animedubad.player.acoustic.DualClockDiagnosticsLog
import com.animedubad.player.acoustic.DualClockTtsPermissions
import com.animedubad.player.acoustic.EventApplicationStatus
import com.animedubad.player.acoustic.ExternalConfirmationState
import com.animedubad.player.acoustic.ExternalTtsContinuityEvaluator
import com.animedubad.player.acoustic.FingerprintMatcher
import com.animedubad.player.acoustic.MatchCandidate
import com.animedubad.player.acoustic.SrafValidationResult
import com.animedubad.player.acoustic.StoredAcousticIndexEntry
import com.animedubad.player.data.InstalledOverlayPackage
import com.animedubad.player.player.ExternalAudioModality
import com.animedubad.player.player.ExternalScreenExtendedAdPolicy
import com.animedubad.player.player.OverlaySyncController
import com.animedubad.player.player.PlaybackSessionCoordinator
import com.animedubad.player.ui.theme.BgDeepNight
import com.animedubad.player.ui.theme.BorderSubtle
import com.animedubad.player.ui.theme.LavenderPrimary
import com.animedubad.player.ui.theme.OnLavenderDark
import com.animedubad.player.ui.theme.SurfaceCard
import com.animedubad.player.ui.theme.SurfaceCardElevated
import com.animedubad.player.ui.theme.TextPrimary
import com.animedubad.player.ui.theme.TextSecondary
import kotlinx.coroutines.delay

/**
 * Filtro anti-spam para anuncios TalkBack (LiveRegion polite) en pantalla externa:
 * - Nunca anuncia ventanas acústicas periódicas ni actualizaciones de posición.
 * - Aplica un enfriamiento mínimo de 5 segundos entre anuncios de transición de estado.
 */
class AcousticAnnouncementDebouncer(
    private val minIntervalMs: Long = 5_000L,
    private val monotonicTimeMsProvider: () -> Long = { SystemClock.elapsedRealtime() },
) {
    private var lastAnnouncement: String = ""
    private var lastAnnouncedAtMs: Long = Long.MIN_VALUE

    fun evaluate(candidateMessage: String, forceImmediate: Boolean = false): String? {
        val clean = candidateMessage.trim()
        if (clean.isEmpty()) return null
        val now = monotonicTimeMsProvider()
        if (clean == lastAnnouncement && !forceImmediate) return null
        val elapsed = if (lastAnnouncedAtMs == Long.MIN_VALUE) Long.MAX_VALUE else (now - lastAnnouncedAtMs)
        if (!forceImmediate && elapsed < minIntervalMs) return null
        lastAnnouncement = clean
        lastAnnouncedAtMs = now
        return clean
    }

    fun reset() {
        lastAnnouncement = ""
        lastAnnouncedAtMs = Long.MIN_VALUE
    }
}

@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
@Composable
fun ExternalSyncScreen(
    initialPackage: InstalledOverlayPackage?,
    installedPackages: List<InstalledOverlayPackage>,
    adVoiceName: String,
    maleVoiceName: String,
    femaleVoiceName: String,
    extraVoiceName: String,
    ttsBaseSpeed: Float,
    onBack: () -> Unit,
) {
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current
    val scope = rememberCoroutineScope()

    val indexRepository = remember { AcousticIndexRepository(context.applicationContext) }
    val announcementDebouncer = remember { AcousticAnnouncementDebouncer() }

    var storedIndices by remember { mutableStateOf(indexRepository.listStoredIndices()) }
    var selectedPackage by remember(initialPackage) {
        mutableStateOf(initialPackage ?: installedPackages.firstOrNull())
    }
    var selectedModality by remember { mutableStateOf(ExternalAudioModality.SOLO_AD) }
    var isActivityVisible by remember { mutableStateOf(true) }
    var isListening by remember { mutableStateOf(false) }
    var syncStatus by remember { mutableStateOf(AcousticSyncStatus.INACTIVO) }
    var confirmationState by remember { mutableStateOf(ExternalConfirmationState.INACTIVO) }
    var identifiedTitle by remember { mutableStateOf<String?>(null) }
    var identifiedEdition by remember { mutableStateOf<String?>(null) }
    var positionSec by remember { mutableStateOf(0.0) }
    var ambiguousEditions by remember { mutableStateOf<List<MatchCandidate>>(emptyList()) }
    var routingInfo by remember { mutableStateOf<AudioRoutingSnapshot?>(null) }
    var statusNotice by remember { mutableStateOf("Importa un índice acústico (.sraf) y pulsa Iniciar sincronización.") }
    var accessibleAnnouncement by remember { mutableStateOf("") }
    var errorMessage by remember { mutableStateOf<String?>(null) }
    var pendingStartAfterPermission by remember { mutableStateOf(false) }

    val mainHandler = remember { Handler(Looper.getMainLooper()) }
    val syncController = remember {
        OverlaySyncController(
            context = context,
            onVideoVolumeChange = { /* Nunca modificar volumen de la televisión externa */ },
            onRequestVideoPause = { /* Nunca pausar televisión externa */ },
            onRequestVideoResume = { /* Nunca reanudar televisión externa */ },
        ).apply {
            externalScreenMode = true
        }
    }
    val sessionCoordinator = remember(syncController) {
        PlaybackSessionCoordinator(
            sink = syncController,
            sinkDispatcher = { block ->
                if (Looper.myLooper() == Looper.getMainLooper()) {
                    block()
                } else {
                    mainHandler.post(block)
                }
            },
        )
    }

    var activeSessionId by remember { mutableLongStateOf(0L) }
    var principalClock by remember { mutableStateOf<ContinuousPlaybackClock?>(null) }
    var observerClock by remember { mutableStateOf<AcousticObserverClock?>(null) }
    val dualClockDiagnostics = remember { DualClockDiagnosticsLog() }
    var activePipeline by remember { mutableStateOf<AcousticCapturePipeline?>(null) }

    fun pushAnnouncement(msg: String, force: Boolean = false) {
        announcementDebouncer.evaluate(msg, forceImmediate = force)?.let {
            accessibleAnnouncement = it
        }
    }

    LaunchedEffect(adVoiceName, maleVoiceName, femaleVoiceName, extraVoiceName, ttsBaseSpeed) {
        syncController.configureDeviceTts(
            adVoice = adVoiceName,
            maleVoice = maleVoiceName,
            femaleVoice = femaleVoiceName,
            extraVoice = extraVoiceName,
            speed = ttsBaseSpeed,
            extendedAd = false,
        )
    }

    LaunchedEffect(selectedPackage, selectedModality) {
        val pkg = selectedPackage
        if (pkg != null) {
            syncController.loadPackage(pkg, selectedModality.trackKey)
        } else {
            syncController.loadPackage(null, "original")
        }
    }

    fun stopExternalSync(reasonAnnouncement: String? = null) {
        val cleanup = {
            isListening = false
            activePipeline?.stop()
            activePipeline = null
            principalClock = null
            observerClock?.reset()
            observerClock = null
            val stoppedSessionId = activeSessionId
            activeSessionId = 0L
            sessionCoordinator.release()
            syncController.applyDualClockPermissions(
                permissions = DualClockTtsPermissions(
                    allowCurrentUtteranceToFinish = false,
                    allowNewUtteranceToStart = false,
                    stopReason = "manual_or_lifecycle_stop",
                    stopCallerMethod = "ExternalSyncScreen.stopExternalSync",
                ),
                currentPositionSec = positionSec,
                shouldRealignSegments = false,
                shouldResetSessionContext = false,
                diagnostics = dualClockDiagnostics,
                sessionId = stoppedSessionId,
                eventType = null,
            )
            syncController.abandonAudioFocus()
            AcousticSyncService.stop(context)
            syncStatus = AcousticSyncStatus.INACTIVO
            confirmationState = ExternalConfirmationState.INACTIVO
            ambiguousEditions = emptyList()
            if (!reasonAnnouncement.isNullOrBlank()) {
                statusNotice = reasonAnnouncement
                pushAnnouncement(reasonAnnouncement, force = true)
            }
        }
        if (Looper.myLooper() == Looper.getMainLooper()) {
            cleanup()
        } else {
            mainHandler.post(cleanup)
        }
    }

    fun startExternalSyncNow() {
        errorMessage = null
        val pkg = selectedPackage
        if (pkg == null) {
            val msg = "Selecciona un guion descargado antes de iniciar la sincronización."
            errorMessage = msg
            pushAnnouncement(msg, force = true)
            return
        }

        val matchingIndices = storedIndices.filter {
            it.contentId.equals(pkg.manifest.videoId, ignoreCase = true)
        }
        if (matchingIndices.isEmpty()) {
            val msg = "Índice incompatible o ausente para '${pkg.manifest.title}'. Importa un archivo .sraf correspondiente."
            errorMessage = msg
            pushAnnouncement("Índice incompatible", force = true)
            return
        }

        val matcher = FingerprintMatcher()
        var loadedCount = 0
        for (entry in matchingIndices) {
            when (val res = indexRepository.loadFingerprint(entry)) {
                is SrafValidationResult.Valid -> {
                    val compatErr = com.animedubad.player.acoustic.SrafIndexValidator.checkManifestCompatibility(
                        res.fingerprint.metadata,
                        pkg.manifest,
                    )
                    if (compatErr == null) {
                        matcher.addReference(res.fingerprint)
                        loadedCount++
                    }
                }
                is SrafValidationResult.Invalid -> Unit
            }
        }
        if (loadedCount == 0) {
            val msg = "Ningún índice guardado es válido o compatible con '${pkg.manifest.title}'."
            errorMessage = msg
            pushAnnouncement("Índice incompatible", force = true)
            return
        }

        val serviceStarted = AcousticSyncService.startOrUpdate(
            context = context,
            title = pkg.manifest.title,
            statusText = "Buscando contenido en pantalla externa...",
            isActivityVisible = isActivityVisible,
        )
        if (!serviceStarted) {
            val msg = "No se pudo iniciar el servicio de micrófono en primer plano."
            errorMessage = msg
            pushAnnouncement(msg, force = true)
            return
        }

        val nextSessionGen = sessionCoordinator.currentSessionId + 1L
        val mainClock = ContinuousPlaybackClock(
            sessionId = nextSessionGen,
            initialReferenceId = null,
            monotonicTimeMsProvider = { SystemClock.elapsedRealtime() },
            diagnostics = dualClockDiagnostics,
        )
        val secondaryObserver = AcousticObserverClock(
            sessionId = nextSessionGen,
            monotonicTimeMsProvider = { SystemClock.elapsedRealtime() },
        )
        val activation = sessionCoordinator.activateSession(
            clock = mainClock,
            sourceKey = "external_acoustic:${pkg.manifest.videoId}",
            preservePositionMs = 0L,
        )
        if (!activation.accepted) {
            AcousticSyncService.stop(context)
            errorMessage = activation.rejectionReason ?: "No se pudo activar el reloj principal continuo."
            return
        }

        syncController.setExternalSessionId(activation.sessionId)
        syncController.requestAudioFocusForPlayback()
        principalClock = mainClock
        observerClock = secondaryObserver
        activeSessionId = activation.sessionId

        val pipeline = AcousticCapturePipeline(
            context = context,
            matcher = matcher,
            onUpdate = { update ->
                val outcome = update.outcome
                syncStatus = outcome.status
                routingInfo = update.routing
                ambiguousEditions = outcome.ambiguousEditions
                outcome.activeMetadata?.let {
                    identifiedTitle = it.title
                    identifiedEdition = it.edition
                }

                // Reloj Secundario observa, marca provisionalmente o confirma; NUNCA controla TTS directamente.
                val principalPosSec = mainClock.currentPositionMs / 1000.0
                val events = secondaryObserver.observeOutcome(
                    outcome = outcome,
                    confidence = update.confidence,
                    principalPositionSec = principalPosSec,
                    principalReferenceId = mainClock.currentReferenceId,
                )

                var appliedConfirmed = false
                for (evt in events) {
                    val res = mainClock.applyEvent(evt, observerStateLabel = outcome.status.wireValue)
                    positionSec = res.principalPositionSec
                    if (res.status == EventApplicationStatus.APPLIED_CONFIRMED) {
                        appliedConfirmed = true
                        syncController.applyDualClockPermissions(
                            permissions = res.ttsPermissions,
                            currentPositionSec = res.principalPositionSec,
                            shouldRealignSegments = res.shouldRealignSegments,
                            shouldResetSessionContext = res.shouldResetSessionContext,
                            diagnostics = dualClockDiagnostics,
                            sessionId = activation.sessionId,
                            eventId = evt.eventId,
                            eventType = evt.eventType,
                        )
                        when (evt.eventType) {
                            AcousticClockEventType.CONFIRMED_PAUSE -> {
                                confirmationState = ExternalConfirmationState.PAUSA_CONFIRMADA
                                statusNotice = ExternalTtsContinuityEvaluator.MSG_PAUSED
                                pushAnnouncement(ExternalTtsContinuityEvaluator.MSG_PAUSED)
                            }
                            AcousticClockEventType.CONFIRMED_SEEK_FORWARD,
                            AcousticClockEventType.CONFIRMED_SEEK_BACKWARD -> {
                                confirmationState = ExternalConfirmationState.SALTO_TEMPORAL_CONFIRMADO
                                statusNotice = ExternalTtsContinuityEvaluator.MSG_JUMP
                                pushAnnouncement(ExternalTtsContinuityEvaluator.MSG_JUMP)
                            }
                            AcousticClockEventType.CONFIRMED_CONTENT_CHANGE,
                            AcousticClockEventType.CONFIRMED_EDITION_CHANGE -> {
                                confirmationState = ExternalConfirmationState.CONTENIDO_NO_IDENTIFICADO_CONFIRMADO
                                statusNotice = ExternalTtsContinuityEvaluator.MSG_UNIDENTIFIED
                                pushAnnouncement(ExternalTtsContinuityEvaluator.MSG_UNIDENTIFIED)
                            }
                            AcousticClockEventType.CONFIRMED_RECOVERY -> {
                                val wasPaused = confirmationState == ExternalConfirmationState.PAUSA_CONFIRMADA ||
                                    confirmationState == ExternalConfirmationState.CONTENIDO_NO_IDENTIFICADO_CONFIRMADO
                                confirmationState = if (wasPaused) {
                                    ExternalConfirmationState.RECUPERACION_CONFIRMADA
                                } else {
                                    ExternalConfirmationState.SINCRONIZACION_CONFIRMADA
                                }
                                statusNotice = if (wasPaused) {
                                    ExternalTtsContinuityEvaluator.MSG_RECOVERED
                                } else {
                                    ExternalTtsContinuityEvaluator.MSG_SYNCED
                                }
                                if (wasPaused) {
                                    pushAnnouncement(ExternalTtsContinuityEvaluator.MSG_RECOVERED)
                                } else if (mainClock.latestConfirmedEvent?.sequenceNumber == 1L) {
                                    pushAnnouncement("Contenido identificado. Sincronización activa.")
                                }
                            }
                            else -> Unit
                        }
                    } else if (res.status == EventApplicationStatus.IGNORED_PROVISIONAL &&
                        evt.eventType.isProvisional
                    ) {
                        // Detección provisional: el reloj principal sigue avanzando y AD/Dub NO se cortan.
                        if (confirmationState == ExternalConfirmationState.SINCRONIZACION_CONFIRMADA ||
                            confirmationState == ExternalConfirmationState.RECUPERACION_CONFIRMADA
                        ) {
                            statusNotice = ExternalTtsContinuityEvaluator.MSG_WEAK_SIGNAL
                        }
                    }
                }

                if (appliedConfirmed) {
                    sessionCoordinator.dispatchTick(activation.sessionId)
                }
            },
            onError = { err ->
                errorMessage = err
                stopExternalSync("Micrófono desconectado")
            },
            onHeadphonesDisconnected = {
                syncController.applyDualClockPermissions(
                    permissions = DualClockTtsPermissions(
                        allowCurrentUtteranceToFinish = false,
                        allowNewUtteranceToStart = false,
                        stopReason = "headphones_disconnected",
                        stopCallerMethod = "ExternalSyncScreen.onHeadphonesDisconnected",
                    ),
                    currentPositionSec = positionSec,
                    shouldRealignSegments = false,
                    shouldResetSessionContext = false,
                    diagnostics = dualClockDiagnostics,
                    sessionId = activation.sessionId,
                )
                statusNotice = "Auriculares desconectados. Narración pausada para evitar eco."
                pushAnnouncement("Auriculares desconectados. Narración pausada.", force = true)
            },
        )

        if (!pipeline.start(scope)) {
            stopExternalSync("No se pudo iniciar la captura de micrófono.")
            return
        }

        activePipeline = pipeline
        isListening = true
        syncStatus = AcousticSyncStatus.ESCUCHANDO
        confirmationState = ExternalConfirmationState.BUSCANDO
        statusNotice = ExternalTtsContinuityEvaluator.MSG_SEARCHING
        pushAnnouncement("Buscando contenido", force = true)
    }

    val micPermissionLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.RequestPermission(),
    ) { granted ->
        val shouldStart = pendingStartAfterPermission
        pendingStartAfterPermission = false
        if (granted && shouldStart) {
            startExternalSyncNow()
        } else if (!granted) {
            val msg = "Permiso de micrófono denegado. Puedes concederlo para sincronizar con tu televisor."
            errorMessage = msg
            pushAnnouncement(msg, force = true)
        }
    }

    val importSrafLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.OpenDocument(),
    ) { uri ->
        if (uri != null) {
            when (val res = indexRepository.importFromUri(context, uri, targetManifest = selectedPackage?.manifest)) {
                is SrafValidationResult.Valid -> {
                    storedIndices = indexRepository.listStoredIndices()
                    errorMessage = null
                    val meta = res.fingerprint.metadata
                    statusNotice = "Índice '${meta.title}' (${meta.edition}) importado correctamente."
                    pushAnnouncement("Índice acústico importado correctamente.", force = true)
                }
                is SrafValidationResult.Invalid -> {
                    errorMessage = res.reasonEs
                    pushAnnouncement("Índice incompatible", force = true)
                }
            }
        }
    }

    // Bucle continuo de 200 ms gobernado exclusivamente por el Reloj Principal (ContinuousPlaybackClock)
    LaunchedEffect(isListening, activeSessionId) {
        if (isListening && activeSessionId != 0L) {
            while (isListening) {
                val mainClk = principalClock
                val obsClk = observerClock
                if (mainClk != null && obsClk != null) {
                    val expiredEvt = obsClk.checkMarkerExpiration(mainClk.currentPositionMs / 1000.0)
                    if (expiredEvt != null) {
                        mainClk.applyEvent(expiredEvt, observerStateLabel = "marker_expired")
                    }
                }
                val snap = sessionCoordinator.dispatchTick(activeSessionId)
                if (snap != null) {
                    positionSec = snap.positionSec.toDouble()
                }
                delay(200L)
            }
        }
    }

    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_START, Lifecycle.Event.ON_RESUME -> isActivityVisible = true
                Lifecycle.Event.ON_STOP -> isActivityVisible = false
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose {
            lifecycleOwner.lifecycle.removeObserver(observer)
        }
    }

    DisposableEffect(Unit) {
        AcousticSyncService.onStopRequestedFromNotification = {
            stopExternalSync("Sincronización detenida desde la notificación.")
        }
        AcousticSyncService.onServiceStartError = { err ->
            errorMessage = err
            stopExternalSync(err)
        }
        onDispose {
            AcousticSyncService.onStopRequestedFromNotification = null
            AcousticSyncService.onServiceStartError = null
            stopExternalSync(null)
            syncController.release()
        }
    }

    val compatibleIndicesCount = remember(storedIndices, selectedPackage) {
        val pkgId = selectedPackage?.manifest?.videoId ?: return@remember 0
        storedIndices.count { it.contentId.equals(pkgId, ignoreCase = true) }
    }

    Scaffold(
        containerColor = BgDeepNight,
        topBar = {
            TopAppBar(
                colors = TopAppBarDefaults.topAppBarColors(containerColor = BgDeepNight),
                title = {
                    Text(
                        text = "Pantalla externa (TV)",
                        modifier = Modifier.semantics { heading() },
                    )
                },
                navigationIcon = {
                    IconButton(
                        onClick = {
                            stopExternalSync(null)
                            onBack()
                        },
                        modifier = Modifier.semantics { contentDescription = "Volver a la pantalla anterior" },
                    ) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = null)
                    }
                },
            )
        },
    ) { innerPadding ->
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(innerPadding)
                .padding(horizontal = 16.dp, vertical = 12.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            // Indicador permanente accesible mientras el micrófono esté activo
            if (isListening) {
                item {
                    Surface(
                        shape = RoundedCornerShape(16.dp),
                        color = Color(0xFF2B1A16),
                        border = BorderStroke(1.dp, Color(0xFFE57373)),
                        modifier = Modifier
                            .fillMaxWidth()
                            .clearAndSetSemantics {
                                contentDescription = "Micrófono activo. Procesamiento local en memoria RAM, sin grabación ni envío a Internet."
                            },
                    ) {
                        Row(
                            modifier = Modifier.padding(14.dp),
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Icon(Icons.Default.Mic, contentDescription = null, tint = Color(0xFFFFAB91))
                            Spacer(Modifier.width(10.dp))
                            Text(
                                text = "Micrófono activo (solo memoria RAM, sin grabación ni envío a Internet).",
                                style = MaterialTheme.typography.bodyMedium.copy(fontWeight = FontWeight.SemiBold),
                                color = Color(0xFFFFCCBC),
                            )
                        }
                    }
                }
            }

            // LiveRegion polite con debounce mínimo de 5 segundos
            if (accessibleAnnouncement.isNotBlank()) {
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
                            text = accessibleAnnouncement,
                            style = MaterialTheme.typography.bodySmall,
                            color = LavenderPrimary,
                            modifier = Modifier.padding(12.dp),
                        )
                    }
                }
            }

            // Aviso claro de privacidad y limitación de AD extendida
            item {
                Card(
                    shape = RoundedCornerShape(18.dp),
                    colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                    border = BorderStroke(1.dp, BorderSubtle),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Column(
                        modifier = Modifier.padding(14.dp),
                        verticalArrangement = Arrangement.spacedBy(6.dp),
                    ) {
                        Text(
                            text = "Cómo funciona y privacidad",
                            style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.Bold),
                            color = TextPrimary,
                            modifier = Modifier.semantics { heading() },
                        )
                        Text(
                            text = "El audio del televisor se analiza localmente en tu teléfono para sincronizar la audiodescripción o el doblaje en tus auriculares. Nunca se graba ni se envía a Internet.",
                            style = MaterialTheme.typography.bodySmall,
                            color = TextSecondary,
                        )
                        Text(
                            text = ExternalScreenExtendedAdPolicy.EXTERNAL_EXTENDED_AD_NOTICE_ES,
                            style = MaterialTheme.typography.bodySmall,
                            color = TextSecondary,
                        )
                    }
                }
            }

            // Estado actual de sincronización
            item {
                Card(
                    shape = RoundedCornerShape(20.dp),
                    colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                    border = BorderStroke(1.dp, BorderSubtle),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Column(
                        modifier = Modifier.padding(16.dp),
                        verticalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Icon(Icons.Default.GraphicEq, contentDescription = null, tint = LavenderPrimary)
                            Spacer(Modifier.width(8.dp))
                            Text(
                                text = statusTitleFor(syncStatus, principalClock?.isAdvancing == true),
                                style = MaterialTheme.typography.titleMedium.copy(fontWeight = FontWeight.Bold),
                                color = TextPrimary,
                                modifier = Modifier.semantics { heading() },
                            )
                        }
                        Text(
                            text = statusNotice,
                            style = MaterialTheme.typography.bodyMedium,
                            color = TextSecondary,
                        )
                        if (!identifiedTitle.isNullOrBlank()) {
                            val min = (positionSec / 60).toInt()
                            val sec = (positionSec % 60).toInt()
                            Text(
                                text = "Contenido identificado: $identifiedTitle" +
                                    (identifiedEdition?.takeIf { it.isNotBlank() }?.let { " ($it)" } ?: "") +
                                    " · %02d:%02d".format(min, sec),
                                style = MaterialTheme.typography.bodySmall,
                                color = LavenderPrimary,
                            )
                        }
                        routingInfo?.let { r ->
                            Text(
                                text = "Salida: ${r.effectiveOutputDevice}",
                                style = MaterialTheme.typography.bodySmall,
                                color = TextSecondary,
                            )
                        }
                        errorMessage?.let { err ->
                            Text(
                                text = err,
                                style = MaterialTheme.typography.bodySmall.copy(fontWeight = FontWeight.SemiBold),
                                color = Color(0xFFFFAB91),
                            )
                        }
                    }
                }
            }

            // Selección explícita de edición si hay ambigüedad
            if (ambiguousEditions.size > 1) {
                item {
                    Card(
                        shape = RoundedCornerShape(18.dp),
                        colors = CardDefaults.cardColors(containerColor = SurfaceCardElevated),
                        border = BorderStroke(1.dp, LavenderPrimary),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Column(
                            modifier = Modifier.padding(14.dp),
                            verticalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            Text(
                                text = "Selecciona la edición que estás viendo",
                                style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.Bold),
                                color = LavenderPrimary,
                                modifier = Modifier.semantics { heading() },
                            )
                            ambiguousEditions.forEach { cand ->
                                OutlinedButton(
                                    onClick = {
                                        activePipeline?.stateMachine?.selectEdition(cand.referenceId)
                                        val obs = observerClock
                                        val mainClk = principalClock
                                        if (obs != null && mainClk != null) {
                                            val edEvt = obs.confirmUserEditionSelection(
                                                newReferenceId = cand.referenceId,
                                                principalPositionSec = mainClk.currentPositionMs / 1000.0,
                                                principalReferenceId = mainClk.currentReferenceId,
                                            )
                                            val res = mainClk.applyEvent(edEvt, observerStateLabel = "user_edition")
                                            if (res.status == EventApplicationStatus.APPLIED_CONFIRMED) {
                                                syncController.applyDualClockPermissions(
                                                    permissions = res.ttsPermissions,
                                                    currentPositionSec = res.principalPositionSec,
                                                    shouldRealignSegments = res.shouldRealignSegments,
                                                    shouldResetSessionContext = res.shouldResetSessionContext,
                                                    diagnostics = dualClockDiagnostics,
                                                    sessionId = activeSessionId,
                                                    eventId = edEvt.eventId,
                                                )
                                            }
                                        }
                                        identifiedEdition = cand.metadata.edition
                                        ambiguousEditions = emptyList()
                                        statusNotice = "Edición seleccionada: ${cand.metadata.edition}."
                                        pushAnnouncement("Edición seleccionada: ${cand.metadata.edition}", force = true)
                                    },
                                    shape = RoundedCornerShape(18.dp),
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .height(52.dp),
                                ) {
                                    Text("${cand.metadata.title} · ${cand.metadata.edition}", color = TextPrimary)
                                }
                            }
                        }
                    }
                }
            }

            // Botón principal Iniciar / Detener sincronización (>= 52 dp)
            item {
                Button(
                    onClick = {
                        if (isListening) {
                            stopExternalSync("Sincronización detenida.")
                        } else {
                            val hasPerm = ContextCompat.checkSelfPermission(
                                context,
                                Manifest.permission.RECORD_AUDIO,
                            ) == PackageManager.PERMISSION_GRANTED
                            if (hasPerm) {
                                startExternalSyncNow()
                            } else {
                                pendingStartAfterPermission = true
                                micPermissionLauncher.launch(Manifest.permission.RECORD_AUDIO)
                            }
                        }
                    },
                    shape = RoundedCornerShape(26.dp),
                    colors = ButtonDefaults.buttonColors(
                        containerColor = if (isListening) Color(0xFFB71C1C) else LavenderPrimary,
                        contentColor = if (isListening) Color.White else OnLavenderDark,
                    ),
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(56.dp)
                        .clearAndSetSemantics {
                            role = Role.Button
                            contentDescription = if (isListening) {
                                "Detener sincronización acústica con pantalla externa"
                            } else {
                                "Iniciar sincronización acústica con pantalla externa"
                            }
                        },
                ) {
                    Icon(
                        imageVector = if (isListening) Icons.Default.MicOff else Icons.Default.Mic,
                        contentDescription = null,
                    )
                    Spacer(Modifier.width(8.dp))
                    Text(
                        text = if (isListening) "Detener sincronización" else "Iniciar sincronización",
                        fontWeight = FontWeight.Bold,
                    )
                }
            }

            // Selector de modalidad (Solo AD, Solo Doblaje, AD + Doblaje)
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
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Icon(Icons.Default.Headphones, contentDescription = null, tint = LavenderPrimary)
                            Spacer(Modifier.width(8.dp))
                            Text(
                                text = "Modalidad en auriculares",
                                style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.SemiBold),
                                color = TextPrimary,
                                modifier = Modifier.semantics { heading() },
                            )
                        }
                        FlowRow(
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                            verticalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            ExternalAudioModality.entries.forEach { modality ->
                                FilterChip(
                                    selected = selectedModality == modality,
                                    onClick = { selectedModality = modality },
                                    label = { Text(modality.labelEs) },
                                    modifier = Modifier.height(52.dp),
                                )
                            }
                        }
                    }
                }
            }

            // Selección de paquete descargado e importación de índice .sraf
            item {
                Card(
                    shape = RoundedCornerShape(20.dp),
                    colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                    border = BorderStroke(1.dp, BorderSubtle),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Column(
                        modifier = Modifier.padding(14.dp),
                        verticalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        Text(
                            text = "Contenido e índice acústico (.sraf)",
                            style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.SemiBold),
                            color = TextPrimary,
                            modifier = Modifier.semantics { heading() },
                        )
                        Text(
                            text = selectedPackage?.let {
                                "Guion activo: ${it.manifest.title} · Índices compatibles guardados: $compatibleIndicesCount"
                            } ?: "No hay guiones descargados en el dispositivo.",
                            style = MaterialTheme.typography.bodySmall,
                            color = TextSecondary,
                        )
                        if (installedPackages.size > 1 && !isListening) {
                            FlowRow(
                                horizontalArrangement = Arrangement.spacedBy(8.dp),
                                verticalArrangement = Arrangement.spacedBy(6.dp),
                            ) {
                                installedPackages.take(6).forEach { pkg ->
                                    FilterChip(
                                        selected = selectedPackage?.manifest?.videoId == pkg.manifest.videoId,
                                        onClick = { selectedPackage = pkg },
                                        label = { Text(pkg.manifest.title, maxLines = 1) },
                                        modifier = Modifier.height(52.dp),
                                    )
                                }
                            }
                        }
                        OutlinedButton(
                            onClick = { importSrafLauncher.launch(arrayOf("*/*")) },
                            enabled = !isListening,
                            shape = RoundedCornerShape(22.dp),
                            border = BorderStroke(1.dp, BorderSubtle),
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(52.dp),
                        ) {
                            Icon(Icons.Default.FolderOpen, contentDescription = null)
                            Spacer(Modifier.width(8.dp))
                            Text("Importar índice acústico (.sraf)", color = TextPrimary)
                        }
                    }
                }
            }

            item { Spacer(Modifier.height(24.dp)) }
        }
    }
}

private fun statusTitleFor(status: AcousticSyncStatus, advancing: Boolean): String = when (status) {
    AcousticSyncStatus.INACTIVO -> "Listo para sincronizar"
    AcousticSyncStatus.ESCUCHANDO -> "Buscando contenido"
    AcousticSyncStatus.SINCRONIZADO -> "Sincronización activa"
    AcousticSyncStatus.SALTO_TEMPORAL -> "Reajustando sincronización"
    AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE -> if (advancing) "Señal insuficiente (reloj activo)" else "Señal insuficiente"
    AcousticSyncStatus.SILENCIO_PROBABLE -> if (advancing) "Silencio probable (reloj activo)" else "Silencio probable"
    AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO -> "Contenido no identificado"
    AcousticSyncStatus.EDICION_DIFERENTE -> "Selecciona la edición"
    AcousticSyncStatus.ERROR_CAPTURA -> "Error de micrófono"
}
