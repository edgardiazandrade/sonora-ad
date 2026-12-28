package com.animedubad.player.ui.theme

import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color

// Paleta elegida: Amarillo + Turquesa (alegre, reconocible, tecnológico y WCAG AAA)
val BgDeepNight = Color(0xFF0B0F19)
val SurfaceCard = Color(0xFF141B2D)
val SurfaceCardElevated = Color(0xFF1C253B)
val BorderSubtle = Color(0xFF334466)
val LavenderPrimary = Color(0xFFFFD166) // Amarillo (#FFD166) para acciones principales
val OnLavenderDark = Color(0xFF0B0F19)
val VioletAccent = Color(0xFF55D6E8)    // Turquesa (#55D6E8) para acentos y foco
val TextPrimary = Color(0xFFF5F7FA)     // Blanco (#F5F7FA)
val TextSecondary = Color(0xFFC5D0E0)
val YouTubeRed = Color(0xFFE52D27)

private val SonoraDarkScheme = darkColorScheme(
    primary = LavenderPrimary,
    onPrimary = OnLavenderDark,
    primaryContainer = Color(0xFF23304A),
    onPrimaryContainer = Color(0xFFFFEAB3),
    secondary = VioletAccent,
    onSecondary = BgDeepNight,
    secondaryContainer = SurfaceCardElevated,
    onSecondaryContainer = TextPrimary,
    background = BgDeepNight,
    onBackground = TextPrimary,
    surface = SurfaceCard,
    onSurface = TextPrimary,
    surfaceVariant = SurfaceCardElevated,
    onSurfaceVariant = TextSecondary,
    outline = BorderSubtle,
)

@Composable
fun AudioDubTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = SonoraDarkScheme,
        content = content,
    )
}
