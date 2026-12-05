package com.milkywaze.podbattery

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ProximityParserTest {

    /** Builds a 27-byte proximity pairing payload with the given model/status/battery/charge bytes. */
    private fun payload(model: Int, status: Int, battery: Int, chargeCase: Int): ByteArray {
        val b = ByteArray(27)
        b[0] = 0x07; b[1] = 0x19; b[2] = 0x01
        b[3] = (model shr 8).toByte(); b[4] = (model and 0xFF).toByte()
        b[5] = status.toByte(); b[6] = battery.toByte(); b[7] = chargeCase.toByte()
        return b
    }

    @Test
    fun leftBudBroadcasting() {
        // bit5 set: left bud is broadcasting. Both in ear. Left 90 charging, right 80, case 60.
        val s = ProximityParser.parse(payload(0x0E20, 0x2B, 0x89, 0x16))!!
        assertEquals(PodModel.AIRPODS_PRO, s.model)
        assertEquals(Pod(90, charging = true, inEar = true), s.left)
        assertEquals(Pod(80, charging = false, inEar = true), s.right)
        assertEquals(Pod(60, charging = false), s.case)
        assertFalse(s.single)
    }

    @Test
    fun rightBudBroadcastingSwapsSides() {
        // bit5 clear: flipped. Only bit1 (this = right) in ear. Right charging + case charging, case unknown.
        val s = ProximityParser.parse(payload(0x1420, 0x02, 0x89, 0x5F))!!
        assertEquals(PodModel.AIRPODS_PRO_2, s.model)
        assertEquals(Pod(80, charging = false, inEar = false), s.left)
        assertEquals(Pod(90, charging = true, inEar = true), s.right)
        assertEquals(Pod(null, charging = true), s.case)
    }

    @Test
    fun disconnectedBudIsUnknown() {
        val s = ProximityParser.parse(payload(0x0F20, 0x20, 0xFA, 0x03))!!
        assertEquals(100, s.left?.level)
        assertNull(s.right?.level)
        assertEquals(30, s.case?.level)
        assertEquals("왼쪽 100% · 오른쪽 – · 케이스 30%", s.summary())
    }

    @Test
    fun headphonesHaveSingleBattery() {
        val s = ProximityParser.parse(payload(0x0A20, 0x20, 0x07, 0x1F))!!
        assertTrue(s.single)
        assertEquals(Pod(70, charging = true), s.left)
        assertNull(s.right)
        assertNull(s.case)
    }

    @Test
    fun unknownModelStillParses() {
        val s = ProximityParser.parse(payload(0x7720, 0x20, 0x55, 0x05))!!
        assertEquals(PodModel.UNKNOWN, s.model)
        assertEquals(50, s.left?.level)
    }

    @Test
    fun readsModelCodeAndColor() {
        val p = payload(0x2720, 0x20, 0x55, 0x05).also { it[9] = 0x01 }
        val s = ProximityParser.parse(p)!!
        assertEquals(0x2720, s.modelId)
        assertEquals(1, s.color)
        assertEquals("2720/01", s.deviceKey)
        assertEquals("AirPods (2720)", s.displayName)
        assertEquals("AirPods Pro", ProximityParser.parse(payload(0x0E20, 0x20, 0x55, 0x05))!!.displayName)
    }

    @Test
    fun acceptsOtherPayloadLengths() {
        val p = payload(0x1420, 0x20, 0x55, 0x05).also { it[1] = 0x0F }.copyOf(17)
        assertEquals(50, ProximityParser.parse(p)?.case?.level)
    }

    @Test
    fun rejectsOtherMessages() {
        assertNull(ProximityParser.parse(null))
        assertNull(ProximityParser.parse(ByteArray(10)))
        val wrongType = payload(0x0E20, 0x20, 0x55, 0x05).also { it[0] = 0x10 }
        assertNull(ProximityParser.parse(wrongType))
        // Type 0x07 but not an AirPods model code (seen in the wild: 8252, 5194).
        assertNull(ProximityParser.parse(payload(0x8252, 0x20, 0x55, 0x05)))
        assertNull(ProximityParser.parse(payload(0x5194, 0x20, 0x55, 0x05)))
        // Impossible battery value (12).
        assertNull(ProximityParser.parse(payload(0x1420, 0x20, 0xC5, 0x05)))
    }

    @Test
    fun hexRoundTrip() {
        val p = payload(0x0E20, 0x2B, 0x89, 0x16)
        val back = p.toHex().hexToBytes()!!
        assertTrue(p.contentEquals(back))
        assertNull("xyz".hexToBytes())
    }
}

class BeaconSelectorTest {
    private val a = ProximityParser.parse(ByteArray(27).also { it[0] = 7; it[1] = 0x19; it[3] = 0x0E; it[4] = 0x20; it[6] = 0x55 })!!
    private val b = a.copy(case = Pod(10))

    @Test
    fun ignoresWeakSignals() {
        val sel = BeaconSelector()
        assertNull(sel.offer(a, "a", rssi = -75, now = 0, minRssi = -60))
    }

    @Test
    fun prefersClosestDevice() {
        val sel = BeaconSelector()
        sel.offer(a, "a", rssi = -45, now = 0, minRssi = -80)
        // A stranger's AirPods, much weaker but newer: still ours.
        assertEquals("a", sel.offer(b, "b", rssi = -75, now = 1000, minRssi = -80)?.raw)
        // Our AirPods again with a slightly different signal and new reading: newest wins.
        assertEquals("a2", sel.offer(a, "a2", rssi = -50, now = 2000, minRssi = -80)?.raw)
    }

    @Test
    fun forgetsOldBeacons() {
        val sel = BeaconSelector(windowMs = 5000)
        sel.offer(a, "a", rssi = -40, now = 0, minRssi = -80)
        assertEquals("b", sel.offer(b, "b", rssi = -70, now = 6000, minRssi = -80)?.raw)
    }
}

class PodNamesTest {
    @Test
    fun matchesTypicalNames() {
        assertTrue(PodNames.looksLikePods("민수의 AirPods Pro"))
        assertTrue(PodNames.looksLikePods("Powerbeats Pro"))
        assertTrue(PodNames.looksLikePods("내 에어팟"))
        assertTrue(PodNames.looksLikePods("요미아이팟💕"))
        assertFalse(PodNames.looksLikePods("Galaxy Buds2 Pro"))
        assertFalse(PodNames.looksLikePods(null))
    }
}
