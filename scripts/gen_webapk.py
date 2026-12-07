#!/usr/bin/env python3
"""
gen_webapk.py - konfigurasi pusat pipeline worker (BOT BUILD WEB2APK)

Satu file untuk semua tahap build di GitHub Actions:
  prepare   ekstrak ZIP dengan aman (anti zip-slip / zip-bomb) + terapkan patches.json (AI AutoFix)
  autofix   perbaikan otomatis project Flutter / Native (aturan, tanpa AI)
  flutter   flutter pub get + flutter build apk
  native    gradle assemble (Java/Kotlin) + tanda tangan APK release
  web       generate project WebView (URL atau HTML) lalu build -> Web2APK
  context   tulis out/context.json (file penting + ekor log) untuk AI AutoFix

Semua hasil ke folder out/ :  app.apk, build.log, context.json
Hanya library standar Python (tidak perlu pip).
"""
import argparse, base64, glob, json, os, re, shutil, struct, subprocess, sys, tarfile, urllib.request, zipfile

# ───────────────────────── KONFIGURASI PUSAT (versi dependensi build) ─────────────────────────
CFG = {
    "java": "17",
    "gradle": "8.10.2",          # dipakai bila project tidak punya gradle wrapper
    "agp": "8.7.3",              # Android Gradle Plugin untuk project Web2APK
    "kotlin": "2.0.21",
    "compile_sdk": 35,
    "target_sdk": 35,
    "min_sdk": 21,
    "build_tools_prefer": "35.0.0",
    "jvmargs": "-Xmx4g -Dfile.encoding=UTF-8",
    "max_extract_bytes": 6 * 1024 ** 3,
    "max_files": 200000,
    "max_patch_bytes": 200 * 1024,
}
OUT = "out"
LOG = os.path.join(OUT, "build.log")
os.makedirs(OUT, exist_ok=True)


def log(*a):
    msg = " ".join(str(x) for x in a)
    print(msg, flush=True)
    with open(LOG, "a", encoding="utf-8", errors="replace") as f:
        f.write(msg + "\n")


def sh(cmd, cwd=None, env=None, check=True):
    """jalankan perintah, alirkan output ke log"""
    log("$", cmd if isinstance(cmd, str) else " ".join(cmd))
    e = dict(os.environ)
    if env:
        e.update(env)
    p = subprocess.Popen(cmd, cwd=cwd, env=e, shell=isinstance(cmd, str), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, errors="replace")
    with open(LOG, "a", encoding="utf-8", errors="replace") as f:
        for line in p.stdout:
            sys.stdout.write(line)
            f.write(line)
    p.wait()
    if check and p.returncode != 0:
        log("!! perintah gagal dengan kode", p.returncode)
        raise SystemExit(p.returncode)
    return p.returncode


# ───────────────────────── prepare ─────────────────────────
def safe_extract(zip_path, dest):
    total, count = 0, 0
    os.makedirs(dest, exist_ok=True)
    real = os.path.realpath(dest)
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("__MACOSX/") or name.endswith(".DS_Store"):
                continue
            target = os.path.realpath(os.path.join(dest, name))
            if not (target == real or target.startswith(real + os.sep)):
                raise SystemExit("ZIP ditolak: path berbahaya " + name)
            count += 1
            total += info.file_size
            if count > CFG["max_files"] or total > CFG["max_extract_bytes"]:
                raise SystemExit("ZIP ditolak: terlalu besar / terlalu banyak file (zip-bomb?)")
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            # jangan percaya bit executable dari ZIP, kecuali gradlew
            if os.path.basename(target) == "gradlew":
                os.chmod(target, 0o755)


def find_root(base, markers):
    """cari folder terdekat yang berisi salah satu marker"""
    best = None
    for dp, dn, fn in os.walk(base):
        dn[:] = [d for d in dn if d not in (".git", "build", ".dart_tool", "node_modules", ".gradle")]
        if any(m in fn for m in markers):
            depth = dp[len(base):].count(os.sep)
            if best is None or depth < best[0]:
                best = (depth, dp)
        if best and best[0] == 0:
            break
    return best[1] if best else None


