package com.animedubad.player.acoustic

import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.zip.Deflater
import java.util.zip.Inflater
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.exp
import kotlin.math.hypot
import kotlin.math.ln
import kotlin.math.min
import kotlin.math.round
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * Constantes y umbrales definitivos del motor de sincronización acústica de SonorAD.
 * Promovidos directamente de la implementación validada en Fases 16A, 16B y 16C (equivalencia 100 % Python/Kotlin).
 */
object AcousticConstants {
    const val ALGO_VERSION = "sonorad-constellation-v1"
    const val SAMPLE_RATE = 8000
    const val FFT_SIZE = 512
    const val HOP_SIZE = 256
    const val FRAME_DURATION_SEC = HOP_SIZE.toDouble() / SAMPLE_RATE.toDouble() // 0.032 s
    const val WINDOW_DURATION_SEC = 6.0
    const val STEP_DURATION_SEC = 3.0
    const val WINDOW_SAMPLES = 48_000
    const val STEP_SAMPLES = 24_000

    val FREQ_BANDS: Array<IntArray> = arrayOf(
        intArrayOf(12, 24),
        intArrayOf(24, 44),
        intArrayOf(44, 72),
        intArrayOf(72, 112),
        intArrayOf(112, 168),
        intArrayOf(168, 240),
    )

    const val FANOUT = 5
    const val MIN_DT_FRAMES = 3
    const val MAX_DT_FRAMES = 45

    // Umbrales validados en Fases 16A/16B/16C
    const val SILENCE_RMS_THRESHOLD = 0.0015
    const val NOISE_FLATNESS_THRESHOLD = 0.88
    const val MIN_QUERY_LANDMARKS = 8
    const val MIN_ALIGNED_VOTES = 24
    const val UNKNOWN_VOTES_THRESHOLD = 16
    const val MIN_HIT_DENSITY = 0.035
    const val CONFIRMED_MIN_VOTES = 35
    const val CONFIRMED_MIN_MARGIN = 1.7
    const val PROBABLE_MIN_VOTES = 24
    const val PROBABLE_MIN_MARGIN = 1.25
    const val EDITION_TIE_RATIO = 0.80
    const val MAX_CONTINUOUS_DRIFT_SEC = 1.5
    const val SMOOTH_DRIFT_THRESHOLD_SEC = 0.35
    const val SMOOTH_DRIFT_ALPHA = 0.35
    const val HYSTERESIS_UNIDENTIFIED_WINDOWS = 2
}

data class ReferenceMetadata(
    val contentId: String,
    val title: String,
    val edition: String,
    val referenceId: String,
    val durationSec: Double,
    val season: Int? = null,
    val episode: Int? = null,
    val algoVersion: String = AcousticConstants.ALGO_VERSION,
)

data class Landmark(val hash: Int, val frameIdx: Int)
data class SpectralPeak(val frameIdx: Int, val freqBin: Int)
data class ReferenceFingerprint(val metadata: ReferenceMetadata, val landmarks: List<Landmark>)
data class SignalQuality(val rms: Double, val flatness: Double)

// =========================================================================
// 1. AudioPreprocessor
// =========================================================================
object AudioPreprocessor {
    fun stereoInterleavedToMono(stereo: FloatArray): FloatArray {
        val n = stereo.size / 2
        val mono = FloatArray(n)
        for (i in 0 until n) {
            mono[i] = (stereo[2 * i] + stereo[2 * i + 1]) * 0.5f
        }
        return mono
    }

    fun computeSignalQuality(samples: FloatArray): SignalQuality {
        if (samples.isEmpty()) return SignalQuality(0.0, 1.0)
        var sumSq = 0.0
        for (s in samples) {
            val d = s.toDouble()
            sumSq += d * d
        }
        val rms = sqrt(sumSq / samples.size.toDouble())
        if (rms < 1e-5) return SignalQuality(rms, 1.0)

        val n = min(AcousticConstants.FFT_SIZE, samples.size)
        val windowed = DoubleArray(n)
        val denom = if (n > 1) (n - 1).toDouble() else 1.0
        for (k in 0 until n) {
            val w = 0.5 - 0.5 * cos(2.0 * PI * k / denom)
            windowed[k] = samples[k].toDouble() * w
        }
        val mag = SpectralAnalyzer.rfftMagnitude(windowed)
        var sumLog = 0.0
        var sumVal = 0.0
        for (m in mag) {
            val v = m + 1e-9
            sumLog += ln(v)
            sumVal += v
        }
        val geom = exp(sumLog / mag.size.toDouble())
        val arith = sumVal / mag.size.toDouble()
        val flatness = if (arith > 0.0) geom / arith else 1.0
        return SignalQuality(rms, flatness)
    }

    fun normalizeForPeakExtraction(samples: FloatArray): FloatArray? {
        if (samples.size < AcousticConstants.FFT_SIZE) return null
        var sumSq = 0.0
        for (s in samples) {
            val d = s.toDouble()
            sumSq += d * d
        }
        val rms = sqrt(sumSq / samples.size.toDouble()).toFloat()
        if (rms < 1e-4f) return null
        val denom = rms + 1e-8f
        val out = FloatArray(samples.size)
        for (i in samples.indices) {
            out[i] = samples[i] / denom
        }
        return out
    }
}

