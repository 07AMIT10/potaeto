package com.potaeto.wear.ui

import android.graphics.Color
import android.os.Bundle
import android.util.TypedValue
import android.view.Gravity
import android.view.ViewGroup
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import androidx.wear.widget.BoxInsetLayout
import com.potaeto.wear.capability.SensorInventory
import com.potaeto.wear.capability.SensorRecord
import com.potaeto.wear.core.UploadClient
import com.potaeto.wear.transport.Prefs
import com.potaeto.wear.transport.TokenVault
import com.potaeto.wear.transport.WifiRequester
import org.json.JSONObject
import java.util.concurrent.Executors

class SensorListActivity : AppCompatActivity() {

    private val executor = Executors.newSingleThreadExecutor()
    private lateinit var summaryText: TextView
    private lateinit var report: JSONObject
    private lateinit var sensors: List<SensorRecord>

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        sensors = SensorInventory.listSensors(this)
        report = SensorInventory.buildFullReport(this)

        val root = BoxInsetLayout(this).apply { setBackgroundColor(Color.BLACK) }
        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = BoxInsetLayout.LayoutParams(
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
            ).apply { boxedEdges = BoxInsetLayout.LayoutParams.BOX_ALL }
            setPadding(8, 8, 8, 8)
        }

        summaryText = TextView(this).apply {
            setTextColor(Color.parseColor("#ED751A"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            gravity = Gravity.CENTER
            text = "API ${report.optInt("os_sdk")} · ${sensors.size} sensors · ${report.optLong("data_avail_bytes") / (1024 * 1024)}MB free"
        }
        col.addView(summaryText)

        val btnRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            addView(Button(this@SensorListActivity).apply {
                text = "Export JSON"
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                isAllCaps = false
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                setOnClickListener { exportNow() }
            })
            addView(Button(this@SensorListActivity).apply {
                text = "Upload"
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                isAllCaps = false
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                setOnClickListener { uploadNow() }
            })
        }
        col.addView(btnRow)

        val rv = RecyclerView(this).apply {
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                0,
                1f,
            )
            layoutManager = LinearLayoutManager(this@SensorListActivity)
            adapter = SensorAdapter(sensors)
            requestFocus()
        }
        col.addView(rv)
        root.addView(col)
        setContentView(root)
        RotaryScrollHelper.attach(rv)

        if (intent?.getBooleanExtra("auto_export", false) == true) {
            exportNow()
        }
    }

    private fun exportNow() {
        val file = SensorInventory.exportToFile(this, report)
        summaryText.text = "Exported: ${file.name} (${sensors.size})"
    }

    private fun uploadNow() {
        val baseUrl = Prefs(this).baseUrl
        val token = TokenVault(this).loadToken()
        if (baseUrl.isNullOrBlank() || token.isNullOrBlank()) {
            summaryText.text = "Not paired — export only"
            return
        }
        summaryText.text = "Uploading inventory…"
        executor.execute {
            val outcome = runCatching {
                WifiRequester.withAppropriateNetwork(this, baseUrl) { opener ->
                    UploadClient(baseUrl = baseUrl, token = token, opener = opener).putInventory(report)
                }
            }
            runOnUiThread {
                summaryText.text = if (outcome.isSuccess) {
                    "Inventory uploaded ✓ (${sensors.size})"
                } else {
                    "Upload err: ${outcome.exceptionOrNull()?.javaClass?.simpleName}"
                }
            }
        }
    }

    override fun onDestroy() {
        executor.shutdownNow()
        super.onDestroy()
    }
}

private class SensorAdapter(private val items: List<SensorRecord>) :
    RecyclerView.Adapter<SensorAdapter.VH>() {

    class VH(val tv: TextView) : RecyclerView.ViewHolder(tv)

    override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VH {
        val tv = TextView(parent.context).apply {
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setPadding(4, 6, 4, 6)
        }
        return VH(tv)
    }

    override fun onBindViewHolder(holder: VH, position: Int) {
        val s = items[position]
        val tag = when {
            s.isPpgCandidate -> " [PPG-CANDIDATE]"
            s.isHeartRate -> " [HR]"
            else -> ""
        }
        holder.tv.text = "${s.type}: ${s.name}$tag\n" +
            "  ${s.vendor} · ${s.stringType}\n" +
            "  min=${s.minDelayUs}us fifo=${s.fifoMaxEventCount} wake=${s.wakeUp} pwr=${s.powerMa}mA"
    }

    override fun getItemCount(): Int = items.size
}
