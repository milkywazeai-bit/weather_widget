package com.milkywaze.podbattery

import android.content.Context

/** Popup when AirPods appear, and a one-time warning when a battery runs low. */
class Alerts(private val context: Context) {
    private val prefs = Prefs(context)
    private var wasFresh = false
    private val warned = mutableSetOf<String>()

    fun onSnapshot(s: PodState.Snapshot) {
        val status = s.status
        if (s.fresh && !wasFresh && status != null && prefs.popupEnabled) {
            Notifications.showPopup(context, s)
        }
        wasFresh = s.fresh
        if (!s.fresh || status == null) return

        if (status.single) {
            check(context.getString(R.string.label_battery), status.left)
        } else {
            check(context.getString(R.string.label_left), status.left)
            check(context.getString(R.string.label_right), status.right)
        }
    }

    private fun check(which: String, pod: Pod?) {
        val level = pod?.level ?: return
        when {
            PodText.isLow(pod) && which !in warned -> {
                warned += which
                if (prefs.lowBatteryEnabled) Notifications.showLowBattery(context, which, level)
            }
            pod.charging || level >= PodText.LOW_LEVEL + 20 -> warned -= which
        }
    }
}
