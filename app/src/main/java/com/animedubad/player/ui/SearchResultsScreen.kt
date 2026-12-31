package com.animedubad.player.ui

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.CloudDownload
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Search
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.animedubad.player.data.ActivityStatusFormatter
import com.animedubad.player.data.CatalogItem
import com.animedubad.player.data.ExistingContentDetector
import com.animedubad.player.data.ExistingCoverage
import com.animedubad.player.data.InstalledOverlayPackage
import com.animedubad.player.data.LibraryItemStatus
import com.animedubad.player.data.LibraryPresentationFormatter
import com.animedubad.player.ui.theme.BgDeepNight
import com.animedubad.player.ui.theme.BorderSubtle
import com.animedubad.player.ui.theme.LavenderPrimary
import com.animedubad.player.ui.theme.OnLavenderDark
import com.animedubad.player.ui.theme.SurfaceCard
import com.animedubad.player.ui.theme.TextPrimary
import com.animedubad.player.ui.theme.TextSecondary

data class CombinedSearchResult(
    val videoId: String,
    val title: String,
    val summary: String,
    val sourceType: String,
    val sizeBytes: Long,
    val isDownloaded: Boolean,
    val localPackage: InstalledOverlayPackage? = null,
    val catalogItem: CatalogItem? = null,
)

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SearchResultsScreen(
    initialQuery: String,
    downloadedPackages: List<InstalledOverlayPackage>,
    catalogItems: List<CatalogItem>,
    isLoadingServer: Boolean,
    statusMessage: String?,
    onBack: () -> Unit,
    onRefreshServer: () -> Unit,
    onSelectResult: (CombinedSearchResult) -> Unit,
) {
    var query by remember { mutableStateOf(initialQuery) }
    var filterType by remember { mutableStateOf("all") } // all, youtube, local

    val combinedResults = remember(downloadedPackages, catalogItems, query, filterType) {
        val byId = LinkedHashMap<String, CombinedSearchResult>()
        downloadedPackages.forEach { pkg ->
            byId[pkg.manifest.videoId] = CombinedSearchResult(
                videoId = pkg.manifest.videoId,
                title = pkg.manifest.title,
                summary = pkg.manifest.summary,
                sourceType = pkg.manifest.sourceType,
                sizeBytes = pkg.totalSizeBytes,
                isDownloaded = true,
                localPackage = pkg,
            )
        }
        catalogItems.forEach { item ->
            if (!byId.containsKey(item.videoId)) {
                byId[item.videoId] = CombinedSearchResult(
                    videoId = item.videoId,
                    title = item.title,
                    summary = item.summary,
                    sourceType = item.sourceType,
                    sizeBytes = item.totalSizeBytes,
                    isDownloaded = false,
                    catalogItem = item,
                )
            }
        }

        val q = query.trim().lowercase()
        byId.values.filter { r ->
            val matchesFilter = when (filterType) {
                "youtube" -> r.sourceType == "youtube"
                "local" -> r.sourceType != "youtube"
                else -> true
            }
            val matchesQuery = q.isEmpty() ||
                r.title.lowercase().contains(q) ||
                r.videoId.lowercase().contains(q) ||
                r.summary.lowercase().contains(q)
            matchesFilter && matchesQuery
        }
    }

    Scaffold(
        containerColor = BgDeepNight,
        topBar = {
            TopAppBar(
                colors = TopAppBarDefaults.topAppBarColors(containerColor = BgDeepNight),
                title = {
                    Text(
                        text = "Resultados de búsqueda",
                        modifier = Modifier.semantics { heading() },
                    )
                },
                navigationIcon = {
                    IconButton(
                        onClick = onBack,
                        modifier = Modifier.semantics { contentDescription = "Volver al inicio" },
                    ) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = null)
                    }
                },
                actions = {
                    IconButton(
                        onClick = onRefreshServer,
                        enabled = !isLoadingServer,
                        modifier = Modifier.semantics { contentDescription = "Actualizar biblioteca del servidor" },
                    ) {
                        Icon(Icons.Default.Refresh, contentDescription = null)
                    }
                },
            )
        },
    ) { innerPadding ->
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(innerPadding)
                .padding(horizontal = 16.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            item {
                OutlinedTextField(
                    value = query,
                    onValueChange = { query = it },
                    label = { Text("Filtrar resultados") },
                    leadingIcon = { Icon(Icons.Default.Search, contentDescription = null) },
                    singleLine = true,
                    shape = RoundedCornerShape(16.dp),
                    modifier = Modifier.fillMaxWidth(),
                )
                Spacer(Modifier.height(8.dp))
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    FilterChip(
                        selected = filterType == "all",
                        onClick = { filterType = "all" },
                        label = { Text("Todos") },
                    )
                    FilterChip(
                        selected = filterType == "youtube",
                        onClick = { filterType = "youtube" },
                        label = { Text("YouTube") },
                    )
                    FilterChip(
                        selected = filterType == "local",
                        onClick = { filterType = "local" },
                        label = { Text("Local") },
                    )
                }
            }

            if (!statusMessage.isNullOrBlank()) {
                item {
                    Column(
                        modifier = Modifier
                            .fillMaxWidth()
                            .semantics(mergeDescendants = true) { liveRegion = LiveRegionMode.Polite },
                        verticalArrangement = Arrangement.spacedBy(2.dp),
                    ) {
                        Text(
                            text = ActivityStatusFormatter.HEADER_LABEL,
                            style = MaterialTheme.typography.labelSmall.copy(fontWeight = FontWeight.SemiBold),
                            color = LavenderPrimary,
                        )
                        Text(
                            text = statusMessage,
                            style = MaterialTheme.typography.bodySmall,
                            color = TextSecondary,
                        )
                    }
                }
            }

            item {
                Text(
                    text = ActivityStatusFormatter.formatSearchCount(combinedResults.size),
                    style = MaterialTheme.typography.labelLarge,
                    color = TextSecondary,
                    modifier = Modifier.semantics { liveRegion = LiveRegionMode.Polite },
                )
            }

            if (combinedResults.isEmpty()) {
                item {
                    Card(
                        shape = RoundedCornerShape(20.dp),
                        colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                        border = BorderStroke(1.dp, BorderSubtle),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text(
                            text = "No se encontraron pistas que coincidan con tu búsqueda. " +
                                "Pulsa el botón de actualizar arriba o procesa un nuevo enlace desde la pantalla principal.",
                            style = MaterialTheme.typography.bodyMedium,
                            color = TextSecondary,
                            modifier = Modifier.padding(16.dp),
                        )
                    }
                }
            } else {
                items(combinedResults, key = { "${it.isDownloaded}_${it.videoId}" }) { item ->
                    val cov = item.localPackage?.let { ExistingContentDetector.coverageOf(it.manifest) }
                        ?: when (item.catalogItem?.mode?.lowercase()) {
                            "ad" -> ExistingCoverage.AD_ONLY
                            "dub" -> ExistingCoverage.DUB_ONLY
                            else -> ExistingCoverage.AD_AND_DUB
                        }
                    val metaLine = LibraryPresentationFormatter.metadataLine(
                        mediaType = item.localPackage?.manifest?.mediaType ?: item.catalogItem?.resolvedMediaType,
                        sourceType = item.sourceType,
                        season = item.localPackage?.manifest?.season ?: item.catalogItem?.season,
                        episode = item.localPackage?.manifest?.episode ?: item.catalogItem?.episode,
                        language = item.localPackage?.manifest?.language ?: item.catalogItem?.language,
                        edition = item.localPackage?.manifest?.edition ?: item.catalogItem?.edition,
                    )
                    val availLine = LibraryPresentationFormatter.availabilitySummary(
                        status = if (item.isDownloaded) LibraryItemStatus.DOWNLOADED else LibraryItemStatus.AVAILABLE_IN_LIBRARY,
                        coverage = cov,
                    )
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
                                text = item.title,
                                style = MaterialTheme.typography.titleMedium,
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
                            if (item.summary.isNotBlank()) {
                                Text(
                                    text = item.summary,
                                    style = MaterialTheme.typography.bodySmall,
                                    color = TextSecondary,
                                    maxLines = 2,
                                    overflow = TextOverflow.Ellipsis,
                                )
                            }
                            Button(
                                onClick = { onSelectResult(item) },
                                shape = RoundedCornerShape(22.dp),
                                colors = ButtonDefaults.buttonColors(
                                    containerColor = LavenderPrimary,
                                    contentColor = OnLavenderDark,
                                ),
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .height(48.dp),
                            ) {
                                Icon(
                                    imageVector = if (item.isDownloaded) Icons.Default.PlayArrow else Icons.Default.CloudDownload,
                                    contentDescription = null,
                                )
                                Spacer(Modifier.width(8.dp))
                                Text(
                                    text = if (item.isDownloaded) "Abrir en reproductor" else "Descargar guion",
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
}
