package com.milkywaze.podbattery

import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.res.ColorStateList
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings
import android.view.View
import android.widget.Button
import android.widget.ProgressBar
import android.widget.Switch
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat

class MainActivity : ComponentActivity() {

    private class ColumnViews(root: View, ids: IntArray) {
        val col: View = root.findViewById(ids[0])
        val label: TextView = root.findViewById(ids[1])
        val value: TextView = root.findViewById(ids[2])
        val bar: ProgressBar = root.findViewById(ids[3])
        val state: TextView = root.findViewById(ids[4])
    }

    private lateinit var prefs: Prefs
    private lateinit var title: TextView
    private lateinit var subtitle: TextView
    private lateinit var podsRow: View
    private lateinit var left: ColumnViews
    private lateinit var right: ColumnViews
    private lateinit var case: ColumnViews
    private lateinit var banner: View
    private lateinit var bannerText: TextView
    private lateinit var bannerButton: Button
    private lateinit var batteryButton: Button
    private lateinit var diag: TextView
    private lateinit var myDevice: TextView
    private lateinit var registerButton: Button
    private lateinit var unregisterButton: Button
    private var registeringUntil = 0L

    private val handler = Handler(Looper.getMainLooper())
    private val ticker = object : Runnable {
        override fun run() {
            render(PodState.snapshot)
            handler.postDelayed(this, 1000)
        }
    }
    private val listener: (PodState.Snapshot) -> Unit = { render(it) }
    private var started = false

    private val permissionLauncher =
        registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { onPermissionsChanged() }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        prefs = Prefs(this)

        title = findViewById(R.id.title)
        subtitle = findViewById(R.id.subtitle)
        podsRow = findViewById(R.id.pods_row)
        val root = window.decorView
        left = ColumnViews(root, intArrayOf(R.id.col_left, R.id.label_left, R.id.value_left, R.id.bar_left, R.id.state_left))
        right = ColumnViews(root, intArrayOf(R.id.col_right, R.id.label_right, R.id.value_right, R.id.bar_right, R.id.state_right))
        case = ColumnViews(root, intArrayOf(R.id.col_case, R.id.label_case, R.id.value_case, R.id.bar_case, R.id.state_case))
        banner = findViewById(R.id.banner)
        bannerText = findViewById(R.id.banner_text)
        bannerButton = findViewById(R.id.banner_button)
        batteryButton = findViewById(R.id.battery_optimization)
        diag = findViewById(R.id.diag)
        myDevice = findViewById(R.id.my_device)
        registerButton = findViewById(R.id.register)
        unregisterButton = findViewById(R.id.unregister)
        registerButton.setOnClickListener { startRegistration() }
        unregisterButton.setOnClickListener {
            PodScanner.unregister()
            render(PodState.snapshot)
        }
        findViewById<TextView>(R.id.version).text = "v${BuildConfig.VERSION_NAME}"