// =========================================================================
// 2. SpectralAnalyzer (Radix-2 Cooley-Tukey FFT + exact DFT fallback)
// =========================================================================
object SpectralAnalyzer {
    private val HANN_512: FloatArray = FloatArray(AcousticConstants.FFT_SIZE) { k ->
        (0.5 - 0.5 * cos(2.0 * PI * k / (AcousticConstants.FFT_SIZE - 1).toDouble())).toFloat()
    }

    private val BIT_REV_512: IntArray = IntArray(512) { i ->
        var x = i
        var rev = 0
        for (b in 0 until 9) {
            rev = (rev shl 1) or (x and 1)
            x = x ushr 1
        }
        rev
    }

    fun rfftMagnitude(input: DoubleArray): DoubleArray {
        val n = input.size
        if (n == 512) {
            val re = DoubleArray(512)
            val im = DoubleArray(512)
            for (i in 0 until 512) {
                re[BIT_REV_512[i]] = input[i]
            }
            fft512InPlace(re, im)
            val out = DoubleArray(257)
            for (k in 0..256) {
                out[k] = hypot(re[k], im[k])
            }
            return out
        }
        val bins = n / 2 + 1
        val out = DoubleArray(bins)
        val twoPiOverN = 2.0 * PI / n.toDouble()
        for (k in 0 until bins) {
            var re = 0.0
            var im = 0.0
            for (t in 0 until n) {
                val angle = twoPiOverN * k * t
                re += input[t] * cos(angle)
                im -= input[t] * sin(angle)
            }
            out[k] = hypot(re, im)
        }
        return out
    }

    private fun fft512InPlace(re: DoubleArray, im: DoubleArray) {
        var len = 2
        while (len <= 512) {
            val half = len ushr 1
            val ang = -2.0 * PI / len.toDouble()
            val wLenRe = cos(ang)
            val wLenIm = sin(ang)
            var i = 0
            while (i < 512) {
                var wRe = 1.0
                var wIm = 0.0
                for (j in 0 until half) {
                    val uRe = re[i + j]
                    val uIm = im[i + j]
                    val vRe = re[i + j + half] * wRe - im[i + j + half] * wIm
                    val vIm = re[i + j + half] * wIm + im[i + j + half] * wRe
                    re[i + j] = uRe + vRe
                    im[i + j] = uIm + vIm
                    re[i + j + half] = uRe - vRe
                    im[i + j + half] = uIm - vIm
                    val nextWRe = wRe * wLenRe - wIm * wLenIm
                    wIm = wRe * wLenIm + wIm * wLenRe
                    wRe = nextWRe
                }
                i += len
            }
            len = len shl 1
        }
    }

    fun computeLogSpectrogram(normalizedSamples: FloatArray): Array<DoubleArray> {
        val numFrames = 1 + (normalizedSamples.size - AcousticConstants.FFT_SIZE) / AcousticConstants.HOP_SIZE
        if (numFrames <= 2) return emptyArray()
        val re = DoubleArray(512)
        val im = DoubleArray(512)
        return Array(numFrames) { fIdx ->
            val base = fIdx * AcousticConstants.HOP_SIZE
            for (k in 0 until 512) {
                re[BIT_REV_512[k]] = (normalizedSamples[base + k] * HANN_512[k]).toDouble()
                im[k] = 0.0
            }
            fft512InPlace(re, im)
            DoubleArray(257) { bin ->
                ln(1.0 + hypot(re[bin], im[bin]))
            }
        }
    }
}

// =========================================================================
// 3. LandmarkDetector
// =========================================================================
object LandmarkDetector {
    fun extractConstellationPeaks(logMag: Array<DoubleArray>): List<SpectralPeak> {
        val numFrames = logMag.size
        if (numFrames <= 2) return emptyList()
        val peaks = ArrayList<SpectralPeak>(numFrames * 3)
        val bandSpan = 240 - 12

        for (fIdx in 1 until numFrames - 1) {
            val row = logMag[fIdx]
            val prevRow = logMag[fIdx - 1]
            val nextRow = logMag[fIdx + 1]

            var sum = 0.0
            for (b in 12 until 240) sum += row[b]
            val mean = sum / bandSpan.toDouble()
            var sumSqDiff = 0.0
            for (b in 12 until 240) {
                val d = row[b] - mean
                sumSqDiff += d * d
            }
            val std = sqrt(sumSqDiff / bandSpan.toDouble())
            val frameFloor = mean + 0.65 * std

            for (band in AcousticConstants.FREQ_BANDS) {
                val bLo = band[0]
                val bHi = band[1]
                var peakBin = bLo
                var maxVal = row[bLo]
                for (b in (bLo + 1) until bHi) {
                    if (row[b] > maxVal) {
                        maxVal = row[b]
                        peakBin = b
                    }
                }
                if (maxVal < frameFloor) continue
                if (maxVal >= prevRow[peakBin] &&
                    maxVal >= nextRow[peakBin] &&
                    maxVal >= row[peakBin - 1] &&
                    maxVal >= row[peakBin + 1]
                ) {
                    peaks.add(SpectralPeak(fIdx, peakBin))
                }
            }
        }
        return peaks
    }

