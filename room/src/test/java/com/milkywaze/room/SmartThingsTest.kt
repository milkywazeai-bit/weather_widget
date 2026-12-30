package com.milkywaze.room

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.Instant

class SmartThingsTest {
    private fun status(main: String) = """{"components":{"sub":{"temperatureMeasurement":
        {"temperature":{"value":3,"unit":"C"}}},"main":$main}}"""

    @Test fun readsMainComponent() {
        val r = SmartThings.parseStatus(status("""{"switch":{"switch":{"value":"off"}},
            "relativeHumidityMeasurement":{"humidity":{"value":37,"unit":"%"}},
            "temperatureMeasurement":{"temperature":{"value":21.5,"unit":"C","timestamp":"2026-12-29T12:52:00.000Z"}}}"""))!!
        assertEquals(21.5, r.temperature, 0.0)
        assertEquals(37.0, r.humidity!!, 0.0)
        assertEquals("off", r.power)
        val line = Store.line(Instant.parse("2026-12-29T13:00:00Z"), r)
        assertTrue(line, line.contains("21.5℃  습도 37%  꺼짐  ("))
    }

    @Test fun convertsFahrenheit() {
        val r = SmartThings.parseStatus(status("""{"temperatureMeasurement":{"temperature":{"value":68,"unit":"F"}}}"""))!!
        assertEquals(20.0, r.temperature, 1e-9)
        assertNull(r.humidity)
        assertNull(r.measuredAt)
    }

    @Test fun missingTemperatureIsNull() {
        assertNull(SmartThings.parseStatus("""{"components":{"main":{"temperatureMeasurement":{"temperature":{"value":null}}}}}"""))
        assertNull(SmartThings.parseStatus("""{"components":{"main":{"switch":{"switch":{"value":"on"}}}}}"""))
    }

    @Test fun listsOnlyDevicesWithTemperature() {
        val row = { id: String, cap: String -> """{"deviceId":"$id","label":"이름 $id","components":[{"id":"main","capabilities":[{"id":"$cap"}]}]}""" }
        val list = "[${row("a", "temperatureMeasurement")},${row("b", "switch")}]"
        val expected = listOf(Device("a", "이름 a"))
        assertEquals(expected, SmartThings.parseDevices(list))
        assertEquals(expected, SmartThings.parseDevices("""{"items":$list}"""))
        assertFalse(SmartThings.hasNextPage(list, 0))
        assertTrue(SmartThings.hasNextPage("""{"items":$list,"_links":{"next":{"href":"x"}}}""", 0))
        assertFalse(SmartThings.hasNextPage("""{"items":$list,"hasNext":true}""", 19))
    }

    @Test fun classifiesAnswers() {
        assertEquals(Answer.OK, SmartThings.classify(200, "application/json; charset=utf-8"))
        assertEquals(Answer.LOGIN, SmartThings.classify(302, null))
        assertEquals(Answer.LOGIN, SmartThings.classify(401, "application/json"))
        assertEquals(Answer.LOGIN, SmartThings.classify(200, "text/html"))
        assertEquals(Answer.ERROR, SmartThings.classify(503, null))
    }

    @Test(expected = IllegalArgumentException::class)
    fun refusesOddDeviceId() { SmartThings.statusPath("../x") }
}
