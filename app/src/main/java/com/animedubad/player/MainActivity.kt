package com.animedubad.player

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.documentfile.provider.DocumentFile
import com.animedubad.player.data.AppUpdateChecker
import com.animedubad.player.data.AppUpdateInfo
import com.animedubad.player.data.BackendClient
import com.animedubad.player.data.CatalogItem
import com.animedubad.player.data.ExistingContentDetector
import com.animedubad.player.data.ExistingContentMatch
import com.animedubad.player.data.ExistingMatchKind
import com.animedubad.player.data.InstalledOverlayPackage
import com.animedubad.player.data.LocalVideoAccessStatus
import com.animedubad.player.data.LocalVideoCheckResult
import com.animedubad.player.data.LocalVideoIdentityValidator
import com.animedubad.player.data.OverlayRepository
import com.animedubad.player.data.RelinkMatchConfidence
import com.animedubad.player.data.RelinkValidationResult
import com.animedubad.player.data.UserFacingNetworkException
import com.animedubad.player.data.YouTubeUrlParser
import com.animedubad.player.ui.HomeScreen
import com.animedubad.player.ui.LoadingScreen
import com.animedubad.player.ui.OnboardingScreen
import com.animedubad.player.ui.PlayerScreen
import com.animedubad.player.ui.SearchResultsScreen
import com.animedubad.player.ui.theme.AudioDubTheme
import kotlinx.coroutines.launch

private sealed class ScreenState {
    data object Onboarding : ScreenState()
    data object Home : ScreenState()
    data class Search(val initialQuery: String = "") : ScreenState()
    data class LoadingYouTube(
        val youtubeVideoId: String,
        val mode: String = "both",
        val attempt: Int = 1,
    ) : ScreenState()
    data class LoadingLocal(
        val localVideoUri: Uri,
        val displayName: String,
        val mode: String = "both",
        val attempt: Int = 1,
    ) : ScreenState()
    data class Player(
        val youtubeVideoId: String? = null,
        val localVideoUri: Uri? = null,
        val overlayPackage: InstalledOverlayPackage? = null,
        val preferredMode: String = "both",
    ) : ScreenState()
}

class MainActivity : ComponentActivity() {
    companion object {
        private const val READY_CHANNEL_ID = "sonora_video_ready_channel"
        private const val READY_NOTIFICATION_ID = 4102
        private const val UPDATE_NOTIFICATION_ID = 4103
    }

