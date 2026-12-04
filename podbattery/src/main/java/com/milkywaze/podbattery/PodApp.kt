package com.milkywaze.podbattery

import android.app.Application
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

class PodApp : Application() {
    override fun onCreate() {
        super.onCreate()
        PodState.init(Prefs(this))
        Notifications.createChannels(this)
        val alerts = Alerts(this)
        PodState.addListener { snapshot ->
            alerts.onSnapshot(snapshot)
            PodWidget.updateAll(this)
        }
    }
}

/** Restarts background monitoring after a reboot or an app update. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        when (intent.action) {
            Intent.ACTION_BOOT_COMPLETED, Intent.ACTION_MY_PACKAGE_REPLACED -> PodScanService.start(context)
        }
    }
}
