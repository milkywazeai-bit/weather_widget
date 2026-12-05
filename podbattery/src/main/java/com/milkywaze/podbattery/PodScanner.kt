package com.milkywaze.podbattery

import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothManager
import android.bluetooth.le.ScanCallback
import android.bluetooth.le.ScanFilter
import android.bluetooth.le.ScanResult
import android.bluetooth.le.ScanSettings
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.Handler
import android.os.Looper
import android.util.Log
import androidx.core.content.ContextCompat

/**
 * Listens for AirPods advertisements while at least one holder (the background
 * service and/or the visible activity) wants it. Results go to [PodState].
 */
@SuppressLint("MissingPermission")
object PodScanner {
    private const val TAG = "PodScanner"
    private const val FRESHNESS_CHECK_MS = 15_000L

    private val main = Handler(Looper.getMainLooper())
    private lateinit var app: Context

    /** holder key -> wants low-latency scanning (an activity on screen). */
    private val holders = mutableMapOf<String, Boolean>()
    private val selector = BeaconSelector()
    private var tracker: ConnectionTracker? = null
    /** Scan mode currently running, or null when not scanning. */
    private var activeMode: Int? = null

    /** Diagnostics for the main screen: advertisements received, by kind, and the strongest recent AirPods signal. */
    @Volatile var total = 0
        private set
    @Volatile var apple = 0
        private set
    /** Apple message type -> count, to see what nearby Apple devices actually send. */
    val appleTypes = java.util.concurrent.ConcurrentHashMap<Int, Int>()
    @Volatile var heard = 0
        private set
    @Volatile var strongestRssi = Int.MIN_VALUE
        private set
    @Volatile var strongestAt = 0L
        private set
    val scanning: Boolean get() = activeMode != null

    /** Weakest signal accepted: lower when an audio device is connected (AirPods may be in a pocket away). */
    fun minRssi(): Int {
        val s = PodState.snapshot
        return when {
            s.connectedName != null -> BeaconSelector.RSSI_PODS_CONNECTED
            s.audioName != null -> BeaconSelector.RSSI_CONNECTED
            else -> BeaconSelector.RSSI_NEARBY
        }
    }

    /** Background: only Apple advertisements (a filter is required to keep scanning with the screen off). */
    private val appleFilters = listOf(
        ScanFilter.Builder()
            .setManufacturerData(ProximityParser.APPLE_COMPANY_ID, byteArrayOf())
            .build(),
    )

    private val callback = object : ScanCallback() {
        override fun onScanResult(callbackType: Int, result: ScanResult) = handle(result)

        override fun onBatchScanResults(results: MutableList<ScanResult>) = results.forEach(::handle)

        override fun onScanFailed(errorCode: Int) {
            Log.w(TAG, "scan failed: $errorCode")
            activeMode = null
            main.postDelayed(::restartScan, 10_000)
        }
    }

