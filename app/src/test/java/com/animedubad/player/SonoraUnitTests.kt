package com.animedubad.player

import com.animedubad.player.player.TtsRateCalculator
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SonoraUnitTests {

    @Test
    fun ttsRateCalculator_doesNotCrashAbove155xOrWithEmotions() {
        val speeds = listOf(0.75f, 1.0f, 1.55f, 1.75f, 1.80f, 2.0f)
        val emotions = listOf("neutral", "excited", "angry", "cheerful", "sad")

        for (speed in speeds) {
            for (emotion in emotions) {
                val resAd = TtsRateCalculator.computeSafeSpeechRate(
                    baseSpeechRate = speed,
                    emotion = emotion,
                    isAd = true,
                    extendedAdEnabled = false,
                    availSec = 1.5,
                    wordCount = 25,
                )
                assertTrue("Rate fuera de rango: ${resAd.speechRate}", resAd.speechRate in 0.75f..2.0f)
                assertFalse(resAd.shouldPauseForExtendedAd)

                val resDub = TtsRateCalculator.computeSafeSpeechRate(
                    baseSpeechRate = speed,
                    emotion = emotion,
                    isAd = false,
                    extendedAdEnabled = true,
                    availSec = 2.0,
                    wordCount = 15,
                )
                assertTrue("Rate fuera de rango: ${resDub.speechRate}", resDub.speechRate in 0.75f..2.0f)
                assertFalse(resDub.shouldPauseForExtendedAd)
            }
        }
    }

    @Test
    fun ttsRateCalculator_triggersExtendedAdPauseOnLongDescription() {
        val res = TtsRateCalculator.computeSafeSpeechRate(
            baseSpeechRate = 1.0f,
            emotion = "neutral",
            isAd = true,
            extendedAdEnabled = true,
            availSec = 2.0,
            wordCount = 20,
        )
        assertTrue(res.shouldPauseForExtendedAd)
        assertEquals(1.0f, res.speechRate, 0.01f)
    }
}
