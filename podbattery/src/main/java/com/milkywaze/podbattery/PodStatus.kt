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
) {
    val single: Boolean get() = model.single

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

    fun isLow(pod: Pod?): Boolean {
        val level = pod?.level ?: return false
        return level <= LOW_LEVEL && !pod.charging
    }
}
