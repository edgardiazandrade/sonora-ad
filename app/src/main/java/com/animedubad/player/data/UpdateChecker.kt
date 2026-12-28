package com.animedubad.player.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import java.net.HttpURLConnection
import java.net.URL

@Serializable
private data class GitHubAsset(
    val name: String = "",
    @SerialName("browser_download_url") val downloadUrl: String = "",
)

@Serializable
private data class GitHubRelease(
    @SerialName("tag_name") val tagName: String = "",
    val name: String = "",
    val body: String = "",
    @SerialName("html_url") val htmlUrl: String = "",
    val assets: List<GitHubAsset> = emptyList(),
)

data class AppUpdateInfo(
    val latestVersion: String,
    val releaseNotes: String,
    val apkDownloadUrl: String,
)

/**
 * Verificador automático de actualizaciones estilo Nuvio usando GitHub Releases (100% gratis).
 */
object AppUpdateChecker {
    // Repositorio oficial en GitHub Releases para actualizaciones automáticas estilo Nuvio
    const val GITHUB_REPO = "edgardiazandrade/sonora-ad"

    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
    }

    suspend fun checkForUpdate(
        currentVersionName: String,
        repoOverride: String = GITHUB_REPO,
    ): AppUpdateInfo? = withContext(Dispatchers.IO) {
        val repo = repoOverride.trim()
        if (repo.isBlank() || !repo.contains("/")) return@withContext null

        runCatching {
            val conn = (URL("https://api.github.com/repos/$repo/releases/latest").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = 8_000
                readTimeout = 10_000
                setRequestProperty("Accept", "application/vnd.github+json")
                setRequestProperty("User-Agent", "SonoraAD-Android")
            }
            val body = try {
                if (conn.responseCode !in 200..299) return@runCatching null
                conn.inputStream.bufferedReader(Charsets.UTF_8).readText()
            } finally {
                conn.disconnect()
            }

            val release = json.decodeFromString<GitHubRelease>(body)
            val latestTag = release.tagName.trim().removePrefix("v").removePrefix("V")
            val currentClean = currentVersionName.trim().removePrefix("v").removePrefix("V")
            if (latestTag.isBlank() || !isNewerVersion(latestTag, currentClean)) {
                return@runCatching null
            }

            val apkAsset = release.assets.firstOrNull { it.name.endsWith(".apk", ignoreCase = true) }
            val downloadUrl = apkAsset?.downloadUrl?.takeIf { it.isNotBlank() } ?: release.htmlUrl
            if (downloadUrl.isBlank()) return@runCatching null

            AppUpdateInfo(
                latestVersion = latestTag,
                releaseNotes = release.body.trim().take(240),
                apkDownloadUrl = downloadUrl,
            )
        }.getOrNull()
    }

    private fun isNewerVersion(latest: String, current: String): Boolean {
        val lParts = latest.substringBefore("-").split(".").map { it.toIntOrNull() ?: 0 }
        val cParts = current.substringBefore("-").split(".").map { it.toIntOrNull() ?: 0 }
        val maxLen = maxOf(lParts.size, cParts.size)
        for (i in 0 until maxLen) {
            val lv = lParts.getOrElse(i) { 0 }
            val cv = cParts.getOrElse(i) { 0 }
            if (lv != cv) return lv > cv
        }
        return false
    }
}
