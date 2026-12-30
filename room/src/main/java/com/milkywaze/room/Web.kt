package com.milkywaze.room

import android.annotation.SuppressLint
import android.content.Context
import android.os.Handler
import android.os.Looper
import android.webkit.CookieManager
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

class LoginNeeded : IOException("로그인이 필요합니다")

/** Reads SmartThings with the session the user opened in LoginActivity. Only GET, only my.smartthings.com. */
class Web(private val context: Context) {

    /** Call off the main thread. An expired session is renewed once in a hidden page. */
    fun get(path: String, mayRenew: Boolean = true): String = try {
        fetch(path)
    } catch (e: LoginNeeded) {
        if (!mayRenew || !renew()) throw e
        fetch(path)
    }

    private fun fetch(path: String): String {
        val url = URL(SmartThings.ORIGIN + path)
        val cookies = CookieManager.getInstance()
        val connection = url.openConnection() as HttpURLConnection
        try {
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 15_000
            connection.readTimeout = 20_000
            connection.useCaches = false
            connection.setRequestProperty("Accept", "application/json")
            connection.setRequestProperty("User-Agent", userAgent(context))
            cookies.getCookie(url.toString())?.let { connection.setRequestProperty("Cookie", it) }
            val code = connection.responseCode
            when (SmartThings.classify(code, connection.contentType)) {
                Answer.LOGIN -> throw LoginNeeded()
                Answer.ERROR -> throw IOException("스마트싱스 웹 HTTP $code")
                Answer.OK -> Unit
            }
            connection.headerFields.filterKeys { it.equals("Set-Cookie", ignoreCase = true) }
                .values.flatten().forEach { cookies.setCookie(SmartThings.ORIGIN, it) }
            return connection.inputStream.bufferedReader().use { it.readText() }
        } finally {
            connection.disconnect()
        }
    }

    /** Opens the site as a browser would, so Samsung can sign the user back in by itself. */
    private fun renew(): Boolean {
        val done = CountDownLatch(1)
        val main = Handler(Looper.getMainLooper())
        var view: WebView? = null
        var returned = false
        main.post {
            try {
                view = WebView(context).also { page ->
                    configure(page)
                    page.webViewClient = object : WebViewClient() {
                        override fun onPageFinished(v: WebView, url: String) {
                            main.removeCallbacksAndMessages(SETTLED)
                            // Leave time for the page's own scripts to redirect.
                            main.postAtTime({
                                returned = v.url.orEmpty().startsWith(SmartThings.ORIGIN + "/")
                                if (returned) done.countDown()
                            }, SETTLED, android.os.SystemClock.uptimeMillis() + 6_000)
                        }
                    }
                    page.loadUrl(SmartThings.HOME)
                }
            } catch (e: RuntimeException) {
                done.countDown()
            }
        }
        done.await(45, TimeUnit.SECONDS)
        main.post {
            main.removeCallbacksAndMessages(SETTLED)
            view?.stopLoading()
            view?.destroy()
        }
        CookieManager.getInstance().flush()
        return returned
    }

    companion object {
        private val SETTLED = Any()

        /** A plain mobile Chrome name: some login pages refuse the embedded-browser marker. */
        fun userAgent(context: Context): String =
            WebSettings.getDefaultUserAgent(context).replace("; wv", "").replace(Regex("Version/\\S+ "), "")

        @SuppressLint("SetJavaScriptEnabled")
        fun configure(view: WebView) {
            view.settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                allowFileAccess = false
                allowContentAccess = false
                userAgentString = userAgent(view.context)
                useWideViewPort = true
                loadWithOverviewMode = true
                builtInZoomControls = true
                displayZoomControls = false
            }
            CookieManager.getInstance().setAcceptThirdPartyCookies(view, true)
        }
    }
}
