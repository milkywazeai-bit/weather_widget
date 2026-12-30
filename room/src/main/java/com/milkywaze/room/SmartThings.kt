package com.milkywaze.room

import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import org.json.JSONTokener

data class Device(val id: String, val name: String)

data class Reading(val temperature: Double, val humidity: Double?, val power: String?, val measuredAt: String?)

/** What a web answer means, before looking at its body. */
enum class Answer { OK, LOGIN, ERROR }

/** Addresses and parsing for the SmartThings Advanced web. No Android classes, so it is unit tested. */
object SmartThings {
    const val ORIGIN = "https://my.smartthings.com"
    const val HOME = "$ORIGIN/advanced"
    private const val API = "/advanced/cupcake-api/api"
    private const val LIST = "$API/devices?includeStatus=true&includeUserDevices=true&includeHealth=true" +
        "&includeGroups=true&includeAllowedActions=true&includeRestricted=true"
    private const val MAX_PAGES = 20

    fun devicesPath(page: Int): String = if (page == 0) LIST else "$LIST&isNext=true&max=200&page=$page"

    fun statusPath(id: String): String {
        require(Regex("[A-Za-z0-9-]{1,128}").matches(id)) { "device id" }
        return "$API/devices/$id/status"
    }

    fun classify(code: Int, contentType: String?): Answer = when {
        code == 401 || code in 300..399 -> Answer.LOGIN
        code != 200 -> Answer.ERROR
        // A login page served in place of the data.
        contentType?.startsWith("text/html") == true -> Answer.LOGIN
        else -> Answer.OK
    }

    /** Devices that report a temperature on this page. */
    fun parseDevices(body: String): List<Device> = rows(body).mapNotNull { row ->
        val id = row.optString("deviceId")
        if (id.isEmpty() || !row.toString().contains("\"temperatureMeasurement\"")) null
        else Device(id, row.optString("label").ifEmpty { row.optString("name").ifEmpty { id } })
    }

    fun hasNextPage(body: String, page: Int): Boolean {
        if (page + 1 >= MAX_PAGES) return false
        val root = JSONTokener(body).nextValue() as? JSONObject ?: return false
        val links = root.opt("links") as? JSONObject ?: root.opt("_links") as? JSONObject
        return root.optBoolean("hasNext") || root.optBoolean("isNext") ||
            (links != null && !links.isNull("next")) || rows(body).size >= 200
    }

    private fun rows(body: String): List<JSONObject> {
        val root = JSONTokener(body).nextValue()
        val array = root as? JSONArray
            ?: (root as? JSONObject)?.let { o ->
                listOf("items", "devices", "data", "results").firstNotNullOfOrNull { o.optJSONArray(it) }
            }
            ?: throw JSONException("no device list")
        return (0 until array.length()).mapNotNull { array.optJSONObject(it) }
    }

    /** Null when the device sends no temperature. The main component wins over sub-components. */
    fun parseStatus(body: String): Reading? {
        val components = JSONObject(body).optJSONObject("components") ?: throw JSONException("no components")
        val names = components.keys().asSequence().toList().sortedBy { it != "main" }
        for (name in names) {
            val part = components.optJSONObject(name) ?: continue
            val temperature = attribute(part, "temperatureMeasurement", "temperature") ?: continue
            val value = number(temperature) ?: continue
            val celsius = if (temperature.optString("unit") == "F") (value - 32) * 5 / 9 else value
            return Reading(
                celsius,
                attribute(part, "relativeHumidityMeasurement", "humidity")?.let(::number),
                attribute(part, "switch", "switch")?.optString("value")?.ifEmpty { null },
                temperature.optString("timestamp").ifEmpty { null },
            )
        }
        return null
    }

    private fun attribute(part: JSONObject, capability: String, name: String): JSONObject? =
        part.optJSONObject(capability)?.optJSONObject(name)

    private fun number(o: JSONObject): Double? = o.optDouble("value").takeIf { it.isFinite() }
}
