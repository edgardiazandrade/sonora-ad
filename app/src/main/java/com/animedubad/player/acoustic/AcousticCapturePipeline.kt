package com.animedubad.player.acoustic

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Handler
import android.os.Looper
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.util.concurrent.atomic.AtomicBoolean

object Pcm16Converter {
    private const val SCALE = 32768.0f

    fun shortToFloatInto(input: ShortArray, count: Int, dest: FloatArray): Int {
        val safeCount = count.coerceIn(0, minOf(input.size, dest.size))
        for (i in 0 until safeCount) {
            dest[i] = (input[i].toFloat() / SCALE).coerceIn(-1.0f, 1.0f)
        }
        return safeCount
    }
}

/**
 * Buffer circular reutilizable en RAM (6 s a 8,000 Hz = 48,000 muestras = 192 KB).
 * Nunca escribe audio en disco y borra con ceros la memoria al detenerse.
 */
class PcmCircularBuffer(
    val windowSamples: Int = AcousticConstants.WINDOW_SAMPLES,
    val stepSamples: Int = AcousticConstants.STEP_SAMPLES,
) {
    init {
        require(windowSamples > 0) { "windowSamples debe ser > 0" }
        require(stepSamples in 1..windowSamples) { "stepSamples debe estar entre 1 y windowSamples" }
    }

    private val ring = FloatArray(windowSamples)
    private val reusableWindow = FloatArray(windowSamples)
    private var writePos = 0
    private var totalWritten = 0L
    private var sinceLastEmit = 0

    fun appendAndCollectWindows(chunk: FloatArray, count: Int = chunk.size): List<FloatArray> {
        val safeCount = count.coerceIn(0, chunk.size)
        if (safeCount == 0) return emptyList()
        val emitted = ArrayList<FloatArray>(1)
        for (i in 0 until safeCount) {
            ring[writePos] = chunk[i]
            writePos = (writePos + 1) % windowSamples
            totalWritten++
            sinceLastEmit++
            if (totalWritten >= windowSamples && sinceLastEmit >= stepSamples) {
                emitted.add(copyOrderedWindow(reusableWindow))
                sinceLastEmit = 0
            }
        }
        return emitted
    }

    private fun copyOrderedWindow(dest: FloatArray): FloatArray {
        val tailLen = windowSamples - writePos
        System.arraycopy(ring, writePos, dest, 0, tailLen)
        if (writePos > 0) {
            System.arraycopy(ring, 0, dest, tailLen, writePos)
        }
        return dest.copyOf()
    }

    fun clear() {
        ring.fill(0f)
        reusableWindow.fill(0f)
        writePos = 0
        totalWritten = 0L
        sinceLastEmit = 0
    }
}

class WindowProcessingGate {
    private val busy = AtomicBoolean(false)
    var droppedCount: Int = 0
        private set

    fun tryAcquire(): Boolean {
        if (busy.compareAndSet(false, true)) return true
        droppedCount++
        return false
    }

    fun release() {
        busy.set(false)
    }

    fun reset() {
        busy.set(false)
        droppedCount = 0
    }
}

object AudioRecordErrorClassifier {
    const val ERROR_INVALID_OPERATION = -3
    const val ERROR_BAD_VALUE = -2
    const val ERROR_DEAD_OBJECT = -6
    const val ERROR_GENERIC = -1

    fun describeReadError(code: Int): String = when (code) {
        ERROR_INVALID_OPERATION -> "AudioRecord no inicializado o detenido (ERROR_INVALID_OPERATION)."
        ERROR_BAD_VALUE -> "Parámetros de lectura inválidos en AudioRecord (ERROR_BAD_VALUE)."
        ERROR_DEAD_OBJECT -> "El dispositivo de micrófono se desconectó o fue revocado (ERROR_DEAD_OBJECT)."
        ERROR_GENERIC -> "Error genérico de captura de micrófono."
        else -> "Error inesperado de AudioRecord (código $code)."
    }
}

