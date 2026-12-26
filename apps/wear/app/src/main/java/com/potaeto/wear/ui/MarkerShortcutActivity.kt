package com.potaeto.wear.ui

import android.content.Intent
import android.graphics.Color
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.TypedValue
import android.view.Gravity
import android.view.ViewGroup
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.wear.widget.BoxInsetLayout
import com.potaeto.wear.acquisition.CollectionService
import com.potaeto.wear.acquisition.CollectionState
import com.potaeto.wear.acquisition.Collector
import com.potaeto.wear.actuators.HapticController

/**
 * 1-click hardware-button tag picker ("Potaeto Tag"): quick event markers,
 * auto-recording voice notes, calibration sequence, and 1-click sync.
 */
class MarkerShortcutActivity : AppCompatActivity() {

    companion object {
        // Matches com.potaeto.wear.acquisition.MarkerTaxonomy numeric codes.
        private const val CODE_MEAL = 10.0f
        private const val CODE_CAFFEINE = 11.0f
        private const val CODE_SLEEP_START = 12.0f
        private const val CODE_WAKE_UP = 13.0f
        private const val CODE_WALK_START = 14.0f
        private const val CODE_WALK_END = 15.0f
        private const val CODE_STRESSED = 16.0f
        private const val CODE_HEADACHE = 17.0f
        private const val CODE_MEDS = 18.0f

        private const val ACTION_RUN_CALIBRATION = "com.potaeto.wear.ACTION_RUN_CALIBRATION"
        private const val AUTO_CLOSE_DELAY_MS = 1_200L
    }

    private data class TagChip(val label: String, val code: Float, val colorHex: String)

    private val mainHandler = Handler(Looper.getMainLooper())
    private lateinit var statusView: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        buildUi()
    }

    private fun buildUi() {
        val root = BoxInsetLayout(this).apply { setBackgroundColor(Color.BLACK) }
        val scroll = ScrollView(this).apply {
            layoutParams = BoxInsetLayout.LayoutParams(
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
            ).apply { boxedEdges = BoxInsetLayout.LayoutParams.BOX_ALL }
        }
        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(8, 10, 8, 24)
        }

        statusView = TextView(this).apply {
            text = if (CollectionState.snapshot.active) "Tap to Tag" else "Tag (capture idle)"
            setTextColor(Color.parseColor("#ED751A"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            gravity = Gravity.CENTER
            setPadding(4, 4, 4, 8)
        }
        col.addView(statusView)

        val chips = listOf(
            TagChip("Meal", CODE_MEAL, "#1F2937"),
            TagChip("Caffeine", CODE_CAFFEINE, "#1F2937"),
            TagChip("Walk Start", CODE_WALK_START, "#14532D"),
            TagChip("Walk End", CODE_WALK_END, "#1F2937"),
            TagChip("Sleep", CODE_SLEEP_START, "#1E3A8A"),
            TagChip("Wake", CODE_WAKE_UP, "#1F2937"),
            TagChip("Stressed", CODE_STRESSED, "#7C2D12"),
            TagChip("Headache", CODE_HEADACHE, "#7F1D1D"),
            TagChip("Meds", CODE_MEDS, "#1F2937"),
        )

        for (chip in chips) {
            col.addView(
                makeChipButton(chip.label, chip.colorHex) {
                    sendTag(chip.label, chip.code)
                },
            )
        }

        col.addView(
            makeChipButton("Voice Note", "#ED751A") {
                startActivity(
                    Intent(this, AudioActivity::class.java).apply {
                        putExtra("auto_record", true)
                    },
                )
                finish()
            },
        )

        col.addView(
            makeChipButton("Calibration", "#4C1D95") {
                triggerCalibration()
            },
        )

        col.addView(
            makeChipButton("Sync", "#1D4ED8") {
                startActivity(Intent(this, SyncShortcutActivity::class.java))
                finish()
            },
        )

        scroll.addView(col)
        root.addView(scroll)
        setContentView(root)
        RotaryScrollHelper.attach(scroll)
    }

    private fun makeChipButton(label: String, colorHex: String, onClick: () -> Unit): Button =
        Button(this).apply {
            text = label
            isAllCaps = false
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setBackgroundColor(Color.parseColor(colorHex))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = 6 }
            setOnClickListener { onClick() }
        }

    private fun sendTag(label: String, code: Float) {
        val active = CollectionState.snapshot.active
        runCatching {
            startService(
                Intent(this, CollectionService::class.java).apply {
                    action = CollectionService.ACTION_MARK
                    putExtra(CollectionService.EXTRA_MARKER_CODE, code)
                },
            )
        }
        HapticController.trigger(this, "marker_added", bypassCooldown = true)
        statusView.setTextColor(Color.parseColor("#22C55E"))
        statusView.text = if (active) "Tagged: $label ✓" else "Tagged: $label (idle)"
        mainHandler.postDelayed({ finish() }, AUTO_CLOSE_DELAY_MS)
    }

    private fun triggerCalibration() {
        val snap = CollectionState.snapshot
        if (!snap.active) {
            showCalibrationError("Start capture first")
            return
        }
        if (snap.profile != Collector.PROFILE_ECO) {
            showCalibrationError("Calibration needs eco mode")
            return
        }
        val started = runCatching {
            startService(
                Intent(this, CollectionService::class.java).apply {
                    action = ACTION_RUN_CALIBRATION
                },
            )
        }.isSuccess
        if (!started) {
            showCalibrationError("Calibration failed to start")
            return
        }
        HapticController.trigger(this, "ack_short", bypassCooldown = true)
        statusView.setTextColor(Color.parseColor("#22C55E"))
        statusView.text = "Calibration started ✓"
        mainHandler.postDelayed({ finish() }, AUTO_CLOSE_DELAY_MS)
    }

    private fun showCalibrationError(message: String) {
        HapticController.trigger(this, "urgent", bypassCooldown = true)
        statusView.setTextColor(Color.parseColor("#EF4444"))
        statusView.text = message
    }

    override fun onDestroy() {
        mainHandler.removeCallbacksAndMessages(null)
        super.onDestroy()
    }
}
