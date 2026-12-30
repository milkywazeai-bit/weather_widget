package com.milkywaze.room

import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Switch
import android.widget.TextView
import kotlin.concurrent.thread

@SuppressLint("SetTextI18n")
class MainActivity : Activity() {
    private lateinit var store: Store
    private lateinit var status: TextView
    private lateinit var log: TextView
    private lateinit var auto: Switch

    private val changed = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) = show()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        store = Store(this)
        status = TextView(this).apply { textSize = 20f; setPadding(0, 0, 0, 32) }
        log = TextView(this).apply { textSize = 14f; setTextIsSelectable(true); setPadding(0, 32, 0, 0) }
        auto = Switch(this).apply {
            text = "10분마다 자동으로 읽기"
            textSize = 16f
            setPadding(0, 24, 0, 24)
            setOnClickListener { toggle(isChecked) }
        }
        setContentView(ScrollView(this).apply {
            fitsSystemWindows = true
            addView(LinearLayout(context).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(48, 48, 48, 48)
                addView(status)
                addView(button("1. 스마트싱스 로그인") {
                    startActivityForResult(Intent(this@MainActivity, LoginActivity::class.java), LOGIN)
                })
                addView(button("2. 기기 고르기") { choose() })
                addView(button("3. 지금 읽어 보기") { readNow() })
                addView(auto)
                addView(button("기록 보내기") { share() })
                addView(log)
            })
        })
    }

    private fun button(label: String, action: () -> Unit) = Button(this).apply {
        text = label
        setOnClickListener { action() }
    }

    override fun onResume() {
        super.onResume()
        if (Build.VERSION.SDK_INT >= 33) {
            registerReceiver(changed, IntentFilter(ReadService.CHANGED), RECEIVER_NOT_EXPORTED)
        } else {
            @SuppressLint("UnspecifiedRegisterReceiverFlag")
            registerReceiver(changed, IntentFilter(ReadService.CHANGED))
        }
        show()
    }

    override fun onPause() {
        unregisterReceiver(changed)
        super.onPause()
    }

    private fun show() {
        val name = store.device?.name
        val last = store.lines().lastOrNull { it.contains('℃') }
        status.text = store.problem
            ?: if (name == null) "로그인한 뒤 온도를 읽을 기기를 고르세요."
            else "$name\n${last ?: "아직 읽은 온도가 없습니다."}"
        auto.isChecked = store.enabled
        log.text = store.lines().asReversed().take(150).joinToString("\n")
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode != LOGIN || resultCode != RESULT_OK) return
        store.problem = null
        store.renewFailedAt = 0
        if (store.device == null) choose() else readNow()
    }

    /** Runs [work] in the background, then [then] here unless the screen is gone. */
    private fun <T> background(busy: String, work: () -> T, then: (T) -> Unit) {
        status.text = busy
        thread {
            val result = runCatching(work)
            runOnUiThread {
                if (isDestroyed) return@runOnUiThread
                result.fold(then) {
                    status.text = if (it is LoginNeeded) ReadService.LOGIN else "실패: ${it.message ?: it.javaClass.simpleName}"
                }
            }
        }
    }

    private fun choose() = background("기기를 찾는 중…", {
        val web = Web(applicationContext)
        val found = LinkedHashMap<String, Device>()
        var page = 0
        while (true) {
            val body = web.get(SmartThings.devicesPath(page))
            SmartThings.parseDevices(body).forEach { found[it.id] = it }
            if (!SmartThings.hasNextPage(body, page)) break
            page++
        }
        found.values.sortedBy { it.name }
    }) { devices ->
        show()
        if (devices.isEmpty()) {
            status.text = "온도를 보내는 기기를 찾지 못했습니다."
        } else {
            AlertDialog.Builder(this).setTitle("온도를 읽을 기기")
                .setItems(devices.map { it.name }.toTypedArray()) { _, i ->
                    store.device = devices[i]
                    readNow()
                }.show()
        }
    }

    private fun readNow() {
        if (store.device == null) return choose()
        background("읽는 중…", { ReadService.read(applicationContext, store) }) { show() }
    }

    private fun toggle(on: Boolean) {
        if (on && store.device == null) {
            auto.isChecked = false
            return choose()
        }
        store.enabled = on
        if (on) {
            if (Build.VERSION.SDK_INT >= 33) requestPermissions(arrayOf("android.permission.POST_NOTIFICATIONS"), 1)
            // Without this Android may hold the ten-minute readings back while the phone sleeps.
            if (!getSystemService(PowerManager::class.java).isIgnoringBatteryOptimizations(packageName)) {
                @SuppressLint("BatteryLife")
                val ask = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName"))
                startActivity(ask)
            }
        }
        ReadService.start(this)
    }

    private fun share() {
        val send = Intent(Intent.ACTION_SEND).setType("text/plain")
            .putExtra(Intent.EXTRA_TEXT, store.lines().takeLast(300).joinToString("\n"))
        startActivity(Intent.createChooser(send, "기록 보내기"))
    }

    companion object {
        private const val LOGIN = 10
    }
}