    fun generateLandmarks(peaks: List<SpectralPeak>): List<Landmark> {
        if (peaks.size < 2) return emptyList()
        val landmarks = ArrayList<Landmark>(peaks.size * AcousticConstants.FANOUT)
        val n = peaks.size
        for (i in 0 until n) {
            val (t1, f1) = peaks[i]
            var paired = 0
            for (j in (i + 1) until n) {
                val (t2, f2) = peaks[j]
                val dt = t2 - t1
                if (dt < AcousticConstants.MIN_DT_FRAMES) continue
                if (dt > AcousticConstants.MAX_DT_FRAMES) break
                val h = ((f1 and 0xFF) shl 14) or ((f2 and 0xFF) shl 6) or (dt and 0x3F)
                landmarks.add(Landmark(h, t1))
                paired++
                if (paired >= AcousticConstants.FANOUT) break
            }
        }
        return landmarks
    }

    fun generateLandmarksFromSamples(samples: FloatArray): List<Landmark> {
        val norm = AudioPreprocessor.normalizeForPeakExtraction(samples) ?: return emptyList()
        val spec = SpectralAnalyzer.computeLogSpectrogram(norm)
        val peaks = extractConstellationPeaks(spec)
        return generateLandmarks(peaks)
    }
}

// =========================================================================
// 4. FingerprintEncoder (.sraf binary + zlib, 100 % compatible con Fase 16A/16B/16C)
// =========================================================================
object FingerprintEncoder {
    private fun escapeJson(s: String): String =
        s.replace("\\", "\\\\").replace("\"", "\\\"")

    private fun metadataToJson(m: ReferenceMetadata): String {
        val seasonStr = m.season?.toString() ?: "null"
        val episodeStr = m.episode?.toString() ?: "null"
        return """{"content_id":"${escapeJson(m.contentId)}","title":"${escapeJson(m.title)}","edition":"${escapeJson(m.edition)}","reference_id":"${escapeJson(m.referenceId)}","duration_sec":${m.durationSec},"season":$seasonStr,"episode":$episodeStr,"algo_version":"${escapeJson(m.algoVersion)}"}"""
    }

    private fun parseSimpleMetaJson(json: String): ReferenceMetadata {
        fun strField(key: String): String {
            val r = Regex(""""$key"\s*:\s*"((?:[^"\\]|\\.)*)"""")
            return r.find(json)?.groupValues?.get(1)?.replace("\\\"", "\"")?.replace("\\\\", "\\") ?: ""
        }
        fun numField(key: String): Double {
            val r = Regex(""""$key"\s*:\s*(-?\d+(?:\.\d+)?)""")
            return r.find(json)?.groupValues?.get(1)?.toDoubleOrNull() ?: 0.0
        }
        fun intOrNull(key: String): Int? {
            val r = Regex(""""$key"\s*:\s*(\d+)""")
            return r.find(json)?.groupValues?.get(1)?.toIntOrNull()
        }
        return ReferenceMetadata(
            contentId = strField("content_id"),
            title = strField("title"),
            edition = strField("edition"),
            referenceId = strField("reference_id"),
            durationSec = numField("duration_sec"),
            season = intOrNull("season"),
            episode = intOrNull("episode"),
            algoVersion = strField("algo_version").ifBlank { AcousticConstants.ALGO_VERSION },
        )
    }

    fun serializeBinary(fp: ReferenceFingerprint): ByteArray {
        val metaBytes = metadataToJson(fp.metadata).toByteArray(Charsets.UTF_8)
        val rawSize = 4 + 2 + 4 + metaBytes.size + 4 + fp.landmarks.size * 6
        val bb = ByteBuffer.allocate(rawSize).order(ByteOrder.LITTLE_ENDIAN)
        bb.put('S'.code.toByte()).put('R'.code.toByte()).put('A'.code.toByte()).put('F'.code.toByte())
        bb.putShort(1)
        bb.putInt(metaBytes.size)
        bb.put(metaBytes)
        bb.putInt(fp.landmarks.size)
        for (lm in fp.landmarks) {
            bb.putInt(lm.hash)
            bb.putShort(lm.frameIdx.coerceIn(0, 65535).toShort())
        }
        val raw = bb.array()
        val deflater = Deflater(6)
        deflater.setInput(raw)
        deflater.finish()
        val out = ByteArrayOutputStream(raw.size / 2)
        val buf = ByteArray(8192)
        while (!deflater.finished()) {
            val count = deflater.deflate(buf)
            out.write(buf, 0, count)
        }
        deflater.end()
        return out.toByteArray()
    }

    fun deserializeBinary(blob: ByteArray): ReferenceFingerprint {
        require(blob.isNotEmpty()) { "El archivo .sraf está vacío." }
        val inflater = Inflater()
        val raw = try {
            inflater.setInput(blob)
            val out = ByteArrayOutputStream((blob.size * 3).coerceAtLeast(1024))
            val buf = ByteArray(8192)
            while (!inflater.finished()) {
                val count = inflater.inflate(buf)
                if (count == 0 && (inflater.needsInput() || inflater.needsDictionary())) break
                out.write(buf, 0, count)
            }
            out.toByteArray()
        } catch (t: Throwable) {
            throw IllegalArgumentException("El archivo .sraf está dañado o no se pudo descomprimir.", t)
        } finally {
            inflater.end()
        }

        require(
            raw.size >= 14 &&
                raw[0] == 'S'.code.toByte() &&
                raw[1] == 'R'.code.toByte() &&
                raw[2] == 'A'.code.toByte() &&
                raw[3] == 'F'.code.toByte()
        ) {
            "Cabecera binaria SRAF inválida."
        }
        val bb = ByteBuffer.wrap(raw).order(ByteOrder.LITTLE_ENDIAN)
        bb.position(4)
        val formatVersion = bb.short.toInt()
        require(formatVersion == 1) { "Versión de formato SRAF no soportada: $formatVersion." }

        val metaLen = bb.int
        require(metaLen in 2..(raw.size - 14)) { "Longitud de metadatos SRAF inválida." }
        val metaBytes = ByteArray(metaLen)
        bb.get(metaBytes)
        val meta = parseSimpleMetaJson(String(metaBytes, Charsets.UTF_8))
        val count = bb.int
        require(count >= 0 && bb.remaining() >= count * 6) { "Tabla de landmarks SRAF truncada o corrupta." }

        val landmarks = ArrayList<Landmark>(count)
        for (i in 0 until count) {
            val h = bb.int
            val t = bb.short.toInt() and 0xFFFF
            landmarks.add(Landmark(h, t))
        }
        return ReferenceFingerprint(meta, landmarks)
    }
}

// =========================================================================
// 5. FingerprintMatcher
// =========================================================================
enum class MatchConfidence(val wireValue: String) {
    CONFIRMED("coincidencia_confirmada"),
    PROBABLE("coincidencia_probable"),
    INSUFFICIENT("coincidencia_insuficiente"),
    UNKNOWN("contenido_desconocido"),
    TOO_NOISY("audio_demasiado_ruidoso"),
    NEEDS_EDITION_CONFIRMATION("requiere_confirmacion_edicion"),
}

data class MatchCandidate(
    val referenceId: String,
    val metadata: ReferenceMetadata,
    val alignedVotes: Int,
    val estimatedPosSec: Double,
    var confidenceRatio: Double = 0.0,
)

data class RecognitionResult(
    val confidence: MatchConfidence,
    val bestMatch: MatchCandidate?,
    val runnerUp: MatchCandidate?,
    val ambiguousEditions: List<MatchCandidate>,
    val reason: String,
    val queryLandmarks: Int,
    val signalQuality: SignalQuality = SignalQuality(0.0, 1.0),
)

class FingerprintMatcher {
    private val postings = HashMap<Int, LongArrayList>()
    private val refs = ArrayList<ReferenceMetadata>()
    private val refIdToIdx = HashMap<String, Int>()

