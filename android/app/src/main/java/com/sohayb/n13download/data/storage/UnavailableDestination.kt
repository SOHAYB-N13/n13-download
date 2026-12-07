package com.sohayb.n13download.data.storage

import android.net.Uri
import com.sohayb.n13download.domain.download.DownloadDestination
import com.sohayb.n13download.domain.model.DestinationKind
import java.io.IOException
import java.io.OutputStream

/**
 * A destination that deliberately cannot hold bytes.
 *
 * Used when the user selected the SAF "chosen folder" destination but has not
 * picked a folder yet. It must never fall back to app-private storage: the
 * add/queue path checks [isAvailable] and reports
 * [com.sohayb.n13download.core.N13Errors.DESTINATION_UNAVAILABLE], so the user
 * is told to choose a folder instead of silently receiving a file in
 * `Android/data/...`.
 */
class UnavailableDestination(
    override val kind: DestinationKind,
    override val displayPath: String,
    private val reason: String,
) : DownloadDestination {

    override val reference: String get() = ""

    override suspend fun isAvailable(): Boolean = false

    override suspend fun listNames(): Set<String> = emptySet()

    override suspend fun exists(name: String): Boolean = false

    override suspend fun delete(name: String): Boolean = false

    override suspend fun openOutput(name: String): OutputStream = throw IOException(reason)

    override suspend fun finalize(name: String) = Unit

    override suspend fun abort(name: String) = Unit

    override fun contentUri(name: String): Uri = Uri.EMPTY

    override fun filePath(name: String): String? = null
}
