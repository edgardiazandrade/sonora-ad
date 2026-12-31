package com.animedubad.player.ui

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.view.accessibility.AccessibilityManager
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.clickable
import androidx.compose.foundation.focusable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ExpandLess
import androidx.compose.material.icons.filled.ExpandMore
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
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
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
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
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.animedubad.player.player.DeviceVoiceOption
import com.animedubad.player.player.TtsCatalogSnapshot
import com.animedubad.player.player.loadInstalledSpanishVoicesCatalog
import com.animedubad.player.ui.theme.BgDeepNight
import com.animedubad.player.ui.theme.BorderSubtle
import com.animedubad.player.ui.theme.LavenderPrimary
import com.animedubad.player.ui.theme.OnLavenderDark
import com.animedubad.player.ui.theme.SurfaceCard
import com.animedubad.player.ui.theme.SurfaceCardElevated
import com.animedubad.player.ui.theme.TextPrimary
import com.animedubad.player.ui.theme.TextSecondary
import java.util.Locale

/**
 * Controlador determinista para muestras automáticas de voz con TalkBack y muestras manuales:
 * - Solo reproduce automáticamente cuando TalkBack está activo, la pantalla está visible y el foco
 *   corresponde a una opción real de voz.
 * - Evita reproducciones por recomposición, foco repetido o al regresar de otra pantalla.
 * - Detiene la muestra anterior antes de iniciar una nueva (cero solapamiento) y libera recursos al salir.
 */
class VoicePreviewFocusController(
    private val onStopAudio: () -> Unit,
    private val onScheduleSample: (voiceName: String, sampleText: String, delayMs: Long) -> Unit,
    private val onReleaseResources: () -> Unit = {},
    private val talkBackDelayMs: Long = 450L,
) {
    var isScreenActive: Boolean = true
        private set
    var isReleased: Boolean = false
        private set
    var activeFocusedKey: String? = null
        private set
    var playingVoiceKey: String? = null
        private set

    fun onVoiceFocused(
        voiceKey: String,
        voiceName: String,
        sampleText: String,
        isTalkBackEnabled: Boolean,
        isValidVoiceOption: Boolean,
    ): Boolean {
        if (isReleased || !isScreenActive || !isTalkBackEnabled || !isValidVoiceOption) return false
        if (voiceKey.isBlank() || voiceName.isBlank() || sampleText.isBlank()) return false
        if (activeFocusedKey == voiceKey) return false
        activeFocusedKey = voiceKey
        playingVoiceKey = voiceKey
        onStopAudio()
        onScheduleSample(voiceName, sampleText, talkBackDelayMs)
        return true
    }

    fun onManualPreview(voiceKey: String, voiceName: String, sampleText: String): Boolean {
        if (isReleased || !isScreenActive || voiceName.isBlank() || sampleText.isBlank()) return false
        playingVoiceKey = voiceKey
        onStopAudio()
        onScheduleSample(voiceName, sampleText, 120L)
        return true
    }

    fun onStop() {
        playingVoiceKey = null
        onStopAudio()
    }

    fun onCategoryCollapsedOrChanged() {
        activeFocusedKey = null
        playingVoiceKey = null
        onStopAudio()
    }

    fun onScreenVisibilityChanged(active: Boolean) {
        isScreenActive = active
        activeFocusedKey = null
        if (!active) {
            playingVoiceKey = null
            onStopAudio()
        }
    }

    fun release() {
        if (isReleased) return
        isReleased = true
        isScreenActive = false
        activeFocusedKey = null
        playingVoiceKey = null
        onStopAudio()
        onReleaseResources()
    }
}