    fun addReference(fp: ReferenceFingerprint) {
        val refIdx = refIdToIdx.getOrPut(fp.metadata.referenceId) {
            refs.add(fp.metadata)
            refs.size - 1
        }
        val packedHigh = refIdx.toLong() shl 32
        for (lm in fp.landmarks) {
            val list = postings.getOrPut(lm.hash) { LongArrayList() }
            list.add(packedHigh or (lm.frameIdx.toLong() and 0xFFFFFFFFL))
        }
    }

    fun loadedReferences(): List<ReferenceMetadata> = refs.toList()
    val referenceCount: Int get() = refs.size
    val uniqueHashes: Int get() = postings.size

    fun matchWindow(
        samples: FloatArray,
        windowDurationSec: Double = AcousticConstants.WINDOW_DURATION_SEC,
        preferredReferenceId: String? = null,
    ): RecognitionResult {
        val quality = AudioPreprocessor.computeSignalQuality(samples)
        if (quality.rms < AcousticConstants.SILENCE_RMS_THRESHOLD) {
            return RecognitionResult(
                confidence = MatchConfidence.INSUFFICIENT,
                bestMatch = null,
                runnerUp = null,
                ambiguousEditions = emptyList(),
                reason = "Señal de micrófono casi silenciosa; no se asume pausa automáticamente.",
                queryLandmarks = 0,
                signalQuality = quality,
            )
        }
        if (quality.flatness > AcousticConstants.NOISE_FLATNESS_THRESHOLD) {
            return RecognitionResult(
                confidence = MatchConfidence.TOO_NOISY,
                bestMatch = null,
                runnerUp = null,
                ambiguousEditions = emptyList(),
                reason = "Ruido ambiental excesivo sin picos espectrales distinguibles.",
                queryLandmarks = 0,
                signalQuality = quality,
            )
        }

        val qLandmarks = LandmarkDetector.generateLandmarksFromSamples(samples)
        if (qLandmarks.size < AcousticConstants.MIN_QUERY_LANDMARKS) {
            return RecognitionResult(
                confidence = MatchConfidence.INSUFFICIENT,
                bestMatch = null,
                runnerUp = null,
                ambiguousEditions = emptyList(),
                reason = "Insuficientes puntos acústicos en esta ventana.",
                queryLandmarks = qLandmarks.size,
                signalQuality = quality,
            )
        }

        val votesByRef = Array<HashMap<Int, Int>?>(refs.size) { null }
        for (lm in qLandmarks) {
            val list = postings[lm.hash] ?: continue
            for (k in 0 until list.size) {
                val packed = list.get(k)
                val refIdx = (packed ushr 32).toInt()
                val tRef = (packed and 0xFFFFFFFFL).toInt()
                val delta = tRef - lm.frameIdx
                val bucket = Math.floorDiv(delta, 2)
                val hist = votesByRef[refIdx] ?: HashMap<Int, Int>().also { votesByRef[refIdx] = it }
                hist[bucket] = (hist[bucket] ?: 0) + 1
            }
        }

        val candidates = ArrayList<MatchCandidate>()
        for (refIdx in votesByRef.indices) {
            val hist = votesByRef[refIdx] ?: continue
            if (hist.isEmpty()) continue
            var topBucket = 0
            var topVotes = -1
            for ((b, v) in hist) {
                if (v > topVotes) {
                    topVotes = v
                    topBucket = b
                }
            }
            val aligned = topVotes + (hist[topBucket - 1] ?: 0) + (hist[topBucket + 1] ?: 0)
            val startSec = maxOf(0.0, (topBucket * 2) * AcousticConstants.FRAME_DURATION_SEC)
            val estPosSec = round((startSec + windowDurationSec) * 100.0) / 100.0
            candidates.add(
                MatchCandidate(
                    referenceId = refs[refIdx].referenceId,
                    metadata = refs[refIdx],
                    alignedVotes = aligned,
                    estimatedPosSec = estPosSec,
                )
            )
        }

        if (candidates.isEmpty()) {
            return RecognitionResult(
                confidence = MatchConfidence.UNKNOWN,
                bestMatch = null,
                runnerUp = null,
                ambiguousEditions = emptyList(),
                reason = "Contenido desconocido: sin coincidencias en el índice.",
                queryLandmarks = qLandmarks.size,
                signalQuality = quality,
            )
        }

        candidates.sortByDescending { it.alignedVotes }
        val filtered = if (!preferredReferenceId.isNullOrBlank()) {
            val pref = candidates.firstOrNull { it.referenceId == preferredReferenceId }
            if (pref != null) listOf(pref) + candidates.filter { it.referenceId != preferredReferenceId } else candidates
        } else {
            candidates
        }

        val best = filtered[0]
        val runner = if (filtered.size > 1) filtered[1] else null
        val ratio = if (runner != null) best.alignedVotes.toDouble() / maxOf(1, runner.alignedVotes) else best.alignedVotes.toDouble()
        best.confidenceRatio = round(ratio * 100.0) / 100.0

        val hitDensity = best.alignedVotes.toDouble() / maxOf(1, qLandmarks.size)
        if (best.alignedVotes < AcousticConstants.MIN_ALIGNED_VOTES || hitDensity < AcousticConstants.MIN_HIT_DENSITY) {
            return RecognitionResult(
                confidence = if (best.alignedVotes < AcousticConstants.UNKNOWN_VOTES_THRESHOLD) MatchConfidence.UNKNOWN else MatchConfidence.INSUFFICIENT,
                bestMatch = best,
                runnerUp = runner,
                ambiguousEditions = emptyList(),
                reason = "Coincidencia insuficiente (${best.alignedVotes} landmarks, densidad ${"%.3f".format(hitDensity)}).",
                queryLandmarks = qLandmarks.size,
                signalQuality = quality,
            )
        }

        if (preferredReferenceId.isNullOrBlank()) {
            val sameContentTies = candidates.take(4).filter { c ->
                c.metadata.contentId == best.metadata.contentId &&
                    c.alignedVotes >= (best.alignedVotes * AcousticConstants.EDITION_TIE_RATIO).toInt()
            }
            if (sameContentTies.size > 1) {
                return RecognitionResult(
                    confidence = MatchConfidence.NEEDS_EDITION_CONFIRMATION,
                    bestMatch = best,
                    runnerUp = sameContentTies[1],
                    ambiguousEditions = sameContentTies,
                    reason = "Varias ediciones de la misma obra coinciden en este tramo.",
                    queryLandmarks = qLandmarks.size,
                    signalQuality = quality,
                )
            }
        }

        val effectiveMargin = if (!preferredReferenceId.isNullOrBlank() && best.referenceId == preferredReferenceId) {
            maxOf(ratio, AcousticConstants.CONFIRMED_MIN_MARGIN)
        } else {
            ratio
        }

        if (best.alignedVotes >= AcousticConstants.CONFIRMED_MIN_VOTES && effectiveMargin >= AcousticConstants.CONFIRMED_MIN_MARGIN) {
            return RecognitionResult(
                confidence = MatchConfidence.CONFIRMED,
                bestMatch = best,
                runnerUp = runner,
                ambiguousEditions = emptyList(),
                reason = "Coincidencia confirmada (${best.alignedVotes} landmarks, margen ${"%.2f".format(effectiveMargin)}x).",
                queryLandmarks = qLandmarks.size,
                signalQuality = quality,
            )
        }

        if (best.alignedVotes >= AcousticConstants.PROBABLE_MIN_VOTES && effectiveMargin >= AcousticConstants.PROBABLE_MIN_MARGIN) {
            return RecognitionResult(
                confidence = MatchConfidence.PROBABLE,
                bestMatch = best,
                runnerUp = runner,
                ambiguousEditions = emptyList(),
                reason = "Coincidencia probable (${best.alignedVotes} landmarks, margen ${"%.2f".format(effectiveMargin)}x).",
                queryLandmarks = qLandmarks.size,
                signalQuality = quality,
            )
        }

        return RecognitionResult(
            confidence = MatchConfidence.INSUFFICIENT,
            bestMatch = best,
            runnerUp = runner,
            ambiguousEditions = emptyList(),
            reason = "Margen insuficiente (${best.alignedVotes} landmarks, margen ${"%.2f".format(effectiveMargin)}x).",
            queryLandmarks = qLandmarks.size,
            signalQuality = quality,
        )
    }
}

private class LongArrayList(initialCapacity: Int = 4) {
    private var data = LongArray(initialCapacity)
    var size: Int = 0
        private set

