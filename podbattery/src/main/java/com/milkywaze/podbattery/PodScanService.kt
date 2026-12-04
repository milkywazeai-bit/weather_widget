package com.milkywaze.podbattery

import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat

/** Keeps listening for AirPods in the background and shows their battery in a notification. */
class PodScanService : Service() {

    private var lastShown: PodState.Snapshot? = null
    private val listener: (PodState.Snapshot) -> Unit = { show(it) }

    override fun onCreate() {
        super.onCreate()
        Notifications.createChannels(this)
        val type = when {
            Build.VERSION.SDK_INT >= Build.VERSION_CODES.S -> ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE
            // Before Android 12, BLE scan results need location access, which a background
            // service only keeps with the location type.
            Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q ->
                ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE or ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION
            else -> 0
        }
        val snapshot = PodState.snapshot
        ServiceCompat.startForeground(this, Notifications.ID_STATUS, Notifications.status(this, snapshot), type)
        lastShown = snapshot.copy(lastSeen = 0)
        PodState.addListener(listener)
        PodScanner.acquire(this, HOLDER, foreground = false)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        PodScanner.refresh()
        return START_STICKY
    }

    override fun onDestroy() {
        PodState.removeListener(listener)
        PodScanner.release(HOLDER)
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun show(s: PodState.Snapshot) {
        val key = s.copy(lastSeen = 0)
        if (key == lastShown) return
        lastShown = key
        Notifications.showStatus(this, s)
    }

    companion object {
        private const val HOLDER = "service"

        /** Starts the service if it is enabled and the needed permissions are granted. */
        fun start(context: Context) {
            if (!Prefs(context).serviceEnabled || !Perms.hasScan(context)) return
            try {
                ContextCompat.startForegroundService(context, Intent(context, PodScanService::class.java))
            } catch (e: IllegalStateException) {
                // Not allowed from the background on Android 12+; it starts next time the app opens.
                Log.w("PodScanService", "start", e)
            } catch (e: SecurityException) {
                Log.w("PodScanService", "start", e)
            }
        }

        fun stop(context: Context) {
            context.stopService(Intent(context, PodScanService::class.java))
        }
    }
}
