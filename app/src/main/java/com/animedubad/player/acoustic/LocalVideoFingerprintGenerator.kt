package com.animedubad.player.acoustic

import android.content.Context
import android.media.MediaCodec
import android.media.MediaExtractor
import android.media.MediaFormat
import android.net.Uri
import kotlin.math.floor
import kotlin.math.min

/**
 * Resultado tipado de la generación de huella acústica desde un video local.
 */
sealed class FingerprintGenerationResult {
    data class Success(
        val fingerprint: ReferenceFingerprint,
        val srafBytes: ByteArray,
        val processedDurationSec: Double,
        val truncatedToSrafV1Limit: Boolean,
    ) : FingerprintGenerationResult()

    data class Failure(
        val code: String,
        val reasonEs: String,
    ) : FingerprintGenerationResult()

    object Cancelled : FingerprintGenerationResult()
}

/**
 * Constructor por bloques (streaming) de huellas acústicas compatible 100 % con
 * [AcousticConstants], [SpectralAnalyzer] y [LandmarkDetector] (Fases 16A/16B/16C).
 *
 * Nunca carga el audio completo de una película en memoria RAM:
 * - Recibe buffers PCM pequeños del decodificador, los convierte a mono 8 kHz y los procesa
 *   en bloques acotados (~30 s, < 1 MB) con solapamiento exacto para no perder pares de picos
 *   en los bordes de bloque.
 * - Respeta el límite de índices de trama de SRAF v1 (uint16 = 65 535 tramas ≈ 34.95 min).
 */
