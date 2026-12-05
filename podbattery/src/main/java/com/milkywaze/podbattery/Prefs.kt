package com.milkywaze.podbattery

import android.content.Context

class Prefs(context: Context) {
    private val sp = context.applicationContext.getSharedPreferences("pods", Context.MODE_PRIVATE)

    /** Keep scanning in the background with a status notification. */
    var serviceEnabled: Boolean
        get() = sp.getBoolean("service_enabled", true)
        set(v) = sp.edit().putBoolean("service_enabled", v).apply()

    /** Heads-up popup when AirPods show up (case opened / connected). */
    var popupEnabled: Boolean
        get() = sp.getBoolean("popup_enabled", true)
        set(v) = sp.edit().putBoolean("popup_enabled", v).apply()

    var lowBatteryEnabled: Boolean
        get() = sp.getBoolean("low_battery_enabled", true)
        set(v) = sp.edit().putBoolean("low_battery_enabled", v).apply()

    var permissionAsked: Boolean
        get() = sp.getBoolean("permission_asked", false)
        set(v) = sp.edit().putBoolean("permission_asked", v).apply()

    /** Registered AirPods as model code + color ("1420/01"), or null. */
    var myDevice: String?
        get() = sp.getString("my_device", null)
        set(v) = sp.edit().putString("my_device", v).apply()

    fun clearLast() {
        sp.edit().remove("last_raw").remove("last_seen").apply()
    }

    val lastRaw: String? get() = sp.getString("last_raw", null)
    val lastSeen: Long get() = sp.getLong("last_seen", 0L)

    fun saveLast(raw: String, seen: Long) {
        sp.edit().putString("last_raw", raw).putLong("last_seen", seen).apply()
    }
}
