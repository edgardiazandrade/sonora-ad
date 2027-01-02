package com.animedubad.player.data

import org.junit.Assert.assertFalse
import org.junit.Test

class Phase17StandardFingerprintPolicyTest {
    @Test
    fun standardBuildCannotGenerateFingerprintsFromAnySource() {
        val entitlement = SonoradEntitlementPolicy.currentBuildEntitlement()
        assertFalse(entitlement.isEffectivePro)
        assertFalse(entitlement.temporaryStandardLocalFingerprintException)
        ContentSourceKind.values().forEach { source ->
            ContentMediaCategory.values().forEach { category ->
                assertFalse(SonoradEntitlementPolicy.canGenerateAcousticFingerprint(entitlement, source, category).allowed)
            }
        }
    }

    @Test
    fun legacyStandardExceptionCannotGrantFingerprintGeneration() {
        val entitlement = SonoradEntitlementSnapshot(temporaryStandardLocalFingerprintException = true)
        assertFalse(SonoradEntitlementPolicy.canGenerateAcousticFingerprint(entitlement, ContentSourceKind.LOCAL_VIDEO).allowed)
    }
}
