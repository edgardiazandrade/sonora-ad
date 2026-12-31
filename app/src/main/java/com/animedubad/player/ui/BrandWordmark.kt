package com.animedubad.player.ui

import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.luminance
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.Font
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.TextUnit
import androidx.compose.ui.unit.sp
import com.animedubad.player.R
import com.animedubad.player.ui.theme.LavenderPrimary

/**
 * Constantes de identidad visual visible ("SonorAD").
 * El nombre interno del proyecto y sus identificadores técnicos continúan siendo Sonora AD / com.animedubad.player.
 */
object BrandIdentity {
    const val VISIBLE_NAME = "SonorAD"
    const val ACCESSIBLE_NAME = "SonorAD"
    const val PREFIX = "Sonor"
    const val ACCENT_SUFFIX = "AD"
}

val SonorAdBrandFontFamily: FontFamily = FontFamily(
    Font(
        resId = R.font.sonorad_brand_italic,
        weight = FontWeight.Bold,
        style = FontStyle.Italic,
    ),
)

// Acento dorado de alto contraste sobre fondos claros (WCAG AA+)
private val BrandAccentLightSurface = Color(0xFF9A6700)

/**
 * Logotipo textual reutilizable "SonorAD" en tipografía sans-serif cursiva moderna (Poppins Bold Italic, SIL OFL-1.1).
 * - Compatible con modo claro y modo oscuro manteniendo alto contraste.
 * - Escalable con el tamaño de fuente de Android (sp).
 * - TalkBack anuncia exactamente "SonorAD" en un solo bloque (nunca letra por letra ni duplicado).
 */
@Composable
fun SonorAdWordmark(
    modifier: Modifier = Modifier,
    fontSize: TextUnit = 26.sp,
    isHeading: Boolean = true,
) {
    val isLightSurface = MaterialTheme.colorScheme.background.luminance() > 0.5f
    val prefixColor = MaterialTheme.colorScheme.onBackground
    val accentColor = if (isLightSurface) BrandAccentLightSurface else LavenderPrimary

    val styledBrand = buildAnnotatedString {
        withStyle(SpanStyle(color = prefixColor)) {
            append(BrandIdentity.PREFIX)
        }
        withStyle(SpanStyle(color = accentColor)) {
            append(BrandIdentity.ACCENT_SUFFIX)
        }
    }

    Text(
        text = styledBrand,
        fontFamily = SonorAdBrandFontFamily,
        fontWeight = FontWeight.Bold,
        fontStyle = FontStyle.Italic,
        fontSize = fontSize,
        letterSpacing = (-0.4).sp,
        maxLines = 1,
        modifier = modifier.clearAndSetSemantics {
            if (isHeading) heading()
            contentDescription = BrandIdentity.ACCESSIBLE_NAME
        },
    )
}