        findViewById<Switch>(R.id.switch_service).apply {
            isChecked = prefs.serviceEnabled
            setOnCheckedChangeListener { _, on ->
                prefs.serviceEnabled = on
                if (on) PodScanService.start(this@MainActivity) else PodScanService.stop(this@MainActivity)
            }
        }
        findViewById<Switch>(R.id.switch_popup).apply {
            isChecked = prefs.popupEnabled
            setOnCheckedChangeListener { _, on -> prefs.popupEnabled = on }
        }
        findViewById<Switch>(R.id.switch_low).apply {
            isChecked = prefs.lowBatteryEnabled
            setOnCheckedChangeListener { _, on -> prefs.lowBatteryEnabled = on }
        }
        batteryButton.setOnClickListener { requestIgnoreBatteryOptimizations() }
        bannerButton.setOnClickListener { fixProblem() }
    }

    override fun onStart() {
        super.onStart()
        PodState.addListener(listener)
        if (Perms.hasScan(this)) {
            startScanning()
        } else if (!prefs.permissionAsked) {
            prefs.permissionAsked = true
            permissionLauncher.launch(Perms.all)
        }
        handler.post(ticker)
    }

    override fun onResume() {
        super.onResume()
        // The user may have changed permissions or Bluetooth in system settings.
        if (Perms.hasScan(this)) startScanning()
        PodScanner.refresh()
        batteryButton.visibility = if (isIgnoringBatteryOptimizations()) View.GONE else View.VISIBLE
    }

    override fun onStop() {
        PodState.removeListener(listener)
        handler.removeCallbacks(ticker)
        if (started) {
            PodScanner.release(HOLDER)
            started = false
        }
        super.onStop()
    }

    private fun startScanning() {
        if (!started) {
            PodScanner.acquire(this, HOLDER, foreground = true)
            started = true
        }
        PodScanService.start(this)
    }

    private fun onPermissionsChanged() {
        if (Perms.hasScan(this)) {
            startScanning()
            PodScanner.refresh()
        }
        render(PodState.snapshot)
    }

    private fun startRegistration() {
        if (!started) return
        registeringUntil = System.currentTimeMillis() + REGISTER_MS
        PodScanner.register(REGISTER_MS) { key ->
            registeringUntil = 0L
            val text = if (key != null) getString(R.string.register_ok, key) else getString(R.string.register_fail)
            android.widget.Toast.makeText(this, text, android.widget.Toast.LENGTH_LONG).show()
            render(PodState.snapshot)
        }
        render(PodState.snapshot)
    }

    private fun renderMyDevice(s: PodState.Snapshot, now: Long) {
        val key = prefs.myDevice
        val left = registeringUntil - now
        myDevice.text = when {
            left > 0 -> getString(R.string.registering, (left / 1000) + 1)
            key == null -> getString(R.string.my_device_none)
            else -> getString(R.string.my_device_set, s.status?.displayName ?: getString(R.string.default_model), key)
        }
        registerButton.isEnabled = left <= 0 && started
        registerButton.setText(if (key == null) R.string.register else R.string.register_again)
        unregisterButton.visibility = if (key != null && left <= 0) View.VISIBLE else View.GONE
    }

    private fun render(s: PodState.Snapshot) {
        val problem = s.problem ?: if (!Perms.hasScan(this)) PodState.Problem.NO_PERMISSION else null
        banner.visibility = if (problem != null) View.VISIBLE else View.GONE
        if (problem != null) {
            bannerText.text = Notifications.problemText(this, problem)
            bannerButton.visibility = if (problem == PodState.Problem.NO_BLUETOOTH) View.GONE else View.VISIBLE
            bannerButton.setText(
                if (problem == PodState.Problem.BLUETOOTH_OFF) R.string.action_bluetooth_on else R.string.action_permission,
            )
        }

        val status = s.status
        title.text = Notifications.title(this, s)
        val now = System.currentTimeMillis()
        subtitle.text = when {
            (status == null || !s.fresh) && s.linkBattery != null -> getString(R.string.link_battery, s.linkBattery)
            status == null -> getString(R.string.waiting_text)
            s.fresh -> getString(R.string.updated_ago, ago(now - s.lastSeen))
            else -> getString(R.string.last_seen_ago, Notifications.time(this, s.lastSeen), ago(now - s.lastSeen))
        }
        podsRow.alpha = if (s.fresh) 1f else 0.4f

        renderMyDevice(s, now)
        val mine = prefs.myDevice
        val nearbyText = PodScanner.nearby.entries
            .filter { now - it.value.at < PodScanner.NEARBY_WINDOW_MS }
            .sortedByDescending { it.value.rssi }
            .take(5)
            .joinToString(", ") { (key, n) -> "$key ${n.rssi}dBm×${n.count}" + if (key == mine) " ✓" else "" }
            .ifEmpty { getString(R.string.diag_none) }
        val recent = now - PodScanner.strongestAt < BeaconSelector.WINDOW_MS
        diag.text = getString(
            R.string.diag_line,
            getString(if (PodScanner.scanning) R.string.diag_scanning else R.string.diag_stopped),
            PodScanner.total,
            PodScanner.apple,
            PodScanner.appleTypes.entries.sortedBy { it.key }
                .joinToString(" ") { "%02X×%d".format(it.key, it.value) }.ifEmpty { "–" },
            PodScanner.heard,
            if (recent) "${PodScanner.strongestRssi} dBm" else "–",
            PodScanner.minRssi(),
            s.audioName?.let {
                "$it (" + getString(if (s.connectedName != null) R.string.diag_pods_yes else R.string.diag_pods_no) + ")"
            } ?: getString(R.string.diag_none),
            s.linkBattery?.let { "$it%" } ?: getString(R.string.diag_none),
            nearbyText,
        )

        val single = status?.single == true
        bind(left, status?.left, if (single) R.string.label_battery else R.string.label_left)
        bind(right, status?.right, R.string.label_right)
        bind(case, status?.case, R.string.label_case)
        right.col.visibility = if (single) View.GONE else View.VISIBLE
        case.col.visibility = if (single) View.GONE else View.VISIBLE
    }

    private fun bind(c: ColumnViews, pod: Pod?, label: Int) {
        c.label.setText(label)
        c.value.text = PodText.level(pod)
        c.bar.progress = pod?.level ?: 0
        c.state.text = PodText.state(pod)
        val low = PodText.isLow(pod)
        c.value.setTextColor(ContextCompat.getColor(this, if (low) R.color.pod_low else R.color.pod_text))
        c.bar.progressTintList = ColorStateList.valueOf(ContextCompat.getColor(this, if (low) R.color.pod_low else R.color.pod_ok))
    }

    private fun ago(ms: Long): String {
        val sec = (ms / 1000).coerceAtLeast(0)
        return when {
            sec < 5 -> getString(R.string.ago_now)
            sec < 60 -> getString(R.string.ago_seconds, sec)
            sec < 3600 -> getString(R.string.ago_minutes, sec / 60)
            sec < 86400 -> getString(R.string.ago_hours, sec / 3600)
            else -> getString(R.string.ago_days, sec / 86400)
        }
    }

    @SuppressLint("MissingPermission")
    private fun fixProblem() {
        if (!Perms.hasScan(this)) {
            // After a "don't ask again" denial the dialog no longer shows: open app settings instead.
            val canAsk = Perms.all.any { shouldShowRequestPermissionRationale(it) }
            if (canAsk || !prefs.permissionAsked) {
                prefs.permissionAsked = true
                permissionLauncher.launch(Perms.all)
            } else {
                openAppSettings()
            }
            return
        }
        if (PodState.snapshot.problem == PodState.Problem.BLUETOOTH_OFF) {
            try {
                startActivity(Intent(BluetoothAdapter.ACTION_REQUEST_ENABLE))
            } catch (e: Exception) {
                startActivity(Intent(Settings.ACTION_BLUETOOTH_SETTINGS))
            }
        }
    }

    private fun openAppSettings() {
        startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", packageName, null)))
    }

    private fun isIgnoringBatteryOptimizations(): Boolean =
        getSystemService(PowerManager::class.java)?.isIgnoringBatteryOptimizations(packageName) == true

    @SuppressLint("BatteryLife")
    private fun requestIgnoreBatteryOptimizations() {
        val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName"))
        try {
            startActivity(intent)
        } catch (e: ActivityNotFoundException) {
            startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
        }
    }

    companion object {
        private const val HOLDER = "activity"
        private const val REGISTER_MS = 10_000L
    }
}
