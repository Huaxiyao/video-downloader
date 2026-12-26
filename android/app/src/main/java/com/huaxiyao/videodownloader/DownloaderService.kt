package com.huaxiyao.videodownloader

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.util.Log
import android.widget.Toast
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import org.json.JSONObject
import java.io.File
import java.util.Locale
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicInteger

class DownloaderService : Service() {

    private val mainHandler = Handler(Looper.getMainLooper())
    private val doneNotifSeq = AtomicInteger(2000)

    inner class PythonBridge {
        @Suppress("unused")
        fun onProgressUpdate(jsonStr: String) {
            runCatching {
                val obj = JSONObject(jsonStr)
                val activeCount = obj.optInt("active_count", 0)
                val status = obj.optString("status", "idle")
                val title = obj.optString("title", "")
                val progress = obj.optInt("progress", 0).coerceIn(0, 100)
                val speed = obj.optDouble("speed", 0.0)
                val eta = obj.optInt("eta", -1)
                updateProgressNotification(activeCount, status, title, progress, speed, eta)
            }.onFailure { err ->
                Log.w(TAG, "Progress notification parse error", err)
            }
        }

        @Suppress("unused")
        fun onTaskComplete(jsonStr: String) {
            val obj = runCatching { JSONObject(jsonStr) }.getOrNull() ?: return
            val taskId = obj.optString("task_id", "")
            val title = obj.optString("title", "视频下载完成")
            val filePath = obj.optString("output_path", "")
            val autoCleanup = obj.optBoolean("auto_cleanup_private_copy", true)

            val file = File(filePath)
            if (!file.isFile) return
            val result = MediaStoreExporter.exportToPublicGallery(applicationContext, file)
            // 若同目录存在随视频下载的 .srt 字幕文件，一并导出到手机 Download/VideoDownloader
            val stemPrefix = "${file.nameWithoutExtension}."
            file.parentFile?.listFiles { f ->
                f.isFile && f.name.startsWith(stemPrefix) && f.extension.lowercase(Locale.ROOT) == "srt"
            }?.forEach { subFile ->
                val subExported = MediaStoreExporter.exportToPublicGallery(applicationContext, subFile)
                if (subExported != null && autoCleanup && Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    runCatching { subFile.delete() }
                }
            }

            var cleanedPrivate = false
            if (result != null) {
                Log.i(TAG, "Exported ${file.name} -> ${result.label}")
                // Android 10+ 已写入公共 MediaStore 后，按用户设置释放 App 私有副本，避免双倍占空间
                if (autoCleanup && Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && result.uri != null) {
                    cleanedPrivate = runCatching { file.delete() }.getOrDefault(false)
                }
                if (taskId.isNotEmpty() && result.uri != null) {
                    markTaskExported(taskId, result.uri.toString(), result.label, cleanedPrivate)
                }
                postCompletedNotification(title, result)
                mainHandler.post {
                    val tip = if (cleanedPrivate) {
                        "已存入手机${result.label}（已自动释放私有缓存）"
                    } else {
                        "已同步到手机${result.label}"
                    }
                    Toast.makeText(applicationContext, tip, Toast.LENGTH_SHORT).show()
                }
            }
        }

        @Suppress("unused")
        fun onRevealFile(filePath: String) {
            val file = File(filePath)
            if (!file.isFile) {
                throw java.io.IOException("文件不存在：$filePath")
            }
            mainHandler.post {
                runCatching {
                    MediaStoreExporter.openFileWithSystem(applicationContext, file)
                }.onFailure { err ->
                    Toast.makeText(
                        applicationContext,
                        "无法打开文件：${err.message}",
                        Toast.LENGTH_SHORT
                    ).show()
                }
            }
        }
    }

    override fun onCreate() {
        super.onCreate()
        createNotificationChannels()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            stopServerAndSelf()
            return START_NOT_STICKY
        }

