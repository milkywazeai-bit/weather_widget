package com.milkywaze.podbattery

import android.Manifest
import android.annotation.SuppressLint
import android.app.Notification
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.text.format.DateFormat
import android.widget.RemoteViews
import androidx.core.app.NotificationChannelCompat
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import java.util.Date

object Notifications {
    private const val CH_STATUS = "status"
    private const val CH_POPUP = "popup"
    private const val CH_LOW = "low_battery"

    const val ID_STATUS = 1
    private const val ID_POPUP = 2
    private const val ID_LOW = 3

    fun createChannels(context: Context) {
        val nm = NotificationManagerCompat.from(context)
        nm.createNotificationChannelsCompat(
            listOf(
                NotificationChannelCompat.Builder(CH_STATUS, NotificationManagerCompat.IMPORTANCE_LOW)
                    .setName(context.getString(R.string.channel_status))
                    .setDescription(context.getString(R.string.channel_status_desc))
                    .setShowBadge(false)
                    .build(),
                NotificationChannelCompat.Builder(CH_POPUP, NotificationManagerCompat.IMPORTANCE_HIGH)
                    .setName(context.getString(R.string.channel_popup))
                    .setDescription(context.getString(R.string.channel_popup_desc))
                    .setSound(null, null)
                    .setVibrationEnabled(false)
                    .build(),
                NotificationChannelCompat.Builder(CH_LOW, NotificationManagerCompat.IMPORTANCE_HIGH)
                    .setName(context.getString(R.string.channel_low))
                    .build(),
            ),
        )
    }

    /** The ongoing notification of the background service. */
    fun status(context: Context, s: PodState.Snapshot): Notification {
        val b = NotificationCompat.Builder(context, CH_STATUS)
            .setSmallIcon(R.drawable.ic_stat_pods)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setSilent(true)
            .setShowWhen(false)
            .setCategory(NotificationCompat.CATEGORY_STATUS)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .setContentIntent(openApp(context))

        val status = s.status
        when {
            s.problem != null -> b.setContentTitle(context.getString(R.string.app_name))
                .setContentText(problemText(context, s.problem))
            status != null && s.fresh -> withPanel(context, b, status, title(context, s))
            s.linkBattery != null -> b.setContentTitle(title(context, s))
                .setContentText(context.getString(R.string.link_battery_short, s.linkBattery))
            status != null -> b.setContentTitle(context.getString(R.string.waiting_title))
                .setContentText(context.getString(R.string.last_seen_summary, time(context, s.lastSeen), status.summary()))
            else -> b.setContentTitle(context.getString(R.string.waiting_title))
                .setContentText(context.getString(R.string.waiting_text))
        }
        return b.build()
    }

    fun showStatus(context: Context, s: PodState.Snapshot) = post(context, ID_STATUS, status(context, s))

    /** Heads-up popup, like the iPhone's battery card, when AirPods appear. */
    fun showPopup(context: Context, s: PodState.Snapshot) {
        val status = s.status ?: return
        val b = NotificationCompat.Builder(context, CH_POPUP)
            .setSmallIcon(R.drawable.ic_stat_pods)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_STATUS)
            .setAutoCancel(true)
            .setTimeoutAfter(10_000)
            .setContentIntent(openApp(context))
        post(context, ID_POPUP, withPanel(context, b, status, title(context, s)).build())
    }

    fun showLowBattery(context: Context, which: String, level: Int) {
        val n = NotificationCompat.Builder(context, CH_LOW)
            .setSmallIcon(R.drawable.ic_stat_pods)
            .setContentTitle(context.getString(R.string.low_title, which, level))
            .setContentText(context.getString(R.string.low_text))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(openApp(context))
            .build()
        post(context, ID_LOW, n)
    }

    fun problemText(context: Context, problem: PodState.Problem): String = context.getString(
        when (problem) {
            PodState.Problem.NO_BLUETOOTH -> R.string.problem_no_bluetooth
            PodState.Problem.NO_PERMISSION -> R.string.problem_permission
            PodState.Problem.BLUETOOTH_OFF -> R.string.problem_bluetooth_off
        },
    )

    fun title(context: Context, s: PodState.Snapshot): String {
        val model = s.status?.model?.displayName ?: context.getString(R.string.default_model)
        return if (s.connectedName != null) context.getString(R.string.title_connected, model) else model
    }

    fun time(context: Context, millis: Long): String = DateFormat.getTimeFormat(context).format(Date(millis))

    private fun withPanel(
        context: Context,
        b: NotificationCompat.Builder,
        status: PodStatus,
        title: String,
    ): NotificationCompat.Builder {
        val views = RemoteViews(context.packageName, R.layout.notif_pods)
        PodViews.bind(context, views, status)
        return b.setContentTitle(title)
            .setContentText(status.summary())
            .setStyle(NotificationCompat.DecoratedCustomViewStyle())
            .setCustomContentView(views)
            .setCustomHeadsUpContentView(views)
    }

    private fun openApp(context: Context): PendingIntent = PendingIntent.getActivity(
        context, 0,
        Intent(context, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
    )

    @SuppressLint("MissingPermission")
    private fun post(context: Context, id: Int, n: Notification) {
        if (android.os.Build.VERSION.SDK_INT >= 33 && !Perms.has(context, Manifest.permission.POST_NOTIFICATIONS)) return
        NotificationManagerCompat.from(context).notify(id, n)
    }
}
