package com.potaeto.wear.ui

import android.graphics.Color
import android.os.Bundle
import android.util.TypedValue
import android.view.Gravity
import android.view.ViewGroup
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.wear.widget.BoxInsetLayout
import com.potaeto.wear.acquisition.CollectionState
import com.potaeto.wear.actuators.HapticController
import com.potaeto.wear.core.UploadClient
import com.potaeto.wear.transport.Prefs
import com.potaeto.wear.transport.TokenVault
import com.potaeto.wear.transport.WifiRequester
import org.json.JSONObject
import java.util.concurrent.Executors

/**
 * Interactive server-initiated wrist prompt (`show_prompt` downlink command).
 * Posts the user's selected response directly back to `/v1/wearables/commands/{id}/ack`.
 */
class PromptActivity : AppCompatActivity() {

    private val executor = Executors.newSingleThreadExecutor()
    private var commandId: String? = null
    private lateinit var statusView: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        commandId = intent?.getStringExtra("command_id") ?: CollectionState.snapshot.pendingPromptCommandId
        val promptText = intent?.getStringExtra("text")
            ?: CollectionState.snapshot.activePrompt
            ?: "Check-in requested"
        val options = intent?.getStringArrayListExtra("options")?.takeIf { it.isNotEmpty() }
            ?: CollectionState.snapshot.pendingPromptOptions.takeIf { it.isNotEmpty() }
            ?: listOf("Ack", "Good", "Tired", "Snooze")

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
            setPadding(10, 12, 10, 24)
        }

        col.addView(TextView(this).apply {
            text = "POTAETO PROMPT"
            setTextColor(Color.parseColor("#ED751A"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            gravity = Gravity.CENTER
        })

        col.addView(TextView(this).apply {
            text = promptText
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            gravity = Gravity.CENTER
            setPadding(4, 10, 4, 12)
        })

        statusView = TextView(this).apply {
            setTextColor(Color.LTGRAY)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            gravity = Gravity.CENTER
        }

        for ((idx, opt) in options.withIndex()) {
            col.addView(Button(this).apply {
                text = opt
                isAllCaps = false
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                setTextColor(Color.WHITE)
                setBackgroundColor(
                    if (idx == 0) Color.parseColor("#ED751A") else Color.parseColor("#27272A")
                )
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { setMargins(8, 4, 8, 4) }
                setOnClickListener { respond(opt) }
            })
        }
        col.addView(statusView)
        scroll.addView(col)
        root.addView(scroll)
        setContentView(root)
        RotaryScrollHelper.attach(scroll)
    }

    private fun respond(choice: String) {
        HapticController.trigger(this, "ack_short", bypassCooldown = true)
        CollectionState.update {
            it.copy(
                activePrompt = null,
                pendingPromptCommandId = null,
                pendingPromptOptions = emptyList(),
            )
        }
        val cid = commandId
        val baseUrl = Prefs(this).baseUrl
        val token = TokenVault(applicationContext).loadToken()
        if (cid.isNullOrBlank() || baseUrl.isNullOrBlank() || token.isNullOrBlank()) {
            finish()
            return
        }
        statusView.text = "Sending…"
        executor.execute {
            runCatching {
                WifiRequester.withAppropriateNetwork(applicationContext, baseUrl) { opener ->
                    UploadClient(baseUrl = baseUrl, token = token, opener = opener).ackCommand(
                        commandId = cid,
                        accepted = true,
                        result = JSONObject()
                            .put("detail", "user_responded")
                            .put("choice", choice),
                    )
                }
            }
            runOnUiThread { finish() }
        }
    }

    override fun onDestroy() {
        executor.shutdownNow()
        super.onDestroy()
    }
}
