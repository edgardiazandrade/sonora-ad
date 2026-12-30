package com.animedubad.player.ui

import android.os.Handler
import android.os.Looper
import android.speech.tts.TextToSpeech
import androidx.compose.foundation.BorderStroke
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
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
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
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.stateDescription
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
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
 * Asistente accesible de configuración inicial de Sonora AD (4 pasos).
 * Conserva siempre los valores ya configurados al reabrirse y nunca altera la voz global de TalkBack.
 */
@Composable
fun OnboardingScreen(
    initialAdVoice: String,
    initialMaleVoice: String,
    initialFemaleVoice: String,
    initialExtraVoice: String,
    initialApiKey: String,
    initialDailyTokenLimit: Long,
    onSkip: () -> Unit,
    onComplete: (
        adVoice: String,
        maleVoice: String,
        femaleVoice: String,
        extraVoice: String,
        apiKey: String,
        dailyTokenLimit: Long,
    ) -> Unit,
) {
    val context = LocalContext.current
    var step by remember { mutableIntStateOf(1) }
    var catalog by remember { mutableStateOf<TtsCatalogSnapshot?>(null) }

    var adVoice by remember { mutableStateOf(initialAdVoice) }
    var maleVoice by remember { mutableStateOf(initialMaleVoice) }
    var femaleVoice by remember { mutableStateOf(initialFemaleVoice) }
    var extraVoice by remember { mutableStateOf(initialExtraVoice) }
    var selectedCategory by remember { mutableIntStateOf(0) }
    var apiKeyInput by remember { mutableStateOf(initialApiKey) }
    var limitInput by remember { mutableStateOf(initialDailyTokenLimit.toString()) }
    var statusAnnouncement by remember { mutableStateOf("Paso 1 de 4: Bienvenida a Sonora AD.") }

    // Motor TTS dedicado solo para muestras breves dentro del asistente (sin alterar TalkBack)
    val previewHandler = remember { Handler(Looper.getMainLooper()) }
    var previewTts by remember { mutableStateOf<TextToSpeech?>(null) }

    fun stopPreview() {
        previewHandler.removeCallbacksAndMessages(null)
        runCatching { previewTts?.stop() }
    }

    fun playVoiceSample(voiceName: String, sampleText: String) {
        stopPreview()
        val tts = previewTts ?: return
        previewHandler.postDelayed({
            runCatching {
                if (voiceName.isNotBlank()) {
                    tts.voices?.firstOrNull { it.name == voiceName }?.let { tts.voice = it }
                }
                tts.setSpeechRate(1.05f)
                tts.speak(sampleText, TextToSpeech.QUEUE_FLUSH, null, "onboarding_sample_${System.nanoTime()}")
            }
        }, 250L)
    }

    LaunchedEffect(Unit) {
        loadInstalledSpanishVoicesCatalog(context) { snap ->
            catalog = snap
            // Aplicar selección inteligente solo en categorías que aún estén vacías (no sobrescribir preferencias existentes)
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
            stopPreview()
            runCatching { previewTts?.shutdown() }
            previewTts = null
        }
    }

    LaunchedEffect(step) {
        stopPreview()
        statusAnnouncement = when (step) {
            1 -> "Paso 1 de 4: Bienvenida a Sonora AD."
            2 -> "Paso 2 de 4: Selección de voces en español."
            3 -> "Paso 3 de 4: Configuración de procesamiento y cuota."
            else -> "Paso 4 de 4: Confirmación de ajustes."
        }
    }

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
                modifier = Modifier.semantics {
                    liveRegion = LiveRegionMode.Polite
                    contentDescription = statusAnnouncement
                },
            )

            when (step) {
                // PANTALLA 1: BIENVENIDA
                1 -> {
                    Text(
                        text = "Hola, bienvenido a Sonora AD",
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
                            verticalArrangement = Arrangement.spacedBy(10.dp),
                        ) {
                            Text(
                                text = "Hola, bienvenido a Sonora AD. Esta aplicación convierte videos en experiencias más accesibles mediante audiodescripción y doblaje.",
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
                                title = "Procesamiento de enlaces",
                                description = "Pega o comparte enlaces públicos de YouTube para generar audio accesible en la nube.",
                            )
                            OnboardingFeatureItem(
                                title = "Procesamiento de archivos locales",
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

                // PANTALLA 2: SELECCIÓN DE VOCES
                2 -> {
                    val categories = listOf(
                        "Narrador / audiodescripción" to "Ejemplo de audiodescripción: una puerta se abre lentamente hacia un pasillo iluminado.",
                        "Personajes masculinos" to "Ejemplo de voz masculina: vamos por el sendero del norte antes de que anochezca.",
                        "Personajes femeninos" to "Ejemplo de voz femenina: creo que encontré la pista que estábamos buscando.",
                        "Voces adicionales" to "Ejemplo de voz adicional: atención, el tren saldrá en pocos minutos.",
                    )
                    val currentVoiceValue = when (selectedCategory) {
                        0 -> adVoice
                        1 -> maleVoice
                        2 -> femaleVoice
                        else -> extraVoice
                    }
                    fun setCurrentVoice(vName: String) {
                        when (selectedCategory) {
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
                                text = "Esta selección es independiente y no cambia la voz global de tu teléfono ni de TalkBack.",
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

                    Text(
                        text = "Elige una categoría de voz:",
                        style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.Bold),
                        color = TextPrimary,
                        modifier = Modifier.semantics { heading() },
                    )

                    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        categories.forEachIndexed { idx, (catTitle, _) ->
                            val isCatSelected = selectedCategory == idx
                            OutlinedButton(
                                onClick = {
                                    stopPreview()
                                    selectedCategory = idx
                                },
                                shape = RoundedCornerShape(16.dp),
                                border = BorderStroke(
                                    width = if (isCatSelected) 2.dp else 1.dp,
                                    color = if (isCatSelected) LavenderPrimary else BorderSubtle,
                                ),
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .heightIn(min = 48.dp)
                                    .semantics {
                                        selected = isCatSelected
                                        stateDescription = if (isCatSelected) "Categoría activa" else "Categoría inactiva"
                                    },
                            ) {
                                Text(
                                    text = if (isCatSelected) "$catTitle (Activa)" else catTitle,
                                    color = if (isCatSelected) LavenderPrimary else TextPrimary,
                                    fontWeight = if (isCatSelected) FontWeight.Bold else FontWeight.Normal,
                                )
                            }
                        }
                    }

                    val sampleText = categories[selectedCategory].second
                    val voices: List<DeviceVoiceOption> = snap?.voices.orEmpty()

                    Text(
                        text = "Voces disponibles (${voices.size}) — doble toque selecciona:",
                        style = MaterialTheme.typography.titleSmall.copy(fontWeight = FontWeight.Bold),
                        color = TextPrimary,
                        modifier = Modifier.semantics { heading() },
                    )

                    if (voices.isEmpty()) {
                        Text(
                            text = "No se detectaron voces adicionales en español; Sonora AD usará la voz automática del motor TTS instalado.",
                            style = MaterialTheme.typography.bodyMedium,
                            color = TextSecondary,
                        )
                    } else {
                        voices.take(12).forEach { voiceOpt ->
                            val isSelected = currentVoiceValue == voiceOpt.name
                            Card(
                                shape = RoundedCornerShape(16.dp),
                                colors = CardDefaults.cardColors(
                                    containerColor = if (isSelected) SurfaceCardElevated else SurfaceCard,
                                ),
                                border = BorderStroke(
                                    width = if (isSelected) 2.dp else 1.dp,
                                    color = if (isSelected) LavenderPrimary else BorderSubtle,
                                ),
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .selectable(
                                        selected = isSelected,
                                        role = Role.RadioButton,
                                        onClick = {
                                            setCurrentVoice(voiceOpt.name)
                                            statusAnnouncement = "Seleccionada ${voiceOpt.label} para ${categories[selectedCategory].first}."
                                        },
                                    )
                                    .semantics {
                                        stateDescription = if (isSelected) "Seleccionada" else "No seleccionada"
                                    },
                            ) {
                                Column(
                                    modifier = Modifier.padding(14.dp),
                                    verticalArrangement = Arrangement.spacedBy(6.dp),
                                ) {
                                    Text(
                                        text = if (isSelected) "${voiceOpt.label} • Seleccionada" else voiceOpt.label,
                                        style = MaterialTheme.typography.bodyMedium.copy(
                                            fontWeight = if (isSelected) FontWeight.Bold else FontWeight.Medium,
                                        ),
                                        color = if (isSelected) LavenderPrimary else TextPrimary,
                                    )
                                    Text(
                                        text = "Motor: ${voiceOpt.engineLabel} • Idioma: ${voiceOpt.localeTag}",
                                        style = MaterialTheme.typography.bodySmall,
                                        color = TextSecondary,
                                    )
                                    Row(
                                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                                        verticalAlignment = Alignment.CenterVertically,
                                    ) {
                                        OutlinedButton(
                                            onClick = { playVoiceSample(voiceOpt.name, sampleText) },
                                            shape = RoundedCornerShape(20.dp),
                                            modifier = Modifier.heightIn(min = 48.dp),
                                        ) {
                                            Text("Escuchar muestra", color = TextPrimary)
                                        }
                                        TextButton(
                                            onClick = { stopPreview() },
                                            modifier = Modifier.heightIn(min = 48.dp),
                                        ) {
                                            Text("Detener", color = TextSecondary)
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

                // PANTALLA 3: CONFIGURACIÓN DE PROCESAMIENTO
                3 -> {
                    Text(
                        text = "Configuración de procesamiento",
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
                            Text(
                                text = "No es obligatorio introducir una clave API propia de Gemini si el servidor ya tiene configuración activa. Si agregas tu propia clave gratuita, se guardará cifrada en Android Keystore.",
                                style = MaterialTheme.typography.bodyMedium,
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
                    val voicesByName = catalog?.voices?.associateBy { it.name }.orEmpty()
                    fun friendlyVoice(vName: String): String =
                        voicesByName[vName]?.label ?: if (vName.isBlank()) "Automática recomendada" else vName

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
                                text = "API de Gemini: ${if (apiKeyInput.isBlank()) "Usar configuración del servidor" else "Clave personal configurada"}",
                                color = TextPrimary,
                            )
                            Text("Límite diario de tokens: $parsedLimit", color = TextSecondary)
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
