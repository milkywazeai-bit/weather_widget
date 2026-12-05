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
import android.os.Build
import android.os.Handler
import android.os.Looper
import androidx.core.content.ContextCompat
import java.util.UUID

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
    /** Battery levels seen in system broadcasts, by device address. */
    private val reportedBattery = mutableMapOf<String, Int>()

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
            if (intent.action == ACTION_BATTERY_LEVEL_CHANGED) {
                @Suppress("DEPRECATION")
                val device = intent.getParcelableExtra<BluetoothDevice>(BluetoothDevice.EXTRA_DEVICE)
                val level = intent.getIntExtra(EXTRA_BATTERY_LEVEL, -1)
                if (device != null) {
                    if (level in 0..100) reportedBattery[device.address] = level else reportedBattery.remove(device.address)
                }
            }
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
            addAction(BluetoothDevice.ACTION_UUID)
            addAction(ACTION_BATTERY_LEVEL_CHANGED)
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
        val devices = if (Perms.hasConnect(context)) {
            proxies.values
                .flatMap { proxy -> runCatching { proxy.connectedDevices }.getOrDefault(emptyList()) }
                .distinctBy { it.address }
                .map(::describe)
        } else {
            emptyList()
        }
        val connection = devices.firstOrNull { it.looksLikePods } ?: devices.firstOrNull()
        if (connection != current) {
            current = connection
            onChange(connection)
        }
    }

    /**
     * AirPods are recognized by the Apple-specific Bluetooth service they offer, whatever
     * their name; the name is only a fallback. The shown name is the one set on this phone.
     */
    private fun describe(device: BluetoothDevice): Connection {
        val alias = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) runCatching { device.alias }.getOrNull() else null
        val name = runCatching { device.name }.getOrNull()
        val apple = runCatching { device.uuids }.getOrNull()?.any { it.uuid == AIRPODS_SERVICE } == true
        return Connection(
            name = alias ?: name ?: device.address,
            looksLikePods = apple || PodNames.looksLikePods(alias) || PodNames.looksLikePods(name),
            battery = batteryLevel(device) ?: reportedBattery[device.address],
        )
    }

    /** Battery the headset itself reported to Android over the hands-free link, or null. */
    private fun batteryLevel(device: BluetoothDevice): Int? = runCatching {
        BluetoothDevice::class.java.getMethod("getBatteryLevel").invoke(device) as Int
    }.getOrNull()?.takeIf { it in 0..100 }

    companion object {
        /** Vendor-specific service offered by AirPods (and recent Beats). */
        val AIRPODS_SERVICE: UUID = UUID.fromString("74ec2172-0bad-4d01-8f77-997b2be0722a")
        const val ACTION_BATTERY_LEVEL_CHANGED = "android.bluetooth.device.action.BATTERY_LEVEL_CHANGED"
        private const val EXTRA_BATTERY_LEVEL = "android.bluetooth.device.extra.BATTERY_LEVEL"
    }
}

data class Connection(val name: String, val looksLikePods: Boolean, val battery: Int? = null)