/**
 * Asistente accesible de configuración inicial de Sonora AD (4 pasos).
 * - Paso 1: Bienvenida.
 * - Paso 2: Selección de voces en acordeón desplegable (se guarda y contrae al elegir;
 *           con vista previa controlada en TalkBack y botones explícitos sin TalkBack).
 * - Paso 3: Audiodescripción extendida + acceso opcional a Configuración avanzada (API / cuota).
 * - Paso 4: Confirmación.
 * Conserva siempre los valores ya configurados al reabrirse y nunca altera la voz global de TalkBack.
 */
@Composable
fun OnboardingScreen(
    initialAdVoice: String,
    initialMaleVoice: String,
    initialFemaleVoice: String,
    initialExtraVoice: String,
    initialExtendedAd: Boolean,
    initialApiKey: String,
    initialDailyTokenLimit: Long,
    onSkip: () -> Unit,
    onComplete: (
        adVoice: String,
        maleVoice: String,
        femaleVoice: String,
        extraVoice: String,
        extendedAd: Boolean,
        apiKey: String,
        dailyTokenLimit: Long,
    ) -> Unit,
) {
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current
    val accessibilityManager = remember {
        context.getSystemService(Context.ACCESSIBILITY_SERVICE) as? AccessibilityManager
    }
    var isTalkBackEnabled by remember {
        mutableStateOf(accessibilityManager?.isTouchExplorationEnabled == true)
    }

    DisposableEffect(accessibilityManager) {
        val listener = AccessibilityManager.TouchExplorationStateChangeListener { enabled ->
            isTalkBackEnabled = enabled
        }
        accessibilityManager?.addTouchExplorationStateChangeListener(listener)
        onDispose {
            accessibilityManager?.removeTouchExplorationStateChangeListener(listener)
        }
    }

    var step by remember { mutableIntStateOf(1) }
    var catalog by remember { mutableStateOf<TtsCatalogSnapshot?>(null) }

    var adVoice by remember { mutableStateOf(initialAdVoice) }
    var maleVoice by remember { mutableStateOf(initialMaleVoice) }
    var femaleVoice by remember { mutableStateOf(initialFemaleVoice) }
    var extraVoice by remember { mutableStateOf(initialExtraVoice) }
    var extendedAd by remember { mutableStateOf(initialExtendedAd) }
    var expandedCategory by remember { mutableIntStateOf(-1) }
    var apiKeyInput by remember { mutableStateOf(initialApiKey) }
    var limitInput by remember { mutableStateOf(initialDailyTokenLimit.toString()) }
    var showAdvancedDialog by remember { mutableStateOf(false) }
    var statusAnnouncement by remember { mutableStateOf("Paso 1 de 4: Bienvenida a SonorAD.") }

    // Motor TTS dedicado solo para muestras breves dentro del asistente (sin alterar TalkBack)
    val previewHandler = remember { Handler(Looper.getMainLooper()) }
    var previewTts by remember { mutableStateOf<TextToSpeech?>(null) }

    val previewController = remember {
        VoicePreviewFocusController(
            onStopAudio = {
                previewHandler.removeCallbacksAndMessages(null)
                runCatching { previewTts?.stop() }
            },
            onScheduleSample = { voiceName, sampleText, delayMs ->
                previewHandler.postDelayed({
                    val tts = previewTts ?: return@postDelayed
                    runCatching {
                        if (voiceName.isNotBlank()) {
                            tts.voices?.firstOrNull { it.name == voiceName }?.let { tts.voice = it }
                        }
                        tts.setSpeechRate(1.05f)
                        tts.speak(sampleText, TextToSpeech.QUEUE_FLUSH, null, "onboarding_sample_${System.nanoTime()}")
                    }
                }, delayMs)
            },
            onReleaseResources = {
                runCatching { previewTts?.shutdown() }
                previewTts = null
            },
        )
    }

    fun stopPreview() {
        previewController.onStop()
    }

    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_RESUME -> previewController.onScreenVisibilityChanged(true)
                Lifecycle.Event.ON_PAUSE, Lifecycle.Event.ON_STOP -> previewController.onScreenVisibilityChanged(false)
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose {
            lifecycleOwner.lifecycle.removeObserver(observer)
        }
    }

    LaunchedEffect(Unit) {
        loadInstalledSpanishVoicesCatalog(context) { snap ->
            catalog = snap
            // Aplicar selección inteligente solo en categorías que aún estén vacías
            if (adVoice.isBlank() && snap.defaults.adVoice.isNotBlank()) adVoice = snap.defaults.adVoice
            if (maleVoice.isBlank() && snap.defaults.maleVoice.isNotBlank()) maleVoice = snap.defaults.maleVoice
            if (femaleVoice.isBlank() && snap.defaults.femaleVoice.isNotBlank()) femaleVoice = snap.defaults.femaleVoice
            if (extraVoice.isBlank() && snap.defaults.extraVoice.isNotBlank()) extraVoice = snap.defaults.extraVoice

            val enginePkg = snap.engine.packageName
            val initListener = TextToSpeech.OnInitListener { status ->
                if (status == TextToSpeech.SUCCESS) {
                    runCatching {
                        val res = previewTts?.setLanguage(Locale("es", "MX"))
                        if (res == TextToSpeech.LANG_MISSING_DATA || res == TextToSpeech.LANG_NOT_SUPPORTED) {
                            previewTts?.setLanguage(Locale("es", "US"))
                        }
                    }
                }
            }
            previewTts = if (enginePkg != null) {
                TextToSpeech(context.applicationContext, initListener, enginePkg)
            } else {
                TextToSpeech(context.applicationContext, initListener)
            }
        }
    }

    DisposableEffect(Unit) {
        onDispose {
            previewController.release()
        }
    }

    LaunchedEffect(step) {
        previewController.onCategoryCollapsedOrChanged()
        expandedCategory = -1
        statusAnnouncement = when (step) {
            1 -> "Paso 1 de 4: Bienvenida a SonorAD."
            2 -> "Paso 2 de 4: Selección de voces en español."
            3 -> "Paso 3 de 4: Audiodescripción extendida y preferencias."
            else -> "Paso 4 de 4: Confirmación de ajustes."
        }
    }

    val voicesByName = catalog?.voices?.associateBy { it.name }.orEmpty()
    fun friendlyVoice(vName: String): String =
        voicesByName[vName]?.label ?: if (vName.isBlank()) "Automática recomendada" else vName

    Scaffold(containerColor = BgDeepNight) { innerPadding ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(innerPadding)
                .padding(horizontal = 18.dp, vertical = 14.dp)
                .verticalScroll(rememberScrollState()),
            verticalArrangement = Arrangement.spacedBy(14.dp),
        ) {
            Text(
                text = "Paso $step de 4",
                style = MaterialTheme.typography.labelLarge.copy(fontWeight = FontWeight.Bold),
                color = LavenderPrimary,
                modifier = Modifier.clearAndSetSemantics {
                    liveRegion = LiveRegionMode.Polite
                    contentDescription = statusAnnouncement
                },
            )

            when (step) {
                // PANTALLA 1: BIENVENIDA
                1 -> {
                    SonorAdWordmark(
                        fontSize = 30.sp,
                        isHeading = true,
                    )
                    Text(
                        text = "Hola, bienvenido a SonorAD",
                        style = MaterialTheme.typography.titleLarge.copy(fontWeight = FontWeight.Bold),
                        color = TextPrimary,
                    )
                    Card(
                        shape = RoundedCornerShape(18.dp),
                        colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                        border = BorderStroke(1.dp, BorderSubtle),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Column(
                            modifier = Modifier.padding(16.dp),
                            verticalArrangement = Arrangement.spacedBy(10.dp),
                        ) {
                            Text(
                                text = "SonorAD convierte videos y guiones en experiencias accesibles con audiodescripción y doblaje en español.",
                                style = MaterialTheme.typography.bodyLarge,
                                color = TextPrimary,
                            )
                            HorizontalDivider(color = BorderSubtle)
                            OnboardingFeatureItem(
                                title = "Audiodescripción",
                                description = "Narra escenas, gestos, acciones y textos en pantalla durante las pausas.",
                            )
                            OnboardingFeatureItem(
                                title = "Doblaje",
                                description = "Traduce y lee los diálogos al español mexicano con voces distintas por personaje.",
                            )
                            OnboardingFeatureItem(
                                title = "Biblioteca comunitaria y enlaces",
                                description = "Descarga guiones ligeros de la comunidad o procesa enlaces públicos de YouTube.",
                            )
                            OnboardingFeatureItem(
                                title = "Archivos locales",
                                description = "Selecciona videos guardados en tu teléfono para analizarlos y reproducirlos con accesibilidad.",
                            )
                        }
                    }

                    Spacer(Modifier.height(6.dp))
                    Button(
                        onClick = { step = 2 },
                        shape = RoundedCornerShape(24.dp),
                        colors = ButtonDefaults.buttonColors(
                            containerColor = LavenderPrimary,
                            contentColor = OnLavenderDark,
                        ),
                        modifier = Modifier
                            .fillMaxWidth()
                            .heightIn(min = 52.dp),
                    ) {
                        Text("Siguiente", fontWeight = FontWeight.Bold)
                    }
                    OutlinedButton(
                        onClick = {
                            stopPreview()
                            onSkip()
                        },
                        shape = RoundedCornerShape(24.dp),
                        border = BorderStroke(1.dp, BorderSubtle),
                        modifier = Modifier
                            .fillMaxWidth()
                            .heightIn(min = 50.dp),
                    ) {
                        Text("Configurar después", color = TextPrimary)
                    }
                }

                // PANTALLA 2: SELECCIÓN DE VOCES TIPO ACORDEÓN
                2 -> {
                    val categories = listOf(
                        Triple(0, "Narrador / audiodescripción", "Ejemplo de audiodescripción: una puerta se abre lentamente hacia un pasillo iluminado."),
                        Triple(1, "Personajes masculinos", "Ejemplo de voz masculina: vamos por el sendero del norte antes de que anochezca."),
                        Triple(2, "Personajes femeninos", "Ejemplo de voz femenina: creo que encontré la pista que estábamos buscando."),
                        Triple(3, "Voces adicionales", "Ejemplo de voz adicional: atención, el tren saldrá en pocos minutos."),
                    )

                    fun currentVoiceFor(catIdx: Int): String = when (catIdx) {
                        0 -> adVoice
                        1 -> maleVoice
                        2 -> femaleVoice
                        else -> extraVoice
                    }

                    fun setVoiceFor(catIdx: Int, vName: String) {
                        when (catIdx) {
                            0 -> adVoice = vName
                            1 -> maleVoice = vName
                            2 -> femaleVoice = vName
                            else -> extraVoice = vName
                        }
                    }

                    Text(
                        text = "Selección de voces",
                        style = MaterialTheme.typography.headlineSmall.copy(fontWeight = FontWeight.Bold),
                        color = TextPrimary,
                        modifier = Modifier.semantics { heading() },
                    )

                    val snap = catalog
                    val voices: List<DeviceVoiceOption> = snap?.voices.orEmpty()

                    Card(
                        shape = RoundedCornerShape(16.dp),
                        colors = CardDefaults.cardColors(containerColor = SurfaceCardElevated),
                        border = BorderStroke(1.dp, BorderSubtle),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Column(
                            modifier = Modifier.padding(14.dp),
                            verticalArrangement = Arrangement.spacedBy(6.dp),
                        ) {
                            Text(
                                text = "Motor TTS de Sonora AD: ${snap?.engine?.label ?: "Detectando motores..."}",
                                style = MaterialTheme.typography.bodyMedium.copy(fontWeight = FontWeight.SemiBold),
                                color = TextPrimary,
                            )
                            Text(
                                text = "Toca una categoría para desplegar las voces disponibles. Al elegir una voz, se guardará y la lista se contraerá automáticamente. Esta selección no cambia la voz de TalkBack.",
                                style = MaterialTheme.typography.bodySmall,
                                color = TextSecondary,
                            )
                            if (!snap?.engine?.notice.isNullOrBlank()) {
                                Text(
                                    text = snap?.engine?.notice.orEmpty(),
                                    style = MaterialTheme.typography.bodySmall,
                                    color = LavenderPrimary,
                                )
                            }
                        }
                    }

                    categories.forEach { (catIdx, catTitle, sampleText) ->
                        val isExpanded = expandedCategory == catIdx
                        val selectedVoiceName = currentVoiceFor(catIdx)
                        val selectedVoiceFriendly = friendlyVoice(selectedVoiceName)

                        Card(
                            shape = RoundedCornerShape(16.dp),
                            colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                            border = BorderStroke(
                                width = if (isExpanded) 2.dp else 1.dp,
                                color = if (isExpanded) LavenderPrimary else BorderSubtle,
                            ),
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Column(modifier = Modifier.fillMaxWidth()) {
                                Row(
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .clickable {
                                            previewController.onCategoryCollapsedOrChanged()
                                            expandedCategory = if (isExpanded) -1 else catIdx
                                        }
                                        .padding(14.dp)
                                        .clearAndSetSemantics {
                                            role = Role.Button
                                            stateDescription = if (isExpanded) "Desplegado" else "Contraído"
                                            contentDescription = "$catTitle. Voz actual: $selectedVoiceFriendly"
                                        },
                                    verticalAlignment = Alignment.CenterVertically,
                                    horizontalArrangement = Arrangement.SpaceBetween,
                                ) {
                                    Column(modifier = Modifier.weight(1f)) {
                                        Text(
                                            text = catTitle,
                                            style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.Bold),
                                            color = if (isExpanded) LavenderPrimary else TextPrimary,
                                        )
                                        Text(
                                            text = "Actual: $selectedVoiceFriendly",
                                            style = MaterialTheme.typography.bodySmall,
                                            color = TextSecondary,
                                        )
                                    }
                                    Icon(
                                        imageVector = if (isExpanded) Icons.Default.ExpandLess else Icons.Default.ExpandMore,
                                        contentDescription = null,
                                        tint = LavenderPrimary,
                                    )
                                }

                                AnimatedVisibility(visible = isExpanded) {
                                    Column(
                                        modifier = Modifier
                                            .fillMaxWidth()
                                            .padding(start = 12.dp, end = 12.dp, bottom = 12.dp),
                                        verticalArrangement = Arrangement.spacedBy(8.dp),
                                    ) {
                                        if (voices.isEmpty()) {
                                            Text(
                                                text = "No se detectaron voces adicionales en español; Sonora AD usará la voz automática del motor TTS instalado.",
                                                style = MaterialTheme.typography.bodySmall,
                                                color = TextSecondary,
                                            )
                                        } else {
                                            voices.take(12).forEach { voiceOpt ->
                                                val isSelected = selectedVoiceName == voiceOpt.name
                                                val previewKey = "${catIdx}_${voiceOpt.name}"
                                                Card(
                                                    shape = RoundedCornerShape(14.dp),
                                                    colors = CardDefaults.cardColors(
                                                        containerColor = if (isSelected) SurfaceCardElevated else BgDeepNight,
                                                    ),
                                                    border = BorderStroke(
                                                        width = if (isSelected) 2.dp else 1.dp,
                                                        color = if (isSelected) LavenderPrimary else BorderSubtle,
                                                    ),
                                                    modifier = Modifier
                                                        .fillMaxWidth()
                                                        .then(
                                                            if (isTalkBackEnabled) {
                                                                Modifier
                                                                    .onFocusChanged { focusState ->
                                                                        if (focusState.isFocused) {
                                                                            previewController.onVoiceFocused(
                                                                                voiceKey = previewKey,
                                                                                voiceName = voiceOpt.name,
                                                                                sampleText = sampleText,
                                                                                isTalkBackEnabled = isTalkBackEnabled,
                                                                                isValidVoiceOption = true,
                                                                            )
                                                                        }
                                                                    }
                                                                    .focusable()
                                                            } else {
                                                                Modifier
                                                            }
                                                        )
                                                        .selectable(
                                                            selected = isSelected,
                                                            role = Role.RadioButton,
                                                            onClick = {
                                                                previewController.onCategoryCollapsedOrChanged()
                                                                setVoiceFor(catIdx, voiceOpt.name)
                                                                expandedCategory = -1
                                                            },
                                                        )
                                                        .semantics {
                                                            stateDescription = if (isSelected) "Seleccionada" else "No seleccionada"
                                                        },
                                                ) {
                                                    Column(
                                                        modifier = Modifier.padding(12.dp),
                                                        verticalArrangement = Arrangement.spacedBy(6.dp),
                                                    ) {
                                                        Text(
                                                            text = if (isSelected) "${voiceOpt.label} • Seleccionada" else voiceOpt.label,
                                                            style = MaterialTheme.typography.bodyMedium.copy(
                                                                fontWeight = if (isSelected) FontWeight.Bold else FontWeight.Medium,
                                                            ),
                                                            color = if (isSelected) LavenderPrimary else TextPrimary,
                                                        )
                                                        Row(
                                                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                                                            verticalAlignment = Alignment.CenterVertically,
                                                        ) {
                                                            OutlinedButton(
                                                                onClick = {
                                                                    previewController.onManualPreview(
                                                                        voiceKey = previewKey,
                                                                        voiceName = voiceOpt.name,
                                                                        sampleText = sampleText,
                                                                    )
                                                                },
                                                                shape = RoundedCornerShape(20.dp),
                                                                modifier = Modifier.heightIn(min = 48.dp),
                                                            ) {
                                                                Text("Escuchar muestra", color = TextPrimary)
                                                            }
                                                            TextButton(
                                                                onClick = { previewController.onStop() },
                                                                modifier = Modifier.heightIn(min = 48.dp),
                                                            ) {
                                                                Text("Detener", color = TextSecondary)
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
                    }

                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        OutlinedButton(
                            onClick = { step = 1 },
                            shape = RoundedCornerShape(24.dp),
                            modifier = Modifier
                                .weight(1f)
                                .heightIn(min = 50.dp),
                        ) {
                            Text("Atrás", color = TextPrimary)
                        }
                        Button(
                            onClick = { step = 3 },
                            shape = RoundedCornerShape(24.dp),
                            colors = ButtonDefaults.buttonColors(
                                containerColor = LavenderPrimary,
                                contentColor = OnLavenderDark,
                            ),
                            modifier = Modifier
                                .weight(1f)
                                .heightIn(min = 50.dp),
                        ) {
                            Text("Siguiente", fontWeight = FontWeight.Bold)
                        }
                    }
                }

                // PANTALLA 3: AUDIODESCRIPCIÓN EXTENDIDA Y CONFIGURACIÓN AVANZADA OPCIONAL
                3 -> {
                    Text(
                        text = "Audiodescripción y preferencias",
                        style = MaterialTheme.typography.headlineSmall.copy(fontWeight = FontWeight.Bold),
                        color = TextPrimary,
                        modifier = Modifier.semantics { heading() },
                    )
                    Card(
                        shape = RoundedCornerShape(18.dp),
                        colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                        border = BorderStroke(1.dp, BorderSubtle),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Column(
                            modifier = Modifier.padding(16.dp),
                            verticalArrangement = Arrangement.spacedBy(12.dp),
                        ) {
                            Row(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .toggleable(
                                        value = extendedAd,
                                        role = Role.Switch,
                                        onValueChange = { extendedAd = it },
                                    )
                                    .padding(vertical = 4.dp),
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.SpaceBetween,
                            ) {
                                Column(modifier = Modifier.weight(1f)) {
                                    Text(
                                        text = "Audiodescripción extendida",
                                        style = MaterialTheme.typography.titleMedium.copy(fontWeight = FontWeight.Bold),
                                        color = TextPrimary,
                                    )
                                    Text(
                                        text = "Pausa brevemente el video cuando una descripción necesita más tiempo y lo reanuda automáticamente al terminar.",
                                        style = MaterialTheme.typography.bodySmall,
                                        color = TextSecondary,
                                    )
                                }
                                Switch(
                                    checked = extendedAd,
                                    onCheckedChange = null,
                                )
                            }

                            Text(
                                text = if (extendedAd) {
                                    "Con AD extendida escucharás todas las descripciones completas. Siempre podrás cambiarla en el reproductor sin perder segmentos."
                                } else {
                                    "En modo AD normal el video no se pausa; si una descripción no cabe en la pausa del diálogo, puede omitirse durante la reproducción, pero sigue guardada si luego activas AD extendida."
                                },
                                style = MaterialTheme.typography.bodySmall,
                                color = LavenderPrimary,
                            )

                            HorizontalDivider(color = BorderSubtle)

                            Text(
                                text = "Opciones avanzadas (opcional)",
                                style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.SemiBold),
                                color = TextPrimary,
                            )
                            Text(
                                text = "Sonora AD funciona sin introducir ninguna clave API. Si deseas usar tu propia clave de Gemini o ajustar el tope diario, puedes abrir Configuración avanzada.",
                                style = MaterialTheme.typography.bodySmall,
                                color = TextSecondary,
                            )
                            OutlinedButton(
                                onClick = { showAdvancedDialog = true },
                                shape = RoundedCornerShape(20.dp),
                                border = BorderStroke(1.dp, BorderSubtle),
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .heightIn(min = 48.dp),
                            ) {
                                Text("Configuración avanzada (API y cuota)", color = TextPrimary)
                            }
                        }
                    }

                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        OutlinedButton(
                            onClick = { step = 2 },
                            shape = RoundedCornerShape(24.dp),
                            modifier = Modifier
                                .weight(1f)
                                .heightIn(min = 50.dp),
                        ) {
                            Text("Atrás", color = TextPrimary)
                        }
                        Button(
                            onClick = { step = 4 },
                            shape = RoundedCornerShape(24.dp),
                            colors = ButtonDefaults.buttonColors(
                                containerColor = LavenderPrimary,
                                contentColor = OnLavenderDark,
                            ),
                            modifier = Modifier
                                .weight(1f)
                                .heightIn(min = 50.dp),
                        ) {
                            Text("Siguiente", fontWeight = FontWeight.Bold)
                        }
                    }
                }

                // PANTALLA 4: CONFIRMACIÓN
                else -> {
                    val parsedLimit = limitInput.toLongOrNull()?.coerceIn(10_000L, 2_000_000L)
                        ?: initialDailyTokenLimit

                    Text(
                        text = "Confirmación",
                        style = MaterialTheme.typography.headlineSmall.copy(fontWeight = FontWeight.Bold),
                        color = TextPrimary,
                        modifier = Modifier.semantics { heading() },
                    )
                    Card(
                        shape = RoundedCornerShape(18.dp),
                        colors = CardDefaults.cardColors(containerColor = SurfaceCard),
                        border = BorderStroke(1.dp, BorderSubtle),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Column(
                            modifier = Modifier.padding(16.dp),
                            verticalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            Text("Motor TTS: ${catalog?.engine?.label ?: "Predeterminado"}", color = TextPrimary)
                            Text("Narrador AD: ${friendlyVoice(adVoice)}", color = TextSecondary)
                            Text("Personajes masculinos: ${friendlyVoice(maleVoice)}", color = TextSecondary)
                            Text("Personajes femeninos: ${friendlyVoice(femaleVoice)}", color = TextSecondary)
                            Text("Voces adicionales: ${friendlyVoice(extraVoice)}", color = TextSecondary)
                            HorizontalDivider(color = BorderSubtle)
                            Text(
                                text = "Audiodescripción extendida: ${if (extendedAd) "Activada" else "Desactivada (modo normal)"}",
                                color = TextPrimary,
                            )
                            Text(
                                text = "Configuración avanzada (API): ${if (apiKeyInput.isBlank()) "Predeterminada del servidor" else "Clave personal configurada"}",
                                color = TextSecondary,
                            )
                        }
                    }

                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        OutlinedButton(
                            onClick = { step = 3 },
                            shape = RoundedCornerShape(24.dp),
                            modifier = Modifier
                                .weight(1f)
                                .heightIn(min = 50.dp),
                        ) {
                            Text("Atrás", color = TextPrimary)
                        }
                        Button(
                            onClick = {
                                stopPreview()
                                onComplete(
                                    adVoice,
                                    maleVoice,
                                    femaleVoice,
                                    extraVoice,
                                    extendedAd,
                                    apiKeyInput.trim(),
                                    parsedLimit,
                                )
                            },
                            shape = RoundedCornerShape(24.dp),
                            colors = ButtonDefaults.buttonColors(
                                containerColor = LavenderPrimary,
                                contentColor = OnLavenderDark,
                            ),
                            modifier = Modifier
                                .weight(1f)
                                .heightIn(min = 52.dp),
                        ) {
                            Text("Guardar y finalizar", fontWeight = FontWeight.Bold)
                        }
                    }
                }
            }
        }
    }

    if (showAdvancedDialog) {
        AlertDialog(
            onDismissRequest = { showAdvancedDialog = false },
            containerColor = SurfaceCard,
            title = {
                Text(
                    text = "Configuración avanzada",
                    color = TextPrimary,
                    fontWeight = FontWeight.Bold,
                    modifier = Modifier.semantics { heading() },
                )
            },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    Text(
                        text = "Opcional: puedes dejar la clave vacía para usar el servidor. Si introduces una clave propia de Gemini, se guardará cifrada en Android Keystore.",
                        style = MaterialTheme.typography.bodySmall,
                        color = TextSecondary,
                    )
                    OutlinedTextField(
                        value = apiKeyInput,
                        onValueChange = { apiKeyInput = it },
                        label = { Text("API de Gemini (opcional)") },
                        placeholder = { Text("Dejar vacío para usar la del servidor") },
                        visualTransformation = PasswordVisualTransformation(),
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                    OutlinedTextField(
                        value = limitInput,
                        onValueChange = { raw -> limitInput = raw.filter { it.isDigit() } },
                        label = { Text("Límite diario de tokens") },
                        supportingText = { Text("Ejemplo recomendado: 800000 tokens al día.") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            },
            confirmButton = {
                Button(
                    onClick = { showAdvancedDialog = false },
                    colors = ButtonDefaults.buttonColors(
                        containerColor = LavenderPrimary,
                        contentColor = OnLavenderDark,
                    ),
                ) {
                    Text("Aceptar", fontWeight = FontWeight.Bold)
                }
            },
        )
    }
}

@Composable
private fun OnboardingFeatureItem(title: String, description: String) {
    Column(verticalArrangement = Arrangement.spacedBy(2.dp)) {
        Text(
            text = title,
            style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.Bold),
            color = LavenderPrimary,
        )
        Text(
            text = description,
            style = MaterialTheme.typography.bodyMedium,
            color = TextSecondary,
        )
    }
}