def apply_patches(src, patches_file):
    if not os.path.isfile(patches_file):
        return
    try:
        data = json.load(open(patches_file, encoding="utf-8"))
    except Exception as e:
        log("patches.json rusak:", e)
        return
    real = os.path.realpath(src)
    n = 0
    for p in data.get("patches", [])[:20]:
        rel = str(p.get("path", "")).replace("\\", "/").lstrip("/")
        content = p.get("content")
        if not rel or content is None or ".." in rel.split("/") or rel.startswith(".github"):
            continue
        if len(content.encode("utf-8")) > CFG["max_patch_bytes"]:
            continue
        target = os.path.realpath(os.path.join(src, rel))
        if not target.startswith(real + os.sep):
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        open(target, "w", encoding="utf-8").write(content)
        n += 1
        log("AI patch diterapkan:", rel)
    log("total patch AI:", n)


def cmd_prepare(a):
    safe_extract(a.zip, a.out + "_raw")
    markers = ["pubspec.yaml"] if a.type == "flutter" else ["settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts"]
    root = find_root(a.out + "_raw", markers) or (a.out + "_raw")
    if os.path.exists(a.out):
        shutil.rmtree(a.out)
    shutil.move(root, a.out)
    shutil.rmtree(a.out + "_raw", ignore_errors=True)
    log("root project:", a.out)
    apply_patches(a.out, os.path.join(os.path.dirname(a.zip), "patches.json"))


# ───────────────────────── autofix (aturan) ─────────────────────────
TEXT_EXT = (".gradle", ".kts", ".properties", ".xml", ".yaml", ".yml", ".kt", ".java", ".dart")


def fix_crlf(path):
    try:
        b = open(path, "rb").read()
        if b"\r\n" in b:
            open(path, "wb").write(b.replace(b"\r\n", b"\n"))
            return True
    except Exception:
        pass
    return False


def ensure_prop(path, key, value):
    txt = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
    if re.search(r"^\s*" + re.escape(key) + r"\s*=", txt, re.M):
        return False
    with open(path, "a", encoding="utf-8") as f:
        f.write(("\n" if txt and not txt.endswith("\n") else "") + key + "=" + value + "\n")
    return True


def autofix_common(src, android_dir):
    fixed = []
    for junk in ("build", ".dart_tool", ".gradle", ".idea"):
        p = os.path.join(src, junk)
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
            fixed.append("hapus folder " + junk)
    lp = os.path.join(android_dir, "local.properties")
    if os.path.exists(lp):
        os.remove(lp)
        fixed.append("hapus local.properties lokal")
    gw = os.path.join(android_dir, "gradlew")
    if os.path.exists(gw):
        if fix_crlf(gw):
            fixed.append("gradlew CRLF -> LF")
        os.chmod(gw, 0o755)
    gp = os.path.join(android_dir, "gradle.properties")
    for k, v in (("org.gradle.jvmargs", CFG["jvmargs"]), ("android.useAndroidX", "true"), ("android.enableJetifier", "true")):
        if ensure_prop(gp, k, v):
            fixed.append("gradle.properties: " + k)
    # jcenter() sudah mati -> mavenCentral()
    for dp, dn, fn in os.walk(android_dir):
        dn[:] = [d for d in dn if d not in ("build", ".gradle")]
        for f in fn:
            if f.endswith((".gradle", ".kts")):
                p = os.path.join(dp, f)
                t = open(p, encoding="utf-8", errors="replace").read()
                n = re.sub(r"\bjcenter\(\)", "mavenCentral()", t)
                n = n.replace("http://services.gradle.org", "https://services.gradle.org")
                if n != t:
                    open(p, "w", encoding="utf-8").write(n)
                    fixed.append("perbaiki repo/URL di " + f)
    wp = os.path.join(android_dir, "gradle", "wrapper", "gradle-wrapper.properties")
    if os.path.exists(wp):
        t = open(wp, encoding="utf-8").read()
        n = t.replace("http\\://", "https\\://")
        if n != t:
            open(wp, "w", encoding="utf-8").write(n)
            fixed.append("gradle-wrapper: https")
    return fixed


