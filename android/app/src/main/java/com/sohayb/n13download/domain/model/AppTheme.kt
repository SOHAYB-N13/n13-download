package com.sohayb.n13download.domain.model

/**
 * The eight Windows N13 themes plus the existing Android "follow system"
 * choice.
 *
 * The theme ids and display names come from the Windows `AppThemes` registry
 * (`ui/frontend/js/core/themes.js`). Legacy Android values are mapped so an
 * existing install keeps its look: `dark` was the red-accent palette, so it
 * becomes Crimson, and `light` becomes Arctic.
 */
enum class AppTheme(
    val storageValue: String,
    val displayName: String,
    val isDark: Boolean,
) {
    OBSIDIAN("obsidian", "Obsidian", true),
    CRIMSON("crimson", "Crimson", true),
    MIDNIGHT("midnight", "Midnight", true),
    EVERGREEN("evergreen", "Evergreen", true),
    NOIR("noir", "Noir", true),
    TITANIUM("titanium", "Titanium", true),
    ARCTIC("arctic", "Arctic", false),
    IVORY("ivory", "Ivory", false),
    SYSTEM("system", "System", false),
    ;

    companion object {
        /** The eight explicit Windows palettes, in the Windows picker order. */
        val EXPLICIT: List<AppTheme> = entries.filter { it != SYSTEM }

        /** Fresh installs keep the old dark default: Crimson. */
        val DEFAULT: AppTheme = CRIMSON

        fun fromStorage(value: String?): AppTheme =
            when (val normalized = value?.trim()?.lowercase()) {
                "dark" -> CRIMSON
                "light" -> ARCTIC
                null, "" -> DEFAULT
                else -> entries.firstOrNull { it.storageValue == normalized } ?: DEFAULT
            }
    }
}
