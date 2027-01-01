package com.animedubad.player.ui

import android.net.Uri
import android.speech.tts.TextToSpeech
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.CloudDownload
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material.icons.filled.Download
import androidx.compose.material.icons.filled.Folder
import androidx.compose.material.icons.filled.FolderOpen
import androidx.compose.material.icons.filled.Headphones
import androidx.compose.material.icons.filled.Link
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Search
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.VideoFile
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.role
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.animedubad.player.R
import com.animedubad.player.data.ActivityStatusFormatter
import com.animedubad.player.data.AppUpdateInfo
import com.animedubad.player.data.CatalogItem
import com.animedubad.player.data.ExistingContentDetector
import com.animedubad.player.data.ExistingCoverage
import com.animedubad.player.data.InstalledOverlayPackage
import com.animedubad.player.data.LibraryItemStatus
import com.animedubad.player.data.LibraryPresentationFormatter
import com.animedubad.player.data.YouTubeUrlParser
import com.animedubad.player.player.DeviceVoiceOption
import com.animedubad.player.player.loadInstalledSpanishVoices
import com.animedubad.player.ui.theme.BgDeepNight
import com.animedubad.player.ui.theme.BorderSubtle
import com.animedubad.player.ui.theme.LavenderPrimary
import com.animedubad.player.ui.theme.OnLavenderDark
import com.animedubad.player.ui.theme.SurfaceCard
import com.animedubad.player.ui.theme.SurfaceCardElevated
import com.animedubad.player.ui.theme.TextPrimary
import com.animedubad.player.ui.theme.TextSecondary
import com.animedubad.player.ui.theme.VioletAccent
import com.animedubad.player.ui.theme.YouTubeRed
import java.util.Locale

private enum class LibraryFilter(val labelEs: String) {
    ALL("Todos"),
    MOVIES("Películas"),
    SERIES("Series"),
    YOUTUBE("YouTube"),
    DOWNLOADED("Descargados"),
}

