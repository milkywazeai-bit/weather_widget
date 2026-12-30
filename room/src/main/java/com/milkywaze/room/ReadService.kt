package com.milkywaze.room

import android.app.AlarmManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.PowerManager
import android.os.SystemClock
import java.time.Instant
import java.util.concurrent.Executors

/** Reads the temperature every ten minutes behind a quiet, permanent notification. */
class ReadService : Service() {
    private val worker = Executors.newSingleThreadExecutor()
    private lateinit var store: Store

    override fun onBind(intent: Intent?) = null

    override fun onCreate() {
        super.onCreate()
        store = Store(this)
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(QUIET, "온도 읽기", NotificationManager.IMPORTANCE_LOW))
        manager.createNotificationChannel(
            NotificationChannel(ALERT, "다시 로그인 필요", NotificationManager.IMPORTANCE_DEFAULT))
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startForeground(1, notification(QUIET, store.lines().lastOrNull() ?: "온도를 읽는 중"))
        if (!store.enabled) {
            alarm().cancel(tick())
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
            return START_NOT_STICKY
        }
        // Set the next one first, so a failure here cannot end the series.
        alarm().setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, SystemClock.elapsedRealtime() + PERIOD, tick())
        val lock = getSystemService(PowerManager::class.java)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "room:read")
        lock.acquire(120_000)
        worker.execute {
            try {
                read()
            } finally {
                if (lock.isHeld) lock.release()
            }
        }
        return START_STICKY
    }

    private fun read() {
        val before = store.problem
        read(this, store)
        val problem = store.problem
        val manager = getSystemService(NotificationManager::class.java)
        if (store.enabled) manager.notify(1, notification(QUIET, problem ?: store.lines().lastOrNull().orEmpty()))
        if (problem == LOGIN && before != LOGIN) manager.notify(2, notification(ALERT, problem))
        if (problem == null) manager.cancel(2)
        sendBroadcast(Intent(CHANGED).setPackage(packageName))
    }

    private fun notification(channel: String, text: String): Notification =
        Notification.Builder(this, channel)
            .setSmallIcon(R.drawable.ic_stat)
            .setContentTitle(store.device?.name ?: getString(R.string.app_name))
            .setContentText(text)
            .setOngoing(channel == QUIET)
            .setContentIntent(PendingIntent.getActivity(
                this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE))
            .build()

    private fun alarm() = getSystemService(AlarmManager::class.java)

    private fun tick(): PendingIntent = PendingIntent.getForegroundService(
        this, 0, Intent(this, ReadService::class.java),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

    override fun onDestroy() {
        worker.shutdown()
        super.onDestroy()
    }

    companion object {
        const val CHANGED = "com.milkywaze.room.CHANGED"
        const val LOGIN = "스마트싱스에 다시 로그인해 주세요"
        private const val QUIET = "quiet"
        private const val ALERT = "alert"
        private const val PERIOD = 10 * 60_000L
        private const val RENEW_AGAIN = 60 * 60_000L

        fun start(context: Context) {
            context.startForegroundService(Intent(context, ReadService::class.java))
        }

        /** One reading into the log. Call off the main thread. */
        @Synchronized
        fun read(context: Context, store: Store) {
            val device = store.device ?: return
            val now = Instant.now()
            // After a failed sign-in, knock on Samsung's login page once an hour at most.
            val mayRenew = now.toEpochMilli() - store.renewFailedAt > RENEW_AGAIN
            try {
                val body = Web(context.applicationContext).get(SmartThings.statusPath(device.id), mayRenew)
                val reading = SmartThings.parseStatus(body)
                if (reading == null) {
                    store.problem = "이 기기는 온도를 보내지 않습니다"
                    return
                }
                store.add(Store.line(now, reading))
                store.problem = null
                store.renewFailedAt = 0
            } catch (e: LoginNeeded) {
                if (mayRenew) store.renewFailedAt = now.toEpochMilli()
                if (store.problem != LOGIN) store.add("${Store.time(now)}  로그인 풀림")
                store.problem = LOGIN
            } catch (e: Exception) {
                val reason = e.message ?: e.javaClass.simpleName
                store.problem = "읽기 실패: $reason"
                store.add("${Store.time(now)}  실패: $reason")
            }
        }
    }
}
