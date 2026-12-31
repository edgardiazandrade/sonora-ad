package com.animedubad.player.player

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.session.MediaSession
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.animedubad.player.MainActivity

/**
 * Servicio en primer plano (mediaPlayback) exclusivo para reproducción de Solo Audio / AD
 * con pantalla apagada o en segundo plano. No utiliza WakeLock permanente.
 */
class AudioPlaybackService : Service() {

    companion object {
        private const val CHANNEL_ID = "sonora_audio_playback_channel"
        private const val NOTIFICATION_ID = 4201

        const val ACTION_START_OR_UPDATE = "com.animedubad.player.action.AUDIO_UPDATE"
        const val ACTION_TOGGLE_PLAY = "com.animedubad.player.action.AUDIO_TOGGLE"
        const val ACTION_REWIND_10 = "com.animedubad.player.action.AUDIO_REWIND_10"
        const val ACTION_FORWARD_10 = "com.animedubad.player.action.AUDIO_FORWARD_10"
        const val ACTION_STOP = "com.animedubad.player.action.AUDIO_STOP"

        const val EXTRA_TITLE = "extra_title"
        const val EXTRA_IS_PLAYING = "extra_is_playing"

        @Volatile
        var activeMediaToken: MediaSession.Token? = null

        @Volatile
        var onTogglePlayPause: (() -> Unit)? = null

        @Volatile
        var onRewind10: (() -> Unit)? = null

        @Volatile
        var onForward10: (() -> Unit)? = null

        @Volatile
        var onStopPlayback: (() -> Unit)? = null

        fun startOrUpdate(context: Context, title: String, isPlaying: Boolean) {
            val intent = Intent(context, AudioPlaybackService::class.java).apply {
                action = ACTION_START_OR_UPDATE
                putExtra(EXTRA_TITLE, title)
                putExtra(EXTRA_IS_PLAYING, isPlaying)
            }
            runCatching {
                ContextCompat.startForegroundService(context, intent)
            }
        }

        fun stop(context: Context) {
            runCatching {
                context.stopService(Intent(context, AudioPlaybackService::class.java))
            }
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        ensureChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_TOGGLE_PLAY -> {
                onTogglePlayPause?.invoke()
                return START_NOT_STICKY
            }
            ACTION_REWIND_10 -> {
                onRewind10?.invoke()
                return START_NOT_STICKY
            }
            ACTION_FORWARD_10 -> {
                onForward10?.invoke()
                return START_NOT_STICKY
            }
            ACTION_STOP -> {
                onStopPlayback?.invoke()
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
                return START_NOT_STICKY
            }
        }

        val title = intent?.getStringExtra(EXTRA_TITLE).orEmpty().ifBlank { "Sonora AD" }
        val isPlaying = intent?.getBooleanExtra(EXTRA_IS_PLAYING, true) ?: true
        val notification = buildNotification(title, isPlaying)

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK,
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        stopForeground(STOP_FOREGROUND_REMOVE)
        super.onDestroy()
    }

    private fun ensureChannel() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        val channel = NotificationChannel(
            CHANNEL_ID,
            "Reproducción de audio accesible",
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "Controles de audiodescripción y doblaje en segundo plano."
            setShowBadge(false)
        }
        nm.createNotificationChannel(channel)
    }

    private fun serviceActionIntent(action: String, reqCode: Int): PendingIntent {
        val intent = Intent(this, AudioPlaybackService::class.java).apply { this.action = action }
        return PendingIntent.getService(
            this,
            reqCode,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
    }

    private fun buildNotification(title: String, isPlaying: Boolean): Notification {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val contentPi = PendingIntent.getActivity(
            this,
            4200,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val playPauseLabel = if (isPlaying) "Pausar" else "Reproducir"
        val playPauseIcon = if (isPlaying) android.R.drawable.ic_media_pause else android.R.drawable.ic_media_play

        val builder = NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_lock_silent_mode_off)
            .setContentTitle(title)
            .setContentText(if (isPlaying) "Reproduciendo audio accesible en segundo plano" else "Audio accesible en pausa")
            .setContentIntent(contentPi)
            .setOngoing(isPlaying)
            .setOnlyAlertOnce(true)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .addAction(android.R.drawable.ic_media_rew, "-10 s", serviceActionIntent(ACTION_REWIND_10, 4202))
            .addAction(playPauseIcon, playPauseLabel, serviceActionIntent(ACTION_TOGGLE_PLAY, 4203))
            .addAction(android.R.drawable.ic_media_ff, "+10 s", serviceActionIntent(ACTION_FORWARD_10, 4204))
            .addAction(android.R.drawable.ic_menu_close_clear_cancel, "Detener", serviceActionIntent(ACTION_STOP, 4205))

        return builder.build()
    }
}
