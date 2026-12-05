package com.milkywaze.podbattery

/** One battery (left bud, right bud, case, or the single battery of a headphone). */
data class Pod(
    /** 0–100 in steps of 10, or null when unknown (e.g. the bud is not connected). */
    val level: Int?,
    val charging: Boolean = false,
    val inEar: Boolean = false,
)

data class PodStatus(
    val model: PodModel,
    val left: Pod?,
    val right: Pod?,
    val case: Pod?,
    /** Raw model code from the advertisement (e.g. 0x1420), also for models not in [PodModel]. */
    val modelId: Int = model.id,
    /** Color code of the product, or null when not sent. */
    val color: Int? = null,
) {
    val single: Boolean get() = model.single

    /** Model code + color, e.g. "1420/01": tells one pair of AirPods from others nearby. */
    val deviceKey: String get() = PodText.deviceKey(modelId, color)

    val displayName: String
        get() = if (model == PodModel.UNKNOWN) "AirPods (%04X)".format(modelId) else model.displayName

    /** Short one-line text, e.g. "왼쪽 90% · 오른쪽 80% · 케이스 60%". */
    fun summary(): String = if (single) {
        "배터리 ${PodText.level(left)}"
    } else {
        "왼쪽 ${PodText.level(left)} · 오른쪽 ${PodText.level(right)} · 케이스 ${PodText.level(case)}"
    }
}

object PodText {
    const val LOW_LEVEL = 20

    fun level(pod: Pod?): String = pod?.level?.let { "$it%" } ?: "–"

    fun state(pod: Pod?): String = when {
        pod == null || pod.level == null -> ""
        pod.charging -> "⚡ 충전 중"
        pod.inEar -> "착용 중"
        else -> ""
    }

    fun deviceKey(modelId: Int, color: Int?): String =
        "%04X/%s".format(modelId, color?.let { "%02X".format(it) } ?: "--")

    fun isLow(pod: Pod?): Boolean {
        val level = pod?.level ?: return false
        return level <= LOW_LEVEL && !pod.charging
    }
}