    fun add(v: Long) {
        if (size == data.size) {
            data = data.copyOf(data.size * 2)
        }
        data[size++] = v
    }

    fun get(idx: Int): Long = data[idx]
}

// =========================================================================
// 6. AcousticSyncStateMachine (con histéresis para CONTENIDO_NO_IDENTIFICADO)
// =========================================================================
enum class AcousticSyncStatus(val wireValue: String) {
    INACTIVO("inactivo"),
    ESCUCHANDO("escuchando"),
    SINCRONIZADO("sincronizado"),
    SALTO_TEMPORAL("salto_temporal"),
    COINCIDENCIA_INSUFICIENTE("coincidencia_insuficiente"),
    SILENCIO_PROBABLE("silencio_probable"),
    CONTENIDO_NO_IDENTIFICADO("contenido_no_identificado"),
    EDICION_DIFERENTE("edicion_diferente"),
    ERROR_CAPTURA("error_captura"),
}

data class SyncTickOutcome(
    val status: AcousticSyncStatus,
    val activeReferenceId: String?,
    val activeMetadata: ReferenceMetadata?,
    val estimatedMovieSec: Double?,
    val driftSec: Double,
    val adNarrationAllowed: Boolean,
    val ambiguousEditions: List<MatchCandidate> = emptyList(),
    val recoveredFromUnidentified: Boolean = false,
    val recoveredFromInterruption: Boolean = false,
    val monotonicElapsedSecSinceAnchor: Double? = null,
    val note: String,
)

class AcousticSyncStateMachine(
    private val matcher: FingerprintMatcher,
    private val monotonicTimeMsProvider: () -> Long = { System.nanoTime() / 1_000_000L },
) {
    var status: AcousticSyncStatus = AcousticSyncStatus.ESCUCHANDO
        private set
    var lockedRefId: String? = null
        private set
    var lockedMetadata: ReferenceMetadata? = null
        private set
    var estimatedMovieSec: Double? = null
        private set
    var userSelectedReferenceId: String? = null
        private set
    var lastConfirmedMonotonicMs: Long? = null
        private set

    private var consecutiveSilentWindows: Int = 0
    private var consecutiveUnidentifiedWindows: Int = 0
    private var missedWindowsSinceAnchor: Int = 0
    private var pendingJumpPos: Double? = null
    private var pendingJumpRef: String? = null
    private var pendingJumpMeta: ReferenceMetadata? = null

    fun selectEdition(referenceId: String?) {
        userSelectedReferenceId = referenceId
        if (!referenceId.isNullOrBlank()) {
            lockedRefId = referenceId
            lockedMetadata = matcher.loadedReferences().firstOrNull { it.referenceId == referenceId }
            pendingJumpPos = null
            pendingJumpRef = null
            pendingJumpMeta = null
        }
    }

    fun reset() {
        status = AcousticSyncStatus.ESCUCHANDO
        lockedRefId = null
        lockedMetadata = null
        estimatedMovieSec = null
        lastConfirmedMonotonicMs = null
        consecutiveSilentWindows = 0
        consecutiveUnidentifiedWindows = 0
        missedWindowsSinceAnchor = 0
        pendingJumpPos = null
        pendingJumpRef = null
        pendingJumpMeta = null
    }

    /**
     * Procesa directamente una ventana PCM en una sola pasada.
     */
    fun processAcousticWindow(
        samples: FloatArray,
        windowDurationSec: Double = AcousticConstants.WINDOW_DURATION_SEC,
        stepElapsedSec: Double = AcousticConstants.STEP_DURATION_SEC,
    ): Pair<RecognitionResult, SyncTickOutcome> {
        val res = matcher.matchWindow(samples, windowDurationSec, userSelectedReferenceId)
        val outcome = processRecognitionResult(res, stepElapsedSec)
        return res to outcome
    }

    /**
     * Máquina de estados pura sobre RecognitionResult (Fase 16E.2.4):
     * - Separa explícitamente:
     *   1) Tiempo monotónico del dispositivo (diagnóstico; nunca se suma a la posición durante pausas/interrupciones).
     *   2) Tiempo de reproducción estimado (solo avanza bajo seguimiento continuo SINCRONIZADO).
     *   3) Posición acústica reconocida (referencia real de recuperación cuando llega CONFIRMED del mismo lockedRefId).
     * - Mantiene intactos los umbrales de matching, la histéresis de 2 ventanas y la detección de seeks reales (> 1.5 s).
     */
    fun processRecognitionResult(
        res: RecognitionResult,
        stepElapsedSec: Double = AcousticConstants.STEP_DURATION_SEC,
    ): SyncTickOutcome {
        val previousStatus = status
        val wasUnidentified = (previousStatus == AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO)
        val wasInterrupted = (
            previousStatus == AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE ||
                previousStatus == AcousticSyncStatus.SILENCIO_PROBABLE ||
                previousStatus == AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO
            )
        val nowMonotonicMs = monotonicTimeMsProvider()
        val monotonicElapsedSec = lastConfirmedMonotonicMs?.let { prevMs ->
            ((nowMonotonicMs - prevMs).coerceAtLeast(0L)) / 1000.0
        }

        if (res.confidence == MatchConfidence.NEEDS_EDITION_CONFIRMATION) {
            status = AcousticSyncStatus.EDICION_DIFERENTE
            return SyncTickOutcome(
                status = status,
                activeReferenceId = null,
                activeMetadata = null,
                estimatedMovieSec = estimatedMovieSec,
                driftSec = 0.0,
                adNarrationAllowed = false,
                ambiguousEditions = res.ambiguousEditions,
                monotonicElapsedSecSinceAnchor = monotonicElapsedSec,
                note = "Se detectaron varias ediciones compatibles; solicita selección explícita al usuario.",
            )
        }

        if ((res.confidence != MatchConfidence.CONFIRMED && res.confidence != MatchConfidence.PROBABLE) || res.bestMatch == null) {
            missedWindowsSinceAnchor++
            pendingJumpPos = null
            pendingJumpRef = null
            pendingJumpMeta = null
            val isLowEnergySilence = res.signalQuality.rms < AcousticConstants.SILENCE_RMS_THRESHOLD
            if (isLowEnergySilence) {
                consecutiveSilentWindows++
                consecutiveUnidentifiedWindows = 0
                status = if (consecutiveSilentWindows >= AcousticConstants.HYSTERESIS_UNIDENTIFIED_WINDOWS) {
                    AcousticSyncStatus.SILENCIO_PROBABLE
                } else {
                    AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE
                }
            } else {
                consecutiveSilentWindows = 0
                consecutiveUnidentifiedWindows++
                status = if (consecutiveUnidentifiedWindows >= AcousticConstants.HYSTERESIS_UNIDENTIFIED_WINDOWS) {
                    AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO
                } else if (lockedRefId != null) {
                    AcousticSyncStatus.COINCIDENCIA_INSUFICIENTE
                } else {
                    AcousticSyncStatus.ESCUCHANDO
                }
            }
            return SyncTickOutcome(
                status = status,
                activeReferenceId = lockedRefId,
                activeMetadata = lockedMetadata,
                estimatedMovieSec = estimatedMovieSec,
                driftSec = 0.0,
                adNarrationAllowed = false,
                monotonicElapsedSecSinceAnchor = monotonicElapsedSec,
                note = when (status) {
                    AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO ->
                        "Contenido no identificado (anuncio, cambio de canal o audio distinto). AD y doblaje suspendidos."
                    AcousticSyncStatus.SILENCIO_PROBABLE ->
                        "Silencio probable en el audio ambiental. AD y doblaje suspendidos sin asumir pausa."
                    else ->
                        "Coincidencia insuficiente (${res.confidence.wireValue}). Reloj congelado y narración suspendida."
                },
            )
        }

        val match = res.bestMatch
        consecutiveSilentWindows = 0
        consecutiveUnidentifiedWindows = 0

        if (lockedRefId == null || estimatedMovieSec == null) {
            if (res.confidence == MatchConfidence.CONFIRMED) {
                lockedRefId = match.referenceId
                lockedMetadata = match.metadata
                estimatedMovieSec = match.estimatedPosSec
                lastConfirmedMonotonicMs = nowMonotonicMs
                missedWindowsSinceAnchor = 0
                status = AcousticSyncStatus.SINCRONIZADO
                return SyncTickOutcome(
                    status = status,
                    activeReferenceId = lockedRefId,
                    activeMetadata = lockedMetadata,
                    estimatedMovieSec = estimatedMovieSec,
                    driftSec = 0.0,
                    adNarrationAllowed = true,
                    recoveredFromUnidentified = wasUnidentified,
                    monotonicElapsedSecSinceAnchor = 0.0,
                    note = "Contenido identificado y sincronizado inicialmente.",
                )
            }
            status = AcousticSyncStatus.ESCUCHANDO
            return SyncTickOutcome(
                status = status,
                activeReferenceId = lockedRefId,
                activeMetadata = lockedMetadata,
                estimatedMovieSec = null,
                driftSec = 0.0,
                adNarrationAllowed = false,
                monotonicElapsedSecSinceAnchor = monotonicElapsedSec,
                note = "Coincidencia probable inicial; esperando confirmación sólida.",
            )
        }

        // Protección de identidad: nunca aceptar automáticamente un lockedRefId distinto sin selección explícita
        if (match.referenceId != lockedRefId) {
            pendingJumpPos = null
            pendingJumpRef = null
            pendingJumpMeta = null
            val sameWorkDifferentEdition = lockedMetadata != null &&
                match.metadata.contentId.equals(lockedMetadata!!.contentId, ignoreCase = true)
            status = if (sameWorkDifferentEdition) {
                AcousticSyncStatus.EDICION_DIFERENTE
            } else {
                AcousticSyncStatus.CONTENIDO_NO_IDENTIFICADO
            }
            return SyncTickOutcome(
                status = status,
                activeReferenceId = lockedRefId,
                activeMetadata = lockedMetadata,
                estimatedMovieSec = estimatedMovieSec,
                driftSec = 0.0,
                adNarrationAllowed = false,
                ambiguousEditions = if (sameWorkDifferentEdition) listOf(match) else emptyList(),
                monotonicElapsedSecSinceAnchor = monotonicElapsedSec,
                note = if (sameWorkDifferentEdition) {
                    "Se detectó una edición diferente (${match.metadata.edition}); requiere selección explícita."
                } else {
                    "El audio coincide con otro contenido distinto al bloqueado; se mantiene suspendido."
                },
            )
        }

        // Recuperación tras microcaída (COINCIDENCIA_INSUFICIENTE), pausa/silencio (SILENCIO_PROBABLE)
        // o contenido no identificado (CONTENIDO_NO_IDENTIFICADO):
        // Exige CONFIRMED del mismo lockedRefId y reancla directamente con la posición acústica reconocida,
        // sin sumar stepElapsedSec fijo ni tiempo monotónico como si el video hubiera avanzado linealmente.
        if (wasInterrupted) {
            if (res.confidence == MatchConfidence.CONFIRMED) {
                val prevSec = estimatedMovieSec ?: match.estimatedPosSec
                val deltaFromPrev = match.estimatedPosSec - prevSec
                estimatedMovieSec = match.estimatedPosSec
                lastConfirmedMonotonicMs = nowMonotonicMs
                missedWindowsSinceAnchor = 0
                pendingJumpPos = null
                pendingJumpRef = null
                pendingJumpMeta = null
                status = AcousticSyncStatus.SINCRONIZADO
                return SyncTickOutcome(
                    status = status,
                    activeReferenceId = lockedRefId,
                    activeMetadata = lockedMetadata,
                    estimatedMovieSec = estimatedMovieSec,
                    driftSec = round(deltaFromPrev * 1000.0) / 1000.0,
                    adNarrationAllowed = true,
                    recoveredFromUnidentified = wasUnidentified,
                    recoveredFromInterruption = true,
                    monotonicElapsedSecSinceAnchor = monotonicElapsedSec,
                    note = if (wasUnidentified) {
                        "Contenido reconocido nuevamente; reloj reanclado."
                    } else {
                        "Sincronización recuperada con posición acústica confirmada."
                    },
                )
            }
            // No aceptar PROBABLE como recuperación anticipada tras interrupción
            status = previousStatus
            return SyncTickOutcome(
                status = status,
                activeReferenceId = lockedRefId,
                activeMetadata = lockedMetadata,
                estimatedMovieSec = estimatedMovieSec,
                driftSec = 0.0,
                adNarrationAllowed = false,
                monotonicElapsedSecSinceAnchor = monotonicElapsedSec,
                note = "Coincidencia probable tras interrupción; esperando confirmación CONFIRMED del contenido original.",
            )
        }

        // Seguimiento continuo (SINCRONIZADO) o confirmación de salto temporal real (SALTO_TEMPORAL)
        val expectedSec = (estimatedMovieSec ?: 0.0) + stepElapsedSec
        val drift = match.estimatedPosSec - expectedSec

        if (abs(drift) <= AcousticConstants.MAX_CONTINUOUS_DRIFT_SEC) {
            pendingJumpPos = null
            pendingJumpRef = null
            pendingJumpMeta = null
            missedWindowsSinceAnchor = 0
            estimatedMovieSec = if (abs(drift) <= AcousticConstants.SMOOTH_DRIFT_THRESHOLD_SEC) {
                round((expectedSec + AcousticConstants.SMOOTH_DRIFT_ALPHA * drift) * 100.0) / 100.0
            } else {
                match.estimatedPosSec
            }
            lastConfirmedMonotonicMs = nowMonotonicMs
            status = AcousticSyncStatus.SINCRONIZADO
            return SyncTickOutcome(
                status = status,
                activeReferenceId = lockedRefId,
                activeMetadata = lockedMetadata,
                estimatedMovieSec = estimatedMovieSec,
                driftSec = round(drift * 1000.0) / 1000.0,
                adNarrationAllowed = true,
                monotonicElapsedSecSinceAnchor = monotonicElapsedSec,
                note = "Sincronización continua.",
            )
        }

        if ((res.confidence == MatchConfidence.CONFIRMED || res.confidence == MatchConfidence.PROBABLE) &&
            pendingJumpRef == match.referenceId &&
            pendingJumpPos != null &&
            abs(match.estimatedPosSec - (pendingJumpPos!! + stepElapsedSec)) <= AcousticConstants.MAX_CONTINUOUS_DRIFT_SEC
        ) {
            estimatedMovieSec = match.estimatedPosSec
            lastConfirmedMonotonicMs = nowMonotonicMs
            missedWindowsSinceAnchor = 0
            pendingJumpPos = null
            pendingJumpRef = null
            pendingJumpMeta = null
            status = AcousticSyncStatus.SINCRONIZADO
            return SyncTickOutcome(
                status = status,
                activeReferenceId = lockedRefId,
                activeMetadata = lockedMetadata,
                estimatedMovieSec = estimatedMovieSec,
                driftSec = round(drift * 1000.0) / 1000.0,
                adNarrationAllowed = true,
                recoveredFromInterruption = true,
                monotonicElapsedSecSinceAnchor = monotonicElapsedSec,
                note = "Reanclado tras salto temporal confirmado.",
            )
        }

        pendingJumpRef = match.referenceId
        pendingJumpPos = match.estimatedPosSec
        pendingJumpMeta = match.metadata
        status = AcousticSyncStatus.SALTO_TEMPORAL
        return SyncTickOutcome(
            status = status,
            activeReferenceId = lockedRefId,
            activeMetadata = lockedMetadata,
            estimatedMovieSec = estimatedMovieSec,
            driftSec = round(drift * 1000.0) / 1000.0,
            adNarrationAllowed = false,
            monotonicElapsedSecSinceAnchor = monotonicElapsedSec,
            note = "Salto temporal detectado; esperando segunda ventana coherente.",
        )
    }
}