def cmd_autofix(a):
    src = a.src
    fixed = []
    if a.type == "flutter":
        ps = os.path.join(src, "pubspec.yaml")
        if not os.path.exists(ps):
            log("!! pubspec.yaml tidak ditemukan - ini bukan project Flutter")
            raise SystemExit(2)
        t = open(ps, encoding="utf-8").read()
        n = re.sub(r"(sdk:\s*[\"'])(>=[^\"']*?)<\s*3\.0\.0([\"'])", r"\1\2<4.0.0\3", t)
        if n != t:
            open(ps, "w", encoding="utf-8").write(n)
            fixed.append("pubspec: batas atas Dart SDK dilonggarkan")
        android = os.path.join(src, "android")
        if not os.path.isdir(android) or not glob.glob(os.path.join(android, "app", "build.gradle*")):
            log("folder android/ tidak lengkap -> flutter create (dijalankan di langkah build)")
            open(os.path.join(OUT, ".need_flutter_create"), "w").write("1")
            os.makedirs(android, exist_ok=True)
        fixed += autofix_common(src, android)
    else:
        root = src
        if not (glob.glob(os.path.join(root, "settings.gradle*"))):
            alt = find_root(src, ["settings.gradle", "settings.gradle.kts"])
            if alt:
                root = alt
        fixed += autofix_common(root, root)
        open(os.path.join(OUT, ".native_root"), "w").write(root)
    for f in fixed:
        log("AUTOFIX:", f)
    log("autofix selesai:", len(fixed), "perbaikan")


# ───────────────────────── helper Android ─────────────────────────
def sdk_root():
    return os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or "/usr/local/lib/android/sdk"


def build_tools():
    base = os.path.join(sdk_root(), "build-tools")
    if not os.path.isdir(base):
        return None
    vers = sorted(os.listdir(base), key=lambda v: [int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", v)])
    return os.path.join(base, vers[-1]) if vers else None


def write_local_properties(d):
    open(os.path.join(d, "local.properties"), "w").write("sdk.dir=" + sdk_root() + "\n")


def ensure_gradle(d):
    """pakai gradlew bila ada, kalau tidak unduh distribusi Gradle resmi"""
    gw = os.path.join(d, "gradlew")
    if os.path.exists(gw):
        os.chmod(gw, 0o755)
        return "./gradlew"
    ver = CFG["gradle"]
    dst = os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), "gradle-" + ver)
    exe = os.path.join(dst, "gradle-" + ver, "bin", "gradle")
    if not os.path.exists(exe):
        url = "https://services.gradle.org/distributions/gradle-%s-bin.zip" % ver
        log("unduh Gradle", ver)
        z = dst + ".zip"
        urllib.request.urlretrieve(url, z)
        zipfile.ZipFile(z).extractall(dst)
        os.chmod(exe, 0o755)
    return exe


def keystore():
    ks = os.path.join(OUT, "w2a.jks")
    if not os.path.exists(ks):
        sh(["keytool", "-genkeypair", "-v", "-keystore", ks, "-storepass", "w2apass", "-keypass", "w2apass",
            "-alias", "w2a", "-keyalg", "RSA", "-keysize", "2048", "-validity", "10000",
            "-dname", "CN=W2A Build, OU=Bot, O=Web2APK, C=ID"])
    return ks


def sign_apk(apk):
    """zipalign + apksigner untuk APK unsigned (hasil release native/web)"""
    bt = build_tools()
    if not bt:
        log("build-tools tidak ditemukan, APK dikirim apa adanya")
        return apk
    ks = keystore()
    aligned = apk.replace(".apk", "-aligned.apk")
    signed = apk.replace(".apk", "-signed.apk")
    sh([os.path.join(bt, "zipalign"), "-f", "-p", "4", apk, aligned])
    sh([os.path.join(bt, "apksigner"), "sign", "--ks", ks, "--ks-pass", "pass:w2apass", "--key-pass", "pass:w2apass",
        "--out", signed, aligned])
    return signed


def collect_apk(search_root, prefer_release=True):
    apks = [p for p in glob.glob(os.path.join(search_root, "**", "*.apk"), recursive=True)
            if "/intermediates/" not in p and "androidTest" not in p]
    if not apks:
        return None
    apks.sort(key=lambda p: os.path.getsize(p), reverse=True)
    return apks[0]


def finish(apk):
    if not apk:
        log("!! APK tidak ditemukan setelah build")
        raise SystemExit(3)
    shutil.copy(apk, os.path.join(OUT, "app.apk"))
    log("APK siap:", apk, os.path.getsize(apk), "bytes")


