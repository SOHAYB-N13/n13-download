package com.sohayb.n13download.ui.theme

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.remember
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.luminance
import com.sohayb.n13download.domain.model.AppTheme

/**
 * The N13 theme.
 *
 * Dynamic colour is deliberately not used: the product has eight curated
 * Windows palettes and must look the same on every device. Everything Material
 * draws is mapped onto the selected palette, and the palette is exposed through
 * [LocalN13Colors] for the semantic colours Material has no slot for.
 */
@Composable
fun N13Theme(
    theme: AppTheme = AppTheme.DEFAULT,
    accentOverride: Color? = null,
    content: @Composable () -> Unit,
) {
    val systemDark = isSystemInDarkTheme()
    val n13Colors = remember(theme, systemDark, accentOverride) {
        val base = paletteFor(theme, systemDark)
        if (accentOverride != null) base.withAccent(accentOverride) else base
    }

    val materialScheme = remember(n13Colors) { n13Colors.toMaterialScheme() }

    CompositionLocalProvider(LocalN13Colors provides n13Colors) {
        MaterialTheme(
            colorScheme = materialScheme,
            typography = N13Typography,
            shapes = N13Shapes,
            content = content,
        )
    }
}

/**
 * Convenience accessor for the N13 tokens: `MaterialTheme.n13.accent`.
 * Material has no slot for info / violet / soft state fills, so those are read
 * from here.
 */
val MaterialTheme.n13: N13Colors
    @Composable get() = LocalN13Colors.current

private fun N13Colors.toMaterialScheme() = if (isDark) {
    darkColorScheme(
        primary = accent,
        onPrimary = onAccent,
        primaryContainer = accentSoft,
        onPrimaryContainer = text1,
        inversePrimary = accentHi,

        secondary = info,
        onSecondary = onColorFor(info),
        secondaryContainer = infoSoft,
        onSecondaryContainer = text1,

        tertiary = success,
        onTertiary = onColorFor(success),
        tertiaryContainer = successSoft,
        onTertiaryContainer = text1,

        background = background,
        onBackground = text1,

        surface = card,
        onSurface = text1,
        surfaceVariant = secondary,
        onSurfaceVariant = text2,
        surfaceTint = accent,

        surfaceContainerLowest = background,
        surfaceContainerLow = secondary,
        surfaceContainer = card,
        surfaceContainerHigh = elevated,
        surfaceContainerHighest = elevated,

        inverseSurface = text1,
        inverseOnSurface = background,

        outline = borderStrong,
        outlineVariant = border,

        error = danger,
        onError = onDanger,
        errorContainer = dangerSoft,
        onErrorContainer = text1,

        scrim = scrim,
    )
} else {
    lightColorScheme(
        primary = accent,
        onPrimary = onAccent,
        primaryContainer = accentSoft,
        onPrimaryContainer = text1,
        inversePrimary = accentHi,

        secondary = info,
        onSecondary = onColorFor(info),
        secondaryContainer = infoSoft,
        onSecondaryContainer = text1,

        tertiary = success,
        onTertiary = onColorFor(success),
        tertiaryContainer = successSoft,
        onTertiaryContainer = text1,

        background = background,
        onBackground = text1,

        surface = card,
        onSurface = text1,
        surfaceVariant = secondary,
        onSurfaceVariant = text2,
        surfaceTint = accent,

        surfaceContainerLowest = card,
        surfaceContainerLow = secondary,
        surfaceContainer = card,
        surfaceContainerHigh = elevated,
        surfaceContainerHighest = background,

        inverseSurface = text1,
        inverseOnSurface = card,

        outline = borderStrong,
        outlineVariant = border,

        error = danger,
        onError = onDanger,
        errorContainer = dangerSoft,
        onErrorContainer = text1,

        scrim = scrim,
    )
}

/** Picks black or white text for a coloured surface. */
fun onColorFor(background: Color): Color =
    if (background.luminance() > 0.55f) Color(0xFF0E1522) else Color.White
