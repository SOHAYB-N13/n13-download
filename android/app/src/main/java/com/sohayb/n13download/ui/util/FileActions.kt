package com.sohayb.n13download.ui.util

import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.FileUriExposedException
import android.provider.DocumentsContract
import android.util.Log
import android.widget.Toast
import androidx.core.content.FileProvider
import com.sohayb.n13download.R
import com.sohayb.n13download.domain.download.DownloadManager
import com.sohayb.n13download.domain.model.DownloadTask
import java.io.File

/**
 * Open / share / reveal actions for a finished download.
 *
 * Everything goes through a content URI: the MediaStore and SAF destinations
 * already provide one, and app-storage files are handed out through the app's
 * FileProvider.  A MIME type the device cannot handle is reported as a toast
 * instead of crashing, which is the N13 "handle unsupported types gracefully"
 * rule.
 */
object FileActions {

    /** Opens the file with whatever app handles its MIME type. */
    suspend fun open(context: Context, manager: DownloadManager, task: DownloadTask) {
        val uri = manager.contentUriFor(task) ?: return missingFile(context, task)
        val intent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, task.mimeType)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        launch(context, intent, context.getString(R.string.toast_no_app_for_file))
    }

    /** Shares the file through the system share sheet. */
    suspend fun share(context: Context, manager: DownloadManager, task: DownloadTask) {
        val uri = manager.contentUriFor(task) ?: return missingFile(context, task)
        val intent = Intent(Intent.ACTION_SEND).apply {
            type = task.mimeType
            putExtra(Intent.EXTRA_STREAM, uri)
            putExtra(Intent.EXTRA_SUBJECT, task.filename)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        launch(
            context,
            Intent.createChooser(intent, task.filename),
            context.getString(R.string.toast_nothing_to_share),
        )
    }

    /** Copies the source URL to the clipboard. */
    fun copyUrl(context: Context, task: DownloadTask) {
        val clipboard = context.getSystemService(Context.CLIPBOARD_SERVICE)
            as? android.content.ClipboardManager ?: return
        clipboard.setPrimaryClip(android.content.ClipData.newPlainText("N13 link", task.url))
        Toast.makeText(context, context.getString(R.string.toast_link_copied), Toast.LENGTH_SHORT).show()
    }

    /** Copies the on-disk path, or the destination label when there is no path. */
    suspend fun copyPath(context: Context, manager: DownloadManager, task: DownloadTask) {
        val path = manager.filePathFor(task) ?: manager.destinationLabelFor(task)
        val clipboard = context.getSystemService(Context.CLIPBOARD_SERVICE)
            as? android.content.ClipboardManager ?: return
        clipboard.setPrimaryClip(android.content.ClipData.newPlainText("N13 path", path))
        Toast.makeText(context, context.getString(R.string.toast_path_copied), Toast.LENGTH_SHORT).show()
    }

    /**
     * Opens the folder that *contains* the download, not the download itself.
     *
     * The action addresses the folder through its document URI only.  It never
     * falls back to the file, and it never builds a `file://` URI: an app
     * targeting Android 7 or newer cannot send one — the platform throws
     * `FileUriExposedException` before the intent is even resolved.  That is
     * exactly what used to crash N13 when the destination was app storage,
     * because no document provider exists for `Android/data/...` and the only
     * candidates left were `file://` ones.  If a destination has no document
     * URI, the honest answer is the toast, not a crash.
     */
    suspend fun openFolder(context: Context, manager: DownloadManager, task: DownloadTask) {
        for (intent in folderIntents(manager.folderUriFor(task))) {
            if (tryStart(context, intent)) return
        }
        Toast.makeText(
            context,
            context.getString(R.string.toast_no_file_manager),
            Toast.LENGTH_LONG,
        ).show()
    }

    /**
     * The single implementation of "which intents can reveal this folder".
     *
     * Both the live action and its test drive this, so the asserted behaviour and
     * the shipped behaviour cannot drift apart.
     */
    private fun folderIntents(folderUri: Uri?): List<Intent> {
        if (folderUri == null) return emptyList()

        // Preferred: the folder as a document. DocumentsUI's FilesActivity
        // declares this action/type pair, and it resolves without any storage
        // permission. Verified on-device: adding CATEGORY_OPENABLE makes the
        // intent unresolvable, because the directory type is not "openable"
        // in the provider's eyes — so it is deliberately omitted.
        val directoryType = DocumentsContract.Document.MIME_TYPE_DIR
        return listOf(
            Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(folderUri, directoryType)
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            },
            // Some pickers only accept the tree form, matched on the data URI.
            Intent(Intent.ACTION_OPEN_DOCUMENT_TREE).apply {
                setDataAndType(folderUriAsTree(folderUri), directoryType)
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            },
        )
    }

    /**
     * Rewrites a `.../document/<id>` URI into the matching `.../tree/<id>` form.
     *
     * `ACTION_OPEN_DOCUMENT_TREE` is matched on the tree URI in the data field,
     * not on a document URI plus an extra, so the id has to be carried across.
     * Returns the input unchanged for URIs that are already trees or that this
     * does not understand — a wrong candidate is simply skipped by [openFolder].
     */
    private fun folderUriAsTree(documentUri: Uri): Uri = runCatching {
        val documentId = DocumentsContract.getDocumentId(documentUri)
        DocumentsContract.buildTreeDocumentUri(documentUri.authority.orEmpty(), documentId)
    }.getOrDefault(documentUri)

    /**
     * The candidate folder intents for a real task, in priority order.
     *
     * Exposed so an instrumentation test can assert against a genuinely
     * completed download — and against the device's real package manager —
     * without launching a file manager. It calls the same private builder the
     * live action uses, so asserted behaviour and shipped behaviour cannot
     * drift. Not part of the app's public surface.
     */
    @androidx.annotation.VisibleForTesting
    internal suspend fun folderIntentsForTask(
        task: DownloadTask,
        manager: DownloadManager,
    ): List<Intent> = folderIntents(manager.folderUriFor(task))

    /** Starts the first activity that accepts [intent], skipping anything else. */
    private fun tryStart(context: Context, intent: Intent): Boolean = try {
        context.startActivity(intent)
        true
    } catch (_: ActivityNotFoundException) {
        false
    } catch (_: SecurityException) {
        false
    } catch (exposed: FileUriExposedException) {
        // Defence in depth: [folderIntents] no longer builds file:// URIs, but a
        // folder candidate must never be able to crash the app if one is added
        // again. The platform rejects such an intent before it is resolved.
        Log.w(TAG, "folder intent rejected a file:// URI", exposed)
        false
    }

    /**
     * The candidate folder intents for a destination folder, in priority order.
     *
     * Exposed so an instrumentation test can assert that "Open Folder" addresses
     * a **folder** — and never the downloaded file — without having to launch a
     * file manager on the device. It calls the same private builder the live
     * action uses. Not part of the app's public surface.
     */
    @androidx.annotation.VisibleForTesting
    internal fun folderIntentsForTest(
        factory: com.sohayb.n13download.domain.download.DestinationFactory,
        folder: String,
    ): List<Intent> {
        val destination = kotlinx.coroutines.runBlocking {
            factory.create(
                com.sohayb.n13download.domain.model.DownloadSettings(
                    destinationKind =
                        com.sohayb.n13download.domain.model.DestinationKind.MEDIA_STORE,
                    destinationFolder = folder,
                ),
            )
        }
        return folderIntents(destination.folderUri(PROBE_NAME))
    }

    private fun missingFile(context: Context, task: DownloadTask) {
        Toast.makeText(
            context,
            context.getString(R.string.toast_file_gone, task.filename),
            Toast.LENGTH_LONG,
        ).show()
    }

    private fun launch(context: Context, intent: Intent, failureMessage: String) {
        try {
            context.startActivity(intent)
        } catch (_: ActivityNotFoundException) {
            Toast.makeText(context, failureMessage, Toast.LENGTH_LONG).show()
        } catch (_: SecurityException) {
            Toast.makeText(context, failureMessage, Toast.LENGTH_LONG).show()
        }
    }

    /** Kept for callers that hold a raw path rather than a task. */
    @Suppress("unused")
    fun fileUri(context: Context, file: File): Uri =
        FileProvider.getUriForFile(context, "${context.packageName}.fileprovider", file)

    private const val TAG = "N13FileActions"

    /**
     * A harmless placeholder name used when only the *folder* is of interest.
     * Folder resolution ignores the leaf name, so any safe value will do.
     */
    private const val PROBE_NAME = "n13-probe.bin"
}