# ───────────────────────── flutter ─────────────────────────
def cmd_flutter(a):
    src = a.src
    android = os.path.join(src, "android")
    if os.path.exists(os.path.join(OUT, ".need_flutter_create")):
        sh(["flutter", "create", "--platforms=android", "."], cwd=src)
        os.remove(os.path.join(OUT, ".need_flutter_create"))
        fixed = autofix_common(src, android)
        for f in fixed:
            log("AUTOFIX:", f)
    write_local_properties(android)
    if a.step == "deps":
        sh(["flutter", "--version"], cwd=src)
        sh(["flutter", "pub", "get"], cwd=src)
        return
    mode = "--release" if a.mode == "release" else "--debug"
    sh(["flutter", "build", "apk", mode], cwd=src)
    apk = collect_apk(os.path.join(src, "build", "app", "outputs"))
    finish(apk)


# ───────────────────────── native ─────────────────────────
def cmd_native(a):
    root = open(os.path.join(OUT, ".native_root")).read().strip() if os.path.exists(os.path.join(OUT, ".native_root")) else a.src
    write_local_properties(root)
    gradle = ensure_gradle(root)
    if a.step == "deps":
        sh([gradle, "--version", "--no-daemon"], cwd=root)
        sh([gradle, "tasks", "--no-daemon", "-q"], cwd=root, check=False)
        return
    task = "assembleRelease" if a.mode == "release" else "assembleDebug"
    sh([gradle, task, "--no-daemon", "--stacktrace", "-Dorg.gradle.jvmargs=" + CFG["jvmargs"]], cwd=root)
    apk = collect_apk(root)
    if apk and "unsigned" in os.path.basename(apk):
        apk = sign_apk(apk)
    finish(apk)


# ───────────────────────── web2apk ─────────────────────────
def pkg_from_name(name):
    s = re.sub(r"[^a-z0-9]", "", name.lower()) or "app"
    if s[0].isdigit():
        s = "a" + s
    return "com.w2a." + s[:24]


def xml_esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "\\'")


def darker(hexcolor):
    h = hexcolor.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return "#%02X%02X%02X" % (int(r * .8), int(g * .8), int(b * .8))


MANIFEST = r'''<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android">
    <uses-permission android:name="android.permission.INTERNET" />
    <uses-permission android:name="android.permission.ACCESS_NETWORK_STATE" />
    <application
        android:allowBackup="true"
        android:icon="@drawable/ic_launcher"
        android:roundIcon="@drawable/ic_launcher"
        android:label="@string/app_name"
        android:usesCleartextTraffic="true"
        android:theme="@style/AppTheme">
        <activity android:name=".MainActivity" android:exported="true"
            android:configChanges="orientation|screenSize|keyboardHidden"
            android:windowSoftInputMode="adjustResize">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
    </application>
</manifest>
'''

MAIN_KT = r'''package PKG

import android.annotation.SuppressLint
import android.app.Activity
import android.content.Intent
import android.graphics.Bitmap
import android.net.Uri
import android.os.Bundle
import android.view.View
import android.webkit.*
import android.widget.ProgressBar
import android.widget.FrameLayout

class MainActivity : Activity() {
    private lateinit var web: WebView
    private var filePathCallback: ValueCallback<Array<Uri>>? = null

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val root = FrameLayout(this)
        web = WebView(this)
        val bar = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal)
        bar.layoutParams = FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, 8)
        root.addView(web, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
        root.addView(bar)
        setContentView(root)

        val s = web.settings
        s.javaScriptEnabled = true
        s.domStorageEnabled = true
        s.allowFileAccess = true
        s.mediaPlaybackRequiresUserGesture = false
        s.mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(v: WebView, r: WebResourceRequest): Boolean {
                val u = r.url.toString()
                if (u.startsWith("http") || u.startsWith("file:")) return false
                try { startActivity(Intent(Intent.ACTION_VIEW, r.url)) } catch (e: Exception) {}
                return true
            }
            override fun onPageStarted(v: WebView, url: String, f: Bitmap?) { bar.visibility = View.VISIBLE }
            override fun onPageFinished(v: WebView, url: String) { bar.visibility = View.GONE }
        }
        web.webChromeClient = object : WebChromeClient() {
            override fun onProgressChanged(v: WebView, p: Int) { bar.progress = p }
            override fun onShowFileChooser(w: WebView, cb: ValueCallback<Array<Uri>>, p: FileChooserParams): Boolean {
                filePathCallback?.onReceiveValue(null)
                filePathCallback = cb
                try { startActivityForResult(p.createIntent(), 1) } catch (e: Exception) { filePathCallback = null; return false }
                return true
            }
        }
        web.setDownloadListener { url, _, _, _, _ ->
            try { startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url))) } catch (e: Exception) {}
        }
        web.loadUrl(START_URL)
    }

    override fun onActivityResult(req: Int, res: Int, data: Intent?) {
        if (req == 1) {
            filePathCallback?.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(res, data))
            filePathCallback = null
        } else super.onActivityResult(req, res, data)
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (web.canGoBack()) web.goBack() else super.onBackPressed()
    }
}
'''


