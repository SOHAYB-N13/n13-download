package com.sohayb.n13download.ui.theme

import androidx.compose.runtime.Immutable
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.ui.graphics.Color

/**
 * The N13 semantic palette.
 *
 * The eight concrete palettes are generated from the Windows design tokens
 * (`ui/frontend/css/themes.css`) into [N13Palettes]. Components read these
 * semantic tokens instead of hard-coded colors, so switching themes changes
 * every screen at once.
 */
@Immutable
data class N13Colors(
    // Surfaces
    val background: Color,
    val secondary: Color,
    val card: Color,
    val elevated: Color,
    val input: Color,
    val hover: Color,
    val active: Color,

    // Lines
    val border: Color,
    val borderStrong: Color,

    // Brand and state
    val accent: Color,
    val accentHi: Color,
    val accentText: Color,
    val accentSoft: Color,
    val accentRing: Color,
    val onAccent: Color,
    val onDanger: Color,
    val success: Color,
    val successSoft: Color,
    val warning: Color,
    val warningSoft: Color,
    val danger: Color,
    val dangerSoft: Color,
    val info: Color,
    val infoSoft: Color,
    val violet: Color,
    val violetSoft: Color,

    // Text
    val text1: Color,
    val text2: Color,
    val text3: Color,

    // Scrim / modal overlay
    val scrim: Color,

    val isDark: Boolean,
)

/** The accent swatches the existing Android appearance page offers. */
val N13AccentSwatches = listOf(
    Color(0xFF3B82F6),
    Color(0xFF8B5CF6),
    Color(0xFF14B8A6),
    Color(0xFF22C55E),
    Color(0xFFF59E0B),
    Color(0xFFEC4899),
    Color(0xFFEF4444),
)

val LocalN13Colors = compositionLocalOf { N13DarkColors }

/** Lightens [accent] the way the Windows UI derives `--accent-hi` (28% toward white). */
fun N13Colors.withAccent(accent: Color): N13Colors = copy(
    accent = accent,
    accentHi = lerpColor(accent, Color.White, 0.28f),
    accentText = accent,
    accentSoft = accent.copy(alpha = if (isDark) 0.14f else 0.12f),
    accentRing = accent.copy(alpha = 0.35f),
)

private fun lerpColor(start: Color, stop: Color, fraction: Float): Color = Color(
    red = start.red + (stop.red - start.red) * fraction,
    green = start.green + (stop.green - start.green) * fraction,
    blue = start.blue + (stop.blue - start.blue) * fraction,
    alpha = start.alpha + (stop.alpha - start.alpha) * fraction,
)