private data class LibraryEntryUi(
    val videoId: String,
    val title: String,
    val mediaType: String,
    val sourceType: String,
    val season: Int?,
    val episode: Int?,
    val year: Int?,
    val language: String,
    val edition: String?,
    val mode: String,
    val durationSec: Double,
    val status: LibraryItemStatus,
    val localPackage: InstalledOverlayPackage?,
    val catalogItem: CatalogItem?,
) {
    fun coverage(): ExistingCoverage {
        val pkg = localPackage
        if (pkg != null) {
            return ExistingContentDetector.coverageOf(pkg.manifest)
        }
        return when (mode.lowercase()) {
            "ad" -> ExistingCoverage.AD_ONLY
            "dub" -> ExistingCoverage.DUB_ONLY
            else -> ExistingCoverage.AD_AND_DUB
        }
    }

    fun metadataLine(): String = LibraryPresentationFormatter.metadataLine(
        mediaType = mediaType,
        sourceType = sourceType,
        season = season,
        episode = episode,
        language = language,
        edition = edition,
    )

    fun availabilityLine(isDownloading: Boolean = false): String = LibraryPresentationFormatter.availabilitySummary(
        status = if (isDownloading) LibraryItemStatus.PENDING_DOWNLOAD else status,
        coverage = coverage(),
    )
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun HomeScreen(
    packages: List<InstalledOverlayPackage>,
    catalogItems: List<CatalogItem>,
    isLoadingCatalog: Boolean,
    hasMoreCatalog: Boolean,
    downloadingVideoId: String?,
    selectedLocalVideoUri: Uri?,
    selectedLocalVideoName: String?,
    statusMessage: String?,
    initialServerUrl: String,
    initialApiKey: String,
    initialDailyTokenLimit: Long,
    initialAdVoice: String,
    initialMaleVoice: String,
    initialFemaleVoice: String,
    initialExtraVoice: String,
    initialTtsSpeed: Float,
    initialAutoReadSummary: Boolean,
    lastErrorLog: String,
    availableUpdate: AppUpdateInfo? = null,
    acousticIndexIds: Set<String> = emptySet(),
    onOpenUpdateDownload: (String) -> Unit = {},
    onProcessYouTube: (videoId: String, mode: String) -> Unit,
    onPickLocalVideo: () -> Unit,
    onProcessLocalVideo: (videoUri: Uri, displayName: String, mode: String) -> Unit,
    onPlayLocalVideoDirect: (videoUri: Uri) -> Unit,
    onImportOverlayFolder: () -> Unit,
    onRefreshCatalog: () -> Unit,
    onLoadMoreCatalog: () -> Unit,
    onDownloadCatalogScript: (CatalogItem) -> Unit,
    onOpenPackage: (InstalledOverlayPackage) -> Unit,
    onOpenExternalSync: (InstalledOverlayPackage?) -> Unit = {},
    onDeletePackage: (InstalledOverlayPackage) -> Unit,
    onUnlinkLocalVideo: (InstalledOverlayPackage) -> Unit = {},
    onRelinkLocalVideo: (InstalledOverlayPackage) -> Unit = {},
    canDeleteOriginalVideo: (InstalledOverlayPackage) -> Boolean = { false },
    onDeleteOriginalVideo: (InstalledOverlayPackage) -> Unit = {},
    onOpenOnboarding: () -> Unit = {},
    onSaveApiSettings: (
        serverUrl: String,
        apiKey: String,
        dailyTokenLimit: Long,
        adVoice: String,
        maleVoice: String,
        femaleVoice: String,
        extraVoice: String,
        ttsSpeed: Float,
        autoReadSummary: Boolean,
    ) -> Unit,
) {
    // Exactamente 3 pestañas principales: 0 = URL, 1 = Local, 2 = Búsqueda/descargas
    var selectedTab by remember { mutableIntStateOf(0) }
    var urlInput by remember { mutableStateOf("") }
    var urlError by remember { mutableStateOf<String?>(null) }
    var searchQuery by remember { mutableStateOf("") }
    var selectedFilter by remember { mutableStateOf(LibraryFilter.ALL) }
    var catalogLoadedOnce by remember { mutableStateOf(false) }

    var showApiDialog by remember { mutableStateOf(false) }
    var showSettingsPrompt by remember { mutableStateOf(false) }
    var selectedEntryForDetail by remember { mutableStateOf<LibraryEntryUi?>(null) }
    var packagePendingDeleteMenu by remember { mutableStateOf<InstalledOverlayPackage?>(null) }
    var packagePendingOriginalDelete by remember { mutableStateOf<InstalledOverlayPackage?>(null) }

    LaunchedEffect(selectedTab) {
        if (selectedTab == 2 && !catalogLoadedOnce && catalogItems.isEmpty() && !isLoadingCatalog) {
            catalogLoadedOnce = true
            onRefreshCatalog()
        }
    }

    val combinedEntries = remember(packages, catalogItems, downloadingVideoId, searchQuery, selectedFilter) {
        val byId = linkedMapOf<String, LibraryEntryUi>()
        packages.forEach { pkg ->
            val m = pkg.manifest
            val inferredMedia = m.mediaType?.takeIf { it.isNotBlank() }
                ?: if (m.sourceType == "local") "local" else "youtube"
            byId[m.videoId] = LibraryEntryUi(
                videoId = m.videoId,
                title = m.title,
                mediaType = inferredMedia,
                sourceType = m.sourceType,
                season = m.season,
                episode = m.episode,
                year = m.year,
                language = m.language,
                edition = m.edition,
                mode = m.mode,
                durationSec = m.durationSec,
                status = LibraryItemStatus.DOWNLOADED,
                localPackage = pkg,
                catalogItem = null,
            )
        }
        catalogItems.forEach { item ->
            val existing = byId[item.videoId]
            val isDownloading = downloadingVideoId == item.videoId
            if (existing != null) {
                byId[item.videoId] = existing.copy(
                    mediaType = item.resolvedMediaType,
                    season = existing.season ?: item.season,
                    episode = existing.episode ?: item.episode,
                    year = existing.year ?: item.year,
                    edition = existing.edition ?: item.edition,
                    catalogItem = item,
                )
            } else {
                byId[item.videoId] = LibraryEntryUi(
                    videoId = item.videoId,
                    title = item.title,
                    mediaType = item.resolvedMediaType,
                    sourceType = item.sourceType,
                    season = item.season,
                    episode = item.episode,
                    year = item.year,
                    language = item.language,
                    edition = item.edition,
                    mode = item.mode,
                    durationSec = item.durationSec,
                    status = if (isDownloading) LibraryItemStatus.PENDING_DOWNLOAD else LibraryItemStatus.AVAILABLE_IN_LIBRARY,
                    localPackage = null,
                    catalogItem = item,
                )
            }
        }
        val q = searchQuery.trim().lowercase()
        byId.values.filter { entry ->
            val matchesFilter = when (selectedFilter) {
                LibraryFilter.ALL -> true
                LibraryFilter.MOVIES -> entry.mediaType.equals("movie", ignoreCase = true)
                LibraryFilter.SERIES -> entry.mediaType.equals("series", ignoreCase = true)
                LibraryFilter.YOUTUBE -> entry.sourceType.equals("youtube", ignoreCase = true)
                LibraryFilter.DOWNLOADED -> entry.status == LibraryItemStatus.DOWNLOADED
            }
            val matchesQuery = q.isEmpty() ||
                entry.title.lowercase().contains(q) ||
                entry.videoId.lowercase().contains(q) ||
                entry.edition.orEmpty().lowercase().contains(q)
            matchesFilter && matchesQuery
        }
    }

    Scaffold(
        containerColor = BgDeepNight,
    ) { innerPadding ->
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(innerPadding)
                .padding(horizontal = 16.dp),
            verticalArrangement = Arrangement.spacedBy(14.dp),
        ) {
            // 1. Encabezado limpio
            item {
                Spacer(Modifier.height(8.dp))
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween,
                ) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Surface(
                            shape = RoundedCornerShape(14.dp),
                            color = BgDeepNight,
                            border = BorderStroke(1.dp, BorderSubtle),
                            modifier = Modifier.size(50.dp),
                        ) {
                            Image(
                                painter = painterResource(id = R.drawable.ic_launcher_foreground),
                                contentDescription = null,
                                modifier = Modifier.fillMaxSize(),
                            )
                        }
                        Spacer(Modifier.width(12.dp))
                        Column {
                            SonorAdWordmark(
                                fontSize = 26.sp,
                                isHeading = true,
                            )
                            Text(
                                text = "Tu video, narrado para ti",
                                style = MaterialTheme.typography.bodySmall,
                                color = TextSecondary,
                            )
                        }
                    }

                    Surface(
                        onClick = { showSettingsPrompt = true },
                        shape = RoundedCornerShape(14.dp),
                        color = SurfaceCardElevated,
                        border = BorderStroke(1.dp, BorderSubtle),
                        modifier = Modifier
                            .size(48.dp)
                            .clearAndSetSemantics {
                                role = Role.Button
                                contentDescription = "Ajustes y configuración"
                            },
                    ) {
                        Box(contentAlignment = Alignment.Center) {
                            Icon(
                                imageVector = Icons.Default.Settings,
                                contentDescription = null,
                                tint = LavenderPrimary,
                            )
                        }
                    }
                }
            }

            if (availableUpdate != null) {
                item {
                    Card(
                        shape = RoundedCornerShape(20.dp),
                        colors = CardDefaults.cardColors(containerColor = SurfaceCardElevated),
                        border = BorderStroke(1.dp, LavenderPrimary),
                        modifier = Modifier
                            .fillMaxWidth()
                            .semantics { liveRegion = LiveRegionMode.Polite },
                    ) {
                        Column(
                            modifier = Modifier.padding(14.dp),
                            verticalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            Text(
                                text = "Nueva actualización disponible (v${availableUpdate.latestVersion})",
                                style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.Bold),
                                color = LavenderPrimary,
                            )
                            if (availableUpdate.releaseNotes.isNotBlank()) {
                                Text(
                                    text = availableUpdate.releaseNotes,
                                    style = MaterialTheme.typography.bodySmall,
                                    color = TextSecondary,
                                    maxLines = 3,
                                    overflow = TextOverflow.Ellipsis,
                                )
                            }
                            Button(
                                onClick = { onOpenUpdateDownload(availableUpdate.apkDownloadUrl) },
                                shape = RoundedCornerShape(22.dp),
                                colors = ButtonDefaults.buttonColors(
                                    containerColor = LavenderPrimary,
                                    contentColor = OnLavenderDark,
                                ),
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .height(48.dp),
                            ) {
                                Icon(Icons.Default.Download, contentDescription = null)
                                Spacer(Modifier.width(8.dp))
                                Text("Descargar actualización (APK)", fontWeight = FontWeight.SemiBold)
                            }
                        }
                    }
                }
            }

            if (!statusMessage.isNullOrBlank()) {
                item {
                    // Indicador informativo no interactivo ("Actividad reciente") — sin rol Button ni acción de clic
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(vertical = 2.dp)
                            .semantics(mergeDescendants = true) {
                                liveRegion = LiveRegionMode.Polite
                            },
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Box(
                            modifier = Modifier
                                .width(3.dp)
                                .height(38.dp)
                                .clip(RoundedCornerShape(2.dp))
                                .background(LavenderPrimary),
                        )
                        Spacer(Modifier.width(10.dp))
                        Column(
                            modifier = Modifier.weight(1f),
                            verticalArrangement = Arrangement.spacedBy(2.dp),
                        ) {
                            Text(
                                text = ActivityStatusFormatter.HEADER_LABEL,
                                style = MaterialTheme.typography.labelMedium.copy(fontWeight = FontWeight.SemiBold),
                                color = LavenderPrimary,
                            )
                            Text(
                                text = statusMessage,
                                style = MaterialTheme.typography.bodyMedium,
                                color = TextPrimary,
                            )
                        }
                    }
                }
            }

            // 2. Navegación principal: exactamente 3 pestañas (URL, Local, Búsqueda/descargas)
            item {
                Surface(
                    shape = RoundedCornerShape(28.dp),
                    color = SurfaceCard,
                    border = BorderStroke(1.dp, BorderSubtle),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(4.dp),
                        horizontalArrangement = Arrangement.spacedBy(4.dp),
                    ) {
                        SegmentedTabButton(
                            label = "URL",
                            icon = Icons.Default.Link,
                            isSelected = selectedTab == 0,
                            onClick = { selectedTab = 0 },
                            modifier = Modifier.weight(1f),
                        )
                        SegmentedTabButton(
                            label = "Local",
                            icon = Icons.Default.Folder,
                            isSelected = selectedTab == 1,
                            onClick = { selectedTab = 1 },
                            modifier = Modifier.weight(1f),
                        )
                        SegmentedTabButton(
                            label = "Búsqueda/descargas",
                            accessibleLabel = "Búsqueda y descargas",
                            icon = Icons.Default.Search,
                            isSelected = selectedTab == 2,
                            onClick = { selectedTab = 2 },
                            modifier = Modifier.weight(1.4f),
                        )
                    }
                }
            }

            // 3. Contenido exclusivo de la pestaña activa
            when (selectedTab) {
                0 -> item {
                    UrlTabCard(
                        urlInput = urlInput,
                        urlError = urlError,
                        onUrlChange = {
                            urlInput = it
                            urlError = null
                        },
                        onProcessMode = { mode ->
                            val videoId = YouTubeUrlParser.extractVideoId(urlInput)
                            if (videoId == null) {
                                urlError = "Enlace de YouTube no válido. Pega una URL de youtube.com o youtu.be."
                            } else {
                                onProcessYouTube(videoId, mode)
                            }
                        },
                    )
                }

                1 -> item {
                    LocalTabCard(
                        selectedVideoUri = selectedLocalVideoUri,
                        selectedVideoName = selectedLocalVideoName,
                        onPickLocalVideo = onPickLocalVideo,
                        onProcessLocalMode = { mode ->
                            if (selectedLocalVideoUri != null) {
                                onProcessLocalVideo(
                                    selectedLocalVideoUri,
                                    selectedLocalVideoName ?: "video_local.mp4",
                                    mode,
                                )
                            } else {
                                onPickLocalVideo()
                            }
                        },
                        onPlayDirect = {
                            if (selectedLocalVideoUri != null) {
                                onPlayLocalVideoDirect(selectedLocalVideoUri)
                            } else {
                                onPickLocalVideo()
                            }
                        },
                        onImportOverlayFolder = onImportOverlayFolder,
                    )
                    if (selectedLocalVideoUri != null) {
                        Spacer(Modifier.height(10.dp))
                        Card(
                            shape = RoundedCornerShape(16.dp),
                            colors = CardDefaults.cardColors(containerColor = SurfaceCardElevated),
                            border = BorderStroke(1.dp, LavenderPrimary),
                            modifier = Modifier
                                .fillMaxWidth()
                                .semantics { liveRegion = LiveRegionMode.Polite },
                        ) {
                            Text(
                                text = "Importante: Sonora AD necesita conservar el video original para reproducirlo junto con la audiodescripción o el doblaje. No elimines ni muevas el archivo después de procesarlo.",
                                style = MaterialTheme.typography.bodySmall,
                                color = TextPrimary,
                                modifier = Modifier.padding(14.dp),
                            )
                        }
                    }
                }

                else -> {
                    // Pestaña 3: Búsqueda/descargas (Biblioteca comunitaria + descargas locales)
                    item {
                        Card(
                            shape = RoundedCornerShape(22.dp),
                            colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                            border = BorderStroke(1.dp, BorderSubtle),
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Column(
                                modifier = Modifier.padding(16.dp),
                                verticalArrangement = Arrangement.spacedBy(10.dp),
                            ) {
                                Text(
                                    text = "Biblioteca y descargas",
                                    style = MaterialTheme.typography.titleMedium.copy(fontWeight = FontWeight.Bold),
                                    color = TextPrimary,
                                    modifier = Modifier.semantics { heading() },
                                )
                                OutlinedTextField(
                                    value = searchQuery,
                                    onValueChange = { searchQuery = it },
                                    label = { Text("Buscar por título, serie o ID") },
                                    placeholder = { Text("Película, serie, YouTube o local...") },
                                    leadingIcon = { Icon(Icons.Default.Search, contentDescription = null) },
                                    singleLine = true,
                                    shape = RoundedCornerShape(16.dp),
                                    modifier = Modifier.fillMaxWidth(),
                                )
                                FlowRow(
                                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                                    verticalArrangement = Arrangement.spacedBy(6.dp),
                                ) {
                                    LibraryFilter.entries.forEach { filter ->
                                        FilterChip(
                                            selected = selectedFilter == filter,
                                            onClick = { selectedFilter = filter },
                                            label = { Text(filter.labelEs) },
                                        )
                                    }
                                }
                                OutlinedButton(
                                    onClick = onRefreshCatalog,
                                    enabled = !isLoadingCatalog,
                                    shape = RoundedCornerShape(20.dp),
                                    border = BorderStroke(1.dp, BorderSubtle),
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .height(48.dp),
                                ) {
                                    Icon(Icons.Default.Refresh, contentDescription = null)
                                    Spacer(Modifier.width(8.dp))
                                    Text(if (isLoadingCatalog) "Actualizando biblioteca..." else "Actualizar biblioteca comunitaria")
                                }
                            }
                        }
                    }

                    if (combinedEntries.isEmpty()) {
                        item {
                            Card(
                                shape = RoundedCornerShape(18.dp),
                                colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                                border = BorderStroke(1.dp, BorderSubtle),
                                modifier = Modifier.fillMaxWidth(),
                            ) {
                                Text(
                                    text = if (isLoadingCatalog) {
                                        "Cargando biblioteca comunitaria..."
                                    } else {
                                        "No hay resultados para este filtro. Actualiza la biblioteca o procesa un video desde las pestañas URL o Local."
                                    },
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = TextSecondary,
                                    modifier = Modifier.padding(16.dp),
                                )
                            }
                        }
                    } else {
                        items(combinedEntries, key = { it.videoId }) { entry ->
                            LibraryEntryCard(
                                entry = entry,
                                hasAcousticFingerprint = entry.videoId in acousticIndexIds,
                                onOpenDetail = { selectedEntryForDetail = entry },
                                onManageDelete = { pkg ->
                                    if (pkg.manifest.sourceType == "local") {
                                        packagePendingDeleteMenu = pkg
                                    } else {
                                        onDeletePackage(pkg)
                                    }
                                },
                            )
                        }
                    }

                    if (hasMoreCatalog) {
                        item {
                            OutlinedButton(
                                onClick = onLoadMoreCatalog,
                                enabled = !isLoadingCatalog,
                                shape = RoundedCornerShape(22.dp),
                                border = BorderStroke(1.dp, LavenderPrimary),
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .height(48.dp),
                            ) {
                                Text(
                                    text = if (isLoadingCatalog) "Cargando..." else "Cargar más resultados",
                                    color = LavenderPrimary,
                                    fontWeight = FontWeight.SemiBold,
                                )
                            }
                        }
                    }
                }
            }

            item { Spacer(Modifier.height(24.dp)) }
        }
    }

    // Diálogo de detalles y confirmación antes de abrir el reproductor (nunca salta directo al reproductor)
    selectedEntryForDetail?.let { entry ->
        val localPkg = entry.localPackage
        val isDownloading = downloadingVideoId == entry.videoId
        AlertDialog(
            onDismissRequest = { selectedEntryForDetail = null },
            containerColor = SurfaceCard,
            title = {
                Text(
                    text = entry.title,
                    color = TextPrimary,
                    fontWeight = FontWeight.Bold,
                    modifier = Modifier.semantics { heading() },
                )
            },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text(
                        text = entry.metadataLine(),
                        style = MaterialTheme.typography.bodyMedium,
                        color = TextSecondary,
                    )
                    Text(
                        text = entry.availabilityLine(isDownloading = isDownloading),
                        style = MaterialTheme.typography.bodyMedium.copy(fontWeight = FontWeight.SemiBold),
                        color = LavenderPrimary,
                    )
                    if (localPkg != null) {
                        val hasSraf = entry.videoId in acousticIndexIds
                        Text(
                            text = if (hasSraf) {
                                "Recursos guardados: Guion + huella acústica (.sraf) lista para pantalla externa."
                            } else {
                                "Recursos guardados: Solo guion (sin huella acústica .sraf)."
                            },
                            style = MaterialTheme.typography.bodySmall,
                            color = if (hasSraf) LavenderPrimary else TextSecondary,
                        )
                        localPkg.manifest.identification?.let { ident ->
                            val statusEs = when (ident.identificationStatus.uppercase()) {
                                "VERIFIED" -> "Verificado"
                                "USER_CONFIRMED" -> "Confirmado por usuario"
                                "PROBABLE" -> "Probable"
                                "AMBIGUOUS" -> "Ambiguo"
                                else -> "Sin homologar"
                            }
                            val displayName = ident.canonicalTitle?.takeIf { it.isNotBlank() }
                                ?: ident.originalFilename.takeIf { it.isNotBlank() }
                                ?: entry.title
                            val extras = buildList {
                                ident.releaseYear?.let { add(it.toString()) }
                                if (ident.seasonNumber != null || ident.episodeNumber != null) {
                                    add("T${ident.seasonNumber ?: "?"}E${ident.episodeNumber ?: "?"}")
                                }
                                if (ident.verificationMethod.isNotBlank() && ident.verificationMethod != "NONE") {
                                    val methodLabel = when (ident.verificationMethod.uppercase()) {
                                        "GOOGLE_SEARCH_GROUNDING" -> "Verificación web"
                                        "LOCAL_METADATA" -> "Metadatos locales"
                                        "USER_MANUAL" -> "Confirmación manual"
                                        else -> ident.verificationMethod
                                    }
                                    add(methodLabel)
                                }
                            }.joinToString(" · ")
                            Text(
                                text = "Identificación ($statusEs): $displayName" + if (extras.isNotBlank()) " · $extras" else "",
                                style = MaterialTheme.typography.bodySmall,
                                color = TextSecondary,
                            )
                        }
                    }
                    val summary = localPkg?.manifest?.summary.orEmpty().trim()
                    if (summary.isNotBlank()) {
                        HorizontalDivider(color = BorderSubtle)
                        Text(
                            text = summary,
                            style = MaterialTheme.typography.bodySmall,
                            color = TextSecondary,
                            maxLines = 4,
                            overflow = TextOverflow.Ellipsis,
                        )
                    }
                    if (localPkg == null && entry.catalogItem != null) {
                        Text(
                            text = "Guion disponible para escuchar con las voces de tu teléfono.",
                            style = MaterialTheme.typography.bodySmall,
                            color = TextSecondary,
                        )
                    }
                    if (localPkg != null && localPkg.manifest.sourceType == "local") {
                        OutlinedButton(
                            onClick = {
                                selectedEntryForDetail = null
                                onRelinkLocalVideo(localPkg)
                            },
                            shape = RoundedCornerShape(18.dp),
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text("Volver a vincular video", color = TextPrimary)
                        }
                    }
                    if (localPkg != null) {
                        OutlinedButton(
                            onClick = {
                                selectedEntryForDetail = null
                                onOpenExternalSync(localPkg)
                            },
                            shape = RoundedCornerShape(18.dp),
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text("Sincronizar con pantalla externa (TV)", color = LavenderPrimary)
                        }
                        OutlinedButton(
                            onClick = {
                                selectedEntryForDetail = null
                                if (localPkg.manifest.sourceType == "local") {
                                    packagePendingDeleteMenu = localPkg
                                } else {
                                    onDeletePackage(localPkg)
                                }
                            },
                            shape = RoundedCornerShape(18.dp),
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text("Eliminar o gestionar", color = TextPrimary)
                        }
                    }
                }
            },
            confirmButton = {
                if (localPkg != null) {
                    Button(
                        onClick = {
                            selectedEntryForDetail = null
                            onOpenPackage(localPkg)
                        },
                        colors = ButtonDefaults.buttonColors(
                            containerColor = LavenderPrimary,
                            contentColor = OnLavenderDark,
                        ),
                    ) {
                        Icon(Icons.Default.PlayArrow, contentDescription = null)
                        Spacer(Modifier.width(6.dp))
                        Text("Reproducir", fontWeight = FontWeight.Bold)
                    }
                } else if (entry.catalogItem != null) {
                    Button(
                        onClick = {
                            val item = entry.catalogItem
                            selectedEntryForDetail = null
                            onDownloadCatalogScript(item)
                        },
                        enabled = !isDownloading,
                        colors = ButtonDefaults.buttonColors(
                            containerColor = LavenderPrimary,
                            contentColor = OnLavenderDark,
                        ),
                    ) {
                        Icon(Icons.Default.CloudDownload, contentDescription = null)
                        Spacer(Modifier.width(6.dp))
                        Text(if (isDownloading) "Descargando..." else "Descargar guion", fontWeight = FontWeight.Bold)
                    }
                }
            },
            dismissButton = {
                TextButton(onClick = { selectedEntryForDetail = null }) {
                    Text("Cerrar", color = TextSecondary)
                }
            },
        )
    }

    packagePendingDeleteMenu?.let { pkg ->
        val canDeleteOrig = canDeleteOriginalVideo(pkg)
        AlertDialog(
            onDismissRequest = { packagePendingDeleteMenu = null },
            containerColor = SurfaceCard,
            title = {
                Text(
                    text = "Gestionar ${pkg.manifest.title}",
                    color = TextPrimary,
                    fontWeight = FontWeight.Bold,
                    modifier = Modifier.semantics { heading() },
                )
            },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text(
                        text = "Elige qué deseas hacer. Desvincular o eliminar el video original NO borra automáticamente el guion ni los audios generados.",
                        style = MaterialTheme.typography.bodySmall,
                        color = TextSecondary,
                    )
                    OutlinedButton(
                        onClick = {
                            packagePendingDeleteMenu = null
                            onUnlinkLocalVideo(pkg)
                        },
                        shape = RoundedCornerShape(18.dp),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text("Desvincular video (conservar audios y guion)", color = TextPrimary)
                    }
                    OutlinedButton(
                        onClick = {
                            packagePendingDeleteMenu = null
                            onDeletePackage(pkg)
                        },
                        shape = RoundedCornerShape(18.dp),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text("Eliminar paquete de accesibilidad (conservar video)", color = TextPrimary)
                    }
                    if (canDeleteOrig) {
                        OutlinedButton(
                            onClick = {
                                packagePendingDeleteMenu = null
                                packagePendingOriginalDelete = pkg
                            },
                            shape = RoundedCornerShape(18.dp),
                            border = BorderStroke(1.dp, YouTubeRed),
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text("Eliminar video original del dispositivo", color = YouTubeRed)
                        }
                    }
                }
            },
            confirmButton = {
                TextButton(onClick = { packagePendingDeleteMenu = null }) {
                    Text("Cancelar", color = LavenderPrimary)
                }
            },
        )
    }

    packagePendingOriginalDelete?.let { pkg ->
        AlertDialog(
            onDismissRequest = { packagePendingOriginalDelete = null },
            containerColor = SurfaceCard,
            title = {
                Text(
                    text = "¿Eliminar video original?",
                    color = TextPrimary,
                    fontWeight = FontWeight.Bold,
                    modifier = Modifier.semantics { heading() },
                )
            },
            text = {
                Text(
                    text = "Si eliminas este archivo, Sonora AD ya no podrá reproducirlo junto con su audiodescripción o doblaje.\n\nLos audios y datos generados podrían permanecer guardados, pero no funcionarán como reproducción sincronizada sin el video original.",
                    style = MaterialTheme.typography.bodyMedium,
                    color = TextSecondary,
                )
            },
            confirmButton = {
                Button(
                    onClick = {
                        packagePendingOriginalDelete = null
                        onDeleteOriginalVideo(pkg)
                    },
                    colors = ButtonDefaults.buttonColors(containerColor = YouTubeRed, contentColor = TextPrimary),
                ) {
                    Text("Eliminar video", fontWeight = FontWeight.Bold)
                }
            },
            dismissButton = {
                TextButton(onClick = { packagePendingOriginalDelete = null }) {
                    Text("Cancelar", color = LavenderPrimary)
                }
            },
        )
    }

    if (showSettingsPrompt) {
        AlertDialog(
            onDismissRequest = { showSettingsPrompt = false },
            containerColor = SurfaceCard,
            title = {
                Text(
                    text = "¿Quieres configurar Sonora AD desde el inicio?",
                    color = TextPrimary,
                    fontWeight = FontWeight.Bold,
                    modifier = Modifier.semantics { heading() },
                )
            },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text(
                        text = "El asistente conservará tus preferencias actuales (voces, AD extendida y ajustes). También puedes abrir la Configuración avanzada.",
                        style = MaterialTheme.typography.bodyMedium,
                        color = TextSecondary,
                    )
                    OutlinedButton(
                        onClick = {
                            showSettingsPrompt = false
                            showApiDialog = true
                        },
                        shape = RoundedCornerShape(18.dp),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text("Configuración avanzada", color = TextPrimary)
                    }
                }
            },
            confirmButton = {
                Button(
                    onClick = {
                        showSettingsPrompt = false
                        onOpenOnboarding()
                    },
                    colors = ButtonDefaults.buttonColors(
                        containerColor = LavenderPrimary,
                        contentColor = OnLavenderDark,
                    ),
                ) {
                    Text("Sí, abrir asistente", fontWeight = FontWeight.Bold)
                }
            },
            dismissButton = {
                TextButton(onClick = { showSettingsPrompt = false }) {
                    Text("Ahora no", color = TextSecondary)
                }
            },
        )
    }

    if (showApiDialog) {
        FreeApiSettingsDialog(
            initialServerUrl = initialServerUrl,
            initialApiKey = initialApiKey,
            initialDailyTokenLimit = initialDailyTokenLimit,
            initialAdVoice = initialAdVoice,
            initialMaleVoice = initialMaleVoice,
            initialFemaleVoice = initialFemaleVoice,
            initialExtraVoice = initialExtraVoice,
            initialTtsSpeed = initialTtsSpeed,
            initialAutoReadSummary = initialAutoReadSummary,
            lastErrorLog = lastErrorLog,
            onDismiss = { showApiDialog = false },
            onSave = { serverUrl, key, limit, adV, maleV, femaleV, extraV, speed, autoRead ->
                onSaveApiSettings(serverUrl, key, limit, adV, maleV, femaleV, extraV, speed, autoRead)
                showApiDialog = false
            },
        )
    }
}