data class AudioRoutingSnapshot(
    val selectedSourceLabel: String,
    val effectiveInputDevice: String,
    val effectiveOutputDevice: String,
    val isBuiltInMicEffective: Boolean,
    val isBluetoothA2dpActive: Boolean,
    val hasHeadphonesConnected: Boolean,
    val bufferSizeBytes: Int,
)

data class StageTimingsMs(
    val totalWindowMs: Double = 0.0,
    val droppedWindows: Int = 0,
)

data class CaptureUpdate(
    val outcome: SyncTickOutcome,
    val confidence: MatchConfidence,
    val routing: AudioRoutingSnapshot,
    val timings: StageTimingsMs,
)

/**
 * Pipeline de captura acústica 100 % en RAM:
 * - AudioRecord a 8,000 Hz mono PCM16.
 * - Prefiere UNPROCESSED con respaldo MIC (nunca VOICE_COMMUNICATION ni Bluetooth HFP/SCO).
 * - Prefiere micrófono integrado (TYPE_BUILTIN_MIC) preservando salida Bluetooth A2DP.
 * - Ejecuta una sola pasada STFT + landmarks + matching por ventana de 6 s (paso 3 s).
 * - Detecta desconexión de auriculares para evitar retroalimentación acústica altavoz->micrófono.
 */
