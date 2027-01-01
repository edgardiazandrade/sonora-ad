package com.animedubad.player.data

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonObject

internal object UploadSessionPolicy {
    // Only the missing SQLite record is unambiguous. Never replay on an unknown outcome.
    fun canRenew(status: Int, body: String, renewed: Boolean): Boolean {
        if (renewed || status != 401 || body.length > 1024) return false
        return runCatching {
            Json.parseToJsonElement(body).jsonObject["detail"] ==
                JsonPrimitive("Credencial de cliente no reconocida.")
        }.getOrDefault(false)
    }
}
