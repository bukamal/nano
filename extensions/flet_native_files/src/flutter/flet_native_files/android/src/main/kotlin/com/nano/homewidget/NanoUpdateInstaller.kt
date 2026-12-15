package com.nano.homewidget

import android.content.ClipData
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInfo
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import io.flutter.plugin.common.MethodChannel
import java.io.File
import java.security.MessageDigest
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/** Hands a verified private download to Android; never installs silently. */
internal object NanoUpdateInstaller {
    @Suppress("DEPRECATION")
    private fun certificates(info: PackageInfo): Set<String> {
        val signatures = if (Build.VERSION.SDK_INT >= 28) {
            info.signingInfo?.apkContentsSigners
        } else {
            info.signatures
        }
        return signatures.orEmpty().map { signature ->
            MessageDigest.getInstance("SHA-256").digest(signature.toByteArray())
                .joinToString("") { "%02x".format(it) }
        }.toSet()
    }

    @Suppress("DEPRECATION")
    fun install(context: Context, sourcePath: String, result: MethodChannel.Result) {
        CoroutineScope(Dispatchers.IO).launch {
            try {
                val source = File(sourcePath).canonicalFile
                val privateRoot = File(context.applicationInfo.dataDir).canonicalFile
                require(source.isFile && source.extension.equals("apk", ignoreCase = true) &&
                    source.path.startsWith(privateRoot.path + File.separator)) {
                    "ملف التحديث غير موجود في مساحة التطبيق"
                }
                // Only this narrow cache directory is exposed by FileProvider.
                val directory = File(context.cacheDir, "updates").apply { mkdirs() }
                val apk = File(directory, "Cashir.apk")
                source.copyTo(apk, overwrite = true)
                val pm = context.packageManager
                val flags = if (Build.VERSION.SDK_INT >= 28) {
                    PackageManager.GET_SIGNING_CERTIFICATES
                } else {
                    PackageManager.GET_SIGNATURES
                }
                val archive = pm.getPackageArchiveInfo(apk.path, flags)
                    ?: error("ملف APK غير صالح")
                val installed = pm.getPackageInfo(context.packageName, flags)
                require(archive.packageName == context.packageName) { "التحديث ليس لتطبيق Cashir المثبت" }
                val installedSigners = certificates(installed)
                require(installedSigners.isNotEmpty() && certificates(archive) == installedSigners) {
                    "توقيع التحديث لا يطابق توقيع التطبيق المثبت"
                }
                val newVersion = if (Build.VERSION.SDK_INT >= 28) archive.longVersionCode else archive.versionCode.toLong()
                val oldVersion = if (Build.VERSION.SDK_INT >= 28) installed.longVersionCode else installed.versionCode.toLong()
                require(newVersion > oldVersion) { "ملف التحديث ليس أحدث من الإصدار المثبت" }
                withContext(Dispatchers.Main) {
                    if (Build.VERSION.SDK_INT >= 26 && !pm.canRequestPackageInstalls()) {
                        context.startActivity(Intent(
                            Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                            Uri.parse("package:${context.packageName}"),
                        ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                        result.success("permission_required")
                    } else {
                        val uri = FileProvider.getUriForFile(context, "${context.packageName}.cashir.updates", apk)
                        val intent = Intent(Intent.ACTION_VIEW).apply {
                            setDataAndType(uri, "application/vnd.android.package-archive")
                            clipData = ClipData.newRawUri("Cashir update", uri)
                            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
                        }
                        context.startActivity(intent)
                        result.success("ok")
                    }
                }
            } catch (error: Exception) {
                withContext(Dispatchers.Main) {
                    result.error("install_apk", error.message ?: "تعذر فتح مثبت أندرويد", null)
                }
            }
        }
    }
}
