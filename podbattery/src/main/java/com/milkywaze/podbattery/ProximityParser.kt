package com.milkywaze.podbattery

/**
 * Decodes the "proximity pairing" message that AirPods and Beats broadcast over BLE
 * (Apple manufacturer data, company id 0x004C, message type 0x07). This is the same
 * data an iPhone uses for its battery popup; it is not encrypted but battery levels
 * only have 10% resolution.
 *
 * Layout of the manufacturer data (company id already stripped):
 * ```
 * [0]    0x07  message type
 * [1]    0x19  payload length (25)
 * [2]          prefix
 * [3..4]       device model (e.g. 0x0E 0x20 = AirPods Pro)
 * [5]          status: bit5 = the broadcasting bud is the left one ("not flipped"),
 *              bit1 = this bud in ear, bit3 = other bud in ear
 * [6]          battery: high nibble = right (left if flipped), low nibble = left
 * [7]          high nibble = charging flags (bit0 left, bit1 right, bit2 case; L/R swap if flipped),
 *              low nibble = case battery
 * [8]          lid open counter
 * [9]          product color
 * ```
 * A battery nibble of 0–10 means 0–100%, 15 means "not available".
 */
object ProximityParser {
    const val APPLE_COMPANY_ID = 0x004C
    const val TYPE_PROXIMITY_PAIRING = 0x07
    const val PAYLOAD_LENGTH = 0x19
    /** Bytes needed up to the case battery; some firmware sends a length other than 0x19. */
    private const val MIN_BYTES = 8
    /** [8] = lid open counter, [9] = product color. */
    private const val COLOR_INDEX = 9

    fun parse(data: ByteArray?): PodStatus? {
        if (data == null || data.size < MIN_BYTES) return null
        if (data.u(0) != TYPE_PROXIMITY_PAIRING) return null

        // Every Apple/Beats audio model code ends in 0x20 (0x0220, 0x0E20, 0x1420 …).
        if (data.u(4) != 0x20) return null
        // Battery nibbles are 0–10 or 15 ("unknown"); anything else is not this message.
        val nibbles = listOf(data.u(6) shr 4, data.u(6) and 0x0F, data.u(7) and 0x0F)
        if (nibbles.any { it in 11..14 }) return null
        val modelId = (data.u(3) shl 8) or data.u(4)
        val model = PodModel.fromId(modelId)
        val color = if (data.size > COLOR_INDEX) data.u(COLOR_INDEX) else null
        val status = data.u(5)
        val flipped = status and 0x20 == 0
        val batteryHi = data.u(6) shr 4
        val batteryLo = data.u(6) and 0x0F
        val charge = data.u(7) shr 4
        val caseRaw = data.u(7) and 0x0F
        val inEar = status and 0x0F

        if (model.single) {
            return PodStatus(
                model = model,
                left = Pod(level(batteryLo), charging = charge and 0b0001 != 0),
                right = null,
                case = null,
                modelId = modelId,
                color = color,
            )
        }

        val left = Pod(
            level = level(if (flipped) batteryHi else batteryLo),
            charging = charge and (if (flipped) 0b0010 else 0b0001) != 0,
            inEar = inEar and (if (flipped) 0b1000 else 0b0010) != 0,
        )
        val right = Pod(
            level = level(if (flipped) batteryLo else batteryHi),
            charging = charge and (if (flipped) 0b0001 else 0b0010) != 0,
            inEar = inEar and (if (flipped) 0b0010 else 0b1000) != 0,
        )
        val case = Pod(level = level(caseRaw), charging = charge and 0b0100 != 0)
        return PodStatus(model, left, right, case, modelId, color)
    }

    private fun level(nibble: Int): Int? = if (nibble in 0..10) nibble * 10 else null

    private fun ByteArray.u(i: Int): Int = this[i].toInt() and 0xFF
}

fun ByteArray.toHex(): String = joinToString("") { "%02x".format(it.toInt() and 0xFF) }

fun String.hexToBytes(): ByteArray? {
    if (length % 2 != 0) return null
    return try {
        ByteArray(length / 2) { substring(it * 2, it * 2 + 2).toInt(16).toByte() }
    } catch (e: NumberFormatException) {
        null
    }
}