class StreamingFingerprintBuilder(
    private val blockSamples: Int = DEFAULT_BLOCK_SAMPLES,
) {
    companion object {
        const val DEFAULT_BLOCK_SAMPLES = 240_000 // 30 s @ 8 kHz (~960 KB en FloatArray)
        const val OVERLAP_FRAMES = AcousticConstants.MAX_DT_FRAMES + 4 // 49 tramas
        const val OVERLAP_SAMPLES = OVERLAP_FRAMES * AcousticConstants.HOP_SIZE + AcousticConstants.FFT_SIZE
        const val MAX_SRAF_V1_FRAME_IDX = 65_535
        const val MAX_SRAF_V1_SAMPLES = MAX_SRAF_V1_FRAME_IDX * AcousticConstants.HOP_SIZE + AcousticConstants.FFT_SIZE
    }

    private var resampleCarryPos: Double = 0.0
    private val pending8k = FloatArray(blockSamples + OVERLAP_SAMPLES + 8192)
    private var pendingLen: Int = 0
    private var globalSampleOffset: Long = 0L
    private var totalInput8kSamples: Long = 0L
    private var nextEmitFrameIdx: Int = 0
    private var truncatedAtLimit: Boolean = false
    private val landmarks = ArrayList<Landmark>(8192)

    val processedDurationSec: Double
        get() = totalInput8kSamples.toDouble() / AcousticConstants.SAMPLE_RATE.toDouble()

    val isTruncatedToSrafV1Limit: Boolean
        get() = truncatedAtLimit

    /**
     * Ingiere un bloque de muestras PCM float mono ya a 8 kHz.
     */
    fun appendMono8k(samples: FloatArray, count: Int = samples.size) {
        if (count <= 0 || truncatedAtLimit) return
        var idx = 0
        while (idx < count && !truncatedAtLimit) {
            val remainingBeforeLimit = (MAX_SRAF_V1_SAMPLES.toLong() - totalInput8kSamples).toInt()
            if (remainingBeforeLimit <= 0) {
                truncatedAtLimit = true
                break
            }
            val space = pending8k.size - pendingLen
            val take = min(min(count - idx, space), remainingBeforeLimit)
            System.arraycopy(samples, idx, pending8k, pendingLen, take)
            pendingLen += take
            totalInput8kSamples += take.toLong()
            idx += take

            if (pendingLen >= blockSamples + OVERLAP_SAMPLES) {
                processPendingBlock(isFinal = false)
            }
        }
    }

    /**
     * Ingiere un buffer PCM16 intercalado (mono o multicanal) a cualquier tasa de muestreo
     * (44.1 kHz, 48 kHz, etc.), haciendo downmix a mono y remuestreo lineal a 8 kHz al vuelo.
     */
    fun appendPcm16Interleaved(
        pcm16: ShortArray,
        sampleCount: Int,
        sourceSampleRate: Int,
        channelCount: Int,
    ) {
        if (sampleCount <= 0 || sourceSampleRate <= 0 || channelCount <= 0 || truncatedAtLimit) return
        val frames = sampleCount / channelCount
        if (frames <= 0) return

        val mono = FloatArray(frames)
        val invScale = 1.0f / (32768.0f * channelCount.toFloat())
        for (f in 0 until frames) {
            var sum = 0f
            val base = f * channelCount
            for (c in 0 until channelCount) {
                sum += pcm16[base + c].toFloat()
            }
            mono[f] = sum * invScale
        }

        if (sourceSampleRate == AcousticConstants.SAMPLE_RATE) {
            appendMono8k(mono, frames)
            return
        }

        val step = sourceSampleRate.toDouble() / AcousticConstants.SAMPLE_RATE.toDouble()
        val estOut = ((frames - resampleCarryPos) / step).toInt().coerceAtLeast(0) + 2
        val out = FloatArray(estOut)
        var outIdx = 0
        var pos = resampleCarryPos
        while (pos < frames - 1.0 && outIdx < out.size) {
            val i0 = floor(pos).toInt()
            val frac = (pos - i0).toFloat()
            val s0 = mono[i0]
            val s1 = mono[i0 + 1]
            out[outIdx++] = s0 + (s1 - s0) * frac
            pos += step
        }
        resampleCarryPos = (pos - frames).coerceAtLeast(0.0)
        if (outIdx > 0) {
            appendMono8k(out, outIdx)
        }
    }

    private fun processPendingBlock(isFinal: Boolean) {
        if (pendingLen < AcousticConstants.FFT_SIZE) return
        val slice = pending8k.copyOf(pendingLen)
        val norm = AudioPreprocessor.normalizeForPeakExtraction(slice)
        val baseFrame = (globalSampleOffset / AcousticConstants.HOP_SIZE).toInt()
        val totalFramesInSlice = 1 + (pendingLen - AcousticConstants.FFT_SIZE) / AcousticConstants.HOP_SIZE

        // En bloques intermedios dejamos un margen final de OVERLAP_FRAMES para que esos picos
        // encuentren sus parejas t2 en el siguiente bloque sin pérdida de bordes.
        val emitUntilGlobalFrame = if (isFinal) {
            baseFrame + totalFramesInSlice
        } else {
            (baseFrame + totalFramesInSlice - OVERLAP_FRAMES).coerceAtLeast(nextEmitFrameIdx)
        }

        if (norm != null) {
            val spec = SpectralAnalyzer.computeLogSpectrogram(norm)
            val peaks = LandmarkDetector.extractConstellationPeaks(spec)
            val localLandmarks = LandmarkDetector.generateLandmarks(peaks)
            for (lm in localLandmarks) {
                val globalFrame = baseFrame + lm.frameIdx
                if (globalFrame in nextEmitFrameIdx until emitUntilGlobalFrame &&
                    globalFrame <= MAX_SRAF_V1_FRAME_IDX
                ) {
                    landmarks.add(Landmark(lm.hash, globalFrame))
                }
            }
        }
        nextEmitFrameIdx = emitUntilGlobalFrame

        if (!isFinal) {
            // Desplazar en múltiplos exactos de HOP_SIZE para mantener alineación de tramas STFT
            val keepSamples = ((OVERLAP_SAMPLES / AcousticConstants.HOP_SIZE) * AcousticConstants.HOP_SIZE)
                .coerceAtMost(pendingLen)
            val dropSamples = ((pendingLen - keepSamples) / AcousticConstants.HOP_SIZE) * AcousticConstants.HOP_SIZE
            if (dropSamples > 0) {
                val remaining = pendingLen - dropSamples
                System.arraycopy(pending8k, dropSamples, pending8k, 0, remaining)
                pendingLen = remaining
                globalSampleOffset += dropSamples.toLong()
            }
        } else {
            pendingLen = 0
        }
    }

    /**
     * Finaliza el último bloque pendiente y construye el [ReferenceFingerprint] definitivo.
     */
    fun finish(metadata: ReferenceMetadata): ReferenceFingerprint {
        if (pendingLen >= AcousticConstants.FFT_SIZE) {
            processPendingBlock(isFinal = true)
        }
        val finalDuration = if (metadata.durationSec > 0.0) metadata.durationSec else processedDurationSec
        return ReferenceFingerprint(
            metadata = metadata.copy(
                durationSec = finalDuration,
                algoVersion = AcousticConstants.ALGO_VERSION,
            ),
            landmarks = landmarks.toList(),
        )
    }
}

