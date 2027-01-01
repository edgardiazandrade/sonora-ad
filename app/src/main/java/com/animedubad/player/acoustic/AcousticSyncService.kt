package com.animedubad.player.acoustic

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.animedubad.player.MainActivity

/**
 * Validación pura de precondiciones para iniciar AcousticSyncService en Android 14+ (API 34/35).
 */
object AcousticServiceStartGuard {
    data class StartCheckResult(
        val allowed: Boolean,
        val errorMessage: String? = null,
    )

    fun canStartCaptureService(
        hasRecordAudioPermission: Boolean,
        isActivityVisible: Boolean,
    ): StartCheckResult {
        if (!hasRecordAudioPermission) {
            return StartCheckResult(
                allowed = false,
                errorMessage = "Se requiere permiso de micrófono para iniciar la sincronización con pantalla externa.",
            )
        }
        if (!isActivityVisible) {
            return StartCheckResult(
                allowed = false,
                errorMessage = "La sincronización con micrófono debe iniciarse con SonorAD visible en primer plano.",
            )
        }
        return StartCheckResult(allowed = true)
    }
}

/**
 * Servicio en primer plano independiente (microphone|mediaPlayback) exclusivo para
 * sincronización acústica con pantallas externas.
 * - Completamente separado de AudioPlaybackService (que no solicita micrófono).
 * - No utiliza WakeLock permanente.
 * - Solo se inicia desde una actividad visible tras conceder RECORD_AUDIO.
 */
class AcousticSyncService : Service() {

    companion object {
        private const val CHANNEL_ID = "sonorad_acoustic_sync_channel"
        private const val NOTIFICATION_ID = 4301

        const val ACTION_START_OR_UPDATE = "com.animedubad.player.action.ACOUSTIC_START_OR_UPDATE"
        const val ACTION_STOP = "com.animedubad.player.action.ACOUSTIC_STOP"

        const val EXTRA_TITLE = "extra_acoustic_title"
        const val EXTRA_STATUS_TEXT = "extra_acoustic_status"

        @Volatile
        var isServiceRunning: Boolean = false
            private set

        @Volatile
        var onStopRequestedFromNotification: (() -> Unit)? = null

        @Volatile
        var onServiceStartError: ((String) -> Unit)? = null

        fun startOrUpdate(
            context: Context,
            title: String,
            statusText: String,
            isActivityVisible: Boolean,
        ): Boolean {
            val hasPerm = ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.RECORD_AUDIO,
            ) == PackageManager.PERMISSION_GRANTED
            val check = AcousticServiceStartGuard.canStartCaptureService(
                hasRecordAudioPermission = hasPerm,
                isActivityVisible = isActivityVisible,
            )
            if (!check.allowed) {
                onServiceStartError?.invoke(check.errorMessage ?: "No se pudo iniciar el servicio de micrófono.")
                return false
            }

            val intent = Intent(context, AcousticSyncService::class.java).apply {
                action = ACTION_START_OR_UPDATE
                putExtra(EXTRA_TITLE, title)
                putExtra(EXTRA_STATUS_TEXT, statusText)
            }
            return try {
                ContextCompat.startForegroundService(context, intent)
                true
            } catch (t: Throwable) {
                onServiceStartError?.invoke("No se pudo iniciar el servicio en primer plano: ${t.message}")
                false
            }
        }

        fun stop(context: Context) {
            isServiceRunning = false
            runCatching {
                context.stopService(Intent(context, AcousticSyncService::class.java))
            }
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        ensureChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            isServiceRunning = false
            onStopRequestedFromNotification?.invoke()
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
            return START_NOT_STICKY
        }

        val hasPerm = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.RECORD_AUDIO,
        ) == PackageManager.PERMISSION_GRANTED
        if (!hasPerm) {
            isServiceRunning = false
            onServiceStartError?.invoke("Permiso de micrófono revocado. Sincronización detenida.")
            stopSelf()
            return START_NOT_STICKY
        }

        val title = intent?.getStringExtra(EXTRA_TITLE).orEmpty().ifBlank { "SonorAD · Pantalla externa" }
        val statusText = intent?.getStringExtra(EXTRA_STATUS_TEXT).orEmpty()
            .ifBlank { "Micrófono activo en RAM (sin grabación ni envío a red)." }
        val notification = buildNotification(title, statusText)

        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE or
                        ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK,
                )
            } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK,
                )
            } else {
                startForeground(NOTIFICATION_ID, notification)
            }
            isServiceRunning = true
        } catch (se: SecurityException) {
            isServiceRunning = false
            onServiceStartError?.invoke("Android bloqueó el servicio de micrófono: ${se.message}")
            stopSelf()
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        isServiceRunning = false
        stopForeground(STOP_FOREGROUND_REMOVE)
        super.onDestroy()
    }

    private fun ensureChannel() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        val channel = NotificationChannel(
            CHANNEL_ID,
            "Sincronización acústica con pantalla externa",
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "Indicador permanente mientras el micrófono sincroniza audiodescripción con tu televisor."
            setShowBadge(false)
        }
        nm.createNotificationChannel(channel)
    }

    private fun buildNotification(title: String, statusText: String): Notification {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val contentPi = PendingIntent.getActivity(
            this,
            4300,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val stopIntent = Intent(this, AcousticSyncService::class.java).apply {
            action = ACTION_STOP
        }
        val stopPi = PendingIntent.getService(
            this,
            4302,
            stopIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle(title)
            .setContentText(statusText)
            .setContentIntent(contentPi)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .addAction(android.R.drawable.ic_menu_close_clear_cancel, "Detener escucha", stopPi)
            .build()
    }
}
