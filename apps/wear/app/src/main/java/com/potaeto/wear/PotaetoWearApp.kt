package com.potaeto.wear

import android.app.Application
import com.potaeto.wear.transport.WifiRequester

/**
 * Process-wide startup hook. Restores a persisted pending Wi-Fi restore left
 * behind if the process died during the 5 s button-sync prompt, so
 * `clockwork_wifi_setting` can never stay stuck ON after we powered it up.
 */
class PotaetoWearApp : Application() {

    override fun onCreate() {
        super.onCreate()
        runCatching { WifiRequester.recoverPersistedRestore(this) }
    }
}