    private val adapterReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            when (intent.getIntExtra(BluetoothAdapter.EXTRA_STATE, -1)) {
                BluetoothAdapter.STATE_ON -> {
                    tracker?.refresh()
                    restartScan()
                }
                BluetoothAdapter.STATE_OFF -> {
                    activeMode = null // the system drops scans when Bluetooth goes off
                    selector.clear()
                    PodState.update { it.copy(problem = PodState.Problem.BLUETOOTH_OFF, connectedName = null, audioName = null) }
                }
            }
        }
    }

    private val freshnessCheck = object : Runnable {
        override fun run() {
            PodState.checkFreshness(System.currentTimeMillis())
            main.postDelayed(this, FRESHNESS_CHECK_MS)
        }
    }

    fun acquire(context: Context, key: String, foreground: Boolean) {
        app = context.applicationContext
        val first = holders.isEmpty()
        holders[key] = foreground
        if (first) {
            tracker = ConnectionTracker(app) { c ->
                PodState.update {
                    it.copy(
                        connectedName = c?.name?.takeIf { c.looksLikePods },
                        audioName = c?.name,
                        linkBattery = c?.battery?.takeIf { c.looksLikePods },
                    )
                }
                restartScan()
            }.also { it.start() }
            ContextCompat.registerReceiver(
                app, adapterReceiver,
                IntentFilter(BluetoothAdapter.ACTION_STATE_CHANGED),
                ContextCompat.RECEIVER_NOT_EXPORTED,
            )
            main.postDelayed(freshnessCheck, FRESHNESS_CHECK_MS)
        }
        restartScan()
    }

    fun release(key: String) {
        if (holders.remove(key) == null) return
        if (holders.isNotEmpty()) {
            restartScan()
            return
        }
        stopScan()
        tracker?.stop()
        tracker = null
        runCatching { app.unregisterReceiver(adapterReceiver) }
        main.removeCallbacks(freshnessCheck)
    }

    /** Re-evaluates permissions / Bluetooth state, e.g. after the user granted access. */
    fun refresh() {
        if (holders.isEmpty()) return
        tracker?.refresh()
        restartScan()
    }

    private fun adapter(): BluetoothAdapter? = app.getSystemService(BluetoothManager::class.java)?.adapter

    private fun currentProblem(adapter: BluetoothAdapter?): PodState.Problem? = when {
        adapter == null -> PodState.Problem.NO_BLUETOOTH
        !Perms.hasScan(app) -> PodState.Problem.NO_PERMISSION
        !adapter.isEnabled -> PodState.Problem.BLUETOOTH_OFF
        else -> null
    }

    private fun desiredMode(): Int = when {
        holders.values.any { it } -> ScanSettings.SCAN_MODE_LOW_LATENCY
        PodState.snapshot.audioName != null -> ScanSettings.SCAN_MODE_BALANCED
        else -> ScanSettings.SCAN_MODE_LOW_POWER
    }

    private fun restartScan() {
        if (holders.isEmpty()) return
        val adapter = adapter()
        val problem = currentProblem(adapter)
        PodState.update { it.copy(problem = problem) }
        if (problem != null || adapter == null) {
            stopScan()
            return
        }
        val mode = desiredMode()
        if (activeMode == mode) return
        stopScan()
        val scanner = adapter.bluetoothLeScanner ?: return
        val settings = ScanSettings.Builder()
            .setScanMode(mode)
            .setCallbackType(ScanSettings.CALLBACK_TYPE_ALL_MATCHES)
            .setReportDelay(0)
            .build()
        try {
            // On screen: no filter at all, so the diagnostics can count every advertisement.
            val filters = if (mode == ScanSettings.SCAN_MODE_LOW_LATENCY) emptyList() else appleFilters
            scanner.startScan(filters, settings, callback)
            activeMode = mode
        } catch (e: SecurityException) {
            Log.w(TAG, "startScan", e)
        } catch (e: IllegalStateException) {
            Log.w(TAG, "startScan", e)
        }
    }

    private fun stopScan() {
        if (activeMode == null) return
        activeMode = null
        try {
            adapter()?.takeIf { it.isEnabled }?.bluetoothLeScanner?.stopScan(callback)
        } catch (e: SecurityException) {
            Log.w(TAG, "stopScan", e)
        } catch (e: IllegalStateException) {
            Log.w(TAG, "stopScan", e)
        }
    }

    private fun handle(result: ScanResult) {
        total++
        val data = result.scanRecord?.getManufacturerSpecificData(ProximityParser.APPLE_COMPANY_ID) ?: return
        apple++
        if (data.isNotEmpty()) appleTypes.merge(data[0].toInt() and 0xFF, 1, Int::plus)
        val status = ProximityParser.parse(data) ?: return
        val now = System.currentTimeMillis()
        val minRssi = minRssi()
        heard++
        if (now - strongestAt > BeaconSelector.WINDOW_MS || result.rssi >= strongestRssi) {
            strongestRssi = result.rssi
            strongestAt = now
        }
        val chosen = selector.offer(status, data.toHex(), result.rssi, now, minRssi) ?: return
        PodState.publish(chosen.status, chosen.raw, now)
    }
}
