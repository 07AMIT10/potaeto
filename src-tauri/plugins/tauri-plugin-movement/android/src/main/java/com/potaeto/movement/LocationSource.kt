package com.potaeto.movement

import android.annotation.SuppressLint
import android.content.Context
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.Bundle
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import com.google.android.gms.location.LocationCallback
import com.google.android.gms.location.LocationRequest
import com.google.android.gms.location.LocationResult
import com.google.android.gms.location.LocationServices
import com.google.android.gms.location.Priority

/**
 * One source of 1 Hz high-accuracy fixes for the recorder.
 *
 * The primary provider is Google Play Services' fused client (it runs locally
 * and does not upload anything). When Play Services is absent, too old, or the
 * request fails, the recorder falls back to `LocationManager.GPS_PROVIDER`.
 * Both paths use a one-second interval and `minUpdateDistance = 0` so a slow
 * walk still produces a sample every second.
 *
 * Callbacks are delivered on the main looper. [start] throws a
 * [SecurityException] when no location permission is granted; the service
 * treats that as "cannot record" and shuts down cleanly.
 */
class LocationSource(
  context: Context,
  private val onFix: (Location) -> Unit,
  private val onError: (String) -> Unit,
) {

  companion object {
    private const val TAG = "PotaetoMovementLocation"
    private const val INTERVAL_MS = 1_000L

    /**
     * Fused reports `LocationAvailability=false` for the first seconds while
     * the GNSS chip warms up. Turn that into a real gap only after a fix has
     * arrived once, or after this grace period at the start of a session.
     */
    private const val AVAILABILITY_GRACE_MS = 15_000L
  }

  private val appContext = context.applicationContext
  private val mainLooper = Looper.getMainLooper()
  private var started = false
  private var usingFused = false
  private var receivedFix = false
  private var startedElapsedMs = 0L
  private var fusedClient: com.google.android.gms.location.FusedLocationProviderClient? = null
  private var locationManager: LocationManager? = null

  private val fusedCallback = object : LocationCallback() {
    override fun onLocationResult(result: LocationResult) {
      result.lastLocation?.let {
        receivedFix = true
        onFix(it)
      }
    }

    override fun onLocationAvailability(availability: com.google.android.gms.location.LocationAvailability) {
      if (availability.isLocationAvailable) return
      // A session that just started has no fix yet; the provider is almost
      // always still searching, not broken. Report the gap only once we know
      // it is real, so the first event is not a spurious gps_gap.
      val graceElapsed = SystemClock.elapsedRealtime() - startedElapsedMs
      if (receivedFix || graceElapsed >= AVAILABILITY_GRACE_MS) {
        onError("location_unavailable")
      }
    }
  }

  private val gpsListener = object : LocationListener {
    override fun onLocationChanged(location: Location) {
      receivedFix = true
      onFix(location)
    }
    override fun onProviderEnabled(provider: String) = Unit
    override fun onProviderDisabled(provider: String) = onError("gps_disabled")

    @Deprecated("Deprecated in the platform, still called on older releases")
    override fun onStatusChanged(provider: String?, status: Int, extras: Bundle?) = Unit
  }

  @SuppressLint("MissingPermission")
  fun start() {
    if (started) return
    started = true
    receivedFix = false
    startedElapsedMs = SystemClock.elapsedRealtime()
    if (startFused()) return
    startFallback()
  }

  fun stop() {
    if (!started) return
    started = false
    if (usingFused) {
      runCatching { fusedClient?.removeLocationUpdates(fusedCallback) }
        .onFailure { Log.w(TAG, "fused stop failed: ${it.javaClass.simpleName}") }
    } else {
      runCatching { locationManager?.removeUpdates(gpsListener) }
        .onFailure { Log.w(TAG, "gps stop failed: ${it.javaClass.simpleName}") }
    }
    fusedClient = null
    locationManager = null
    usingFused = false
  }

  private fun startFused(): Boolean {
    val client = try {
      LocationServices.getFusedLocationProviderClient(appContext)
    } catch (error: Exception) {
      Log.w(TAG, "fused unavailable: ${error.javaClass.simpleName}")
      return false
    } catch (error: LinkageError) {
      // Play Services classes are missing entirely; the GPS fallback still works.
      Log.w(TAG, "play services missing: ${error.javaClass.simpleName}")
      return false
    }

    return try {
      val request = LocationRequest.Builder(Priority.PRIORITY_HIGH_ACCURACY, INTERVAL_MS)
        .setMinUpdateIntervalMillis(INTERVAL_MS)
        .setMinUpdateDistanceMeters(0f)
        .setWaitForAccurateLocation(false)
        .build()
      val task = client.requestLocationUpdates(
        request,
        ContextCompat.getMainExecutor(appContext),
        fusedCallback,
      )
      task.addOnFailureListener { error ->
        Log.w(TAG, "fused request failed: ${error.javaClass.simpleName}")
        // The fused task failed asynchronously; drop it and use GPS once.
        if (started && usingFused) {
          usingFused = false
          fusedClient = null
          startFallback()
        }
      }
      fusedClient = client
      usingFused = true
      Log.i(MARKER, "location provider=fused")
      true
    } catch (denied: SecurityException) {
      throw denied
    } catch (error: Exception) {
      Log.w(TAG, "fused start failed: ${error.javaClass.simpleName}")
      false
    }
  }

  @SuppressLint("MissingPermission")
  private fun startFallback() {
    if (!started || (usingFused && fusedClient != null)) return
    val manager = appContext.getSystemService(LocationManager::class.java)
    if (manager == null) {
      onError("location_unavailable")
      return
    }
    if (!manager.isProviderEnabled(LocationManager.GPS_PROVIDER)) {
      onError("gps_disabled")
      return
    }
    try {
      manager.requestLocationUpdates(
        LocationManager.GPS_PROVIDER,
        INTERVAL_MS,
        0f,
        gpsListener,
        mainLooper,
      )
      locationManager = manager
      usingFused = false
      Log.i(MARKER, "location provider=gps")
    } catch (denied: SecurityException) {
      throw denied
    } catch (error: Exception) {
      Log.w(TAG, "gps start failed: ${error.javaClass.simpleName}")
      onError("location_unavailable")
    }
  }
}

/** Stable logcat marker for on-device verification. */
const val MARKER = "POTAETO_MOVEMENT"
