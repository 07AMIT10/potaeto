package com.potaeto.wear.ui

import android.view.InputDevice
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import androidx.core.view.ViewConfigurationCompat
import kotlin.math.roundToInt

/**
 * Enables smooth target Wear OS watch rotating crown (`bg-spi`) scrolling on Wear OS views.
 */
object RotaryScrollHelper {

    fun attach(target: View) {
        target.isFocusable = true
        target.isFocusableInTouchMode = true
        val scrollFactor = ViewConfigurationCompat.getScaledVerticalScrollFactor(
            ViewConfiguration.get(target.context),
            target.context,
        )
        target.setOnGenericMotionListener { v, event ->
            if (
                event.action == MotionEvent.ACTION_SCROLL &&
                event.isFromSource(InputDevice.SOURCE_ROTARY_ENCODER)
            ) {
                val delta = -event.getAxisValue(MotionEvent.AXIS_SCROLL) * scrollFactor
                v.scrollBy(0, delta.roundToInt())
                true
            } else {
                false
            }
        }
        target.requestFocus()
    }
}