/**
 * Extractor y generador de huellas acústicas .sraf desde un archivo de video local Android (Uri SAF)
 * mediante MediaExtractor + MediaCodec en bloques acotados (sin cargar el video en RAM).
 */
object LocalVideoFingerprintGenerator {

    fun buildDeterministicReferenceId(
        contentId: String,
        edition: String,
        partialSha256: String?,
    ): String {
        val cleanContent = contentId.trim().replace(Regex("[^A-Za-z0-9_-]"), "_").ifBlank { "local" }
        val cleanEdition = edition.trim().lowercase().replace(Regex("[^a-z0-9]+"), "_").trim('_').ifBlank { "std" }
        val hashSuffix = partialSha256?.trim()?.take(10)?.lowercase().orEmpty()
        return if (hashSuffix.isNotBlank()) {
            "ref_${cleanContent}_${cleanEdition}_$hashSuffix"
        } else {
            "ref_${cleanContent}_$cleanEdition"
        }
    }

    fun generateFromUri(
        context: Context,
        videoUri: Uri,
        metadata: ReferenceMetadata,
        isCancelled: () -> Boolean = { false },
        onProgress: (Float) -> Unit = {},
    ): FingerprintGenerationResult {
        val extractor = MediaExtractor()
        var codec: MediaCodec? = null
        try {
            try {
                extractor.setDataSource(context, videoUri, null)
            } catch (t: Throwable) {
                return FingerprintGenerationResult.Failure(
                    code = "read_error",
                    reasonEs = "No se pudo abrir el video local para generar la huella acústica: ${t.message}",
                )
            }

            var audioTrackIdx = -1
            var audioFormat: MediaFormat? = null
            for (i in 0 until extractor.trackCount) {
                val fmt = extractor.getTrackFormat(i)
                val mime = fmt.getString(MediaFormat.KEY_MIME).orEmpty()
                if (mime.startsWith("audio/")) {
                    audioTrackIdx = i
                    audioFormat = fmt
                    break
                }
            }
            if (audioTrackIdx < 0 || audioFormat == null) {
                return FingerprintGenerationResult.Failure(
                    code = "no_audio_track",
                    reasonEs = "El archivo seleccionado no contiene una pista de audio compatible.",
                )
            }

            val mime = audioFormat.getString(MediaFormat.KEY_MIME).orEmpty()
            var sampleRate = if (audioFormat.containsKey(MediaFormat.KEY_SAMPLE_RATE)) {
                audioFormat.getInteger(MediaFormat.KEY_SAMPLE_RATE)
            } else {
                44_100
            }
            var channelCount = if (audioFormat.containsKey(MediaFormat.KEY_CHANNEL_COUNT)) {
                audioFormat.getInteger(MediaFormat.KEY_CHANNEL_COUNT)
            } else {
                2
            }
            val durationUs = if (audioFormat.containsKey(MediaFormat.KEY_DURATION)) {
                audioFormat.getLong(MediaFormat.KEY_DURATION)
            } else {
                (metadata.durationSec * 1_000_000.0).toLong().coerceAtLeast(0L)
            }

            extractor.selectTrack(audioTrackIdx)
            codec = try {
                MediaCodec.createDecoderByType(mime).apply {
                    configure(audioFormat, null, null, 0)
                    start()
                }
            } catch (t: Throwable) {
                return FingerprintGenerationResult.Failure(
                    code = "unsupported_codec",
                    reasonEs = "Códec de audio no soportado ($mime) para generar la huella acústica.",
                )
            }

            val builder = StreamingFingerprintBuilder()
            val bufferInfo = MediaCodec.BufferInfo()
            var inputDone = false
            var outputDone = false
            var lastProgress = -1f
            val pcmScratch = ShortArray(65_536)

            while (!outputDone) {
                if (isCancelled()) {
                    return FingerprintGenerationResult.Cancelled
                }

                if (!inputDone) {
                    val inIdx = codec.dequeueInputBuffer(10_000L)
                    if (inIdx >= 0) {
                        val inBuf = codec.getInputBuffer(inIdx)
                        if (inBuf != null) {
                            val readSize = extractor.readSampleData(inBuf, 0)
                            if (readSize < 0) {
                                codec.queueInputBuffer(inIdx, 0, 0, 0L, MediaCodec.BUFFER_FLAG_END_OF_STREAM)
                                inputDone = true
                            } else {
                                val ptsUs = extractor.sampleTime.coerceAtLeast(0L)
                                codec.queueInputBuffer(inIdx, 0, readSize, ptsUs, 0)
                                extractor.advance()
                            }
                        }
                    }
                }

                val outIdx = codec.dequeueOutputBuffer(bufferInfo, 10_000L)
                when {
                    outIdx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> {
                        val outFmt = codec.outputFormat
                        if (outFmt.containsKey(MediaFormat.KEY_SAMPLE_RATE)) {
                            sampleRate = outFmt.getInteger(MediaFormat.KEY_SAMPLE_RATE)
                        }
                        if (outFmt.containsKey(MediaFormat.KEY_CHANNEL_COUNT)) {
                            channelCount = outFmt.getInteger(MediaFormat.KEY_CHANNEL_COUNT)
                        }
                    }
                    outIdx >= 0 -> {
                        val outBuf = codec.getOutputBuffer(outIdx)
                        if (outBuf != null && bufferInfo.size > 0) {
                            outBuf.position(bufferInfo.offset)
                            outBuf.limit(bufferInfo.offset + bufferInfo.size)
                            val shortCount = bufferInfo.size / 2
                            val bufShorts = if (shortCount <= pcmScratch.size) pcmScratch else ShortArray(shortCount)
                            outBuf.asShortBuffer().get(bufShorts, 0, shortCount)
                            builder.appendPcm16Interleaved(
                                pcm16 = bufShorts,
                                sampleCount = shortCount,
                                sourceSampleRate = sampleRate,
                                channelCount = channelCount,
                            )
                        }
                        codec.releaseOutputBuffer(outIdx, false)

                        if (durationUs > 0L) {
                            val frac = (bufferInfo.presentationTimeUs.toFloat() / durationUs.toFloat()).coerceIn(0f, 1f)
                            if (frac - lastProgress >= 0.05f) {
                                lastProgress = frac
                                onProgress(frac)
                            }
                        }

                        if ((bufferInfo.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM) != 0 ||
                            builder.isTruncatedToSrafV1Limit
                        ) {
                            outputDone = true
                        }
                    }
                }
            }

            if (isCancelled()) {
                return FingerprintGenerationResult.Cancelled
            }

            val fp = builder.finish(metadata)
            if (fp.landmarks.isEmpty()) {
                return FingerprintGenerationResult.Failure(
                    code = "empty_landmarks",
                    reasonEs = "El audio del video es silencioso o demasiado corto para generar una huella acústica válida.",
                )
            }
            val srafBytes = FingerprintEncoder.serializeBinary(fp)
            onProgress(1.0f)
            return FingerprintGenerationResult.Success(
                fingerprint = fp,
                srafBytes = srafBytes,
                processedDurationSec = builder.processedDurationSec,
                truncatedToSrafV1Limit = builder.isTruncatedToSrafV1Limit,
            )
        } catch (t: Throwable) {
            return FingerprintGenerationResult.Failure(
                code = "generation_error",
                reasonEs = "Error al generar huella acústica: ${t.message ?: t.javaClass.simpleName}",
            )
        } finally {
            runCatching { codec?.stop() }
            runCatching { codec?.release() }
            runCatching { extractor.release() }
        }
    }
}
