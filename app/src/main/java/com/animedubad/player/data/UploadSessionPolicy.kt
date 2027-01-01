package com.animedubad.player.data

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonObject

internal object UploadSessionPolicy {
    // Only a missing credential record (e.g. after SQLite -> PostgreSQL migration) is unambiguous.
    // Never auto-renew on revoked, invalid, expired credentials or unknown/5xx outcomes across any endpoint.
    fun canRenew(status: Int, body: String, renewed: Boolean): Boolean {
        if (renewed || status != 401 || body.length > 1024) return false
        return runCatching {
            Json.parseToJsonElement(body).jsonObject["detail"] ==
                JsonPrimitive("Credencial de cliente no reconocida.")
        }.getOrDefault(false)
    }
}

internal object PendingLocalJobPolicy {
    const val DEFAULT_MAX_AGE_MS = 24L * 60L * 60L * 1000L

    enum class ResumeAction {
        DOWNLOAD_READY,
        POLL_EXISTING,
        REUPLOAD_REUSING_PROXY,
        CLEAR_AND_START_FRESH,
    }

    fun buildKey(serverUrl: String, partialSha256: String, sizeBytes: Long, mode: String): String {
        val normUrl = serverUrl.trim().trimEnd('/').lowercase()
        val normHash = partialSha256.trim().lowercase()
        val normMode = mode.trim().lowercase()
        return "$normUrl|$normHash|$sizeBytes|$normMode"
    }

    fun isFresh(updatedAtMs: Long, nowMs: Long, maxAgeMs: Long = DEFAULT_MAX_AGE_MS): Boolean {
        if (updatedAtMs <= 0L || nowMs < updatedAtMs) return false
        return (nowMs - updatedAtMs) <= maxAgeMs
    }

    fun decideResumeAction(status: String?, durableState: String?): ResumeAction {
        val normStatus = status?.trim()?.lowercase().orEmpty()
        val normDurable = durableState?.trim()?.uppercase().orEmpty()
        return when {
            normStatus == "completed" -> ResumeAction.DOWNLOAD_READY
            normStatus == "queued" || normStatus == "processing" -> ResumeAction.POLL_EXISTING
            normStatus == "failed" && normDurable == "RECOVERABLE" -> ResumeAction.REUPLOAD_REUSING_PROXY
            else -> ResumeAction.CLEAR_AND_START_FRESH
        }
    }
}