class AcousticCapturePipeline(
    private val context: Context,
    private val matcher: FingerprintMatcher,
    private val onUpdate: (CaptureUpdate) -> Unit,
    private val onError: (String) -> Unit,
    private val onHeadphonesDisconnected: () -> Unit = {},
) {
    private val audioManager = context.applicationContext.getSystemService(Context.AUDIO_SERVICE) as AudioManager
    private val mainHandler = Handler(Looper.getMainLooper())
    val stateMachine = AcousticSyncStateMachine(matcher)

    private fun postToMain(block: () -> Unit) {
        if (Looper.myLooper() == Looper.getMainLooper()) {
            block()
        } else {
            mainHandler.post(block)
        }
    }
    private val ringBuffer = PcmCircularBuffer()
    private val processingGate = WindowProcessingGate()

    private var audioRecord: AudioRecord? = null
    private var captureJob: Job? = null
    private var deviceCallback: AudioDeviceCallback? = null
    private var activeSourceLabel: String = "Sin iniciar"
    private var activeBufferBytes: Int = 0
    private var hadHeadphonesConnected: Boolean = false

    @Volatile
    var isCapturing: Boolean = false
        private set

    fun inspectRoutingSnapshot(): AudioRoutingSnapshot {
        val routedIn = runCatching { audioRecord?.routedDevice }.getOrNull()
        val inputLabel = routedIn?.let { formatDeviceInfo(it) } ?: "Micrófono inactivo"
        val isBuiltInMic = routedIn?.type == AudioDeviceInfo.TYPE_BUILTIN_MIC

        val outputs = runCatching { audioManager.getDevices(AudioManager.GET_DEVICES_OUTPUTS) }.getOrDefault(emptyArray())
        val a2dp = outputs.firstOrNull {
            it.type == AudioDeviceInfo.TYPE_BLUETOOTH_A2DP || it.type == AudioDeviceInfo.TYPE_BLE_HEADSET
        }
        val wired = outputs.firstOrNull {
            it.type == AudioDeviceInfo.TYPE_WIRED_HEADSET ||
                it.type == AudioDeviceInfo.TYPE_WIRED_HEADPHONES ||
                it.type == AudioDeviceInfo.TYPE_USB_HEADSET
        }
        val speaker = outputs.firstOrNull { it.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER }
        val activeOut = a2dp ?: wired ?: speaker
        return AudioRoutingSnapshot(
            selectedSourceLabel = activeSourceLabel,
            effectiveInputDevice = inputLabel,
            effectiveOutputDevice = activeOut?.let { formatDeviceInfo(it) } ?: "Desconocido",
            isBuiltInMicEffective = isBuiltInMic,
            isBluetoothA2dpActive = a2dp != null,
            hasHeadphonesConnected = (a2dp != null || wired != null),
            bufferSizeBytes = activeBufferBytes,
        )
    }

    @SuppressLint("MissingPermission")
    fun start(scope: CoroutineScope): Boolean {
        if (isCapturing) return true
        ringBuffer.clear()
        processingGate.reset()
        stateMachine.reset()

        val minBuf = AudioRecord.getMinBufferSize(
            AcousticConstants.SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        )
        if (minBuf <= 0) {
            onError("El dispositivo no admite captura a 8,000 Hz mono PCM 16-bit (código $minBuf).")
            return false
        }
        val bufBytes = maxOf(minBuf * 2, 8192)
        activeBufferBytes = bufBytes

        val supportsUnprocessed = audioManager.getProperty(AudioManager.PROPERTY_SUPPORT_AUDIO_SOURCE_UNPROCESSED) == "true"
        val (rec, srcLabel) = try {
            if (supportsUnprocessed) {
                val cand = buildAudioRecord(MediaRecorder.AudioSource.UNPROCESSED, bufBytes)
                if (cand.state == AudioRecord.STATE_INITIALIZED) {
                    cand to "UNPROCESSED (8 kHz mono PCM16)"
                } else {
                    cand.release()
                    val fb = buildAudioRecord(MediaRecorder.AudioSource.MIC, bufBytes)
                    fb to "MIC (respaldo 8 kHz mono PCM16)"
                }
            } else {
                val fb = buildAudioRecord(MediaRecorder.AudioSource.MIC, bufBytes)
                fb to "MIC (8 kHz mono PCM16)"
            }
        } catch (_: SecurityException) {
            onError("Permiso de micrófono denegado o revocado.")
            return false
        } catch (t: Throwable) {
            onError("No se pudo inicializar el micrófono: ${t.message}")
            return false
        }

        if (rec.state != AudioRecord.STATE_INITIALIZED) {
            rec.release()
            onError("El micrófono está ocupado o no pudo inicializarse.")
            return false
        }

        val builtInMic = audioManager.getDevices(AudioManager.GET_DEVICES_INPUTS)
            .firstOrNull { it.type == AudioDeviceInfo.TYPE_BUILTIN_MIC }
        if (builtInMic != null) {
            runCatching { rec.preferredDevice = builtInMic }
        }

        audioRecord = rec
        activeSourceLabel = srcLabel
        hadHeadphonesConnected = inspectRoutingSnapshot().hasHeadphonesConnected
        registerDeviceCallback()

        try {
            rec.startRecording()
        } catch (t: Throwable) {
            stop()
            onError("No se pudo iniciar la captura de micrófono: ${t.message}")
            return false
        }

        isCapturing = true
        captureJob = scope.launch(Dispatchers.Default) {
            val readShortBuf = ShortArray(2048)
            val reusableFloatChunk = FloatArray(2048)
            var lastStepSec = 0.0
            try {
                while (isActive && isCapturing) {
                    val readCount = rec.read(readShortBuf, 0, readShortBuf.size)
                    if (readCount < 0) {
                        val readErr = AudioRecordErrorClassifier.describeReadError(readCount)
                        postToMain { onError(readErr) }
                        break
                    }
                    if (readCount == 0) continue

                    val converted = Pcm16Converter.shortToFloatInto(readShortBuf, readCount, reusableFloatChunk)
                    val readyWindows = ringBuffer.appendAndCollectWindows(reusableFloatChunk, converted)
                    for (win in readyWindows) {
                        if (!processingGate.tryAcquire()) {
                            win.fill(0f)
                            continue
                        }
                        try {
                            val t0 = System.nanoTime()
                            val (rawMatch, outcome) = stateMachine.processAcousticWindow(
                                samples = win,
                                windowDurationSec = AcousticConstants.WINDOW_DURATION_SEC,
                                stepElapsedSec = lastStepSec,
                            )
                            lastStepSec = AcousticConstants.STEP_DURATION_SEC
                            val totalMs = (System.nanoTime() - t0) / 1e6
                            val update = CaptureUpdate(
                                outcome = outcome,
                                confidence = rawMatch.confidence,
                                routing = inspectRoutingSnapshot(),
                                timings = StageTimingsMs(
                                    totalWindowMs = totalMs,
                                    droppedWindows = processingGate.droppedCount,
                                ),
                            )
                            // Entregar siempre los resultados al hilo principal para no tocar Player/Compose desde DefaultDispatcher
                            postToMain {
                                if (!isCapturing) return@postToMain
                                try {
                                    onUpdate(update)
                                } catch (cbErr: Throwable) {
                                    stop()
                                    onError("Error al sincronizar reproducción: ${cbErr.message ?: cbErr.javaClass.simpleName}")
                                }
                            }
                        } finally {
                            // Borrar ventana temporal inmediatamente tras extraer huellas
                            win.fill(0f)
                            processingGate.release()
                        }
                    }
                }
            } catch (_: CancellationException) {
                // Cancelación ordenada
            } catch (t: Throwable) {
                val msg = "Interrupción en la captura de micrófono: ${t.message ?: t.javaClass.simpleName}"
                postToMain { onError(msg) }
            } finally {
                readShortBuf.fill(0)
                reusableFloatChunk.fill(0f)
                cleanupInternal()
            }
        }
        return true
    }

    fun stop() {
        isCapturing = false
        captureJob?.cancel()
        captureJob = null
        cleanupInternal()
    }

    private fun cleanupInternal() {
        isCapturing = false
        unregisterDeviceCallback()
        audioRecord?.let { rec ->
            runCatching {
                if (rec.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                    rec.stop()
                }
            }
            runCatching { rec.release() }
        }
        audioRecord = null
        ringBuffer.clear()
        processingGate.reset()
    }

    @SuppressLint("MissingPermission")
    private fun buildAudioRecord(audioSource: Int, bufferBytes: Int): AudioRecord =
        AudioRecord.Builder()
            .setAudioSource(audioSource)
            .setAudioFormat(
                AudioFormat.Builder()
                    .setSampleRate(AcousticConstants.SAMPLE_RATE)
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setChannelMask(AudioFormat.CHANNEL_IN_MONO)
                    .build()
            )
            .setBufferSizeInBytes(bufferBytes)
            .build()

    private fun registerDeviceCallback() {
        unregisterDeviceCallback()
        val cb = object : AudioDeviceCallback() {
            override fun onAudioDevicesAdded(addedDevices: Array<out AudioDeviceInfo>?) {
                hadHeadphonesConnected = inspectRoutingSnapshot().hasHeadphonesConnected
            }

            override fun onAudioDevicesRemoved(removedDevices: Array<out AudioDeviceInfo>?) {
                val stillConnected = inspectRoutingSnapshot().hasHeadphonesConnected
                if (hadHeadphonesConnected && !stillConnected) {
                    onHeadphonesDisconnected()
                }
                hadHeadphonesConnected = stillConnected
            }
        }
        deviceCallback = cb
        runCatching { audioManager.registerAudioDeviceCallback(cb, mainHandler) }
    }

    private fun unregisterDeviceCallback() {
        deviceCallback?.let { cb ->
            runCatching { audioManager.unregisterAudioDeviceCallback(cb) }
        }
        deviceCallback = null
    }

    private fun formatDeviceInfo(info: AudioDeviceInfo): String {
        val typeName = when (info.type) {
            AudioDeviceInfo.TYPE_BUILTIN_MIC -> "Micrófono integrado"
            AudioDeviceInfo.TYPE_BLUETOOTH_A2DP -> "Bluetooth A2DP"
            AudioDeviceInfo.TYPE_BLE_HEADSET -> "Bluetooth LE Audio"
            AudioDeviceInfo.TYPE_BLUETOOTH_SCO -> "Bluetooth SCO"
            AudioDeviceInfo.TYPE_WIRED_HEADSET -> "Auriculares con cable"
            AudioDeviceInfo.TYPE_WIRED_HEADPHONES -> "Audífonos con cable"
            AudioDeviceInfo.TYPE_USB_HEADSET -> "Auriculares USB"
            AudioDeviceInfo.TYPE_BUILTIN_SPEAKER -> "Altavoz integrado"
            else -> "Dispositivo (${info.type})"
        }
        val prod = info.productName?.toString()?.trim().orEmpty()
        return if (prod.isNotEmpty()) "$typeName ($prod)" else typeName
    }
}