    // Recibe enlaces compartidos vía onNewIntent() cuando la app ya está abierta (primer o segundo plano)
    private var incomingSharedYouTube by mutableStateOf<Pair<Long, String>?>(null)

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        val sharedId = extractSharedYouTubeId(intent)
        if (sharedId != null) {
            incomingSharedYouTube = System.nanoTime() to sharedId
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        ensureNotificationChannel()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED
            ) {
                requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 1001)
            }
        }

        val repository = OverlayRepository(applicationContext)
        val backendClient = BackendClient(repository)
        val sharedYouTubeId = extractSharedYouTubeId(intent)

        setContent {
            AudioDubTheme {
                val scope = rememberCoroutineScope()
                var packages by remember { mutableStateOf(repository.listInstalledPackages()) }
                var catalogItems by remember { mutableStateOf<List<CatalogItem>>(emptyList()) }
                var catalogOffset by remember { mutableIntStateOf(0) }
                var hasMoreCatalog by remember { mutableStateOf(false) }
                var downloadingVideoId by remember { mutableStateOf<String?>(null) }
                var isLoadingServer by remember { mutableStateOf(false) }
                var statusMessage by remember { mutableStateOf<String?>(null) }
                var selectedLocalVideoUri by remember { mutableStateOf<Uri?>(null) }
                var selectedLocalVideoName by remember { mutableStateOf<String?>(null) }
                var loadingPercent by remember { mutableIntStateOf(0) }
                var loadingMessage by remember { mutableStateOf("Iniciando...") }
                var loadingLiveSummary by remember { mutableStateOf("") }
                var readyPackageForPlayer by remember { mutableStateOf<InstalledOverlayPackage?>(null) }
                var loadingError by remember { mutableStateOf<String?>(null) }
                var serverUrl by remember { mutableStateOf(repository.getServerUrl()) }
                var apiKey by remember { mutableStateOf(repository.getFreeGeminiApiKey()) }
                var dailyTokenLimit by remember { mutableStateOf(repository.getDailyTokenLimit()) }
                var adVoice by remember { mutableStateOf(repository.getAdVoiceName()) }
                var maleVoice by remember { mutableStateOf(repository.getMaleVoiceName()) }
                var femaleVoice by remember { mutableStateOf(repository.getFemaleVoiceName()) }
                var extraVoice by remember { mutableStateOf(repository.getExtraVoiceName()) }
                var ttsSpeed by remember { mutableStateOf(repository.getTtsBaseSpeed()) }
                var autoReadSummary by remember { mutableStateOf(repository.isAutoReadSummaryOnLoad()) }
                var extendedAd by remember { mutableStateOf(repository.isExtendedAdEnabled()) }
                var lastErrorLog by remember { mutableStateOf(repository.getLastErrorLog()) }
                var availableUpdate by remember { mutableStateOf<AppUpdateInfo?>(null) }
                var activeRemoteJobId by remember { mutableStateOf<String?>(null) }
                var selectedLocalHasPersistablePerm by remember { mutableStateOf(false) }
                var pendingRecoveryPackage by remember { mutableStateOf<Pair<InstalledOverlayPackage, LocalVideoCheckResult>?>(null) }
                var pendingRelinkTarget by remember { mutableStateOf<InstalledOverlayPackage?>(null) }
                var pendingRelinkConfirmation by remember { mutableStateOf<Pair<InstalledOverlayPackage, RelinkValidationResult>?>(null) }
                var pendingExistingYouTube by remember { mutableStateOf<Triple<String, String, ExistingContentMatch>?>(null) }
                var pendingExistingLocal by remember { mutableStateOf<Triple<Uri, Pair<String, String>, ExistingContentMatch>?>(null) }

                // Verificar actualizaciones estilo Nuvio (GitHub Releases) al abrir la app
                LaunchedEffect(Unit) {
                    val currentVer = runCatching {
                        packageManager.getPackageInfo(packageName, 0).versionName ?: "0.1.0"
                    }.getOrDefault("0.1.0")
                    val update = AppUpdateChecker.checkForUpdate(currentVer)
                    if (update != null) {
                        availableUpdate = update
                        sendUpdateAvailableNotification(update)
                    }
                }
                var screen by remember {
                    mutableStateOf<ScreenState>(
                        when {
                            sharedYouTubeId != null ->
                                ScreenState.LoadingYouTube(youtubeVideoId = sharedYouTubeId, mode = "both")
                            !repository.isOnboardingCompleted() ->
                                ScreenState.Onboarding
                            else ->
                                ScreenState.Home
                        }
                    )
                }

                LaunchedEffect(incomingSharedYouTube) {
                    val (_, newVideoId) = incomingSharedYouTube ?: return@LaunchedEffect
                    activeRemoteJobId?.let { oldJob ->
                        scope.launch { backendClient.cancelRemoteJob(serverUrl, oldJob) }
                        activeRemoteJobId = null
                    }
                    readyPackageForPlayer = null
                    loadingError = null
                    loadingPercent = 0
                    screen = ScreenState.LoadingYouTube(youtubeVideoId = newVideoId, mode = "both")
                }

                val catalogPageSize = 30

                fun refreshCatalogFromServer(reset: Boolean = true) {
                    scope.launch {
                        isLoadingServer = true
                        val reqOffset = if (reset) 0 else catalogOffset
                        if (reset) {
                            statusMessage = "Consultando biblioteca comunitaria..."
                        }
                        val res = backendClient.fetchCatalog(
                            baseUrl = serverUrl,
                            limit = catalogPageSize,
                            offset = reqOffset,
                        )
                        res.onSuccess { items ->
                            if (reset) {
                                catalogItems = items
                                catalogOffset = items.size
                            } else {
                                val existingIds = catalogItems.map { it.videoId }.toHashSet()
                                val merged = catalogItems + items.filter { it.videoId !in existingIds }
                                catalogItems = merged
                                catalogOffset = reqOffset + items.size
                            }
                            hasMoreCatalog = items.size >= catalogPageSize
                            statusMessage = if (catalogItems.isEmpty()) {
                                "Conectado al servidor (sin pistas comunitarias aún)."
                            } else {
                                "Biblioteca actualizada: ${catalogItems.size} elemento(s) disponibles."
                            }
                        }.onFailure { err ->
                            statusMessage = "No se pudo consultar la biblioteca: ${BackendClient.formatNetworkError(err)}"
                        }
                        isLoadingServer = false
                    }
                }

                fun downloadCatalogTextScript(item: CatalogItem) {
                    if (downloadingVideoId != null) return
                    scope.launch {
                        downloadingVideoId = item.videoId
                        statusMessage = "Descargando guion ligero de '${item.title}'..."
                        val res = backendClient.downloadTextScriptPackage(serverUrl, item.videoId)
                        res.onSuccess { downloaded ->
                            packages = repository.listInstalledPackages()
                            statusMessage = "Guion '${downloaded.manifest.title}' descargado en el dispositivo. Tócalo para ver detalles y reproducir."
                        }.onFailure { err ->
                            val userMsg = (err as? UserFacingNetworkException)?.userMessage
                                ?: BackendClient.formatNetworkError(err)
                            val techMsg = (err as? UserFacingNetworkException)?.technicalDetail
                                ?: (err.message ?: err.toString())
                            statusMessage = "No se pudo descargar el guion: $userMsg"
                            lastErrorLog = techMsg
                            repository.saveLastErrorLog(techMsg)
                        }
                        downloadingVideoId = null
                    }
                }

                fun openInstalledPackageSafely(pkg: InstalledOverlayPackage) {
                    if (pkg.manifest.sourceType == "youtube") {
                        screen = ScreenState.Player(
                            youtubeVideoId = pkg.manifest.videoId,
                            overlayPackage = pkg,
                            preferredMode = pkg.manifest.mode,
                        )
                    } else if (pkg.manifest.sourceType == "local") {
                        val check = repository.checkLocalVideoAccess(pkg)
                        if (check.status == LocalVideoAccessStatus.OK && check.uri != null) {
                            screen = ScreenState.Player(
                                localVideoUri = check.uri,
                                overlayPackage = pkg,
                                preferredMode = pkg.manifest.mode,
                            )
                        } else {
                            pendingRecoveryPackage = pkg to check
                        }
                    } else {
                        // Guion comunitario de película/serie (reproducción TTS local)
                        screen = ScreenState.Player(
                            youtubeVideoId = null,
                            localVideoUri = null,
                            overlayPackage = pkg,
                            preferredMode = pkg.manifest.mode,
                        )
                    }
                }

                val importFolderLauncher = rememberLauncherForActivityResult(
                    contract = ActivityResultContracts.OpenDocumentTree(),
                ) { treeUri ->
                    if (treeUri != null) {
                        val res = repository.importFromTreeUri(treeUri)
                        res.onSuccess { imported ->
                            packages = repository.listInstalledPackages()
                            statusMessage = "Paquete '${imported.manifest.title}' importado correctamente."
                            val current = screen
                            if (current is ScreenState.Player) {
                                screen = current.copy(overlayPackage = imported)
                            }
                        }.onFailure { err ->
                            statusMessage = "Error al importar: ${err.message}"
                        }
                    }
                }

                val pickLocalVideoLauncher = rememberLauncherForActivityResult(
                    contract = ActivityResultContracts.OpenDocument(),
                ) { videoUri ->
                    if (videoUri != null) {
                        val persistOk = runCatching {
                            contentResolver.takePersistableUriPermission(
                                videoUri,
                                Intent.FLAG_GRANT_READ_URI_PERMISSION,
                            )
                            true
                        }.getOrDefault(false)
                        selectedLocalHasPersistablePerm = persistOk
                        selectedLocalVideoUri = videoUri
                        selectedLocalVideoName = DocumentFile.fromSingleUri(applicationContext, videoUri)?.name
                            ?: "video_local.mp4"
                        statusMessage = if (persistOk) {
                            "Video local seleccionado: $selectedLocalVideoName"
                        } else {
                            "Video local seleccionado: $selectedLocalVideoName. Aviso: este proveedor de archivos no permite conservar el permiso tras reiniciar; si se pierde el acceso, podrás usar 'Volver a vincular video'."
                        }
                    }
                }

                val relinkLocalVideoLauncher = rememberLauncherForActivityResult(
                    contract = ActivityResultContracts.OpenDocument(),
                ) { videoUri ->
                    val targetPkg = pendingRelinkTarget
                    pendingRelinkTarget = null
                    if (videoUri != null && targetPkg != null) {
                        val persistOk = runCatching {
                            contentResolver.takePersistableUriPermission(
                                videoUri,
                                Intent.FLAG_GRANT_READ_URI_PERMISSION,
                            )
                            true
                        }.getOrDefault(false)
                        val displayName = DocumentFile.fromSingleUri(applicationContext, videoUri)?.name
                            ?: targetPkg.manifest.title
                        val candidate = repository.inspectLocalVideoMetadata(
                            uri = videoUri,
                            displayNameFallback = displayName,
                            hasPersistablePermission = persistOk,
                        )
                        val expected = repository.loadLocalVideoLink(targetPkg.directory)
                        val validation = LocalVideoIdentityValidator.validateRelink(
                            expected = expected,
                            expectedManifestDurationSec = targetPkg.manifest.durationSec,
                            candidate = candidate,
                        )
                        if (validation.confidence == RelinkMatchConfidence.EXACT_MATCH) {
                            repository.saveLocalVideoLink(targetPkg.directory, candidate)
                            pendingRecoveryPackage = null
                            statusMessage = if (persistOk) {
                                "Video original vuelto a vincular correctamente sin reprocesar."
                            } else {
                                "Video vuelto a vincular (aviso: el proveedor no concedió permiso persistente)."
                            }
                            screen = ScreenState.Player(
                                localVideoUri = videoUri,
                                overlayPackage = targetPkg,
                                preferredMode = targetPkg.manifest.mode,
                            )
                        } else {
                            // Nunca vincular automáticamente si no hay coincidencia exacta; pedir decisión explícita
                            pendingRelinkConfirmation = targetPkg to validation
                        }
                    }
                }

                // Botón/gesto Atrás del teléfono: volver a Inicio de Sonora AD en lugar de salir al launcher
                BackHandler(enabled = screen != ScreenState.Home) {
                    readyPackageForPlayer = null
                    screen = ScreenState.Home
                }

                when (val s = screen) {
                    ScreenState.Onboarding -> OnboardingScreen(
                        initialAdVoice = adVoice,
                        initialMaleVoice = maleVoice,
                        initialFemaleVoice = femaleVoice,
                        initialExtraVoice = extraVoice,
                        initialExtendedAd = extendedAd,
                        initialApiKey = apiKey,
                        initialDailyTokenLimit = dailyTokenLimit,
                        onSkip = {
                            repository.saveOnboardingCompleted(true)
                            screen = ScreenState.Home
                        },
                        onComplete = { newAd, newMale, newFemale, newExtra, newExtendedAd, newKey, newLimit ->
                            repository.saveAdVoiceName(newAd)
                            repository.saveMaleVoiceName(newMale)
                            repository.saveFemaleVoiceName(newFemale)
                            repository.saveExtraVoiceName(newExtra)
                            repository.saveExtendedAdEnabled(newExtendedAd)
                            repository.saveFreeGeminiApiKey(newKey)
                            repository.saveDailyTokenLimit(newLimit)
                            repository.saveOnboardingCompleted(true)
                            adVoice = newAd
                            maleVoice = newMale
                            femaleVoice = newFemale
                            extraVoice = newExtra
                            extendedAd = newExtendedAd
                            apiKey = newKey
                            dailyTokenLimit = newLimit
                            statusMessage = "Configuración inicial de Sonora AD guardada."
                            screen = ScreenState.Home
                        },
                    )

                    ScreenState.Home -> HomeScreen(
                        packages = packages,
                        catalogItems = catalogItems,
                        isLoadingCatalog = isLoadingServer,
                        hasMoreCatalog = hasMoreCatalog,
                        downloadingVideoId = downloadingVideoId,
                        selectedLocalVideoUri = selectedLocalVideoUri,
                        selectedLocalVideoName = selectedLocalVideoName,
                        statusMessage = statusMessage,
                        initialServerUrl = serverUrl,
                        initialApiKey = apiKey,
                        initialDailyTokenLimit = dailyTokenLimit,
                        initialAdVoice = adVoice,
                        initialMaleVoice = maleVoice,
                        initialFemaleVoice = femaleVoice,
                        initialExtraVoice = extraVoice,
                        initialTtsSpeed = ttsSpeed,
                        initialAutoReadSummary = autoReadSummary,
                        lastErrorLog = lastErrorLog,
                        availableUpdate = availableUpdate,
                        onOpenUpdateDownload = { url ->
                            runCatching {
                                startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
                            }
                        },
                        onProcessYouTube = { videoId, mode ->
                            val existingMatch = ExistingContentDetector.detectForYouTubeOrCatalog(
                                videoId = videoId,
                                installedPackages = packages,
                            )
                            if (existingMatch.kind != ExistingMatchKind.NONE && existingMatch.matchedPackage != null) {
                                pendingExistingYouTube = Triple(videoId, mode, existingMatch)
                            } else {
                                loadingPercent = 0
                                loadingMessage = "Preparando enlace..."
                                loadingLiveSummary = ""
                                loadingError = null
                                screen = ScreenState.LoadingYouTube(youtubeVideoId = videoId, mode = mode)
                            }
                        },
                        onPickLocalVideo = { pickLocalVideoLauncher.launch(arrayOf("video/*")) },
                        onProcessLocalVideo = { videoUri, displayName, mode ->
                            val candidate = repository.inspectLocalVideoMetadata(
                                uri = videoUri,
                                displayNameFallback = displayName,
                                hasPersistablePermission = selectedLocalHasPersistablePerm,
                            )
                            val localPairs = packages
                                .filter { it.manifest.sourceType == "local" }
                                .map { it to repository.loadLocalVideoLink(it.directory) }
                            val existingMatch = ExistingContentDetector.detectForLocalVideo(
                                candidate = candidate,
                                installedLocalPairs = localPairs,
                            )
                            if (existingMatch.kind != ExistingMatchKind.NONE && existingMatch.matchedPackage != null) {
                                pendingExistingLocal = Triple(videoUri, displayName to mode, existingMatch)
                            } else {
                                loadingPercent = 0
                                loadingMessage = "Preparando video local..."
                                loadingLiveSummary = ""
                                loadingError = null
                                screen = ScreenState.LoadingLocal(
                                    localVideoUri = videoUri,
                                    displayName = displayName,
                                    mode = mode,
                                )
                            }
                        },
                        onPlayLocalVideoDirect = { videoUri ->
                            screen = ScreenState.Player(localVideoUri = videoUri)
                        },
                        onImportOverlayFolder = { importFolderLauncher.launch(null) },
                        onRefreshCatalog = { refreshCatalogFromServer(reset = true) },
                        onLoadMoreCatalog = { refreshCatalogFromServer(reset = false) },
                        onDownloadCatalogScript = { item -> downloadCatalogTextScript(item) },
                        onOpenPackage = { pkg -> openInstalledPackageSafely(pkg) },
                        onDeletePackage = { pkg ->
                            repository.deletePackage(pkg)
                            packages = repository.listInstalledPackages()
                            statusMessage = "Paquete '${pkg.manifest.title}' eliminado (video original conservado)."
                        },
                        onUnlinkLocalVideo = { pkg ->
                            repository.unlinkLocalVideo(pkg.directory)
                            statusMessage = "Video desvinculado de '${pkg.manifest.title}'. El guion y los audios siguen guardados."
                        },
                        onRelinkLocalVideo = { pkg ->
                            pendingRelinkTarget = pkg
                            relinkLocalVideoLauncher.launch(arrayOf("video/*"))
                        },
                        canDeleteOriginalVideo = { pkg ->
                            val saved = repository.loadLocalVideoLink(pkg.directory)
                            val uri = saved?.let { runCatching { Uri.parse(it.uriString) }.getOrNull() }
                            uri != null && repository.canDeleteOriginalVideo(uri)
                        },
                        onDeleteOriginalVideo = { pkg ->
                            val saved = repository.loadLocalVideoLink(pkg.directory)
                            val uri = saved?.let { runCatching { Uri.parse(it.uriString) }.getOrNull() }
                            val deleted = uri != null && repository.deleteOriginalVideo(uri)
                            if (deleted) {
                                repository.unlinkLocalVideo(pkg.directory)
                                statusMessage = "Video original eliminado. El guion y los audios generados permanecen guardados."
                            } else {
                                statusMessage = "Android no permitió eliminar el video original desde esta ubicación."
                            }
                        },
                        onOpenOnboarding = {
                            screen = ScreenState.Onboarding
                        },
                        onSaveApiSettings = { newServerUrl, newKey, newLimit, newAdV, newMaleV, newFemaleV, newExtraV, newSpeed, newAutoRead ->
                            repository.saveServerUrl(newServerUrl)
                            repository.saveFreeGeminiApiKey(newKey)
                            repository.saveDailyTokenLimit(newLimit)
                            repository.saveAdVoiceName(newAdV)
                            repository.saveMaleVoiceName(newMaleV)
                            repository.saveFemaleVoiceName(newFemaleV)
                            repository.saveExtraVoiceName(newExtraV)
                            repository.saveTtsBaseSpeed(newSpeed)
                            repository.saveAutoReadSummaryOnLoad(newAutoRead)
                            serverUrl = repository.getServerUrl()
                            apiKey = newKey
                            dailyTokenLimit = newLimit
                            adVoice = newAdV
                            maleVoice = newMaleV
                            femaleVoice = newFemaleV
                            extraVoice = newExtraV
                            ttsSpeed = newSpeed
                            autoReadSummary = newAutoRead
                            statusMessage = "Ajustes de Sonora AD guardados."
                        },
                    )

                    is ScreenState.Search -> SearchResultsScreen(
                        initialQuery = s.initialQuery,
                        downloadedPackages = packages,
                        catalogItems = catalogItems,
                        isLoadingServer = isLoadingServer,
                        statusMessage = statusMessage,
                        onBack = { screen = ScreenState.Home },
                        onRefreshServer = { refreshCatalogFromServer() },
                        onSelectResult = { result ->
                            if (result.localPackage != null) {
                                val ytId = if (result.sourceType == "youtube") result.videoId else null
                                screen = ScreenState.Player(
                                    youtubeVideoId = ytId,
                                    overlayPackage = result.localPackage,
                                    preferredMode = result.localPackage.manifest.mode,
                                )
                            } else if (result.sourceType == "youtube") {
                                loadingPercent = 0
                                loadingMessage = "Descargando desde biblioteca comunitaria..."
                                loadingError = null
                                screen = ScreenState.LoadingYouTube(
                                    youtubeVideoId = result.videoId,
                                    mode = result.catalogItem?.mode ?: "both",
                                )
                            } else {
                                statusMessage = "Este paquete local requiere seleccionar su video en tu dispositivo."
                                screen = ScreenState.Home
                            }
                        },
                    )

                    is ScreenState.LoadingYouTube -> {
                        LaunchedEffect(s.youtubeVideoId, s.mode, s.attempt) {
                            loadingError = null
                            readyPackageForPlayer = null
                            loadingPercent = 5
                            loadingMessage = "Revisando descargas guardadas..."

                            val existing = repository.findByVideoId(s.youtubeVideoId)
                            if (existing != null) {
                                loadingPercent = 100
                                loadingLiveSummary = existing.manifest.summary
                                readyPackageForPlayer = existing
                                return@LaunchedEffect
                            }

                            val res = backendClient.requestOrFetchYouTubePackage(
                                baseUrl = serverUrl,
                                videoId = s.youtubeVideoId,
                                mode = s.mode,
                                optionalFreeApiKey = apiKey,
                                onJobCreated = { jobId -> activeRemoteJobId = jobId },
                                onProgress = { pct, msg, liveSum ->
                                    loadingPercent = pct
                                    loadingMessage = msg
                                    if (liveSum.isNotBlank()) loadingLiveSummary = liveSum
                                },
                            )
                            activeRemoteJobId = null
                            res.onSuccess { downloaded ->
                                packages = repository.listInstalledPackages()
                                loadingPercent = 100
                                if (downloaded.manifest.summary.isNotBlank()) {
                                    loadingLiveSummary = downloaded.manifest.summary
                                }
                                sendVideoReadyNotification(downloaded.manifest.title)
                                readyPackageForPlayer = downloaded
                            }.onFailure { err ->
                                val userMsg = (err as? UserFacingNetworkException)?.userMessage
                                    ?: BackendClient.formatNetworkError(err)
                                val techMsg = (err as? UserFacingNetworkException)?.technicalDetail
                                    ?: (err.message ?: err.toString())
                                loadingError = userMsg
                                lastErrorLog = techMsg
                                repository.saveLastErrorLog(techMsg)
                            }
                        }

                        LoadingScreen(
                            videoId = s.youtubeVideoId,
                            progressPercent = loadingPercent,
                            liveSummary = loadingLiveSummary,
                            isDownloadReady = readyPackageForPlayer != null,
                            autoReadSummary = autoReadSummary,
                            adVoiceName = adVoice,
                            ttsBaseSpeed = ttsSpeed,
                            errorMessage = loadingError,
                            onReadyToOpenPlayer = {
                                val pkg = readyPackageForPlayer
                                readyPackageForPlayer = null
                                screen = ScreenState.Player(
                                    youtubeVideoId = s.youtubeVideoId,
                                    overlayPackage = pkg,
                                    preferredMode = s.mode,
                                )
                            },
                            onCancel = {
                                val jobToCancel = activeRemoteJobId
                                activeRemoteJobId = null
                                if (!jobToCancel.isNullOrBlank()) {
                                    scope.launch { backendClient.cancelRemoteJob(serverUrl, jobToCancel) }
                                }
                                readyPackageForPlayer = null
                                screen = ScreenState.Home
                            },
                            onRetry = { screen = s.copy(attempt = s.attempt + 1) },
                            onOpenOriginalAnyway = {
                                readyPackageForPlayer = null
                                screen = ScreenState.Player(
                                    youtubeVideoId = s.youtubeVideoId,
                                    overlayPackage = null,
                                    preferredMode = s.mode,
                                )
                            },
                        )
                    }

                    is ScreenState.LoadingLocal -> {
                        LaunchedEffect(s.localVideoUri, s.mode, s.attempt) {
                            loadingError = null
                            readyPackageForPlayer = null
                            loadingPercent = 5
                            loadingMessage = "Preparando video local..."
                            loadingLiveSummary = ""

                            val res = backendClient.uploadLocalVideoAndGenerate(
                                context = applicationContext,
                                baseUrl = serverUrl,
                                videoUri = s.localVideoUri,
                                displayName = s.displayName,
                                mode = s.mode,
                                optionalFreeApiKey = apiKey,
                                onJobCreated = { jobId -> activeRemoteJobId = jobId },
                                onProgress = { pct, msg, liveSum ->
                                    loadingPercent = pct
                                    loadingMessage = msg
                                    if (liveSum.isNotBlank()) loadingLiveSummary = liveSum
                                },
                            )
                            activeRemoteJobId = null
                            res.onSuccess { downloaded ->
                                val linkMeta = repository.inspectLocalVideoMetadata(
                                    uri = s.localVideoUri,
                                    displayNameFallback = s.displayName,
                                    hasPersistablePermission = selectedLocalHasPersistablePerm,
                                )
                                repository.saveLocalVideoLink(downloaded.directory, linkMeta)
                                packages = repository.listInstalledPackages()
                                loadingPercent = 100
                                if (downloaded.manifest.summary.isNotBlank()) {
                                    loadingLiveSummary = downloaded.manifest.summary
                                }
                                sendVideoReadyNotification(downloaded.manifest.title)
                                readyPackageForPlayer = downloaded
                            }.onFailure { err ->
                                val userMsg = (err as? UserFacingNetworkException)?.userMessage
                                    ?: BackendClient.formatNetworkError(err)
                                val techMsg = (err as? UserFacingNetworkException)?.technicalDetail
                                    ?: (err.message ?: err.toString())
                                loadingError = userMsg
                                lastErrorLog = techMsg
                                repository.saveLastErrorLog(techMsg)
                            }
                        }

                        LoadingScreen(
                            videoId = s.displayName,
                            progressPercent = loadingPercent,
                            liveSummary = loadingLiveSummary,
                            isDownloadReady = readyPackageForPlayer != null,
                            autoReadSummary = autoReadSummary,
                            adVoiceName = adVoice,
                            ttsBaseSpeed = ttsSpeed,
                            errorMessage = loadingError,
                            onReadyToOpenPlayer = {
                                val pkg = readyPackageForPlayer
                                readyPackageForPlayer = null
                                screen = ScreenState.Player(
                                    localVideoUri = s.localVideoUri,
                                    overlayPackage = pkg,
                                    preferredMode = s.mode,
                                )
                            },
                            onCancel = {
                                val jobToCancel = activeRemoteJobId
                                activeRemoteJobId = null
                                if (!jobToCancel.isNullOrBlank()) {
                                    scope.launch { backendClient.cancelRemoteJob(serverUrl, jobToCancel) }
                                }
                                readyPackageForPlayer = null
                                screen = ScreenState.Home
                            },
                            onRetry = { screen = s.copy(attempt = s.attempt + 1) },
                            onOpenOriginalAnyway = {
                                readyPackageForPlayer = null
                                screen = ScreenState.Player(
                                    localVideoUri = s.localVideoUri,
                                    overlayPackage = null,
                                    preferredMode = s.mode,
                                )
                            },
                        )
                    }

                    is ScreenState.Player -> {
                        val posKey = s.overlayPackage?.manifest?.videoId
                            ?: s.youtubeVideoId
                            ?: s.localVideoUri?.toString().orEmpty()
                        PlayerScreen(
                            youtubeVideoId = s.youtubeVideoId,
                            localVideoUri = s.localVideoUri,
                            overlayPackage = s.overlayPackage,
                            preferredMode = s.preferredMode,
                            initialPositionSec = repository.getSavedPositionSec(posKey),
                            adVoiceName = adVoice,
                            maleVoiceName = maleVoice,
                            femaleVoiceName = femaleVoice,
                            extraVoiceName = extraVoice,
                            ttsBaseSpeed = ttsSpeed,
                            initialExtendedAd = repository.isPackageExtendedAdEnabled(posKey),
                            isFetchingFromServer = isLoadingServer,
                            serverProgressMessage = null,
                            onSavePosition = { sec -> repository.savePositionSec(posKey, sec) },
                            onToggleExtendedAd = { enabled ->
                                repository.savePackageExtendedAdEnabled(posKey, enabled)
                            },
                            onBack = { screen = ScreenState.Home },
                            onAttachOverlayFolder = { importFolderLauncher.launch(null) },
                            onFetchOrGenerateFromServer = { videoId, mode ->
                                loadingPercent = 0
                                loadingMessage = "Iniciando descarga..."
                                loadingError = null
                                screen = ScreenState.LoadingYouTube(youtubeVideoId = videoId, mode = mode)
                            },
                            onRelinkLocalVideo = if (s.overlayPackage?.manifest?.sourceType == "local") {
                                {
                                    pendingRelinkTarget = s.overlayPackage
                                    relinkLocalVideoLauncher.launch(arrayOf("video/*"))
                                }
                            } else {
                                null
                            },
                        )
                    }
                }

                // Diálogo de confirmación cuando un enlace de YouTube ya tiene AD/Doblaje descargado
                pendingExistingYouTube?.let { (videoId, requestedMode, match) ->
                    val matchedPkg = match.matchedPackage
                    AlertDialog(
                        onDismissRequest = { pendingExistingYouTube = null },
                        title = {
                            Text(
                                text = "Contenido ya disponible",
                                modifier = Modifier.semantics { heading() },
                            )
                        },
                        text = {
                            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                                Text(text = match.messageEs)
                                if (matchedPkg != null) {
                                    Text(text = "Título: ${matchedPkg.manifest.title}")
                                    if (matchedPkg.manifest.summary.isNotBlank()) {
                                        Text(text = matchedPkg.manifest.summary.take(180))
                                    }
                                }
                                OutlinedButton(
                                    onClick = {
                                        pendingExistingYouTube = null
                                        loadingPercent = 0
                                        loadingMessage = "Preparando enlace..."
                                        loadingLiveSummary = ""
                                        loadingError = null
                                        screen = ScreenState.LoadingYouTube(youtubeVideoId = videoId, mode = requestedMode)
                                    },
                                    modifier = Modifier.fillMaxWidth(),
                                ) {
                                    Text("Procesar de todos modos")
                                }
                            }
                        },
                        confirmButton = {
                            if (matchedPkg != null) {
                                Button(
                                    onClick = {
                                        pendingExistingYouTube = null
                                        openInstalledPackageSafely(matchedPkg)
                                    },
                                ) {
                                    Text("Reproducir")
                                }
                            }
                        },
                        dismissButton = {
                            TextButton(onClick = { pendingExistingYouTube = null }) {
                                Text("Cancelar")
                            }
                        },
                    )
                }

                // Diálogo de confirmación cuando un video local ya tiene AD/Doblaje descargado
                pendingExistingLocal?.let { (videoUri, nameAndMode, match) ->
                    val (displayName, requestedMode) = nameAndMode
                    val matchedPkg = match.matchedPackage
                    AlertDialog(
                        onDismissRequest = { pendingExistingLocal = null },
                        title = {
                            Text(
                                text = "Contenido local ya disponible",
                                modifier = Modifier.semantics { heading() },
                            )
                        },
                        text = {
                            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                                Text(text = match.messageEs)
                                if (matchedPkg != null) {
                                    Text(text = "Paquete guardado: ${matchedPkg.manifest.title}")
                                }
                                OutlinedButton(
                                    onClick = {
                                        pendingExistingLocal = null
                                        loadingPercent = 0
                                        loadingMessage = "Preparando video local..."
                                        loadingLiveSummary = ""
                                        loadingError = null
                                        screen = ScreenState.LoadingLocal(
                                            localVideoUri = videoUri,
                                            displayName = displayName,
                                            mode = requestedMode,
                                        )
                                    },
                                    modifier = Modifier.fillMaxWidth(),
                                ) {
                                    Text("Procesar nuevamente")
                                }
                            }
                        },
                        confirmButton = {
                            if (matchedPkg != null) {
                                Button(
                                    onClick = {
                                        pendingExistingLocal = null
                                        screen = ScreenState.Player(
                                            localVideoUri = videoUri,
                                            overlayPackage = matchedPkg,
                                            preferredMode = matchedPkg.manifest.mode,
                                        )
                                    },
                                ) {
                                    Text("Reproducir")
                                }
                            }
                        },
                        dismissButton = {
                            TextButton(onClick = { pendingExistingLocal = null }) {
                                Text("Cancelar")
                            }
                        },
                    )
                }

                // Diálogo accesible de recuperación cuando falta el video local antes de reproducir
                pendingRecoveryPackage?.let { (pkg, check) ->
                    val canPlayAudioOnly = pkg.manifest.segments.isNotEmpty() || pkg.manifest.tracks.isNotEmpty()
                    AlertDialog(
                        onDismissRequest = { pendingRecoveryPackage = null },
                        title = {
                            Text(
                                text = "Video original no disponible",
                                modifier = Modifier.semantics { heading() },
                            )
                        },
                        text = {
                            Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                                Text(text = check.userMessage)
                                if (canPlayAudioOnly) {
                                    OutlinedButton(
                                        onClick = {
                                            pendingRecoveryPackage = null
                                            screen = ScreenState.Player(
                                                localVideoUri = null,
                                                overlayPackage = pkg,
                                                preferredMode = pkg.manifest.mode,
                                            )
                                        },
                                        modifier = Modifier.fillMaxWidth(),
                                    ) {
                                        Text("Reproducir solo audio / guion")
                                    }
                                }
                            }
                        },
                        confirmButton = {
                            Button(
                                onClick = {
                                    pendingRecoveryPackage = null
                                    pendingRelinkTarget = pkg
                                    relinkLocalVideoLauncher.launch(arrayOf("video/*"))
                                },
                            ) {
                                Text("Volver a vincular video")
                            }
                        },
                        dismissButton = {
                            TextButton(onClick = { pendingRecoveryPackage = null }) {
                                Text("Cancelar")
                            }
                        },
                    )
                }

                // Diálogo explícito cuando el archivo elegido para re-vincular no coincide con certeza
                pendingRelinkConfirmation?.let { (pkg, validation) ->
                    val isMismatch = validation.confidence == RelinkMatchConfidence.MISMATCH
                    AlertDialog(
                        onDismissRequest = { pendingRelinkConfirmation = null },
                        title = {
                            Text(
                                text = if (isMismatch) "El archivo no coincide con el video procesado" else "Confirmar vinculación de video",
                                modifier = Modifier.semantics { heading() },
                            )
                        },
                        text = {
                            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                                Text(text = validation.reason)
                                Text(
                                    text = if (isMismatch) {
                                        "Sonora AD no vinculó este archivo automáticamente para evitar desincronización. Selecciona el video original correcto."
                                    } else {
                                        "Si confirmas, se vinculará este archivo y se conservarán el guion y los audios sin volver a procesar con Gemini."
                                    },
                                )
                            }
                        },
                        confirmButton = {
                            if (isMismatch) {
                                Button(
                                    onClick = {
                                        pendingRelinkConfirmation = null
                                        pendingRelinkTarget = pkg
                                        relinkLocalVideoLauncher.launch(arrayOf("video/*"))
                                    },
                                ) {
                                    Text("Elegir otro video")
                                }
                            } else {
                                Button(
                                    onClick = {
                                        pendingRelinkConfirmation = null
                                        pendingRecoveryPackage = null
                                        repository.saveLocalVideoLink(pkg.directory, validation.candidate)
                                        statusMessage = "Video vinculado manualmente sin reprocesar."
                                        screen = ScreenState.Player(
                                            localVideoUri = Uri.parse(validation.candidate.uriString),
                                            overlayPackage = pkg,
                                            preferredMode = pkg.manifest.mode,
                                        )
                                    },
                                ) {
                                    Text("Sí, vincular este video")
                                }
                            }
                        },
                        dismissButton = {
                            TextButton(onClick = { pendingRelinkConfirmation = null }) {
                                Text("Cancelar")
                            }
                        },
                    )
                }
            }
        }
    }

    private fun ensureNotificationChannel() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        val channel = NotificationChannel(
            READY_CHANNEL_ID,
            "Videos listos para reproducir",
            NotificationManager.IMPORTANCE_HIGH,
        ).apply {
            description = "Avisa cuando la audiodescripción o doblaje terminó de prepararse."
        }
        nm.createNotificationChannel(channel)
    }

    private fun sendVideoReadyNotification(title: String) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
            != PackageManager.PERMISSION_GRANTED
        ) {
            return
        }
        val tapIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pendingIntent = PendingIntent.getActivity(
            this,
            0,
            tapIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val notification = NotificationCompat.Builder(this, READY_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_launcher_foreground)
            .setContentTitle("Sonora AD: Video listo")
            .setContentText("Ya puedes reproducir \"$title\"")
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(pendingIntent)
            .build()
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        nm.notify(READY_NOTIFICATION_ID, notification)
    }

    private fun sendUpdateAvailableNotification(update: AppUpdateInfo) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
            != PackageManager.PERMISSION_GRANTED
        ) {
            return
        }
        val dlIntent = Intent(Intent.ACTION_VIEW, Uri.parse(update.apkDownloadUrl)).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK
        }
        val pendingIntent = PendingIntent.getActivity(
            this,
            1,
            dlIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val notification = NotificationCompat.Builder(this, READY_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_launcher_foreground)
            .setContentTitle("Actualización disponible: Sonora AD v${update.latestVersion}")
            .setContentText("Toca aquí para descargar el nuevo APK.")
            .setPriority(NotificationCompat.PRIORITY_DEFAULT)
            .setAutoCancel(true)
            .setContentIntent(pendingIntent)
            .build()
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        nm.notify(UPDATE_NOTIFICATION_ID, notification)
    }

    private fun extractSharedYouTubeId(intent: Intent?): String? {
        if (intent?.action != Intent.ACTION_SEND || intent.type != "text/plain") return null
        val sharedText = intent.getStringExtra(Intent.EXTRA_TEXT) ?: return null
        return YouTubeUrlParser.extractVideoId(sharedText)
    }
}
