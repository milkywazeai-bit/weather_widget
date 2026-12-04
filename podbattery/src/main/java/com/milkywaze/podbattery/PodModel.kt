package com.milkywaze.podbattery

/**
 * Apple / Beats audio products as identified by the two "device model" bytes of the
 * proximity pairing advertisement. [single] products have one battery and no case.
 */
enum class PodModel(val id: Int, val displayName: String, val single: Boolean = false) {
    AIRPODS_1(0x0220, "AirPods (1세대)"),
    AIRPODS_2(0x0F20, "AirPods (2세대)"),
    AIRPODS_3(0x1320, "AirPods (3세대)"),
    AIRPODS_4(0x1920, "AirPods 4"),
    AIRPODS_4_ANC(0x1B20, "AirPods 4 (ANC)"),
    AIRPODS_PRO(0x0E20, "AirPods Pro"),
    AIRPODS_PRO_2(0x1420, "AirPods Pro 2"),
    AIRPODS_PRO_2_USBC(0x2420, "AirPods Pro 2 (USB-C)"),
    AIRPODS_MAX(0x0A20, "AirPods Max", single = true),
    AIRPODS_MAX_USBC(0x1F20, "AirPods Max (USB-C)", single = true),
    POWERBEATS_PRO(0x0B20, "Powerbeats Pro"),
    BEATS_FIT_PRO(0x1220, "Beats Fit Pro"),
    BEATS_STUDIO_BUDS(0x1120, "Beats Studio Buds"),
    BEATS_STUDIO_BUDS_PLUS(0x1620, "Beats Studio Buds+"),
    BEATS_SOLO_PRO(0x0C20, "Beats Solo Pro", single = true),
    BEATS_STUDIO_PRO(0x1720, "Beats Studio Pro", single = true),
    BEATS_FLEX(0x1020, "Beats Flex", single = true),
    UNKNOWN(-1, "AirPods");

    companion object {
        fun fromId(id: Int): PodModel = entries.firstOrNull { it.id == id } ?: UNKNOWN
    }
}
