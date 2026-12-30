package com.animedubad.player.ui

import android.net.Uri
import android.speech.tts.TextToSpeech
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.KeyboardArrowRight
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material.icons.filled.Download
import androidx.compose.material.icons.filled.ExpandLess
import androidx.compose.material.icons.filled.ExpandMore
import androidx.compose.material.icons.filled.Folder
import androidx.compose.material.icons.filled.FolderOpen
import androidx.compose.material.icons.filled.Groups
import androidx.compose.material.icons.filled.Headphones
import androidx.compose.material.icons.filled.Link
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material.icons.filled.Search
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.VideoFile
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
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
import com.animedubad.player.R
import java.util.Locale
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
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
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.ui.platform.LocalContext
import com.animedubad.player.data.AppUpdateInfo
import com.animedubad.player.data.InstalledOverlayPackage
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

@Composable
fun HomeScreen(
    packages: List<InstalledOverlayPackage>,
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
    onOpenUpdateDownload: (String) -> Unit = {},
    onProcessYouTube: (videoId: String, mode: String) -> Unit,
    onPickLocalVideo: () -> Unit,
    onProcessLocalVideo: (videoUri: Uri, displayName: String, mode: String) -> Unit,
    onPlayLocalVideoDirect: (videoUri: Uri) -> Unit,
    onImportOverlayFolder: () -> Unit,
    onOpenSearch: (query: String) -> Unit,
    onOpenPackage: (InstalledOverlayPackage) -> Unit,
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
    var selectedTab by remember { mutableIntStateOf(0) } // 0 = Enlace, 1 = Local
    var urlInput by remember { mutableStateOf("") }
    var urlError by remember { mutableStateOf<String?>(null) }
    var searchQuery by remember { mutableStateOf("") }
    var downloadsExpanded by remember { mutableStateOf(packages.isNotEmpty()) }
    var showApiDialog by remember { mutableStateOf(false) }
    var showSettingsPrompt by remember { mutableStateOf(false) }
    var packagePendingDeleteMenu by remember { mutableStateOf<InstalledOverlayPackage?>(null) }
    var packagePendingOriginalDelete by remember { mutableStateOf<InstalledOverlayPackage?>(null) }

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
            // 1. Encabezado limpio estilo AudioDub AD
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
                                contentDescription = "Logotipo de Sonora AD",
                                modifier = Modifier.fillMaxSize(),
                            )
                        }
                        Spacer(Modifier.width(12.dp))
                        Column {
                            Text(
                                text = "Sonora AD",
                                style = MaterialTheme.typography.headlineSmall.copy(fontWeight = FontWeight.Bold),
                                color = TextPrimary,
                                modifier = Modifier.semantics { heading() },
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
                            .semantics {
                                contentDescription = "Ajustes y asistente de configuración"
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
                                    .height(48.dp)
                                    .semantics {
                                        contentDescription = "Descargar actualización de Sonora AD versión ${availableUpdate.latestVersion}"
                                    },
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
                    Surface(
                        shape = RoundedCornerShape(16.dp),
                        color = SurfaceCardElevated,
                        border = BorderStroke(1.dp, BorderSubtle),
                        modifier = Modifier
                            .fillMaxWidth()
                            .semantics { liveRegion = LiveRegionMode.Polite },
                    ) {
                        Text(
                            text = statusMessage,
                            style = MaterialTheme.typography.bodyMedium,
                            color = TextPrimary,
                            modifier = Modifier.padding(14.dp),
                        )
                    }
                }
            }

            // 2. Dos pestañas principales: Enlace (URL) y Local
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
                            label = "Enlace",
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
                    }
                }
            }

            // 3. Contenido de la pestaña activa (Enlace o Local), ambas con AD y AD + Doblaje
            item {
                if (selectedTab == 0) {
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
                } else {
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
            }

            // 4. Sección combinada debajo de las pestañas: Buscador + Biblioteca
            item {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(top = 4.dp),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    HorizontalDivider(modifier = Modifier.weight(1f), color = BorderSubtle)
                    Text(
                        text = "  Buscar y biblioteca  ",
                        style = MaterialTheme.typography.labelLarge,
                        color = TextSecondary,
                        modifier = Modifier.semantics { heading() },
                    )
                    HorizontalDivider(modifier = Modifier.weight(1f), color = BorderSubtle)
                }
            }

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
                        OutlinedTextField(
                            value = searchQuery,
                            onValueChange = { searchQuery = it },
                            label = { Text("Buscar pistas (URL y locales)") },
                            placeholder = { Text("Título, serie o ID de video...") },
                            leadingIcon = { Icon(Icons.Default.Search, contentDescription = null) },
                            singleLine = true,
                            shape = RoundedCornerShape(16.dp),
                            modifier = Modifier.fillMaxWidth(),
                        )
                        Button(
                            onClick = { onOpenSearch(searchQuery.trim()) },
                            shape = RoundedCornerShape(24.dp),
                            colors = ButtonDefaults.buttonColors(
                                containerColor = LavenderPrimary,
                                contentColor = OnLavenderDark,
                            ),
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(50.dp)
                                .semantics {
                                    contentDescription = "Buscar y abrir resultados en pestaña de búsqueda"
                                },
                        ) {
                            Icon(Icons.Default.Search, contentDescription = null)
                            Spacer(Modifier.width(8.dp))
                            Text("Ver resultados", fontWeight = FontWeight.SemiBold)
                        }
                    }
                }
            }

            // 5. Pistas descargadas (desplegable y limpia)
            item {
                Card(
                    shape = RoundedCornerShape(22.dp),
                    colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                    border = BorderStroke(1.dp, BorderSubtle),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Column(modifier = Modifier.fillMaxWidth()) {
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clickable { downloadsExpanded = !downloadsExpanded }
                                .padding(16.dp)
                                .semantics {
                                    contentDescription = "Pistas descargadas, ${packages.size} elementos, " +
                                        if (downloadsExpanded) "expandido, tocar para contraer" else "contraído, tocar para expandir"
                                },
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Box(
                                modifier = Modifier
                                    .size(40.dp)
                                    .clip(CircleShape)
                                    .background(LavenderPrimary.copy(alpha = 0.2f)),
                                contentAlignment = Alignment.Center,
                            ) {
                                Icon(Icons.Default.Download, contentDescription = null, tint = LavenderPrimary)
                            }
                            Spacer(Modifier.width(12.dp))
                            Column(modifier = Modifier.weight(1f)) {
                                Text(
                                    text = "Pistas descargadas (${packages.size})",
                                    style = MaterialTheme.typography.titleMedium,
                                    color = TextPrimary,
                                )
                                Text(
                                    text = "Tu biblioteca personal",
                                    style = MaterialTheme.typography.bodySmall,
                                    color = TextSecondary,
                                )
                            }
                            Icon(
                                imageVector = if (downloadsExpanded) Icons.Default.ExpandLess else Icons.Default.ExpandMore,
                                contentDescription = null,
                                tint = LavenderPrimary,
                            )
                        }

                        AnimatedVisibility(visible = downloadsExpanded) {
                            Column(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .padding(start = 14.dp, end = 14.dp, bottom = 14.dp),
                                verticalArrangement = Arrangement.spacedBy(10.dp),
                            ) {
                                if (packages.isEmpty()) {
                                    Text(
                                        text = "Aún no tienes pistas guardadas. Procesa un enlace o busca en la biblioteca comunitaria.",
                                        style = MaterialTheme.typography.bodySmall,
                                        color = TextSecondary,
                                    )
                                } else {
                                    packages.forEach { pkg ->
                                        val sizeKb = (pkg.totalSizeBytes / 1024L).coerceAtLeast(1L)
                                        val sourceLabel = if (pkg.manifest.sourceType == "youtube") "YouTube" else "Local"
                                        Surface(
                                            shape = RoundedCornerShape(16.dp),
                                            color = SurfaceCardElevated,
                                            border = BorderStroke(1.dp, BorderSubtle),
                                            modifier = Modifier.fillMaxWidth(),
                                        ) {
                                            Column(
                                                modifier = Modifier.padding(12.dp),
                                                verticalArrangement = Arrangement.spacedBy(8.dp),
                                            ) {
                                                Row(
                                                    modifier = Modifier.fillMaxWidth(),
                                                    verticalAlignment = Alignment.CenterVertically,
                                                ) {
                                                    Column(modifier = Modifier.weight(1f)) {
                                                        Text(
                                                            text = pkg.manifest.title,
                                                            style = MaterialTheme.typography.titleSmall,
                                                            color = TextPrimary,
                                                            maxLines = 2,
                                                            overflow = TextOverflow.Ellipsis,
                                                        )
                                                        Text(
                                                            text = "$sizeKb KB • $sourceLabel",
                                                            style = MaterialTheme.typography.bodySmall,
                                                            color = TextSecondary,
                                                        )
                                                    }
                                                    IconButton(
                                                        onClick = {
                                                            if (pkg.manifest.sourceType == "local") {
                                                                packagePendingDeleteMenu = pkg
                                                            } else {
                                                                onDeletePackage(pkg)
                                                            }
                                                        },
                                                        modifier = Modifier.semantics {
                                                            contentDescription = if (pkg.manifest.sourceType == "local") {
                                                                "Opciones de eliminación o desvinculación para ${pkg.manifest.title}"
                                                            } else {
                                                                "Eliminar ${pkg.manifest.title}"
                                                            }
                                                        },
                                                    ) {
                                                        Icon(Icons.Default.Delete, contentDescription = null, tint = LavenderPrimary)
                                                    }
                                                }
                                                if (pkg.manifest.sourceType == "local") {
                                                    OutlinedButton(
                                                        onClick = { onRelinkLocalVideo(pkg) },
                                                        shape = RoundedCornerShape(22.dp),
                                                        border = BorderStroke(1.dp, BorderSubtle),
                                                        modifier = Modifier
                                                            .fillMaxWidth()
                                                            .height(48.dp)
                                                            .semantics {
                                                                contentDescription = "Volver a vincular video original para ${pkg.manifest.title}"
                                                            },
                                                    ) {
                                                        Text("Volver a vincular video", color = TextPrimary)
                                                    }
                                                }
                                                Button(
                                                    onClick = { onOpenPackage(pkg) },
                                                    shape = RoundedCornerShape(22.dp),
                                                    colors = ButtonDefaults.buttonColors(
                                                        containerColor = LavenderPrimary,
                                                        contentColor = OnLavenderDark,
                                                    ),
                                                    modifier = Modifier
                                                        .fillMaxWidth()
                                                        .height(46.dp)
                                                        .semantics {
                                                            contentDescription = "Reproducir ${pkg.manifest.title}"
                                                        },
                                                ) {
                                                    Icon(Icons.Default.PlayArrow, contentDescription = null)
                                                    Spacer(Modifier.width(6.dp))
                                                    Text("Reproducir", fontWeight = FontWeight.SemiBold)
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }

            // 6. Acceso directo a Biblioteca comunitaria (abre pantalla de resultados)
            item {
                Card(
                    onClick = { onOpenSearch("") },
                    shape = RoundedCornerShape(22.dp),
                    colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                    border = BorderStroke(1.dp, BorderSubtle),
                    modifier = Modifier
                        .fillMaxWidth()
                        .semantics {
                            contentDescription = "Biblioteca comunitaria. Descarga contenido gratuito"
                        },
                ) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(16.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Box(
                            modifier = Modifier
                                .size(40.dp)
                                .clip(CircleShape)
                                .background(VioletAccent.copy(alpha = 0.25f)),
                            contentAlignment = Alignment.Center,
                        ) {
                            Icon(Icons.Default.Groups, contentDescription = null, tint = LavenderPrimary)
                        }
                        Spacer(Modifier.width(12.dp))
                        Column(modifier = Modifier.weight(1f)) {
                            Text(
                                text = "Biblioteca comunitaria",
                                style = MaterialTheme.typography.titleMedium,
                                color = TextPrimary,
                            )
                            Text(
                                text = "Explora y descarga contenido gratuito",
                                style = MaterialTheme.typography.bodySmall,
                                color = TextSecondary,
                            )
                        }
                        Icon(
                            imageVector = Icons.AutoMirrored.Filled.KeyboardArrowRight,
                            contentDescription = null,
                            tint = LavenderPrimary,
                        )
                    }
                }
            }

            item { Spacer(Modifier.height(24.dp)) }
        }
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
                        text = "El asistente conservará tus preferencias actuales (API, voces, velocidad y límite diario). También puedes abrir los ajustes avanzados.",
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
                        Text("Abrir ajustes avanzados", color = TextPrimary)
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
                    Text("Sí, configurar", fontWeight = FontWeight.Bold)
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
private fun SegmentedTabButton(
    label: String,
    icon: ImageVector,
    isSelected: Boolean,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
) {
    Surface(
        onClick = onClick,
        shape = RoundedCornerShape(24.dp),
        color = if (isSelected) LavenderPrimary else Color.Transparent,
        modifier = modifier
            .height(48.dp)
            .semantics {
                role = Role.Tab
                selected = isSelected
                contentDescription = "Pestaña $label"
            },
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.Center,
            modifier = Modifier.fillMaxSize(),
        ) {
            Icon(
                imageVector = icon,
                contentDescription = null,
                tint = if (isSelected) OnLavenderDark else TextSecondary,
                modifier = Modifier.size(20.dp),
            )
            Spacer(Modifier.width(8.dp))
            Text(
                text = label,
                style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.SemiBold),
                color = if (isSelected) OnLavenderDark else TextSecondary,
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
                title = "Procesar AD + Doblaje",
                subtitle = "Prioriza subtítulos, texto en imagen y voz",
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
                title = "Procesar AD + Doblaje",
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
                        .height(48.dp)
                        .semantics { contentDescription = "Importar carpeta con manifest.json" },
                ) {
                    Icon(Icons.Default.FolderOpen, contentDescription = null, modifier = Modifier.size(18.dp))
                    Spacer(Modifier.width(6.dp))
                    Text("Importar JSON", maxLines = 1)
                }
                OutlinedButton(
                    onClick = onPlayDirect,
                    shape = RoundedCornerShape(16.dp),
                    border = BorderStroke(1.dp, BorderSubtle),
                    modifier = Modifier
                        .weight(1f)
                        .height(48.dp)
                        .semantics { contentDescription = "Reproducir video local sin procesar" },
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
            .height(60.dp)
            .semantics { contentDescription = "$title. $subtitle" },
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
        title = { Text("Ajustes de Sonora AD") },
        text = {
            Column(
                modifier = Modifier.verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                // Opción accesible: un solo foco TalkBack con Role.Switch (sin acciones duplicadas)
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
                    label = { Text("GEMINI_API_KEY (opcional)") },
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
            modifier = Modifier
                .weight(1f)
                .semantics {
                    contentDescription = "Cambiar voz de $roleLabel. Actual: $currentVoiceLabel"
                },
        ) {
            Text("$roleLabel: $currentVoiceLabel", maxLines = 1, overflow = TextOverflow.Ellipsis)
        }
        IconButton(
            onClick = onPreview,
            modifier = Modifier.semantics {
                contentDescription = "Escuchar vista previa de voz $roleLabel"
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
