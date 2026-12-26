package com.huaxiyao.videodownloader

import android.Manifest
import android.annotation.SuppressLint
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.view.Gravity
import android.view.View
import android.webkit.JavascriptInterface
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private lateinit var loadingOverlay: LinearLayout
    private lateinit var loadingText: TextView

    private var filePathCallback: ValueCallback<Array<Uri>>? = null
    private var pendingSharedText: String? = null
    private var baseServerUrl: String? = null
    private var pageLoaded = false
    private var lastDetectedClip: String = ""
    private val ioExecutor = Executors.newSingleThreadExecutor()

    private inner class AndroidWebBridge {
        @JavascriptInterface
        fun openCookieLogin(platform: String) {
            val normalized = when (platform.lowercase()) {
                CookieLoginActivity.PLATFORM_BILIBILI -> CookieLoginActivity.PLATFORM_BILIBILI
                else -> CookieLoginActivity.PLATFORM_DOUYIN
            }
            runOnUiThread {
                cookieLoginLauncher.launch(
                    CookieLoginActivity.createIntent(this@MainActivity, normalized)
                )
            }
        }

        @JavascriptInterface
        fun openContentUri(uriString: String, mime: String) {
            if (uriString.isBlank()) return
            runOnUiThread {
                runCatching {
                    MediaStoreExporter.openContentUri(
                        this@MainActivity,
                        Uri.parse(uriString),
                        mime
                    )
                }.onFailure { err ->
                    Toast.makeText(
                        this@MainActivity,
                        "无法打开相册文件：${err.message}",
                        Toast.LENGTH_SHORT
                    ).show()
                }
            }
        }

        @JavascriptInterface
        fun getAppVersion(): String {
            return runCatching {
                val pi = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    packageManager.getPackageInfo(
                        packageName,
                        PackageManager.PackageInfoFlags.of(0)
                    )
                } else {
                    @Suppress("DEPRECATION")
                    packageManager.getPackageInfo(packageName, 0)
                }
                pi.versionName ?: "2.0.0"
            }.getOrDefault("2.0.0")
        }

        @JavascriptInterface
        fun restartApp() {
            ioExecutor.execute {
                DownloaderService.shutdownSynchronously()
                runOnUiThread {
                    val launch = packageManager.getLaunchIntentForPackage(packageName)
                    if (launch != null) {
                        val restart = Intent.makeRestartActivityTask(launch.component)
                        startActivity(restart)
                    }
                    finishAffinity()
                    webView.postDelayed({ Runtime.getRuntime().exit(0) }, 250L)
                }
            }
        }
    }

    private val cookieLoginLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode != RESULT_OK) return@registerForActivityResult
        val data = result.data ?: return@registerForActivityResult
        val platform = data.getStringExtra(CookieLoginActivity.EXTRA_PLATFORM) ?: return@registerForActivityResult
        val cookie = data.getStringExtra(CookieLoginActivity.EXTRA_COOKIE) ?: return@registerForActivityResult
        if (cookie.isBlank() || !::webView.isInitialized) return@registerForActivityResult

        val js = "window.onAndroidCookieCaptured && " +
            "window.onAndroidCookieCaptured(${JSONObject.quote(platform)}, ${JSONObject.quote(cookie)});"
        webView.evaluateJavascript(js, null)
    }

    private val fileChooserLauncher = registerForActivityResult(
        ActivityResultContracts.OpenDocument()
    ) { uri ->
        val cb = filePathCallback
        filePathCallback = null
        cb?.onReceiveValue(if (uri != null) arrayOf(uri) else null)
    }

    private val notificationPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { /* 权限无论允许与否均不阻塞本地下载功能 */ }

    private val readyListener: (String?, String?) -> Unit = { url, error ->
        runOnUiThread {
            if (url != null) {
                baseServerUrl = url
                loadingOverlay.visibility = View.GONE
                loadInitialOrShared(url)
            } else {
                loadingText.text = "启动失败：${error ?: "未知错误"}"
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setupUi()
        captureSharedIntent(intent)
        requestNotificationPermissionIfNeeded()

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (::webView.isInitialized && webView.canGoBack()) {
                    webView.goBack()
                } else {
                    isEnabled = false
                    onBackPressedDispatcher.onBackPressed()
                }
            }
        })

        DownloaderService.ensureStarted(this)
        DownloaderService.addReadyListener(readyListener)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        captureSharedIntent(intent)
        val url = baseServerUrl
        if (url != null && pendingSharedText != null) {
            loadInitialOrShared(url)
        }
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus && pageLoaded) {
            checkClipboardForVideoLink()
        }
    }

    override fun onDestroy() {
        DownloaderService.removeReadyListener(readyListener)
        filePathCallback?.onReceiveValue(null)
        filePathCallback = null
        ioExecutor.shutdown()
        super.onDestroy()
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun setupUi() {
        val root = FrameLayout(this).apply {
            setBackgroundColor(Color.parseColor("#0B1020"))
        }
        // Android 15 (targetSdk 35) 默认启用全面屏 edge-to-edge，适配状态栏、导航栏与软键盘避让
        ViewCompat.setOnApplyWindowInsetsListener(root) { view, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime()
            )
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            insets
        }

        webView = WebView(this).apply {
            setBackgroundColor(Color.parseColor("#0B1020"))
            addJavascriptInterface(AndroidWebBridge(), "AndroidBridge")
            settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                allowFileAccess = false
                mediaPlaybackRequiresUserGesture = false
                mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
                useWideViewPort = true
                loadWithOverviewMode = true
            }
            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(
                    view: WebView?,
                    request: WebResourceRequest?
                ): Boolean {
                    val uri = request?.url ?: return false
                    val host = uri.host ?: ""
                    // 仅把本地服务页面留在 WebView 内，外部链接交由系统浏览器打开
                    if (host == "127.0.0.1" || host == "localhost") {
                        return false
                    }
                    runCatching {
                        startActivity(Intent(Intent.ACTION_VIEW, uri))
                    }
                    return true
                }

                override fun onPageFinished(view: WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    pageLoaded = true
                    if (hasWindowFocus()) {
                        checkClipboardForVideoLink()
                    }
                }
            }
            webChromeClient = object : WebChromeClient() {
                override fun onShowFileChooser(
                    webView: WebView?,
                    filePathCallback: ValueCallback<Array<Uri>>?,
                    fileChooserParams: FileChooserParams?
                ): Boolean {
                    this@MainActivity.filePathCallback?.onReceiveValue(null)
                    this@MainActivity.filePathCallback = filePathCallback
                    val mimeTypes = fileChooserParams?.acceptTypes
                        ?.filter { it.isNotBlank() }
                        ?.map { if (it == ".txt") "text/plain" else it }
                        ?.toTypedArray()
                    val filter = if (mimeTypes.isNullOrEmpty()) arrayOf("*/*") else mimeTypes
                    return try {
                        fileChooserLauncher.launch(filter)
                        true
                    } catch (_: Throwable) {
                        this@MainActivity.filePathCallback = null
                        false
                    }
                }
            }
            setDownloadListener { url, _, _, _, _ ->
                handleWebViewDownload(url)
            }
        }

        loadingOverlay = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(Color.parseColor("#0B1020"))
            val progress = ProgressBar(this@MainActivity)
            loadingText = TextView(this@MainActivity).apply {
                text = getString(R.string.loading_hint)
                setTextColor(Color.parseColor("#CBD5E1"))
                textSize = 15f
                setPadding(0, 32, 0, 0)
            }
            addView(progress)
            addView(loadingText)
        }

        root.addView(
            webView,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        )
        root.addView(
            loadingOverlay,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        )
        setContentView(root)
    }

    private fun checkClipboardForVideoLink() {
        val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager ?: return
        if (!cm.hasPrimaryClip()) return
        val text = runCatching {
            cm.primaryClip?.getItemAt(0)?.coerceToText(this)?.toString()?.trim()
        }.getOrNull() ?: return
        if (text.isEmpty() || text == lastDetectedClip || text.length > 2000) return
        if (!CLIP_LINK_PATTERN.containsMatchIn(text)) return

        lastDetectedClip = text
        val js = "window.onAndroidClipboardDetected && " +
            "window.onAndroidClipboardDetected(${JSONObject.quote(text)});"
        webView.evaluateJavascript(js, null)
    }

    private fun captureSharedIntent(intent: Intent?) {
        if (intent?.action == Intent.ACTION_SEND && intent.type == "text/plain") {
            val shared = intent.getStringExtra(Intent.EXTRA_TEXT)?.trim()
            if (!shared.isNullOrEmpty()) {
                pendingSharedText = shared
            }
        }
    }

    private fun loadInitialOrShared(baseUrl: String) {
        val shared = pendingSharedText
        if (!shared.isNullOrEmpty()) {
            pendingSharedText = null
            lastDetectedClip = shared
            val encoded = URLEncoder.encode(shared, "UTF-8")
            webView.loadUrl("$baseUrl/?text=$encoded")
        } else if (webView.url.isNullOrEmpty()) {
            webView.loadUrl(baseUrl)
        }
    }

    private fun handleWebViewDownload(url: String) {
        val uri = runCatching { Uri.parse(url) }.getOrNull() ?: return
        val path = uri.path ?: ""
        if (path.startsWith("/api/file/")) {
            val taskId = path.removePrefix("/api/file/").trim('/')
            ioExecutor.execute {
                val localPath = DownloaderService.getTaskFilePath(taskId)
                val file = if (localPath.isNotEmpty()) File(localPath) else null
                val result = if (file != null && file.isFile) {
                    MediaStoreExporter.exportToPublicGallery(applicationContext, file)
                } else {
                    null
                }
                if (result != null && result.uri != null) {
                    DownloaderService.markTaskExported(taskId, result.uri.toString(), result.label, false)
                }
                runOnUiThread {
                    if (result != null) {
                        Toast.makeText(this, "已保存到手机${result.label}", Toast.LENGTH_LONG).show()
                    } else {
                        Toast.makeText(this, "文件已存入相册或本地缓存已释放", Toast.LENGTH_SHORT).show()
                    }
                }
            }
        } else if (path == "/api/proxy-image") {
            // 支持解析预览页「保存高清封面」直接写入手机相册 Pictures/VideoDownloader
            ioExecutor.execute {
                val savedLabel = runCatching {
                    val conn = (URL(url).openConnection() as HttpURLConnection).apply {
                        connectTimeout = 10_000
                        readTimeout = 15_000
                    }
                    try {
                        if (conn.responseCode != 200) return@runCatching null
                        val ctype = (conn.contentType ?: "image/jpeg").lowercase()
                        val ext = when {
                            ctype.contains("png") -> "png"
                            ctype.contains("webp") -> "webp"
                            else -> "jpg"
                        }
                        val tmpFile = File(cacheDir, "cover_${System.currentTimeMillis()}.$ext")
                        conn.inputStream.use { input ->
                            tmpFile.outputStream().use { out -> input.copyTo(out) }
                        }
                        try {
                            MediaStoreExporter.exportToPublicGallery(applicationContext, tmpFile)?.label
                        } finally {
                            tmpFile.delete()
                        }
                    } finally {
                        conn.disconnect()
                    }
                }.getOrNull()
                runOnUiThread {
                    if (savedLabel != null) {
                        Toast.makeText(this, "封面已保存到手机$savedLabel", Toast.LENGTH_SHORT).show()
                    } else {
                        Toast.makeText(this, "封面保存失败，请稍后重试", Toast.LENGTH_SHORT).show()
                    }
                }
            }
        }
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
    }

    companion object {
        private val CLIP_LINK_PATTERN = Regex(
            "(https?://[^\\s]+|\\bBV[0-9A-Za-z]{10}\\b|\\bav\\d+\\b)",
            RegexOption.IGNORE_CASE
        )
    }
}
