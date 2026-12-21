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
import java.io.File
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.Executors

class DownloaderService : Service() {

    private val mainHandler = Handler(Looper.getMainLooper())

    inner class PythonBridge {
        @Suppress("unused")
        fun onDownloadComplete(filePath: String) {
            val file = File(filePath)
            if (!file.isFile) return
            val dest = MediaStoreExporter.exportToPublicGallery(applicationContext, file)
            if (dest != null) {
                Log.i(TAG, "Exported ${file.name} -> $dest")
                mainHandler.post {
                    Toast.makeText(
                        applicationContext,
                        "已同步到手机$dest",
                        Toast.LENGTH_SHORT
                    ).show()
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
        createNotificationChannel()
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
        val notification = buildNotification()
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

    private fun createNotificationChannel() {
        val manager = getSystemService(NotificationManager::class.java) ?: return
        val channel = NotificationChannel(
            CHANNEL_ID,
            getString(R.string.notif_channel_name),
            NotificationManager.IMPORTANCE_LOW
        ).apply {
            setShowBadge(false)
        }
        manager.createNotificationChannel(channel)
    }

    private fun buildNotification(): Notification {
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
            .setSmallIcon(R.drawable.ic_launcher_foreground)
            .setContentTitle(getString(R.string.notif_title))
            .setContentText(getString(R.string.notif_text))
            .setOngoing(true)
            .setContentIntent(openPending)
            .addAction(0, "停止服务", stopPending)
            .build()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    companion object {
        private const val TAG = "DownloaderService"
        private const val CHANNEL_ID = "video_downloader_service"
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
