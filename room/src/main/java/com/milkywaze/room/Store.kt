package com.milkywaze.room

import android.content.Context
import java.io.File
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

/** Settings and the reading log, kept only on this phone. */
class Store(context: Context) {
    private val prefs = context.getSharedPreferences("room", Context.MODE_PRIVATE)
    private val file = File(context.filesDir, "room.csv")

    var device: Device?
        get() = prefs.getString("id", null)?.let { Device(it, prefs.getString("name", null) ?: it) }
        set(value) = prefs.edit().putString("id", value?.id).putString("name", value?.name).apply()
    var enabled: Boolean
        get() = prefs.getBoolean("enabled", false)
        set(value) = prefs.edit().putBoolean("enabled", value).apply()
    var problem: String?
        get() = prefs.getString("problem", null)
        set(value) = prefs.edit().putString("problem", value).apply()
    var renewFailedAt: Long
        get() = prefs.getLong("renewFailedAt", 0)
        set(value) = prefs.edit().putLong("renewFailedAt", value).apply()

    @Synchronized
    fun add(line: String) {
        val lines = lines() + line
        file.writeText(lines.takeLast(MAX_LINES).joinToString("\n", postfix = "\n"))
    }

    @Synchronized
    fun lines(): List<String> = if (file.exists()) file.readLines().filter { it.isNotBlank() } else emptyList()

    companion object {
        private const val MAX_LINES = 2_000
        private val FORMAT = DateTimeFormatter.ofPattern("MM-dd HH:mm")

        fun time(instant: Instant): String = FORMAT.format(instant.atZone(ZoneId.systemDefault()))

        fun line(now: Instant, reading: Reading): String = buildString {
            append(time(now)).append("  ").append(degrees(reading.temperature))
            reading.humidity?.let { append("  습도 ").append(Math.round(it)).append('%') }
            reading.power?.let { append(if (it == "on") "  켜짐" else "  꺼짐") }
            val measured = reading.measuredAt?.let { runCatching { Instant.parse(it) }.getOrNull() }
            measured?.let { append("  (").append(time(it)).append(" 측정)") }
        }

        fun degrees(value: Double): String = "%.1f℃".format(java.util.Locale.US, value)
    }
}
