package com.huaxiyao.videodownloader

import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.TypedValue
import android.view.Gravity
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat

/**
 * 内置一键验证 / 登录获取 Cookie 页面。
 * 手机端无法像电脑一样按 F12 复制 Cookie；通过本页在内置 WebView 中完成抖音滑块验证
 * 或 B站登录，点右上角「完成导入」即可自动读取 CookieManager 中的 Cookie 回传给下载器。
 */
class CookieLoginActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private lateinit var statusBanner: TextView
    private lateinit var importButton: Button
    private var platform: String = PLATFORM_DOUYIN
    private val mainHandler = Handler(Looper.getMainLooper())

    private val cookiePollTask = object : Runnable {
        override fun run() {
            updateCookieReadyBanner()
            mainHandler.postDelayed(this, 1500L)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        platform = when (intent?.getStringExtra(EXTRA_PLATFORM)?.lowercase()) {
            PLATFORM_BILIBILI -> PLATFORM_BILIBILI
            else -> PLATFORM_DOUYIN
        }
        setupUi()

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (::webView.isInitialized && webView.canGoBack()) {
                    webView.goBack()
                } else {
                    setResult(RESULT_CANCELED)
                    finish()
                }
            }
        })

        val targetUrl = if (platform == PLATFORM_BILIBILI) {
            "https://passport.bilibili.com/login"
        } else {
            "https://www.douyin.com/"
        }
        webView.loadUrl(targetUrl)
        mainHandler.postDelayed(cookiePollTask, 1500L)
    }

    override fun onDestroy() {
        mainHandler.removeCallbacks(cookiePollTask)
        if (::webView.isInitialized) {
            webView.destroy()
        }
        super.onDestroy()
    }

    private fun dp(v: Int): Int = TypedValue.applyDimension(
        TypedValue.COMPLEX_UNIT_DIP,
        v.toFloat(),
        resources.displayMetrics
    ).toInt()

    @SuppressLint("SetJavaScriptEnabled")
    private fun setupUi() {
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.parseColor("#0B1020"))
        }
        ViewCompat.setOnApplyWindowInsetsListener(root) { view, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime()
            )
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            insets
        }

        // 顶部原生工具栏
        val toolbar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setBackgroundColor(Color.parseColor("#111827"))
            setPadding(dp(10), dp(10), dp(10), dp(10))
        }

        val closeBtn = Button(this).apply {
            text = "返回"
            textSize = 13f
            setTextColor(Color.parseColor("#CBD5E1"))
            background = GradientDrawable().apply {
                setColor(Color.parseColor("#1F2937"))
                cornerRadius = dp(8).toFloat()
            }
            minWidth = 0
            minimumWidth = 0
            minHeight = dp(36)
            minimumHeight = dp(36)
            setPadding(dp(12), dp(6), dp(12), dp(6))
            setOnClickListener {
                setResult(RESULT_CANCELED)
                finish()
            }
        }

        val titleView = TextView(this).apply {
            text = if (platform == PLATFORM_BILIBILI) "一键登录 B站" else "一键验证抖音"
            textSize = 15.5f
            setTextColor(Color.WHITE)
            gravity = Gravity.CENTER
            setPadding(dp(8), 0, dp(8), 0)
        }

        importButton = Button(this).apply {
            text = "完成导入"
            textSize = 13.5f
            setTextColor(Color.WHITE)
            background = GradientDrawable().apply {
                setColor(Color.parseColor("#5B7CFA"))
                cornerRadius = dp(8).toFloat()
            }
            minWidth = 0
            minimumWidth = 0
            minHeight = dp(36)
            minimumHeight = dp(36)
            setPadding(dp(14), dp(6), dp(14), dp(6))
            setOnClickListener { handleImportCookies() }
        }

        toolbar.addView(closeBtn)
        toolbar.addView(
            titleView,
            LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        )
        toolbar.addView(importButton)

        // 实时状态引导条
        statusBanner = TextView(this).apply {
            text = if (platform == PLATFORM_BILIBILI) {
                "请在下方登录 B站 账号，登录完成后点右上角「完成导入」"
            } else {
                "等待页面加载（若有滑块验证请滑一下，通常无需登录账号），然后点「完成导入」"
            }
            textSize = 12.5f
            setTextColor(Color.parseColor("#E2E8F0"))
            setBackgroundColor(Color.parseColor("#1E293B"))
            setPadding(dp(12), dp(8), dp(12), dp(8))
        }

        // 便捷辅助栏：刷新页面 / 清除旧 Cookie 重试
        val helperBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.END or Gravity.CENTER_VERTICAL
            setBackgroundColor(Color.parseColor("#0F172A"))
            setPadding(dp(10), dp(4), dp(10), dp(4))
        }

        val reloadBtn = Button(this).apply {
            text = "刷新页面"
            textSize = 11.5f
            setTextColor(Color.parseColor("#94A3B8"))
            setBackgroundColor(Color.TRANSPARENT)
            minHeight = dp(30)
            minimumHeight = dp(30)
            setPadding(dp(10), dp(2), dp(10), dp(2))
            setOnClickListener { webView.reload() }
        }

        val clearBtn = Button(this).apply {
            text = "清除旧 Cookie 重新验证"
            textSize = 11.5f
            setTextColor(Color.parseColor("#FCA5A5"))
            setBackgroundColor(Color.TRANSPARENT)
            minHeight = dp(30)
            minimumHeight = dp(30)
            setPadding(dp(10), dp(2), dp(10), dp(2))
            setOnClickListener {
                val cm = CookieManager.getInstance()
                cm.removeAllCookies {
                    cm.flush()
                    runOnUiThread {
                        statusBanner.setBackgroundColor(Color.parseColor("#1E293B"))
                        statusBanner.setTextColor(Color.parseColor("#E2E8F0"))
                        statusBanner.text = "已清除旧 Cookie，正在重新加载页面..."
                        (importButton.background as? GradientDrawable)?.setColor(
                            Color.parseColor("#5B7CFA")
                        )
                        webView.reload()
                    }
                }
            }
        }
        helperBar.addView(reloadBtn)
        helperBar.addView(clearBtn)

        // 内置验证/登录 WebView
        webView = WebView(this).apply {
            setBackgroundColor(Color.WHITE)
            settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                databaseEnabled = true
                useWideViewPort = true
                loadWithOverviewMode = true
                setSupportZoom(true)
                builtInZoomControls = true
                displayZoomControls = false
                mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
                // 与 downloader.py 保持一致的桌面 Chrome UA，确保抖音返回 www.douyin.com 网页端签名 Cookie
                if (platform == PLATFORM_DOUYIN) {
                    userAgentString = DESKTOP_CHROME_UA
                }
            }
            val cm = CookieManager.getInstance()
            cm.setAcceptCookie(true)
            cm.setAcceptThirdPartyCookies(this, true)

            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(
                    view: WebView?,
                    request: WebResourceRequest?
                ): Boolean {
                    val scheme = request?.url?.scheme?.lowercase() ?: ""
                    // 拦截抖音/B站网页尝试拉起外部 App 的自定义协议（snssdk1128://、bilibili://、intent://）
                    if (scheme != "http" && scheme != "https") {
                        return true
                    }
                    return false
                }

                override fun onPageFinished(view: WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    updateCookieReadyBanner()
                }
            }
            webChromeClient = WebChromeClient()
        }

        root.addView(
            toolbar,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            )
        )
        root.addView(
            statusBanner,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            )
        )
        root.addView(
            helperBar,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            )
        )
        root.addView(
            webView,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                0,
                1f
            )
        )
        setContentView(root)
    }

    private fun collectMergedCookies(): LinkedHashMap<String, String> {
        val cm = CookieManager.getInstance()
        cm.flush()
        val domains = if (platform == PLATFORM_BILIBILI) {
            listOf(
                "https://www.bilibili.com/",
                "https://m.bilibili.com/",
                "https://api.bilibili.com/",
                "https://passport.bilibili.com/"
            )
        } else {
            listOf(
                "https://www.douyin.com/",
                "https://douyin.com/",
                "https://m.douyin.com/",
                "https://iesdouyin.com/"
            )
        }
        val merged = LinkedHashMap<String, String>()
        for (url in domains) {
            val raw = cm.getCookie(url) ?: continue
            for (part in raw.split(";")) {
                val item = part.trim()
                val idx = item.indexOf('=')
                if (idx > 0) {
                    val key = item.substring(0, idx).trim()
                    val value = item.substring(idx + 1).trim()
                    if (key.isNotEmpty()) {
                        merged[key] = value
                    }
                }
            }
        }
        return merged
    }

    private fun updateCookieReadyBanner() {
        val cookies = collectMergedCookies()
        val ready = if (platform == PLATFORM_BILIBILI) {
            cookies.containsKey("SESSDATA")
        } else {
            cookies.containsKey("ttwid") ||
                cookies.containsKey("s_v_web_id") ||
                cookies.containsKey("sessionid")
        }
        if (ready) {
            statusBanner.setBackgroundColor(Color.parseColor("#064E3B"))
            statusBanner.setTextColor(Color.parseColor("#D1FAE5"))
            statusBanner.text = if (platform == PLATFORM_BILIBILI) {
                "已检测到 B站登录 Cookie（共 ${cookies.size} 项），点右上角「完成导入」即可！"
            } else {
                "已检测到抖音验证 Cookie（共 ${cookies.size} 项），点右上角「完成导入」即可！"
            }
            (importButton.background as? GradientDrawable)?.setColor(Color.parseColor("#10B981"))
        }
    }

    private fun handleImportCookies() {
        val cookies = collectMergedCookies()
        if (cookies.isEmpty()) {
            Toast.makeText(
                this,
                "暂未获取到 Cookie，请等待页面加载完成或通过验证后再试",
                Toast.LENGTH_SHORT
            ).show()
            return
        }
        val cookieHeader = cookies.entries.joinToString("; ") { "${it.key}=${it.value}" }
        val data = Intent().apply {
            putExtra(EXTRA_PLATFORM, platform)
            putExtra(EXTRA_COOKIE, cookieHeader)
        }
        setResult(RESULT_OK, data)
        finish()
    }

    companion object {
        const val EXTRA_PLATFORM = "platform"
        const val EXTRA_COOKIE = "cookie"
        const val PLATFORM_DOUYIN = "douyin"
        const val PLATFORM_BILIBILI = "bilibili"

        private const val DESKTOP_CHROME_UA =
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) " +
                "AppleWebKit/537.36 (KHTML, like Gecko) " +
                "Chrome/131.0.0.0 Safari/537.36"

        fun createIntent(context: Context, platform: String): Intent {
            return Intent(context, CookieLoginActivity::class.java).apply {
                putExtra(EXTRA_PLATFORM, platform)
            }
        }
    }
}
