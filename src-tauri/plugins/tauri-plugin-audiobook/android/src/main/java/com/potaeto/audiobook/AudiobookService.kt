package com.potaeto.audiobook

import android.content.Intent
import androidx.annotation.OptIn
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.session.CommandButton
import androidx.media3.session.DefaultMediaNotificationProvider
import androidx.media3.session.MediaSession
import androidx.media3.session.MediaSessionService

/**
 * Foreground `MediaSessionService` that keeps the single [AudiobookPlayer]
 * alive while audio plays and owns the media notification.
 *
 * The service is started explicitly by [AudiobookPlugin] before playback. It
 * attaches the player's session in `onCreate`, which lets media3 promote the
 * service to the foreground and post the `audiobook_playback` notification as
 * soon as the player reports `isPlaying`.
 */
@OptIn(UnstableApi::class)
class AudiobookService : MediaSessionService() {

  companion object {
    /** Notification channel id; also used by the default provider. */
    const val CHANNEL_ID = "audiobook_playback"

    /** Stable id so a new notification replaces the previous one. */
    private const val NOTIFICATION_ID = 2001
  }

  override fun onCreate() {
    super.onCreate()

    val notificationProvider = DefaultMediaNotificationProvider.Builder(this)
      .setChannelId(CHANNEL_ID)
      .setChannelName(R.string.audiobook_channel_name)
      .setNotificationId(NOTIFICATION_ID)
      .build()
    notificationProvider.setSmallIcon(R.drawable.ic_audiobook_notification)
    setMediaNotificationProvider(notificationProvider)

    val player = AudiobookPlayer.getInstance(this)
    applyMediaButtons(player.session)
    addSession(player.session)
  }

  override fun onGetSession(controllerInfo: MediaSession.ControllerInfo): MediaSession =
    AudiobookPlayer.getInstance(this).session

  override fun onTaskRemoved(rootIntent: Intent?) {
    if (AudiobookPlayer.peek()?.isPlaying == true) {
      // Swiping the app away must not stop a long book; the foreground
      // notification stays available to pause it.
      return
    }
    super.onTaskRemoved(rootIntent)
  }

  /**
   * Replaces the default previous/next buttons with -30s/+30s, matching the
   * increments configured on the ExoPlayer builder.
   */
  private fun applyMediaButtons(session: MediaSession) {
    session.setMediaButtonPreferences(
      listOf(
        CommandButton.Builder(R.drawable.ic_audiobook_replay_30)
          .setPlayerCommand(Player.COMMAND_SEEK_BACK)
          .setDisplayName(getString(R.string.audiobook_seek_back))
          .build(),
        CommandButton.Builder(R.drawable.ic_audiobook_forward_30)
          .setPlayerCommand(Player.COMMAND_SEEK_FORWARD)
          .setDisplayName(getString(R.string.audiobook_seek_forward))
          .build(),
      )
    )
  }
}
