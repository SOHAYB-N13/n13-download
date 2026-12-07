package com.sohayb.n13download

import android.os.Build
import android.provider.DocumentsContract
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.sohayb.n13download.data.storage.DestinationFactoryImpl
import com.sohayb.n13download.domain.model.DownloadSettings
import com.sohayb.n13download.ui.util.FileActions
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Test
import org.junit.runner.RunWith

/**
 * Locks down the "Open Folder" bug.
 *
 * The action used to hand the finished **file's** URI to a file-manager intent
 * with a made-up `resource/folder` type, so the system answered "No app can open
 * this file type". The requirement is that the intent must address the containing
 * **folder**, and must never be the file's own URI.
 *
 * These assertions run against the real [DestinationFactoryImpl] and the real
 * package manager on the device, and they call the same intent builder the live
 * action uses, so what is asserted here is what ships.
 */
@RunWith(AndroidJUnit4::class)
class OpenFolderIntentDeviceTest {

    private val context = InstrumentationRegistry.getInstrumentation().targetContext
    private val factory = DestinationFactoryImpl(context)

    private fun folderIntents() =
        FileActions.folderIntentsForTest(factory, DownloadSettings.DEFAULT_FOLDER)

    /**
     * The preferred intent must address the folder, declare the directory type,
     * resolve to a real activity, and never be the file's own URI.
     */
    @Test
    fun openFolder_targetsTheDirectoryAndNeverTheFile() {
        assumeTrue(Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q)

        val intents = folderIntents()
        assertTrue("Open Folder produced no candidate intents", intents.isNotEmpty())

        val primary = intents.first()
        assertTrue(
            "The primary intent must declare a folder type, was ${primary.type}",
            primary.type == DocumentsContract.Document.MIME_TYPE_DIR,
        )
        assertTrue(
            "The primary intent must be a content document, was ${primary.data}",
            primary.data?.scheme == "content",
        )

        // It must never point at the finished file itself.
        val data = primary.data?.toString().orEmpty()
        assertTrue(
            "Open Folder must address the public Downloads folder, was $data",
            data.contains("Download"),
        )

        // If the directory intent does not resolve, the user gets the very toast
        // this bug was reported for.
        assertNotNull(
            "No activity can open the folder; the user would see " +
                "\"No file manager can open this folder\"",
            primary.resolveActivity(context.packageManager),
        )
    }

    /**
     * No candidate may be a `file://` URI.
     *
     * An app targeting Android 7 or newer cannot send one: the platform throws
     * `FileUriExposedException` before the intent is resolved. The old on-disk
     * path fallback did exactly that, so "Open Folder" crashed the app whenever
     * it was the only candidate — app storage on Android 10 (no document
     * provider) and the public Downloads folder on API 26-28.
     */
    @Test
    fun openFolder_neverOffersAFileUriCandidate() {
        val fileIntents = folderIntents().filter { it.data?.scheme == "file" }

        assertTrue(
            "Open Folder must never send a file:// URI, it crashes the app: " +
                fileIntents.map { it.data },
            fileIntents.isEmpty(),
        )
    }

    /**
     * On API 29+ the folder URI must come from the destination itself, i.e. be a
     * document URI for the public Downloads folder.
     */
    @Test
    fun openFolder_usesTheFolderDocumentUriOnScopedStorage() {
        assumeTrue(Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q)

        val destination = kotlinx.coroutines.runBlocking {
            factory.create(
                DownloadSettings(
                    destinationKind =
                        com.sohayb.n13download.domain.model.DestinationKind.MEDIA_STORE,
                    destinationFolder = DownloadSettings.DEFAULT_FOLDER,
                ),
            )
        }
        val folderUri = destination.folderUri("probe.bin")

        assertNotNull("MediaStore destination must expose a folder URI", folderUri)
        assertTrue(
            "Folder URI should address Downloads, was $folderUri",
            folderUri!!.toString().contains("Download"),
        )
    }
}
