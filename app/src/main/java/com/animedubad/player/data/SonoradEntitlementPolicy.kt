package com.animedubad.player.data

/**
 * Niveles de licencia soportados por SonorAD.
 * La condición PRO solo puede establecerse mediante verificación real del sistema de licencias/entitlements.
 */
enum class SonoradPlanTier {
    STANDARD,
    PRO,
}

enum class ContentSourceKind {
    LOCAL_VIDEO,
    NUVIO_MEDIA,
    YOUTUBE_OR_OTHER_URL,
}

enum class ContentMediaCategory {
    MOVIE,
    SERIES,
    GENERAL_VIDEO,
}

/**
 * Estado inmutable de derechos (entitlements) del usuario actual.
 * - En la versión estándar actual, [isProVerifiedByLicense] es siempre false.
 * - [temporaryStandardLocalFingerprintException] habilita únicamente la excepción temporal
 *   autorizada para generar huellas .sraf locales en pruebas, sin otorgar permisos Pro ni
 *   publicación en la biblioteca comunitaria.
 */
data class SonoradEntitlementSnapshot(
    val planTier: SonoradPlanTier = SonoradPlanTier.STANDARD,
    val isProVerifiedByLicense: Boolean = false,
    val temporaryStandardLocalFingerprintException: Boolean = true,
) {
    val isEffectivePro: Boolean
        get() = planTier == SonoradPlanTier.PRO && isProVerifiedByLicense
}

data class FeatureGateDecision(
    val allowed: Boolean,
    val code: String,
    val reasonEs: String,
    val isTemporaryStandardException: Boolean = false,
)

/**
 * Matriz central de permisos Estándar / Pro para generación de huellas acústicas (.sraf)
 * y publicación en biblioteca comunitaria.
 */
object SonoradEntitlementPolicy {

    /**
     * Configuración vigente para la etapa actual (Estándar con excepción temporal solo para video local).
     * Nunca simula una suscripción Pro.
     */
    fun currentBuildEntitlement(): SonoradEntitlementSnapshot = SonoradEntitlementSnapshot(
        planTier = SonoradPlanTier.STANDARD,
        isProVerifiedByLicense = false,
        temporaryStandardLocalFingerprintException = true,
    )

    fun canGenerateAcousticFingerprint(
        entitlement: SonoradEntitlementSnapshot,
        source: ContentSourceKind,
        mediaCategory: ContentMediaCategory = ContentMediaCategory.GENERAL_VIDEO,
    ): FeatureGateDecision {
        if (entitlement.isEffectivePro) {
            return when (source) {
                ContentSourceKind.LOCAL_VIDEO -> FeatureGateDecision(
                    allowed = true,
                    code = "pro_local_fingerprint",
                    reasonEs = "Generación de huella acústica habilitada por licencia SonorAD Pro (video local).",
                )
                ContentSourceKind.NUVIO_MEDIA -> {
                    if (mediaCategory == ContentMediaCategory.MOVIE || mediaCategory == ContentMediaCategory.SERIES) {
                        FeatureGateDecision(
                            allowed = true,
                            code = "pro_nuvio_fingerprint",
                            reasonEs = "Generación de huella acústica habilitada por licencia SonorAD Pro (Nuvio).",
                        )
                    } else {
                        FeatureGateDecision(
                            allowed = false,
                            code = "nuvio_media_category_not_eligible",
                            reasonEs = "Solo películas y series de Nuvio son elegibles para huella acústica.",
                        )
                    }
                }
                ContentSourceKind.YOUTUBE_OR_OTHER_URL -> FeatureGateDecision(
                    allowed = false,
                    code = "url_fingerprint_not_authorized",
                    reasonEs = "Los videos por URL generan únicamente el guion (sin huella acústica).",
                )
            }
        }

        // Versión Estándar (sin licencia Pro verificada)
        return when (source) {
            ContentSourceKind.LOCAL_VIDEO -> {
                if (entitlement.temporaryStandardLocalFingerprintException) {
                    FeatureGateDecision(
                        allowed = true,
                        code = "temporary_standard_local_exception",
                        reasonEs = "Excepción temporal de pruebas: generación local de guion y huella acústica .sraf.",
                        isTemporaryStandardException = true,
                    )
                } else {
                    FeatureGateDecision(
                        allowed = false,
                        code = "requires_pro_entitlement",
                        reasonEs = "La generación de huellas acústicas requiere SonorAD Pro.",
                    )
                }
            }
            ContentSourceKind.NUVIO_MEDIA -> FeatureGateDecision(
                allowed = false,
                code = "requires_pro_entitlement",
                reasonEs = "La generación de huellas acústicas desde Nuvio requiere SonorAD Pro.",
            )
            ContentSourceKind.YOUTUBE_OR_OTHER_URL -> FeatureGateDecision(
                allowed = false,
                code = "url_fingerprint_not_authorized",
                reasonEs = "Los videos por URL generan únicamente el guion.",
            )
        }
    }

    /**
     * La publicación en la biblioteca comunitaria exige licencia Pro verificada y recursos válidos.
     * La excepción temporal estándar JAMÁS concede permisos de publicación comunitaria.
     */
    fun canPublishToCommunityLibrary(
        entitlement: SonoradEntitlementSnapshot,
        hasValidScript: Boolean,
        hasValidSraf: Boolean,
        isEligibleWork: Boolean,
    ): FeatureGateDecision {
        if (!entitlement.isEffectivePro) {
            return FeatureGateDecision(
                allowed = false,
                code = "community_publish_requires_pro",
                reasonEs = "La publicación en la biblioteca comunitaria requiere SonorAD Pro verificado.",
            )
        }
        if (!isEligibleWork) {
            return FeatureGateDecision(
                allowed = false,
                code = "work_not_eligible_for_community",
                reasonEs = "Este recurso no cumple los criterios de elegibilidad comunitaria.",
            )
        }
        if (!hasValidScript || !hasValidSraf) {
            return FeatureGateDecision(
                allowed = false,
                code = "incomplete_resources_for_publish",
                reasonEs = "Se requieren guion y huella acústica .sraf válidos antes de publicar.",
            )
        }
        return FeatureGateDecision(
            allowed = true,
            code = "pro_community_publish_allowed",
            reasonEs = "Recurso elegible para publicación comunitaria con SonorAD Pro.",
        )
    }
}
