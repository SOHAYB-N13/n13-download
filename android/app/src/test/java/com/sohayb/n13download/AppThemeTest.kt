package com.sohayb.n13download

import com.sohayb.n13download.domain.model.AppTheme
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class AppThemeTest {

    @Test
    fun allEightWindowsThemesArePresentInPickerOrder() {
        assertEquals(
            listOf(
                "obsidian",
                "crimson",
                "midnight",
                "evergreen",
                "noir",
                "titanium",
                "arctic",
                "ivory",
            ),
            AppTheme.EXPLICIT.map { it.storageValue },
        )
        assertEquals(8, AppTheme.EXPLICIT.size)
        assertEquals(AppTheme.CRIMSON, AppTheme.DEFAULT)
    }

    @Test
    fun legacyAndroidValuesKeepTheirLook() {
        assertEquals(AppTheme.CRIMSON, AppTheme.fromStorage("dark"))
        assertEquals(AppTheme.ARCTIC, AppTheme.fromStorage("light"))
        assertEquals(AppTheme.SYSTEM, AppTheme.fromStorage("system"))
        assertEquals(AppTheme.DEFAULT, AppTheme.fromStorage(null))
        assertEquals(AppTheme.DEFAULT, AppTheme.fromStorage(""))
        assertEquals(AppTheme.DEFAULT, AppTheme.fromStorage("unknown"))
    }

    @Test
    fun everyExplicitThemeStorageValueRoundTrips() {
        AppTheme.EXPLICIT.forEach { theme ->
            assertEquals(theme, AppTheme.fromStorage(theme.storageValue))
            assertEquals(theme, AppTheme.fromStorage(theme.storageValue.uppercase()))
        }
    }

    @Test
    fun noDuplicateStorageValues() {
        val values = AppTheme.entries.map { it.storageValue }
        assertEquals(values.size, values.toSet().size)
        assertNull(values.firstOrNull { it.isBlank() })
    }
}
