package com.huaxiyao.videodownloader

import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.webkit.MimeTypeMap
import androidx.core.content.FileProvider
import java.io.File
import java.util.Locale

data class ExportResult(
    val uri: Uri?,
    val label: String,
    val mime: String,
)

object MediaStoreExporter {

    private const val SUB_FOLDER = "VideoDownloader"

    fun guessMimeType(file: File): String {
        val ext = file.extension.lowercase(Locale.ROOT)
        return when (ext) {
            "mp4" -> "video/mp4"
            "mkv" -> "video/x-matroska"
            "webm" -> "video/webm"
            "mp3" -> "audio/mpeg"
            "m4a" -> "audio/mp4"
            "aac" -> "audio/aac"
            "flac" -> "audio/flac"
            "jpg", "jpeg" -> "image/jpeg"
            "png" -> "image/png"
            "webp" -> "image/webp"
            else -> MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext)
                ?: "application/octet-stream"
        }
    }

    /**
     * 将已下载的音视频/图片文件导出到手机公共相册 / 音乐 / 图片 / 下载目录。
     * Android 10+ 走 MediaStore，无需申请额外存储权限，并返回可用于直接播放的 content:// URI。
     */
    fun exportToPublicGallery(context: Context, sourceFile: File): ExportResult? {
        if (!sourceFile.isFile) return null
        val mime = guessMimeType(sourceFile)

        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
            MediaScannerConnection.scanFile(
                context.applicationContext,
                arrayOf(sourceFile.absolutePath),
                arrayOf(mime),
                null
            )
            val uri = runCatching {
                FileProvider.getUriForFile(
                    context,
                    "${context.packageName}.fileprovider",
                    sourceFile
                )
            }.getOrNull()
            return ExportResult(uri = uri, label = sourceFile.absolutePath, mime = mime)
        }

        val (collection, relativePath, label) = when {
            mime.startsWith("video/") -> Triple(
                MediaStore.Video.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY),
                "${Environment.DIRECTORY_MOVIES}/$SUB_FOLDER",
                "相册 (Movies/$SUB_FOLDER)"
            )
            mime.startsWith("audio/") -> Triple(
                MediaStore.Audio.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY),
                "${Environment.DIRECTORY_MUSIC}/$SUB_FOLDER",
                "音乐 (Music/$SUB_FOLDER)"
            )
            mime.startsWith("image/") -> Triple(
                MediaStore.Images.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY),
                "${Environment.DIRECTORY_PICTURES}/$SUB_FOLDER",
                "相册 (Pictures/$SUB_FOLDER)"
            )
            else -> Triple(
                MediaStore.Downloads.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY),
                "${Environment.DIRECTORY_DOWNLOADS}/$SUB_FOLDER",
                "下载 (Download/$SUB_FOLDER)"
            )
        }

        val resolver = context.contentResolver
        val values = ContentValues().apply {
            put(MediaStore.MediaColumns.DISPLAY_NAME, sourceFile.name)
            put(MediaStore.MediaColumns.MIME_TYPE, mime)
            put(MediaStore.MediaColumns.RELATIVE_PATH, relativePath)
            put(MediaStore.MediaColumns.IS_PENDING, 1)
        }

        val itemUri = resolver.insert(collection, values) ?: return null
        return try {
            resolver.openOutputStream(itemUri)?.use { out ->
                sourceFile.inputStream().use { input ->
                    input.copyTo(out, bufferSize = 64 * 1024)
                }
            } ?: throw IllegalStateException("Unable to open MediaStore output stream")

            val done = ContentValues().apply {
                put(MediaStore.MediaColumns.IS_PENDING, 0)
            }
            resolver.update(itemUri, done, null, null)
            ExportResult(uri = itemUri, label = label, mime = mime)
        } catch (t: Throwable) {
            runCatching { resolver.delete(itemUri, null, null) }
            null
        }
    }

    /**
     * 通过 Android FileProvider 调用系统播放器或应用选择器打开本地文件。
     */
    fun openFileWithSystem(context: Context, file: File) {
        val uri = FileProvider.getUriForFile(
            context,
            "${context.packageName}.fileprovider",
            file
        )
        openContentUri(context, uri, guessMimeType(file))
    }

    /**
     * 通过 content:// URI 调用系统播放器或应用选择器打开（支持已释放私有副本的相册文件）。
     */
    fun openContentUri(context: Context, uri: Uri, mime: String = "video/*") {
        val resolvedMime = mime.ifBlank {
            context.contentResolver.getType(uri) ?: "video/*"
        }
        val viewIntent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, resolvedMime)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        val chooser = Intent.createChooser(viewIntent, "选择打开方式").apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        context.startActivity(chooser)
    }
}