def cmd_web(a):
    cfgf = json.load(open(a.config, encoding="utf-8"))
    name = (cfgf.get("name") or "Web App")[:40]
    pkg = cfgf.get("package") or pkg_from_name(name)
    color = cfgf.get("color") or "#2196F3"
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
        color = "#2196F3"
    mode = cfgf.get("mode") or a.mode
    proj = os.path.join(OUT, "webproj")
    shutil.rmtree(proj, ignore_errors=True)
    app = os.path.join(proj, "app")
    pkgdir = os.path.join(app, "src", "main", "java", *pkg.split("."))
    res = os.path.join(app, "src", "main", "res")
    for d in (pkgdir, os.path.join(res, "values"), os.path.join(res, "drawable")):
        os.makedirs(d)

    # sumber halaman
    if cfgf.get("source") == "html":
        www = os.path.join(app, "src", "main", "assets", "www")
        os.makedirs(www)
        tmp = os.path.join(OUT, "site_raw")
        safe_extract(a.zip, tmp)
        root = find_root(tmp, ["index.html", "index.htm"]) or tmp
        shutil.copytree(root, www, dirs_exist_ok=True)
        start = '"file:///android_asset/www/' + ("index.html" if os.path.exists(os.path.join(www, "index.html")) else "index.htm") + '"'
    else:
        url = cfgf.get("url") or ""
        if not re.match(r"^https?://", url):
            raise SystemExit("URL tidak valid: " + url)
        start = json.dumps(url)

    open(os.path.join(proj, "settings.gradle.kts"), "w").write(
        'pluginManagement { repositories { google(); mavenCentral(); gradlePluginPortal() } }\n'
        'dependencyResolutionManagement { repositories { google(); mavenCentral() } }\n'
        'rootProject.name = "w2a"\ninclude(":app")\n')
    open(os.path.join(proj, "build.gradle.kts"), "w").write(
        'plugins {\n'
        '    id("com.android.application") version "%s" apply false\n'
        '    id("org.jetbrains.kotlin.android") version "%s" apply false\n'
        '}\n' % (CFG["agp"], CFG["kotlin"]))
    open(os.path.join(proj, "gradle.properties"), "w").write(
        "org.gradle.jvmargs=%s\nandroid.useAndroidX=true\nkotlin.code.style=official\n" % CFG["jvmargs"])
    open(os.path.join(app, "build.gradle.kts"), "w").write(
        'plugins {\n    id("com.android.application")\n    id("org.jetbrains.kotlin.android")\n}\n'
        'android {\n'
        '    namespace = "%s"\n    compileSdk = %d\n'
        '    defaultConfig {\n        applicationId = "%s"\n        minSdk = %d\n        targetSdk = %d\n'
        '        versionCode = %d\n        versionName = "%s"\n    }\n'
        '    buildTypes { release { isMinifyEnabled = false } }\n'
        '    compileOptions { sourceCompatibility = JavaVersion.VERSION_17; targetCompatibility = JavaVersion.VERSION_17 }\n'
        '    kotlinOptions { jvmTarget = "17" }\n}\n'
        % (pkg, CFG["compile_sdk"], pkg, CFG["min_sdk"], CFG["target_sdk"], int(cfgf.get("versionCode") or 1), cfgf.get("versionName") or "1.0"))
    open(os.path.join(app, "src", "main", "AndroidManifest.xml"), "w").write(MANIFEST)
    open(os.path.join(pkgdir, "MainActivity.kt"), "w").write(MAIN_KT.replace("PKG", pkg).replace("START_URL", start))
    open(os.path.join(res, "values", "strings.xml"), "w", encoding="utf-8").write(
        '<resources><string name="app_name">%s</string></resources>\n' % xml_esc(name))
    open(os.path.join(res, "values", "colors.xml"), "w").write(
        '<resources><color name="colorPrimary">%s</color><color name="colorPrimaryDark">%s</color></resources>\n' % (color, darker(color)))
    open(os.path.join(res, "values", "themes.xml"), "w").write(
        '<resources>\n  <style name="AppTheme" parent="android:Theme.Material.Light.NoActionBar">\n'
        '    <item name="android:statusBarColor">@color/colorPrimaryDark</item>\n'
        '    <item name="android:colorPrimary">@color/colorPrimary</item>\n'
        '    <item name="android:colorAccent">@color/colorPrimary</item>\n  </style>\n</resources>\n')

    # ikon: PNG/JPG dari user (Bot sudah mengubah ke PNG bila bisa); default = kotak warna
    icon = None
    for cand in ("icon.png", "icon.jpg", "icon.jpeg"):
        p = os.path.join(os.path.dirname(a.config), cand)
        if os.path.exists(p):
            icon = p
            break
    if icon:
        head = open(icon, "rb").read(4)
        ext = ".png" if head[:4] == b"\x89PNG" else ".jpg"
        shutil.copy(icon, os.path.join(res, "drawable", "ic_launcher" + ext))
    else:
        open(os.path.join(res, "drawable", "ic_launcher.xml"), "w").write(
            '<shape xmlns:android="http://schemas.android.com/apk/res/android" android:shape="oval">'
            '<solid android:color="%s"/><size android:width="96dp" android:height="96dp"/></shape>\n' % color)

    gradle = ensure_gradle(proj)
    write_local_properties(proj)
    if a.step == "deps":
        sh([gradle, "--version", "--no-daemon"], cwd=proj)
        return
    task = "assembleRelease" if mode == "release" else "assembleDebug"
    sh([gradle, task, "--no-daemon", "--stacktrace"], cwd=proj)
    apk = collect_apk(os.path.join(app, "build", "outputs"))
    if apk and "unsigned" in os.path.basename(apk):
        apk = sign_apk(apk)
    finish(apk)