@Composable
private fun LibraryEntryCard(
    entry: LibraryEntryUi,
    hasAcousticFingerprint: Boolean = false,
    onOpenDetail: () -> Unit,
    onManageDelete: (InstalledOverlayPackage) -> Unit,
) {
    val metaLine = entry.metadataLine()
    val baseAvail = entry.availabilityLine()
    val availLine = if (hasAcousticFingerprint && entry.localPackage != null) {
        "$baseAvail · Guion + huella acústica (.sraf)"
    } else {
        baseAvail
    }
    val cardA11yLabel = LibraryPresentationFormatter.cardAccessibilityLabel(
        title = entry.title,
        metadataLine = metaLine,
        availabilityLine = availLine,
    )
    Card(
        shape = RoundedCornerShape(18.dp),
        colors = CardDefaults.cardColors(containerColor = SurfaceCard),
        border = BorderStroke(1.dp, BorderSubtle),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .padding(horizontal = 14.dp, vertical = 12.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column(
                modifier = Modifier
                    .weight(1f)
                    .clickable(
                        onClickLabel = "Ver detalles",
                        onClick = onOpenDetail,
                    )
                    .clearAndSetSemantics {
                        role = Role.Button
                        contentDescription = cardA11yLabel
                    },
                verticalArrangement = Arrangement.spacedBy(4.dp),
            ) {
                Text(
                    text = entry.title,
                    style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.Bold),
                    color = TextPrimary,
                    maxLines = 2,
                    overflow = TextOverflow.Ellipsis,
                )
                Text(
                    text = metaLine,
                    style = MaterialTheme.typography.bodySmall,
                    color = TextSecondary,
                )
                Text(
                    text = availLine,
                    style = MaterialTheme.typography.labelSmall,
                    color = LavenderPrimary,
                )
            }
            if (entry.localPackage != null) {
                IconButton(
                    onClick = { onManageDelete(entry.localPackage) },
                    modifier = Modifier.clearAndSetSemantics {
                        role = Role.Button
                        contentDescription = "Gestionar ${entry.title}"
                    },
                ) {
                    Icon(Icons.Default.Delete, contentDescription = null, tint = LavenderPrimary)
                }
            }
        }
    }
}

