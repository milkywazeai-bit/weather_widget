package com.milkywaze.podbattery

/**
 * Picks "your" AirPods out of every proximity pairing message heard nearby.
 *
 * The broadcast address is random, so we can't match on it. Instead we keep the
 * messages of the last few seconds, find the strongest signal (the closest device),
 * and take the newest message whose signal is close to that one. Weak signals from
 * other people's AirPods are ignored via [minRssi].
 */
class BeaconSelector(private val windowMs: Long = WINDOW_MS) {

    data class Beacon(val status: PodStatus, val raw: String, val rssi: Int, val at: Long)

    private val beacons = ArrayDeque<Beacon>()

    fun offer(status: PodStatus, raw: String, rssi: Int, now: Long, minRssi: Int): Beacon? {
        while (beacons.isNotEmpty() && now - beacons.first().at > windowMs) beacons.removeFirst()
        if (rssi >= minRssi) beacons.addLast(Beacon(status, raw, rssi, now))
        val strongest = beacons.maxOfOrNull { it.rssi } ?: return null
        return beacons.last { it.rssi >= strongest - SAME_DEVICE_DB }
    }

    fun clear() = beacons.clear()

    companion object {
        const val WINDOW_MS = 10_000L
        /** Signals within this many dB of the strongest are treated as the same device. */
        const val SAME_DEVICE_DB = 10
        /** Required signal when the connected device is recognized as AirPods (in ears, phone in a pocket). */
        const val RSSI_PODS_CONNECTED = -95
        /** Required signal when another audio device is connected to this phone (they may be in a pocket away). */
        const val RSSI_CONNECTED = -80
        /** Required signal otherwise: only a case opened right next to the phone. */
        const val RSSI_NEARBY = -60
    }
}

object PodNames {
    private val hints = listOf("airpods", "pods", "beats", "에어팟", "아이팟", "팟")

    /** Whether a connected Bluetooth audio device's name looks like AirPods/Beats. */
    fun looksLikePods(name: String?): Boolean {
        val n = name?.lowercase() ?: return false
        return hints.any { n.contains(it) }
    }
}
