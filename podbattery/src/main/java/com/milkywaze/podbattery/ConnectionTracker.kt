package com.milkywaze.podbattery

import android.annotation.SuppressLint
import android.bluetooth.BluetoothA2dp
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothHeadset
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothProfile
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.Handler
import android.os.Looper
import androidx.core.content.ContextCompat

/**
 * Watches which Bluetooth audio devices are connected. Reports the name of a connected
 * audio device, preferring one whose name looks like AirPods/Beats, and whether it does.
 */
@SuppressLint("MissingPermission")
class ConnectionTracker(
    private val context: Context,
    private val onChange: (Connection?) -> Unit,
) {
    private val adapter = context.getSystemService(BluetoothManager::class.java)?.adapter
    private val main = Handler(Looper.getMainLooper())
    private val proxies = mutableMapOf<Int, BluetoothProfile>()
    private var requested = false
    private var current: Connection? = null

    private val serviceListener = object : BluetoothProfile.ServiceListener {
        override fun onServiceConnected(profile: Int, proxy: BluetoothProfile) {
            main.post {
                proxies[profile] = proxy
                recompute()
            }
        }

        override fun onServiceDisconnected(profile: Int) {
            main.post {
                proxies.remove(profile)
                recompute()
            }
        }
    }

    private val receiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            recompute()
            // Profile proxies can lag behind the broadcast slightly.
            main.postDelayed(::recompute, 1500)
        }
    }

    fun start() {
        val filter = IntentFilter().apply {
            addAction(BluetoothA2dp.ACTION_CONNECTION_STATE_CHANGED)
            addAction(BluetoothHeadset.ACTION_CONNECTION_STATE_CHANGED)
            addAction(BluetoothDevice.ACTION_ACL_DISCONNECTED)
        }
        ContextCompat.registerReceiver(context, receiver, filter, ContextCompat.RECEIVER_NOT_EXPORTED)
        requestProxies()
    }

    fun stop() {
        try {
            context.unregisterReceiver(receiver)
        } catch (_: IllegalArgumentException) {
        }
        main.removeCallbacksAndMessages(null)
        proxies.forEach { (profile, proxy) -> runCatching { adapter?.closeProfileProxy(profile, proxy) } }
        proxies.clear()
        requested = false
    }

    /** Call after permissions are granted or Bluetooth is turned on. */
    fun refresh() {
        if (!requested || proxies.isEmpty()) requestProxies()
        recompute()
    }

    private fun requestProxies() {
        val a = adapter ?: return
        requested = try {
            a.getProfileProxy(context, serviceListener, BluetoothProfile.HEADSET)
            a.getProfileProxy(context, serviceListener, BluetoothProfile.A2DP)
            true
        } catch (_: SecurityException) {
            false
        }
    }

    private fun recompute() {
        val names = if (Perms.hasConnect(context)) {
            proxies.values
                .flatMap { proxy -> runCatching { proxy.connectedDevices }.getOrDefault(emptyList()) }
                .map { device -> runCatching { device.name }.getOrNull() ?: "" }
        } else {
            emptyList()
        }
        val pods = names.firstOrNull(PodNames::looksLikePods)
        val connection = when {
            pods != null -> Connection(pods, looksLikePods = true)
            names.isNotEmpty() -> Connection(names.first(), looksLikePods = false)
            else -> null
        }
        if (connection != current) {
            current = connection
            onChange(connection)
        }
    }
}

data class Connection(val name: String, val looksLikePods: Boolean)