@Composable
private fun SegmentedTabButton(
    label: String,
    icon: ImageVector,
    isSelected: Boolean,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    accessibleLabel: String = label,
) {
    Surface(
        onClick = onClick,
        shape = RoundedCornerShape(24.dp),
        color = if (isSelected) LavenderPrimary else Color.Transparent,
        modifier = modifier
            .height(48.dp)
            .clearAndSetSemantics {
                role = Role.Tab
                selected = isSelected
                contentDescription = accessibleLabel
            },
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.Center,
            modifier = Modifier
                .fillMaxSize()
                .padding(horizontal = 6.dp),
        ) {
            Icon(
                imageVector = icon,
                contentDescription = null,
                tint = if (isSelected) OnLavenderDark else TextSecondary,
                modifier = Modifier.size(18.dp),
            )
            Spacer(Modifier.width(4.dp))
            Text(
                text = label,
                style = MaterialTheme.typography.labelLarge.copy(fontWeight = FontWeight.SemiBold),
                color = if (isSelected) OnLavenderDark else TextSecondary,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
            )
        }
    }
}

@Composable
private fun UrlTabCard(
    urlInput: String,
    urlError: String?,
    onUrlChange: (String) -> Unit,
    onProcessMode: (mode: String) -> Unit,
) {
    Card(
        shape = RoundedCornerShape(24.dp),
        colors = CardDefaults.cardColors(containerColor = SurfaceCard),
        border = BorderStroke(1.dp, BorderSubtle),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(
            modifier = Modifier.padding(18.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Surface(
                    shape = RoundedCornerShape(10.dp),
                    color = YouTubeRed,
                    modifier = Modifier.size(width = 42.dp, height = 30.dp),
                ) {
                    Box(contentAlignment = Alignment.Center) {
                        Icon(
                            imageVector = Icons.Default.PlayArrow,
                            contentDescription = null,
                            tint = Color.White,
                            modifier = Modifier.size(20.dp),
                        )
                    }
                }
                Spacer(Modifier.width(12.dp))
                Column {
                    Text(
                        text = "YouTube",
                        style = MaterialTheme.typography.titleLarge.copy(fontWeight = FontWeight.Bold),
                        color = TextPrimary,
                        modifier = Modifier.semantics { heading() },
                    )
                    Text(
                        text = "Pega el enlace o ID del video",
                        style = MaterialTheme.typography.bodySmall,
                        color = TextSecondary,
                    )
                }
            }

            OutlinedTextField(
                value = urlInput,
                onValueChange = onUrlChange,
                label = { Text("Enlace o ID de video de YouTube") },
                placeholder = { Text("https://youtu.be/...") },
                leadingIcon = { Icon(Icons.Default.Link, contentDescription = null) },
                singleLine = true,
                isError = urlError != null,
                supportingText = { urlError?.let { Text(it) } },
                shape = RoundedCornerShape(16.dp),
                modifier = Modifier.fillMaxWidth(),
            )

            ActionPillButton(
                title = "Procesar AD",
                subtitle = "Solo audiodescripción",
                icon = Icons.Default.PlayArrow,
                onClick = { onProcessMode("ad") },
            )
            ActionPillButton(
                title = "Procesar AD y doblaje",
                subtitle = "Audiodescripción y diálogos en español",
                icon = Icons.Default.Headphones,
                onClick = { onProcessMode("both") },
            )
        }
    }
}