# ───────────────────────── context (untuk AI AutoFix) ─────────────────────────
KEY_FILES = ["pubspec.yaml", "android/build.gradle", "android/build.gradle.kts", "android/app/build.gradle",
             "android/app/build.gradle.kts", "android/settings.gradle", "android/settings.gradle.kts",
             "android/gradle.properties", "android/gradle/wrapper/gradle-wrapper.properties",
             "android/app/src/main/AndroidManifest.xml", "build.gradle", "build.gradle.kts", "settings.gradle",
             "settings.gradle.kts", "gradle.properties", "gradle/wrapper/gradle-wrapper.properties",
             "app/build.gradle", "app/build.gradle.kts", "app/src/main/AndroidManifest.xml"]


def cmd_context(a):
    base = a.src if os.path.isdir(a.src) else "."
    if os.path.exists(os.path.join(OUT, ".native_root")):
        base = open(os.path.join(OUT, ".native_root")).read().strip() or base
    files = {}
    for rel in KEY_FILES:
        p = os.path.join(base, rel)
        if os.path.isfile(p) and os.path.getsize(p) < 40000:
            files[rel] = open(p, encoding="utf-8", errors="replace").read()
    tail = ""
    if os.path.exists(LOG):
        tail = "".join(open(LOG, encoding="utf-8", errors="replace").readlines()[-220:])
    json.dump({"type": a.type, "files": files, "log_tail": tail}, open(os.path.join(OUT, "context.json"), "w"))


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("prepare"); p.add_argument("--zip", required=True); p.add_argument("--out", required=True); p.add_argument("--type", default="flutter"); p.set_defaults(f=cmd_prepare)
    p = sp.add_parser("autofix"); p.add_argument("--type", required=True); p.add_argument("--src", required=True); p.set_defaults(f=cmd_autofix)
    p = sp.add_parser("flutter"); p.add_argument("--src", required=True); p.add_argument("--mode", default="release"); p.add_argument("--step", default="build"); p.set_defaults(f=cmd_flutter)
    p = sp.add_parser("native"); p.add_argument("--src", required=True); p.add_argument("--mode", default="release"); p.add_argument("--step", default="build"); p.set_defaults(f=cmd_native)
    p = sp.add_parser("web"); p.add_argument("--config", required=True); p.add_argument("--zip", default=""); p.add_argument("--mode", default="release"); p.add_argument("--step", default="build"); p.set_defaults(f=cmd_web)
    p = sp.add_parser("context"); p.add_argument("--type", required=True); p.add_argument("--src", default="work"); p.set_defaults(f=cmd_context)
    a = ap.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
