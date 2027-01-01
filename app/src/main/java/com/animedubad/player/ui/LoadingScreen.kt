package com.animedubad.player.ui

import android.os.Handler
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Scaffold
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
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import com.animedubad.player.ui.theme.BgDeepNight
import com.animedubad.player.ui.theme.BorderSubtle
import com.animedubad.player.ui.theme.LavenderPrimary
import com.animedubad.player.ui.theme.OnLavenderDark
import com.animedubad.player.ui.theme.SurfaceCard
import com.animedubad.player.ui.theme.TextPrimary
import com.animedubad.player.ui.theme.TextSecondary
import kotlinx.coroutines.delay
import java.util.Locale

/**
 * Pantalla intermedia limpia:
 * - Porcentaje + barra + tiempo estimado restante.
 * - Al llegar ~88%-90% (o al finalizar), lee el contexto completo SOLO si la app está en primer plano.
 * - Si la descarga llega al 100% mientras aún está narrando el contexto, espera a que termine
 *   de hablar (o que el usuario pulse "Ir al reproductor") antes de arrancar el video.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun LoadingScreen(
    videoId: String,
    progressPercent: Int,
    liveSummary: String,
    isDownloadReady: Boolean,
    autoReadSummary: Boolean,
    adVoiceName: String,
    ttsBaseSpeed: Float,
    errorMessage: String?,
    onReadyToOpenPlayer: () -> Unit,
    onCancel: () -> Unit,
    onRetry: () -> Unit,
    onOpenOriginalAnyway: () -> Unit,
    stageMessage: String = "",
) {
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current
    val currentView = LocalView.current
    val mainHandler = remember { Handler(Looper.getMainLooper()) }

    // Mantener pantalla activa durante subida/descarga para evitar que HyperOS corte el socket Wi-Fi
    DisposableEffect(currentView) {
        currentView.keepScreenOn = true
        onDispose { currentView.keepScreenOn = false }
    }
    val clampedPct = progressPercent.coerceIn(0, 100)
    val announcedPct = (clampedPct / 5) * 5

    val startTimeMs = remember(videoId) { System.currentTimeMillis() }
    var nowMs by remember(videoId) { mutableLongStateOf(System.currentTimeMillis()) }
    LaunchedEffect(videoId, errorMessage, isDownloadReady) {
        while (errorMessage == null && !isDownloadReady && clampedPct < 100) {
            delay(1000L)
            nowMs = System.currentTimeMillis()
        }
    }

    val etaText = remember(clampedPct, nowMs, errorMessage, isDownloadReady) {
        if (errorMessage != null) {
            ""
        } else if (isDownloadReady || clampedPct >= 100) {
            "Video listo. Iniciando al terminar el contexto..."
        } else if (clampedPct < 12) {
            "Calculando tiempo estimado..."
        } else {
            val elapsedSec = ((nowMs - startTimeMs) / 1000L).coerceAtLeast(1L)
            val estRemaining = ((elapsedSec * (100L - clampedPct)) / clampedPct).coerceAtLeast(3L)
            val mins = estRemaining / 60L
            val secs = estRemaining % 60L
            if (mins > 0L) {
                "Tiempo estimado restante: ~$mins min ${secs} s"
            } else {
                "Tiempo estimado restante: ~$secs s"
            }
        }
    }

    var isAppInForeground by remember {
        mutableStateOf(lifecycleOwner.lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED))
    }
    var ttsReady by remember { mutableStateOf(false) }
    var summaryStarted by remember(videoId) { mutableStateOf(false) }
    var isSpeakingSummary by remember(videoId) { mutableStateOf(false) }
    var summaryFinished by remember(videoId) { mutableStateOf(false) }
    var playerOpened by remember(videoId) { mutableStateOf(false) }

    val loadingTts = remember {
        var instance: TextToSpeech? = null
        instance = TextToSpeech(context.applicationContext) { status ->
            if (status == TextToSpeech.SUCCESS) {
                val mx = Locale("es", "MX")
                val res = instance?.setLanguage(mx)
                if (res == TextToSpeech.LANG_MISSING_DATA || res == TextToSpeech.LANG_NOT_SUPPORTED) {
                    instance?.setLanguage(Locale("es", "ES"))
                }
                if (adVoiceName.isNotBlank()) {
                    val v = runCatching { instance?.voices?.firstOrNull { it.name == adVoiceName } }.getOrNull()
                    if (v != null) runCatching { instance?.voice = v }
                }
                instance?.setSpeechRate(ttsBaseSpeed.coerceIn(0.75f, 1.8f))
                instance?.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
                    override fun onStart(utteranceId: String?) {
                        mainHandler.post { isSpeakingSummary = true }
                    }

                    override fun onDone(utteranceId: String?) {
                        mainHandler.post {
                            isSpeakingSummary = false
                            summaryFinished = true
                        }
                    }

                    @Deprecated("Deprecated in Java")
                    override fun onError(utteranceId: String?) {
                        mainHandler.post {
                            isSpeakingSummary = false
                            summaryFinished = true
                        }
                    }
                })
                ttsReady = true
            }
        }
        instance
    }

    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_RESUME -> isAppInForeground = true
                Lifecycle.Event.ON_PAUSE, Lifecycle.Event.ON_STOP -> {
                    isAppInForeground = false
                    loadingTts?.stop()
                    isSpeakingSummary = false
                    if (summaryStarted) summaryFinished = true
                }
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose {
            lifecycleOwner.lifecycle.removeObserver(observer)
        }
    }

    // Disparar lectura del contexto cerca del final (~88% o al estar listo) solo en primer plano
    LaunchedEffect(clampedPct, isDownloadReady, liveSummary, ttsReady, autoReadSummary, isAppInForeground) {
        if (!autoReadSummary || !ttsReady || !isAppInForeground || summaryStarted) return@LaunchedEffect
        val clean = liveSummary.trim()
        if (clean.isNotBlank() && (clampedPct >= 88 || isDownloadReady)) {
            summaryStarted = true
            isSpeakingSummary = true
            loadingTts?.speak("Contexto del video: $clean", TextToSpeech.QUEUE_FLUSH, null, "final_context")
        }
    }

    // Pasar al reproductor en cuanto la descarga esté lista Y haya terminado de leer el contexto
    LaunchedEffect(isDownloadReady, isSpeakingSummary, summaryStarted, summaryFinished, autoReadSummary, isAppInForeground, liveSummary) {
        if (!isDownloadReady || playerOpened) return@LaunchedEffect
        val shouldWaitForSummary = autoReadSummary &&
            isAppInForeground &&
            liveSummary.isNotBlank() &&
            (!summaryFinished && (isSpeakingSummary || !summaryStarted))
        if (!shouldWaitForSummary) {
            playerOpened = true
            onReadyToOpenPlayer()
        }
    }

    DisposableEffect(Unit) {
        onDispose {
            loadingTts?.stop()
            loadingTts?.shutdown()
        }
    }

    Scaffold(
        containerColor = BgDeepNight,
        topBar = {
            TopAppBar(
                colors = TopAppBarDefaults.topAppBarColors(containerColor = BgDeepNight),
                title = {
                    Text(
                        text = "Preparando audio accesible",
                        modifier = Modifier.semantics { heading() },
                    )
                },
                navigationIcon = {
                    IconButton(
                        onClick = onCancel,
                        modifier = Modifier.semantics { contentDescription = "Cancelar y volver al inicio" },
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
                .padding(innerPadding)
                .verticalScroll(rememberScrollState())
                .padding(24.dp),
            verticalArrangement = Arrangement.Center,
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            Text(
                text = "$clampedPct%",
                style = MaterialTheme.typography.displayMedium,
                modifier = Modifier.clearAndSetSemantics {
                    liveRegion = LiveRegionMode.Polite
                    contentDescription = "Avance $announcedPct por ciento"
                },
            )

            Spacer(Modifier.height(14.dp))

            LinearProgressIndicator(
                progress = { clampedPct / 100f },
                modifier = Modifier
                    .fillMaxWidth()
                    .height(12.dp)
                    .semantics {
                        contentDescription = "Barra de progreso al $clampedPct por ciento"
                    },
            )

            if (stageMessage.isNotBlank() && errorMessage == null) {
                Spacer(Modifier.height(12.dp))
                Text(
                    text = stageMessage,
                    style = MaterialTheme.typography.bodyLarge,
                    color = TextPrimary,
                )
            }

            if (etaText.isNotBlank()) {
                Spacer(Modifier.height(12.dp))
                Text(
                    text = etaText,
                    style = MaterialTheme.typography.bodyMedium,
                    color = TextSecondary,
                )
            }

            if (errorMessage != null) {
                Spacer(Modifier.height(16.dp))
                Card(
                    shape = RoundedCornerShape(20.dp),
                    colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                    border = BorderStroke(1.dp, BorderSubtle),
                    modifier = Modifier
                        .fillMaxWidth()
                        .semantics { liveRegion = LiveRegionMode.Polite },
                ) {
                    Column(
                        modifier = Modifier.padding(16.dp),
                        verticalArrangement = Arrangement.spacedBy(6.dp),
                    ) {
                        Text(
                            text = "No se pudo completar la descarga",
                            style = MaterialTheme.typography.titleSmall,
                            color = TextPrimary,
                        )
                        Text(
                            text = errorMessage,
                            style = MaterialTheme.typography.bodyMedium,
                            color = TextSecondary,
                        )
                    }
                }
            }

            if (liveSummary.isNotBlank()) {
                Spacer(Modifier.height(16.dp))
                Card(
                    shape = RoundedCornerShape(20.dp),
                    colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                    border = BorderStroke(1.dp, BorderSubtle),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Column(
                        modifier = Modifier.padding(16.dp),
                        verticalArrangement = Arrangement.spacedBy(6.dp),
                    ) {
                        Text(
                            text = "Contexto y resumen",
                            style = MaterialTheme.typography.titleSmall,
                            color = LavenderPrimary,
                            modifier = Modifier.semantics { heading() },
                        )
                        Text(
                            text = liveSummary,
                            style = MaterialTheme.typography.bodyMedium,
                            color = TextPrimary,
                        )
                    }
                }
            }

            Spacer(Modifier.height(24.dp))

            if (isDownloadReady && isSpeakingSummary) {
                Button(
                    onClick = {
                        loadingTts?.stop()
                        isSpeakingSummary = false
                        summaryFinished = true
                        if (!playerOpened) {
                            playerOpened = true
                            onReadyToOpenPlayer()
                        }
                    },
                    shape = RoundedCornerShape(24.dp),
                    colors = ButtonDefaults.buttonColors(
                        containerColor = LavenderPrimary,
                        contentColor = OnLavenderDark,
                    ),
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(52.dp),
                ) {
                    Text("Saltar contexto e ir al reproductor")
                }
                Spacer(Modifier.height(10.dp))
            }

            if (errorMessage != null) {
                Button(
                    onClick = onRetry,
                    shape = RoundedCornerShape(24.dp),
                    colors = ButtonDefaults.buttonColors(
                        containerColor = LavenderPrimary,
                        contentColor = OnLavenderDark,
                    ),
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(52.dp),
                ) {
                    Text("Reintentar descarga")
                }
                Spacer(Modifier.height(10.dp))
                OutlinedButton(
                    onClick = onOpenOriginalAnyway,
                    shape = RoundedCornerShape(24.dp),
                    border = BorderStroke(1.dp, BorderSubtle),
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(52.dp),
                ) {
                    Text("Abrir solo el video original en el reproductor")
                }
                Spacer(Modifier.height(10.dp))
            }

            OutlinedButton(
                onClick = onCancel,
                shape = RoundedCornerShape(24.dp),
                border = BorderStroke(1.dp, BorderSubtle),
                modifier = Modifier
                    .fillMaxWidth()
                    .height(52.dp),
            ) {
                Text("Cancelar y volver")
            }
        }
    }
}