        startForegroundSafely()
        startPythonBackendAsync()
        return START_STICKY
    }

    private fun startForegroundSafely() {
        val notification = buildIdleNotification()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    private fun startPythonBackendAsync() {
        if (serverUrl != null) {
            notifyReady(serverUrl!!)
            return
        }
        executor.execute {
            synchronized(startLock) {
                if (serverUrl != null) {
                    notifyReady(serverUrl!!)
                    return@execute
                }
                try {
                    if (!Python.isStarted()) {
                        Python.start(AndroidPlatform(applicationContext))
                    }
                    val staticDir = extractStaticAssetsIfNeeded(applicationContext)
                    val dataDir = File(filesDir, "data").apply { mkdirs() }
                    val externalBase = getExternalFilesDir(Environment.DIRECTORY_MOVIES) ?: filesDir
                    val downloadDir = File(externalBase, "VideoDownloader").apply { mkdirs() }
                    val nativeLibDir = applicationInfo.nativeLibraryDir ?: ""

                    val py = Python.getInstance()
                    val entry = py.getModule("android_entry")
                    val port = entry.callAttr(
                        "start_server",
                        dataDir.absolutePath,
                        downloadDir.absolutePath,
                        staticDir.absolutePath,
                        nativeLibDir,
                        8765,
                        PythonBridge()
                    ).toInt()

                    val url = "http://127.0.0.1:$port"
                    serverUrl = url
                    lastError = null
                    Log.i(TAG, "Local downloader server started at $url")
                    notifyReady(url)
                } catch (t: Throwable) {
                    Log.e(TAG, "Failed to start local Python server", t)
                    lastError = t.message ?: t.javaClass.simpleName
                    notifyError(lastError!!)
                }
            }
        }
    }

    private fun stopServerAndSelf() {
        executor.execute {
            runCatching {
                if (Python.isStarted()) {
                    Python.getInstance().getModule("android_entry").callAttr("stop_server")
                }
            }
            serverUrl = null
            mainHandler.post {
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
            }
        }
    }

    private fun createNotificationChannels() {
        val manager = getSystemService(NotificationManager::class.java) ?: return
        val ongoingChannel = NotificationChannel(
            CHANNEL_ID,
            getString(R.string.notif_channel_name),
            NotificationManager.IMPORTANCE_LOW
        ).apply {
            setShowBadge(false)
        }
        val completeChannel = NotificationChannel(
            COMPLETE_CHANNEL_ID,
            "下载完成提醒",
            NotificationManager.IMPORTANCE_DEFAULT
        )
        manager.createNotificationChannel(ongoingChannel)
        manager.createNotificationChannel(completeChannel)
    }

    private fun baseServiceNotificationBuilder(): NotificationCompat.Builder {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val openPending = PendingIntent.getActivity(
            this,
            0,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val stopIntent = Intent(this, DownloaderService::class.java).apply {
            action = ACTION_STOP
        }
        val stopPending = PendingIntent.getService(
            this,
            1,
            stopIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_stat_download)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setContentIntent(openPending)
            .addAction(0, "停止服务", stopPending)
    }

    private fun buildIdleNotification(): Notification {
        return baseServiceNotificationBuilder()
            .setContentTitle(getString(R.string.notif_title))
            .setContentText(getString(R.string.notif_text))
            .build()
    }

    private fun formatSpeed(bps: Double): String {
        if (bps <= 0.0) return ""
        return when {
            bps >= 1024 * 1024 -> String.format(Locale.US, "%.1f MB/s", bps / (1024 * 1024))
            bps >= 1024 -> String.format(Locale.US, "%.0f KB/s", bps / 1024)
            else -> String.format(Locale.US, "%.0f B/s", bps)
        }
    }

    private fun updateProgressNotification(
        activeCount: Int,
        status: String,
        title: String,
        progress: Int,
        speed: Double,
        eta: Int,
    ) {
        val manager = getSystemService(NotificationManager::class.java) ?: return
        if (activeCount <= 0 || status == "idle") {
            manager.notify(NOTIFICATION_ID, buildIdleNotification())
            return
        }

        val headerTitle = if (activeCount > 1) {
            "正在下载 ($activeCount 个任务) · ${title.take(24)}"
        } else {
            title.ifBlank { "正在下载视频..." }.take(34)
        }

        val builder = baseServiceNotificationBuilder().setContentTitle(headerTitle)
        if (status == "merging") {
            builder
                .setContentText("ffmpeg 正在合并音视频 / 转码...")
                .setProgress(100, 99, true)
        } else if (status == "queued") {
            builder
                .setContentText("正在解析并排队准备中...")
                .setProgress(100, 0, true)
        } else {
            val parts = mutableListOf("$progress%")
            val spd = formatSpeed(speed)
            if (spd.isNotEmpty()) parts.add(spd)
            if (eta in 1..3600) parts.add("剩余 ${eta}s")
            builder
                .setContentText(parts.joinToString(" · "))
                .setProgress(100, progress, false)
        }
        manager.notify(NOTIFICATION_ID, builder.build())
    }

    private fun postCompletedNotification(title: String, result: ExportResult) {
        val manager = getSystemService(NotificationManager::class.java) ?: return
        val tapIntent = if (result.uri != null) {
            Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(result.uri, result.mime)
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
        } else {
            Intent(this, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            }
        }
        val seq = doneNotifSeq.incrementAndGet()
        val pending = PendingIntent.getActivity(
            this,
            seq,
            tapIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val notif = NotificationCompat.Builder(this, COMPLETE_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_stat_download)
            .setContentTitle("下载完成 · 点击立即播放")
            .setContentText("${title.take(36)}（已存至${result.label}）")
            .setAutoCancel(true)
            .setContentIntent(pending)
            .build()
        manager.notify(seq, notif)
    }

    override fun onBind(intent: Intent?): IBinder? = null

    companion object {
        private const val TAG = "DownloaderService"
        private const val CHANNEL_ID = "video_downloader_service"
        private const val COMPLETE_CHANNEL_ID = "video_downloader_complete"
        private const val NOTIFICATION_ID = 1001
        const val ACTION_STOP = "com.huaxiyao.videodownloader.ACTION_STOP"

        private val startLock = Any()
        private val executor = Executors.newSingleThreadExecutor()
        private val readyListeners = CopyOnWriteArrayList<(String?, String?) -> Unit>()

        @Volatile
        var serverUrl: String? = null
            private set

        @Volatile
        var lastError: String? = null
            private set

        fun ensureStarted(context: Context) {
            val intent = Intent(context, DownloaderService::class.java)
            ContextCompat.startForegroundService(context, intent)
        }

        fun addReadyListener(listener: (url: String?, error: String?) -> Unit) {
            val url = serverUrl
            if (url != null) {
                listener(url, null)
                return
            }
            readyListeners.add(listener)
        }

        fun removeReadyListener(listener: (url: String?, error: String?) -> Unit) {
            readyListeners.remove(listener)
        }

        fun getTaskFilePath(taskId: String): String {
            return runCatching {
                if (!Python.isStarted()) return ""
                Python.getInstance()
                    .getModule("android_entry")
                    .callAttr("get_task_file_path", taskId)
                    .toString()
            }.getOrDefault("")
        }

        fun markTaskExported(
            taskId: String,
            galleryUri: String,
            galleryLabel: String,
            cleanedPrivate: Boolean,
        ) {
            runCatching {
                if (!Python.isStarted()) return
                Python.getInstance()
                    .getModule("android_entry")
                    .callAttr("mark_task_exported", taskId, galleryUri, galleryLabel, cleanedPrivate)
            }
        }

        fun shutdownSynchronously() {
            runCatching {
                if (Python.isStarted()) {
                    Python.getInstance().getModule("android_entry").callAttr("stop_server")
                }
            }
            serverUrl = null
        }

        private fun notifyReady(url: String) {
            val snapshot = ArrayList(readyListeners)
            readyListeners.clear()
            for (cb in snapshot) {
                cb(url, null)
            }
        }

        private fun notifyError(error: String) {
            val snapshot = ArrayList(readyListeners)
            readyListeners.clear()
            for (cb in snapshot) {
                cb(null, error)
            }
        }

        private fun extractStaticAssetsIfNeeded(context: Context): File {
            val targetDir = File(context.filesDir, "static")
            val stampFile = File(targetDir, ".asset_stamp")
            val currentStamp = try {
                val pi = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    context.packageManager.getPackageInfo(
                        context.packageName,
                        PackageManager.PackageInfoFlags.of(0)
                    )
                } else {
                    @Suppress("DEPRECATION")
                    context.packageManager.getPackageInfo(context.packageName, 0)
                }
                "${pi.lastUpdateTime}"
            } catch (_: Throwable) {
                "1"
            }

            if (stampFile.isFile && stampFile.readText().trim() == currentStamp) {
                return targetDir
            }

            targetDir.mkdirs()
            val assetNames = context.assets.list("static") ?: emptyArray()
            for (name in assetNames) {
                val outFile = File(targetDir, name)
                context.assets.open("static/$name").use { input ->
                    outFile.outputStream().use { output ->
                        input.copyTo(output)
                    }
                }
            }
            stampFile.writeText(currentStamp)
            return targetDir
        }
    }
}
