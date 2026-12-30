package com.milkywaze.room

import android.app.Activity
import android.os.Bundle
import android.webkit.CookieManager
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import kotlin.concurrent.thread

/** Samsung's own login page. The app never looks at what is typed; it only checks that reading works. */
class LoginActivity : Activity() {
    private lateinit var page: WebView
    private lateinit var address: TextView
    private var checking = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        title = "스마트싱스 로그인"
        address = TextView(this).apply { setPadding(24, 16, 24, 16) }
        page = WebView(this)
        Web.configure(page)
        page.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest) =
                request.url.scheme != "https"

            override fun onPageFinished(view: WebView, url: String) {
                address.text = view.url?.let { android.net.Uri.parse(it).host }.orEmpty()
                if (view.url.orEmpty().startsWith(SmartThings.ORIGIN + "/")) check(quiet = true)
            }
        }
        setContentView(LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            fitsSystemWindows = true
            addView(Button(context).apply {
                text = "로그인했어요 (확인)"
                setOnClickListener { check(quiet = false) }
            })
            addView(address)
            addView(page, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))
        })
        page.loadUrl(SmartThings.HOME)
    }

    private fun check(quiet: Boolean) {
        if (checking) return
        checking = true
        if (!quiet) address.text = "확인하는 중…"
        thread {
            val error = try {
                Web(applicationContext).get(SmartThings.devicesPath(0), mayRenew = false)
                null
            } catch (e: Exception) {
                e.message ?: e.javaClass.simpleName
            }
            runOnUiThread {
                checking = false
                if (isDestroyed) return@runOnUiThread
                if (error == null) {
                    CookieManager.getInstance().flush()
                    setResult(RESULT_OK)
                    finish()
                } else if (!quiet) {
                    address.text = "아직 안 됩니다: $error"
                }
            }
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (page.canGoBack()) page.goBack() else super.onBackPressed()
    }

    override fun onDestroy() {
        page.destroy()
        super.onDestroy()
    }
}
