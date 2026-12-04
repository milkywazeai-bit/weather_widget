package com.milkywaze.podbattery

import android.content.Context
import android.content.res.ColorStateList
import android.os.Build
import android.view.View
import android.widget.RemoteViews
import androidx.core.content.ContextCompat

/** Fills the left / right / case columns shared by the notification and widget layouts. */
object PodViews {

    private class Column(val col: Int, val label: Int, val value: Int, val bar: Int, val state: Int)

    private val LEFT = Column(R.id.col_left, R.id.label_left, R.id.value_left, R.id.bar_left, R.id.state_left)
    private val RIGHT = Column(R.id.col_right, R.id.label_right, R.id.value_right, R.id.bar_right, R.id.state_right)
    private val CASE = Column(R.id.col_case, R.id.label_case, R.id.value_case, R.id.bar_case, R.id.state_case)

    fun bind(context: Context, views: RemoteViews, status: PodStatus?) {
        val single = status?.single == true
        bindColumn(context, views, LEFT, status?.left, if (single) R.string.label_battery else R.string.label_left)
        bindColumn(context, views, RIGHT, status?.right, R.string.label_right)
        bindColumn(context, views, CASE, status?.case, R.string.label_case)
        val others = if (single) View.GONE else View.VISIBLE
        views.setViewVisibility(RIGHT.col, others)
        views.setViewVisibility(CASE.col, others)
    }

    private fun bindColumn(context: Context, views: RemoteViews, c: Column, pod: Pod?, label: Int) {
        views.setTextViewText(c.label, context.getString(label))
        views.setTextViewText(c.value, PodText.level(pod))
        views.setProgressBar(c.bar, 100, pod?.level ?: 0, false)
        views.setTextViewText(c.state, PodText.state(pod))
        val low = PodText.isLow(pod)
        views.setTextColor(c.value, ContextCompat.getColor(context, if (low) R.color.pod_low else R.color.pod_text))
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val bar = ContextCompat.getColor(context, if (low) R.color.pod_low else R.color.pod_ok)
            views.setColorStateList(c.bar, "setProgressTintList", ColorStateList.valueOf(bar))
        }
    }
}
