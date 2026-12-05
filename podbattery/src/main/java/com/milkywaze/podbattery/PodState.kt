package com.milkywaze.podbattery

import android.os.Handler
import android.os.Looper
import java.util.concurrent.CopyOnWriteArraySet

/** Process-wide current AirPods state, shared by the scanner, service, activity and widget. */
object PodState {

    enum class Problem { NO_BLUETOOTH, NO_PERMISSION, BLUETOOTH_OFF }

    data class Snapshot(
        val status: PodStatus? = null,
        /** Wall-clock time of the last accepted advertisement. */
        val lastSeen: Long = 0L,
        /** True while advertisements keep arriving (last one within [FRESH_MS]). */
        val fresh: Boolean = false,
        /** Name of the connected AirPods/Beats audio device, if any. */
        val connectedName: String? = null,
        /** Name of any connected Bluetooth audio device (AirPods-looking or not). */
        val audioName: String? = null,
        /** Overall battery the connected AirPods reported to Android itself (no left/right split). */
        val linkBattery: Int? = null,
        val problem: Problem? = null,
    )

    const val FRESH_MS = 90_000L
    private const val PERSIST_INTERVAL_MS = 60_000L

    @Volatile
    var snapshot = Snapshot()
        private set

    private val listeners = CopyOnWriteArraySet<(Snapshot) -> Unit>()
    private val main = Handler(Looper.getMainLooper())
    private var prefs: Prefs? = null
    private var lastPersistedRaw: String? = null
    private var lastPersistedAt = 0L

    fun init(prefs: Prefs) {
        this.prefs = prefs
        val raw = prefs.lastRaw
        val status = raw?.hexToBytes()?.let(ProximityParser::parse)
        if (status != null) {
            snapshot = snapshot.copy(status = status, lastSeen = prefs.lastSeen, fresh = false)
            lastPersistedRaw = raw
            lastPersistedAt = prefs.lastSeen
        }
    }

    fun addListener(l: (Snapshot) -> Unit) { listeners += l }
    fun removeListener(l: (Snapshot) -> Unit) { listeners -= l }

    /** Applies [change]; listeners are told only about meaningful changes. */
    @Synchronized
    fun update(change: (Snapshot) -> Snapshot) {
        val old = snapshot
        val new = change(old)
        snapshot = new
        if (new.copy(lastSeen = 0) != old.copy(lastSeen = 0)) notifyListeners(new)
    }

    fun publish(status: PodStatus, raw: String, now: Long) {
        update { it.copy(status = status, lastSeen = now, fresh = true) }
        if (raw != lastPersistedRaw || now - lastPersistedAt > PERSIST_INTERVAL_MS) {
            prefs?.saveLast(raw, now)
            lastPersistedRaw = raw
            lastPersistedAt = now
        }
    }

    /** Forgets the shown AirPods, e.g. after registering a different pair. */
    fun clearStatus() {
        update { it.copy(status = null, lastSeen = 0L, fresh = false) }
        prefs?.clearLast()
        lastPersistedRaw = null
    }

    /** Marks the state stale once advertisements stop arriving. */
    fun checkFreshness(now: Long) {
        update { if (it.fresh && now - it.lastSeen > FRESH_MS) it.copy(fresh = false) else it }
    }

    private fun notifyListeners(s: Snapshot) {
        val run = Runnable { listeners.forEach { it(s) } }
        if (Looper.myLooper() == Looper.getMainLooper()) run.run() else main.post(run)
    }
}