@Composable
private fun LocalTabCard(
    selectedVideoUri: Uri?,
    selectedVideoName: String?,
    onPickLocalVideo: () -> Unit,
    onProcessLocalMode: (mode: String) -> Unit,
    onPlayDirect: () -> Unit,
    onImportOverlayFolder: () -> Unit,
) {
    Card(
        shape = RoundedCornerShape(24.dp),
        colors = CardDefaults.cardColors(containerColor = SurfaceCard),
        border = BorderStroke(1.dp, BorderSubtle),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(
            modifier = Modifier.padding(18.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Box(
                    modifier = Modifier
                        .size(40.dp)
                        .clip(CircleShape)
                        .background(VioletAccent.copy(alpha = 0.25f)),
                    contentAlignment = Alignment.Center,
                ) {
                    Icon(Icons.Default.VideoFile, contentDescription = null, tint = LavenderPrimary)
                }
                Spacer(Modifier.width(12.dp))
                Column {
                    Text(
                        text = "Archivo local",
                        style = MaterialTheme.typography.titleLarge.copy(fontWeight = FontWeight.Bold),
                        color = TextPrimary,
                        modifier = Modifier.semantics { heading() },
                    )
                    Text(
                        text = selectedVideoName ?: "Selecciona un video de tu dispositivo",
                        style = MaterialTheme.typography.bodySmall,
                        color = TextSecondary,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                    )
                }
            }

            OutlinedButton(
                onClick = onPickLocalVideo,
                shape = RoundedCornerShape(18.dp),
                border = BorderStroke(1.dp, BorderSubtle),
                modifier = Modifier
                    .fillMaxWidth()
                    .height(50.dp),
            ) {
                Icon(Icons.Default.VideoFile, contentDescription = null)
                Spacer(Modifier.width(8.dp))
                Text(if (selectedVideoUri == null) "Seleccionar video local" else "Cambiar video seleccionado")
            }

            ActionPillButton(
                title = "Procesar AD",
                subtitle = "Solo audiodescripción para video local",
                icon = Icons.Default.PlayArrow,
                onClick = { onProcessLocalMode("ad") },
            )
            ActionPillButton(
                title = "Procesar AD y doblaje",
                subtitle = "Audiodescripción con doblaje para video local",
                icon = Icons.Default.Headphones,
                onClick = { onProcessLocalMode("both") },
            )

            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                OutlinedButton(
                    onClick = onImportOverlayFolder,
                    shape = RoundedCornerShape(16.dp),
                    border = BorderStroke(1.dp, BorderSubtle),
                    modifier = Modifier
                        .weight(1f)
                        .height(48.dp),
                ) {
                    Icon(Icons.Default.FolderOpen, contentDescription = null, modifier = Modifier.size(18.dp))
                    Spacer(Modifier.width(6.dp))
                    Text("Importar guion", maxLines = 1)
                }
                OutlinedButton(
                    onClick = onPlayDirect,
                    shape = RoundedCornerShape(16.dp),
                    border = BorderStroke(1.dp, BorderSubtle),
                    modifier = Modifier
                        .weight(1f)
                        .height(48.dp),
                ) {
                    Icon(Icons.Default.PlayArrow, contentDescription = null, modifier = Modifier.size(18.dp))
                    Spacer(Modifier.width(6.dp))
                    Text("Solo abrir", maxLines = 1)
                }
            }
        }
    }
}

