package com.milkywaze.podbattery

import android.app.PendingIntent
import android.appwidget.AppWidgetManager
import android.appwidget.AppWidgetProvider
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.widget.RemoteViews

class PodWidgetProvider : AppWidgetProvider() {
    override fun onUpdate(context: Context, manager: AppWidgetManager, ids: IntArray) {
        manager.updateAppWidget(ids, PodWidget.build(context, PodState.snapshot))
    }
}

object PodWidget {
    fun updateAll(context: Context) {
        val manager = AppWidgetManager.getInstance(context) ?: return
        val ids = manager.getAppWidgetIds(ComponentName(context, PodWidgetProvider::class.java))
        if (ids.isEmpty()) return
        manager.updateAppWidget(ids, build(context, PodState.snapshot))
    }

    fun build(context: Context, s: PodState.Snapshot): RemoteViews {
        val views = RemoteViews(context.packageName, R.layout.widget_pods)
        views.setTextViewText(R.id.title, Notifications.title(context, s))
        val subtitle = when {
            s.status == null -> context.getString(R.string.widget_searching)
            s.fresh -> context.getString(R.string.widget_live)
            else -> context.getString(R.string.widget_last, Notifications.time(context, s.lastSeen))
        }
        views.setTextViewText(R.id.subtitle, subtitle)
        PodViews.bind(context, views, s.status)
        views.setFloat(R.id.pods_row, "setAlpha", if (s.fresh) 1f else 0.45f)
        val open = PendingIntent.getActivity(
            context, 1, Intent(context, MainActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        views.setOnClickPendingIntent(R.id.widget_root, open)
        return views
    }
}