@Composable
private fun ActionPillButton(
    title: String,
    subtitle: String,
    icon: ImageVector,
    onClick: () -> Unit,
) {
    Button(
        onClick = onClick,
        shape = RoundedCornerShape(28.dp),
        colors = ButtonDefaults.buttonColors(
            containerColor = LavenderPrimary,
            contentColor = OnLavenderDark,
        ),
        modifier = Modifier
            .fillMaxWidth()
            .height(60.dp),
    ) {
        Icon(icon, contentDescription = null, modifier = Modifier.size(22.dp))
        Spacer(Modifier.width(10.dp))
        Column(horizontalAlignment = Alignment.Start) {
            Text(
                text = title,
                style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.Bold),
            )
            Text(
                text = subtitle,
                style = MaterialTheme.typography.labelSmall,
                color = OnLavenderDark.copy(alpha = 0.8f),
            )
        }
    }
}

@Composable
private fun FreeApiSettingsDialog(
    initialServerUrl: String,
    initialApiKey: String,
    initialDailyTokenLimit: Long,
    initialAdVoice: String,
    initialMaleVoice: String,
    initialFemaleVoice: String,
    initialExtraVoice: String,
    initialTtsSpeed: Float,
    initialAutoReadSummary: Boolean,
    lastErrorLog: String,
    onDismiss: () -> Unit,
    onSave: (String, String, Long, String, String, String, String, Float, Boolean) -> Unit,
) {
    val context = LocalContext.current
    var serverUrl by remember { mutableStateOf(initialServerUrl) }
    var apiKey by remember { mutableStateOf(initialApiKey) }
    var limitText by remember { mutableStateOf(initialDailyTokenLimit.toString()) }
    var voices by remember { mutableStateOf<List<DeviceVoiceOption>>(emptyList()) }
    var adVoice by remember { mutableStateOf(initialAdVoice) }
    var maleVoice by remember { mutableStateOf(initialMaleVoice) }
    var femaleVoice by remember { mutableStateOf(initialFemaleVoice) }
    var extraVoice by remember { mutableStateOf(initialExtraVoice) }
    var ttsSpeed by remember { mutableStateOf(initialTtsSpeed) }
    var autoReadSummary by remember { mutableStateOf(initialAutoReadSummary) }

    var previewReady by remember { mutableStateOf(false) }
    val previewTts = remember {
        var inst: TextToSpeech? = null
        inst = TextToSpeech(context.applicationContext) { status ->
            if (status == TextToSpeech.SUCCESS) {
                val res = inst?.setLanguage(Locale("es", "MX"))
                if (res == TextToSpeech.LANG_MISSING_DATA || res == TextToSpeech.LANG_NOT_SUPPORTED) {
                    inst?.setLanguage(Locale("es", "ES"))
                }
                previewReady = true
            }
        }
        inst
    }

    DisposableEffect(Unit) {
        onDispose {
            previewTts?.stop()
            previewTts?.shutdown()
        }
    }

    LaunchedEffect(Unit) {
        loadInstalledSpanishVoices(context) { voices = it }
    }

    fun playVoicePreview(voiceName: String, pitch: Float, sampleText: String) {
        val tts = previewTts ?: return
        if (!previewReady) return
        if (voiceName.isNotBlank()) {
            val v = runCatching { tts.voices?.firstOrNull { it.name == voiceName } }.getOrNull()
            if (v != null) runCatching { tts.voice = v }
        }
        tts.setPitch(pitch)
        tts.setSpeechRate(ttsSpeed)
        tts.speak(sampleText, TextToSpeech.QUEUE_FLUSH, null, "voice_preview")
    }

    fun cycleVoice(current: String): String {
        if (voices.isEmpty()) return ""
        val idx = voices.indexOfFirst { it.name == current }
        return if (idx == -1) voices.first().name
        else if (idx + 1 < voices.size) voices[idx + 1].name
        else ""
    }

    fun voiceLabel(name: String): String {
        if (name.isBlank()) return "Predeterminada"
        return voices.firstOrNull { it.name == name }?.label ?: name
    }

    AlertDialog(
        onDismissRequest = onDismiss,
        title = {
            Text(
                text = "Configuración avanzada",
                modifier = Modifier.semantics { heading() },
            )
        },
        text = {
            Column(
                modifier = Modifier.verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .toggleable(
                            value = autoReadSummary,
                            role = Role.Switch,
                            onValueChange = { autoReadSummary = it },
                        )
                        .padding(vertical = 6.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween,
                ) {
                    Column(modifier = Modifier.weight(1f)) {
                        Text(
                            text = "Leer resumen al cargar",
                            style = MaterialTheme.typography.titleSmall,
                        )
                        Text(
                            text = "Narra el contexto conforme se genera",
                            style = MaterialTheme.typography.bodySmall,
                            color = TextSecondary,
                        )
                    }
                    Switch(
                        checked = autoReadSummary,
                        onCheckedChange = null,
                    )
                }

                HorizontalDivider(color = BorderSubtle)

                Text(
                    text = "Voces del teléfono (${voices.size} en español):",
                    style = MaterialTheme.typography.labelLarge,
                )

                VoicePickerRow(
                    roleLabel = "Narrador AD",
                    currentVoiceLabel = voiceLabel(adVoice),
                    onCycle = { adVoice = cycleVoice(adVoice) },
                    onPreview = {
                        playVoicePreview(
                            adVoice,
                            0.88f,
                            "Hola, así suena la voz del narrador de audiodescripción.",
                        )
                    },
                )
                VoicePickerRow(
                    roleLabel = "Masculina",
                    currentVoiceLabel = voiceLabel(maleVoice),
                    onCycle = { maleVoice = cycleVoice(maleVoice) },
                    onPreview = {
                        playVoicePreview(
                            maleVoice,
                            0.92f,
                            "Hola, así suena la voz masculina para doblaje.",
                        )
                    },
                )
                VoicePickerRow(
                    roleLabel = "Femenina",
                    currentVoiceLabel = voiceLabel(femaleVoice),
                    onCycle = { femaleVoice = cycleVoice(femaleVoice) },
                    onPreview = {
                        playVoicePreview(
                            femaleVoice,
                            1.08f,
                            "Hola, así suena la voz femenina para doblaje.",
                        )
                    },
                )
                VoicePickerRow(
                    roleLabel = "Extras",
                    currentVoiceLabel = voiceLabel(extraVoice),
                    onCycle = { extraVoice = cycleVoice(extraVoice) },
                    onPreview = {
                        playVoicePreview(
                            extraVoice,
                            1.02f,
                            "Hola, así suena la voz para personajes extras.",
                        )
                    },
                )

                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    OutlinedButton(
                        onClick = { ttsSpeed = (ttsSpeed - 0.05f).coerceAtLeast(0.75f) },
                        modifier = Modifier.weight(1f),
                    ) { Text("- Vel") }
                    Text(
                        text = "%.2fx".format(ttsSpeed),
                        style = MaterialTheme.typography.titleSmall,
                    )
                    OutlinedButton(
                        onClick = { ttsSpeed = (ttsSpeed + 0.05f).coerceAtMost(1.80f) },
                        modifier = Modifier.weight(1f),
                    ) { Text("+ Vel") }
                }

                HorizontalDivider(color = BorderSubtle)

                OutlinedTextField(
                    value = serverUrl,
                    onValueChange = { serverUrl = it },
                    label = { Text("URL del servidor") },
                    placeholder = { Text(com.animedubad.player.data.BackendClient.DEFAULT_BACKEND_URL) },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = apiKey,
                    onValueChange = { apiKey = it },
                    label = { Text("API de Gemini (opcional)") },
                    visualTransformation = PasswordVisualTransformation(),
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = limitText,
                    onValueChange = { limitText = it.filter { ch -> ch.isDigit() } },
                    label = { Text("Tope diario de tokens") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                if (lastErrorLog.isNotBlank()) {
                    HorizontalDivider(color = BorderSubtle)
                    Text(
                        text = "Último error registrado:",
                        style = MaterialTheme.typography.labelMedium,
                        color = LavenderPrimary,
                    )
                    Text(
                        text = lastErrorLog,
                        style = MaterialTheme.typography.bodySmall,
                        color = TextSecondary,
                    )
                }
            }
        },
        confirmButton = {
            Button(
                onClick = {
                    val parsed = limitText.toLongOrNull() ?: 800_000L
                    onSave(
                        serverUrl,
                        apiKey,
                        parsed,
                        adVoice,
                        maleVoice,
                        femaleVoice,
                        extraVoice,
                        ttsSpeed,
                        autoReadSummary,
                    )
                },
            ) {
                Text("Guardar")
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) {
                Text("Cancelar")
            }
        },
    )
}

@Composable
private fun VoicePickerRow(
    roleLabel: String,
    currentVoiceLabel: String,
    onCycle: () -> Unit,
    onPreview: () -> Unit,
) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.spacedBy(6.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        OutlinedButton(
            onClick = onCycle,
            modifier = Modifier.weight(1f),
        ) {
            Text("$roleLabel: $currentVoiceLabel", maxLines = 1, overflow = TextOverflow.Ellipsis)
        }
        IconButton(
            onClick = onPreview,
            modifier = Modifier.clearAndSetSemantics {
                role = Role.Button
                contentDescription = "Escuchar muestra de $roleLabel"
            },
        ) {
            Icon(Icons.Default.PlayArrow, contentDescription = null, tint = LavenderPrimary)
        }
    }
}

fun trackDisplayName(key: String): String = when (key) {
    "original" -> "Original"
    "tts_dub_ad" -> "Doblaje + AD"
    "tts_ad" -> "Solo AD"
    "tts_dub" -> "Solo Doblaje"
    "dub" -> "Solo Doblaje"
    "ad" -> "Solo AD"
    "dub_ad" -> "Doblaje + AD"
    else -> key
}
