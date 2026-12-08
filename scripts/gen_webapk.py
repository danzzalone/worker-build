#!/usr/bin/env python3
"""
gen_webapk.py - pipeline worker BOT BUILD WEB2APK (jalan di GitHub Actions)

Subcommand:
  prepare   ekstrak SELURUH zip ke work/ (tanpa menghapus apa pun), catat root project di out/.root
  autofix   perbaikan aturan awal (local.properties ditimpa, gradle/wrapper/repo/namespace dst.)
  flutter   flutter pub get / build apk  (loop auto-fix s.d. MAX_ATTEMPTS)
  native    gradle assemble (Java/Kotlin)  (loop auto-fix)
  web       generate project WebView lalu build
  context   tulis out/context.json (untuk AI bot) + out/result.json

KEBIJAKAN BUILD (v3):
  1. ZIP asli tidak pernah diubah (semua kerja di salinan hasil ekstrak) dan tidak ada ZIP yang ditolak.
  2. Percobaan 1 = "apa adanya": hanya menyesuaikan lingkungan (local.properties, JDK, versi Flutter, ~/.gradle) -
     TANPA mengedit gradle/dart milik project, sehingga dependensi lama tetap didukung.
  3. Gagal -> perbaikan berbasis log (namespace, repo, SDK, wrapper...), lalu upgrade bertahap (Flutter stable,
     AGP/Kotlin/Gradle terbaru) hanya bila perlu.

ATURAN EMAS: tidak ada file/folder project user yang dihapus. Yang salah ditimpa / dikomentari
('# [danzz-orig] ...') / dicadangkan (.danzz_backup), bukan dihapus.
Hanya library standar Python.
"""
import argparse, glob, json, os, re, shutil, subprocess, sys, tempfile, time, urllib.request, zipfile

# ───────────── KONFIGURASI PUSAT (perbarui berkala: Gradle/AGP/Kotlin/SDK) ─────────────
CFG = {
    "gradle": "8.14.3",          # dipakai bila project tak punya wrapper / perlu dinaikkan
    "agp": "8.11.1",             # AGP untuk Web2APK & modernisasi
    "kotlin": "2.1.21",
    "compile_sdk": 36,
    "target_sdk": 36,
    "min_sdk": 21,
    "jvmargs": "-Xmx4g -XX:MaxMetaspaceSize=1g -Dfile.encoding=UTF-8",
    "max_attempts": 5,
    "max_extract_bytes": 6 * 1024 ** 3,
    "max_files": 200000,
    "max_patch_bytes": 200 * 1024,
    "max_patches": 12,
}
# AGP (major.minor) -> Gradle minimum yang diwajibkan
AGP_GRADLE = {
    (4, 0): "6.1.1", (4, 1): "6.5", (4, 2): "6.7.1", (7, 0): "7.0.2", (7, 1): "7.2", (7, 2): "7.3.3",
    (7, 3): "7.4", (7, 4): "7.5", (8, 0): "8.0", (8, 1): "8.0", (8, 2): "8.2", (8, 3): "8.4", (8, 4): "8.6",
    (8, 5): "8.7", (8, 6): "8.7", (8, 7): "8.9", (8, 8): "8.10.2", (8, 9): "8.11.1", (8, 10): "8.11.1",
    (8, 11): "8.13", (8, 12): "8.13", (8, 13): "8.13",
}
# library lama bermasalah -> versi aman (diterapkan hanya bila kode versi lebih rendah)
LIB_MIN = {
    "androidx.appcompat:appcompat": "1.7.0", "androidx.core:core-ktx": "1.15.0", "androidx.core:core": "1.15.0",
    "com.google.android.material:material": "1.12.0", "androidx.constraintlayout:constraintlayout": "2.2.0",
    "org.jetbrains.kotlin:kotlin-stdlib": None,
}
OUT = "out"
LOG = os.path.join(OUT, "build.log")
os.makedirs(OUT, exist_ok=True)
T0 = time.time()
STATE = {"fixes": [], "attempts": 0, "notes": [], "type": "", "mode": "release"}


def log(*a):
    msg = " ".join(str(x) for x in a)
    print(msg, flush=True)
    with open(LOG, "a", encoding="utf-8", errors="replace") as f:
        f.write(msg + "\n")


def fixed(msg):
    STATE["fixes"].append(msg)
    log("AUTOFIX:", msg)


def env_extra():
    p = os.path.join(OUT, ".env.json")
    return json.load(open(p)) if os.path.exists(p) else {}


def set_env(k, v):
    e = env_extra()
    e[k] = v
    json.dump(e, open(os.path.join(OUT, ".env.json"), "w"))


def sh(cmd, cwd=None, env=None, check=True, capture=None, timeout=3300):
    """jalankan perintah; output ke log; capture=list untuk menampung baris"""
    log("$", cmd if isinstance(cmd, str) else " ".join(cmd))
    e = dict(os.environ)
    e.update(env_extra())
    if env:
        e.update(env)
    pre = []
    if e.get("FLUTTER_HOME") and os.path.isdir(os.path.join(e["FLUTTER_HOME"], "bin")):
        pre.append(os.path.join(e["FLUTTER_HOME"], "bin"))
    if e.get("JAVA_HOME") and os.path.isdir(os.path.join(e["JAVA_HOME"], "bin")):
        pre.append(os.path.join(e["JAVA_HOME"], "bin"))
    if pre:
        e["PATH"] = os.pathsep.join(pre + [e.get("PATH", "")])
    p = subprocess.Popen(cmd, cwd=cwd, env=e, shell=isinstance(cmd, str), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, errors="replace")
    t_end = time.time() + timeout
    with open(LOG, "a", encoding="utf-8", errors="replace") as f:
        for line in p.stdout:
            sys.stdout.write(line)
            f.write(line)
            if capture is not None:
                capture.append(line)
            if time.time() > t_end:
                p.kill()
                log("!! timeout langkah")
                break
    p.wait()
    if check and p.returncode != 0:
        log("!! perintah gagal dengan kode", p.returncode)
        raise SystemExit(p.returncode)
    return p.returncode


def read(p):
    return open(p, encoding="utf-8", errors="replace").read()


def write(p, t):
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    open(p, "w", encoding="utf-8", newline="\n").write(t)


# ───────────────────────── prepare ─────────────────────────
def clean_member(name):
    """normalisasi nama entri ZIP (tanpa menolak): buang '..', drive/awalan '/', backslash -> '/'"""
    name = name.replace("\\", "/")
    parts = [p for p in name.split("/") if p not in ("", ".", "..")]
    parts = [re.sub(r"^[A-Za-z]:$", "", p) for p in parts]
    return "/".join(p for p in parts if p) + ("/" if name.endswith("/") and parts else "")


def safe_extract(zip_path, dest):
    """ekstrak SEMUA entri. Path aneh dinormalisasi (tidak ada ZIP yang ditolak karena path)."""
    total, count = 0, 0
    os.makedirs(dest, exist_ok=True)
    real = os.path.realpath(dest)
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            raw = info.filename
            if raw.startswith("__MACOSX/") or raw.endswith(".DS_Store"):
                continue
            name = clean_member(raw)
            if not name:
                continue
            target = os.path.realpath(os.path.join(dest, name))
            if not (target == real or target.startswith(real + os.sep)):
                continue  # tak mungkin setelah dinormalisasi; pengaman terakhir
            count += 1
            total += info.file_size
            if count > CFG["max_files"] or total > CFG["max_extract_bytes"]:
                log("PERINGATAN: ZIP sangat besar, ekstrak dihentikan di batas aman")
                break
            if name.endswith("/") or info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            try:
                with z.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
            except Exception as e:  # entri rusak: lewati, build tetap jalan
                log("PERINGATAN: entri dilewati", name, e)
                continue
            if os.path.basename(target) in ("gradlew", "gradlew.bat"):
                os.chmod(target, 0o755)


SKIP_DIRS = {".git", "build", ".dart_tool", "node_modules", ".gradle", ".idea", "Pods", ".danzz_backup"}


def walk(base):
    for dp, dn, fn in os.walk(base):
        dn[:] = [d for d in dn if d not in SKIP_DIRS]
        yield dp, dn, fn


def find_roots(base, markers, exclude=("example", "test", "tests")):
    out = []
    for dp, dn, fn in walk(base):
        rel = os.path.relpath(dp, base)
        parts = [] if rel == "." else rel.split(os.sep)
        if any(p in exclude for p in parts):
            continue
        if any(m in fn for m in markers):
            out.append((len(parts), dp))
    out.sort()
    return [d for _, d in out]


def is_flutter_pubspec(p):
    try:
        t = read(p)
        return re.search(r"sdk:\s*flutter\b", t) is not None or re.search(r"^flutter:\s*$", t, re.M) is not None
    except Exception:
        return False


def detect_type(base):
    """tipe ditentukan dari ISI hasil ekstrak (bukan tebakan bot): flutter > native > web"""
    for d in find_roots(base, ["pubspec.yaml"]):
        if is_flutter_pubspec(os.path.join(d, "pubspec.yaml")):
            return "flutter"
    if detect_root(base, "native"):
        return "native"
    if find_roots(base, ["pubspec.yaml"]):
        return "flutter"
    return None


def detect_root(base, typ):
    if typ == "flutter":
        for d in find_roots(base, ["pubspec.yaml"]):
            if is_flutter_pubspec(os.path.join(d, "pubspec.yaml")):
                return d
        c = find_roots(base, ["pubspec.yaml"])
        return c[0] if c else None
    roots = find_roots(base, ["settings.gradle", "settings.gradle.kts"])
    if roots:
        # hindari android/ milik flutter
        for d in roots:
            if os.path.exists(os.path.join(os.path.dirname(d), "pubspec.yaml")) and os.path.basename(d) == "android":
                continue
            return d
        return roots[0]
    for d in find_roots(base, ["build.gradle", "build.gradle.kts"]):
        if os.path.isdir(os.path.join(d, "app")):
            return d
    return None


def apply_patches(root, patches_file):
    if not os.path.isfile(patches_file):
        return
    try:
        data = json.load(open(patches_file, encoding="utf-8"))
    except Exception as e:
        log("patches.json rusak:", e)
        return
    real = os.path.realpath(root)
    n = 0
    for p in data.get("patches", [])[: CFG["max_patches"]]:
        rel = str(p.get("path", "")).replace("\\", "/").lstrip("/")
        content = p.get("content")
        if not rel or content is None or ".." in rel.split("/") or not patch_allowed(rel):
            log("patch AI ditolak (di luar whitelist):", rel)
            continue
        if len(content.encode("utf-8")) > CFG["max_patch_bytes"]:
            continue
        target = os.path.realpath(os.path.join(root, rel))
        if not target.startswith(real + os.sep):
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if os.path.exists(target):  # cadangkan versi lama, jangan hilang
            shutil.copy(target, target + ".danzz_orig")
        write(target, content)
        n += 1
        log("AI patch diterapkan:", rel)
    if n:
        STATE["notes"].append("AI patch source: %d file" % n)
    log("total patch AI:", n)


def patch_allowed(rel):
    low = rel.lower()
    base = os.path.basename(low)
    if low.startswith(".github") or "/.github/" in low:
        return False
    if base in ("pubspec.yaml", "pubspec.lock", "local.properties", "gradle.properties") or base.startswith("gradle-wrapper"):
        return False
    if base.endswith((".gradle", ".kts", ".jks", ".keystore")):
        return False
    return base.endswith((".dart", ".kt", ".java", ".xml", ".json", ".html", ".js", ".css", ".txt", ".md"))


def gh_output(**kw):
    p = os.environ.get("GITHUB_OUTPUT")
    if not p:
        return
    with open(p, "a") as f:
        for k, v in kw.items():
            f.write("%s=%s\n" % (k, v))


def cmd_prepare(a):
    work = a.out
    safe_extract(a.zip, work)
    typ = detect_type(work)
    if a.type in ("flutter", "native") and typ and typ != a.type:
        log("deteksi isi ZIP: %s (permintaan bot: %s) -> isi ZIP yang dipakai" % (typ, a.type))
        STATE["notes"].append("tipe dideteksi dari isi ZIP: " + typ)
    typ = typ or (a.type if a.type in ("flutter", "native") else "native")
    root = detect_root(work, typ) or work
    open(os.path.join(OUT, ".root"), "w").write(root)
    open(os.path.join(OUT, ".type"), "w").write(typ)
    log("tipe project:", typ, "| root:", root)
    apply_patches(root, os.path.join(os.path.dirname(a.zip), "patches.json"))
    fv, jv = "stable", "17"
    if typ == "flutter":
        fv = flutter_for_pubspec(root)
        jv = java_for_project(os.path.join(root, "android"))
        STATE["notes"].append("Flutter %s" % fv)
    else:
        jv = java_for_project(root)
    log("toolchain terpilih: flutter=%s java=%s" % (fv, jv))
    gh_output(type=typ, flutter_version=("" if fv == "stable" else fv), java=jv)
    # proyek hybrid (Capacitor/Cordova/Ionic/RN): best-effort npm
    if typ == "native":
        base = root if os.path.exists(os.path.join(root, "package.json")) else os.path.dirname(root)
        if os.path.exists(os.path.join(base, "package.json")):
            if not os.path.isdir(os.path.join(base, "node_modules")):
                sh("npm install --no-audit --no-fund --legacy-peer-deps", cwd=base, check=False, timeout=900)
            if glob.glob(os.path.join(base, "capacitor.config.*")):
                sh("npx cap sync android", cwd=base, check=False, timeout=600)
            if os.path.basename(root) != "android" and glob.glob(os.path.join(base, "android", "settings.gradle*")):
                open(os.path.join(OUT, ".root"), "w").write(os.path.join(base, "android"))
                log("root hybrid diubah ke", os.path.join(base, "android"))


def project_root(src):
    p = os.path.join(OUT, ".root")
    if os.path.exists(p):
        r = open(p).read().strip()
        if r and os.path.isdir(r):
            return r
    return src


# ───────────────────────── util Android / gradle ─────────────────────────
def sdk_root():
    return os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or "/usr/local/lib/android/sdk"


def flutter_sdk():
    f = shutil.which("flutter")
    if not f:
        return None
    return os.path.dirname(os.path.dirname(os.path.realpath(f)))


def fix_local_properties(d, flutter=False):
    """TIDAK dihapus: ditimpa agar cocok runner; baris lama yang beda dikomentari."""
    p = os.path.join(d, "local.properties")
    want = {"sdk.dir": sdk_root()}
    fs = flutter_sdk() if flutter else None
    if fs:
        want["flutter.sdk"] = fs
    old = read(p).splitlines() if os.path.exists(p) else []
    keep, seen = [], set()
    for line in old:
        m = re.match(r"^\s*([\w.]+)\s*=\s*(.*)$", line)
        if not m or line.lstrip().startswith("#"):
            keep.append(line)
            continue
        k, v = m.group(1), m.group(2).strip()
        if k in want:
            if v == want[k]:
                keep.append(line)
                seen.add(k)
            else:
                keep.append("# [danzz-orig] " + line)
            continue
        if k in ("ndk.dir", "cmake.dir") and not os.path.isdir(v):
            keep.append("# [danzz-orig] " + line)
            continue
        if re.match(r"^(\w:\\|/Users/|/home/)", v) and k not in ("flutter.versionName", "flutter.versionCode", "flutter.buildMode"):
            keep.append("# [danzz-orig] " + line)  # path mesin lokal lain
            continue
        keep.append(line)
    for k, v in want.items():
        if k not in seen:
            keep.append("%s=%s" % (k, v))
    new = "\n".join(keep).rstrip("\n") + "\n"
    if not os.path.exists(p) or new != read(p):
        write(p, new)
        fixed("local.properties ditimpa/disesuaikan: " + os.path.relpath(p))
    return p


def gradle_files(root):
    out = []
    for dp, dn, fn in walk(root):
        for f in fn:
            if f.endswith((".gradle", ".gradle.kts")):
                out.append(os.path.join(dp, f))
    return out


def edit_file(p, fn, why):
    try:
        t = read(p)
    except Exception:
        return False
    n = fn(t)
    if n != t:
        write(p, n)
        fixed("%s: %s" % (os.path.relpath(p), why))
        return True
    return False


def ver_tuple(v):
    return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", str(v))[:3])


def find_agp(root):
    for p in gradle_files(root):
        t = read(p)
        m = re.search(r"com\.android\.tools\.build:gradle:([\d.]+)", t) or \
            re.search(r"com\.android\.(?:application|library)[\"']\)?\s*version\s*\(?[\"']([\d.]+)", t)
        if m:
            return m.group(1)
    return None


def gradle_for_agp(agp):
    v = ver_tuple(agp)
    key = (v[0], v[1])
    if key in AGP_GRADLE:
        return AGP_GRADLE[key]
    return CFG["gradle"] if v >= (8, 0) else "7.6.4"


def wrapper_version(root):
    wp = os.path.join(root, "gradle", "wrapper", "gradle-wrapper.properties")
    if os.path.exists(wp):
        m = re.search(r"gradle-([\d.]+(?:-\w+)?)-(?:bin|all)\.zip", read(wp))
        return m.group(1) if m else None
    return None


def write_wrapper_props(root, ver):
    wp = os.path.join(root, "gradle", "wrapper", "gradle-wrapper.properties")
    base = ("distributionBase=GRADLE_USER_HOME\ndistributionPath=wrapper/dists\n"
            "distributionUrl=https\\://services.gradle.org/distributions/gradle-%s-bin.zip\n"
            "zipStoreBase=GRADLE_USER_HOME\nzipStorePath=wrapper/dists\n" % ver)
    if os.path.exists(wp):
        t = read(wp)
        n = re.sub(r"distributionUrl=.*", "distributionUrl=https\\\\://services.gradle.org/distributions/gradle-%s-bin.zip" % ver, t)
        n = n.replace("http\\://", "https\\://")
        if n != t:
            shutil.copy(wp, wp + ".danzz_orig")
            write(wp, n)
            fixed("gradle-wrapper -> Gradle %s" % ver)
    else:
        write(wp, base)
        fixed("gradle-wrapper.properties dibuat (Gradle %s)" % ver)


def ensure_gradle_common(root, flutter_dir=False):
    """perbaikan aturan lembut yang aman diterapkan sebelum build"""
    gp = os.path.join(root, "gradle.properties")
    want = {"org.gradle.jvmargs": CFG["jvmargs"], "android.useAndroidX": "true", "android.enableJetifier": "true",
            "org.gradle.daemon": "false", "org.gradle.parallel": "true"}
    txt = read(gp) if os.path.exists(gp) else ""
    add = []
    for k, v in want.items():
        m = re.search(r"^\s*" + re.escape(k) + r"\s*=(.*)$", txt, re.M)
        if not m:
            add.append("%s=%s" % (k, v))
        elif k == "org.gradle.jvmargs" and "Xmx" in m.group(1):
            x = re.search(r"-Xmx(\d+)([mMgG])", m.group(1))
            mb = int(x.group(1)) * (1024 if x.group(2).lower() == "g" else 1) if x else 0
            if mb < 3072:
                txt = txt.replace(m.group(0), "# [danzz-orig] " + m.group(0) + "\norg.gradle.jvmargs=" + CFG["jvmargs"])
                fixed("gradle.properties: jvmargs dinaikkan")
    if add or txt != (read(gp) if os.path.exists(gp) else ""):
        write(gp, txt.rstrip("\n") + ("\n" if txt else "") + "\n".join(add) + "\n")
        if add:
            fixed("gradle.properties: tambah " + ", ".join(a.split("=")[0] for a in add))
    gw = os.path.join(root, "gradlew")
    if os.path.exists(gw):
        b = open(gw, "rb").read()
        if b"\r\n" in b:
            open(gw, "wb").write(b.replace(b"\r\n", b"\n"))
            fixed("gradlew CRLF -> LF")
        os.chmod(gw, 0o755)
    for p in gradle_files(root):
        def f(t):
            n = re.sub(r"\bjcenter\(\)", "mavenCentral()", t)
            n = n.replace("http://services.gradle.org", "https://services.gradle.org")
            n = re.sub(r"maven\s*\{\s*url\s*['\"]http://([^'\"]+)['\"]", lambda m: "maven { url 'https://%s'" % m.group(1), n)
            n = re.sub(r"jcenter\s*\{[^}]*\}", "mavenCentral()", n)
            return n
        edit_file(p, f, "repo/URL usang diperbaiki (jcenter/http)")
    # repositories wajib
    for p in gradle_files(root):
        b = os.path.basename(p)
        if b in ("build.gradle", "settings.gradle") and os.path.dirname(p) == root:
            def g(t):
                if "allprojects" in t and "repositories" in t and "google()" not in t and "google {" not in t:
                    return re.sub(r"(allprojects\s*\{\s*repositories\s*\{)", r"\1\n        google()\n        mavenCentral()", t, 1)
                return t
            edit_file(p, g, "tambah google()/mavenCentral()")
    # wrapper cocok AGP
    agp = find_agp(root)
    wv = wrapper_version(root)
    if agp:
        need = gradle_for_agp(agp)
        if wv and ver_tuple(wv) < ver_tuple(need):
            write_wrapper_props(root, need)
        elif not wv and not os.path.exists(os.path.join(root, "gradlew")):
            write_wrapper_props(root, need)
    elif wv:
        write_wrapper_props(root, wv)  # hanya normalisasi https
    return agp


def inject_namespace(root):
    """AGP 8+ wajib namespace; ambil dari package manifest / applicationId"""
    n = 0
    for p in gradle_files(root):
        if not re.search(r"com\.android\.(application|library)|apply plugin: ['\"]com\.android", read(p)):
            continue
        t = read(p)
        if re.search(r"\bnamespace\b", t):
            continue
        d = os.path.dirname(p)
        pkg = None
        for mf in (os.path.join(d, "src", "main", "AndroidManifest.xml"), os.path.join(d, "AndroidManifest.xml")):
            if os.path.exists(mf):
                m = re.search(r'package\s*=\s*"([\w.]+)"', read(mf))
                if m:
                    pkg = m.group(1)
                    break
        if not pkg:
            m = re.search(r"applicationId\s*=?\s*[\"']([\w.]+)[\"']", t)
            pkg = m.group(1) if m else None
        if not pkg:
            continue
        kts = p.endswith(".kts")
        ns = 'namespace = "%s"' % pkg if kts else "namespace '%s'" % pkg
        n2 = re.sub(r"(\bandroid\s*\{)", r"\1\n    " + ns, t, 1)
        if n2 != t:
            write(p, n2)
            fixed("namespace %s ditambah di %s" % (pkg, os.path.relpath(p)))
            n += 1
    return n


def bump_sdk(root, compile_sdk=None, min_sdk=None):
    for p in gradle_files(root):
        def f(t):
            n = t
            if compile_sdk:
                def cs(m):
                    return m.group(0) if int(m.group(2)) >= compile_sdk else m.group(1) + str(compile_sdk)
                n = re.sub(r"(compileSdk(?:Version)?\s*=?\s*)(\d+)", cs, n)
                n = re.sub(r"(compileSdkVersion\s*\(?)(\d+)", cs, n)
            if min_sdk:
                def ms(m):
                    return m.group(0) if int(m.group(2)) >= min_sdk else m.group(1) + str(min_sdk)
                n = re.sub(r"(minSdk(?:Version)?\s*=?\s*)(\d+)", ms, n)
            return n
        edit_file(p, f, "SDK dinaikkan (compile=%s min=%s)" % (compile_sdk, min_sdk))


def modernize(root):
    """AGP/Kotlin/Gradle sangat lama -> versi modern (hanya saat retry)"""
    agp = find_agp(root)
    if not agp:
        return
    for p in gradle_files(root):
        def f(t):
            n = re.sub(r"(com\.android\.tools\.build:gradle:)[\d.]+", r"\g<1>" + CFG["agp"], t)
            n = re.sub(r"(id\s*\(?[\"']com\.android\.(?:application|library)[\"']\)?\s*version\s*\(?[\"'])[\d.]+", r"\g<1>" + CFG["agp"], n)
            n = re.sub(r"(org\.jetbrains\.kotlin:kotlin-gradle-plugin:)[\d.]+", r"\g<1>" + CFG["kotlin"], n)
            n = re.sub(r"(ext\.kotlin_version\s*=\s*['\"])[\d.]+", r"\g<1>" + CFG["kotlin"], n)
            n = re.sub(r"(id\s*\(?[\"']org\.jetbrains\.kotlin\.android[\"']\)?\s*version\s*\(?[\"'])[\d.]+", r"\g<1>" + CFG["kotlin"], n)
            return n
        edit_file(p, f, "AGP/Kotlin dimodernisasi")
    write_wrapper_props(root, gradle_for_agp(CFG["agp"]))
    inject_namespace(root)
    bump_sdk(root, compile_sdk=CFG["compile_sdk"], min_sdk=CFG["min_sdk"])
    # package= di manifest dilarang AGP 8 -> komentari tidak perlu, AGP hanya warning bila namespace sama


def key_properties_fallback(root):
    """gradle merujuk key.properties tetapi tidak ada -> buat (menambah, bukan menghapus)"""
    for p in gradle_files(root):
        if "key.properties" in read(p):
            kp = os.path.join(os.path.dirname(p), "key.properties")
            cand = [os.path.join(os.path.dirname(p), "key.properties"), os.path.join(os.path.dirname(os.path.dirname(p)), "key.properties"),
                    os.path.join(root, "key.properties")]
            if not any(os.path.exists(c) for c in cand):
                ks = keystore()
                for c in cand[:2]:
                    write(c, "storePassword=w2apass\nkeyPassword=w2apass\nkeyAlias=w2a\nstoreFile=%s\n" % os.path.abspath(ks))
                fixed("key.properties tidak ada -> dibuat memakai keystore uji")
            return True
    return False



# ───────────────────────── toolchain yang COCOK dengan project ─────────────────────────
DART_FLUTTER = [((3, 10), "stable"), ((3, 9), "3.35.7"), ((3, 8), "3.32.8"), ((3, 7), "3.29.3"), ((3, 6), "3.27.4"), ((3, 5), "3.24.5"), ((3, 4), "3.22.3"),
                ((3, 3), "3.19.6"), ((3, 2), "3.16.9"), ((3, 1), "3.13.9"), ((3, 0), "3.10.6")]
FLUTTER_DART2 = "3.7.12"  # Flutter terakhir berbasis Dart 2.x (mendukung null-safety sound/unsound)


def release_for_dart(dm):
    """Flutter stable PALING LAMA yang Dart-nya >= batas bawah project (patch terbaru dari minor itu).
    Sengaja tidak memilih versi terbaru: Flutter baru menuntut Gradle/AGP/Kotlin baru yang membuat project lama gagal."""
    try:
        req = urllib.request.Request("https://storage.googleapis.com/flutter_infra_release/releases/releases_linux.json", headers={"User-Agent": "danzz"})
        data = json.loads(urllib.request.urlopen(req, timeout=25).read().decode())
    except Exception as e:
        log("releases_linux.json tidak terjangkau -> tabel bawaan:", str(e)[:80])
        return None
    best = {}
    for r in data.get("releases", []):
        if r.get("channel") != "stable":
            continue
        m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", str(r.get("version", "")))
        d = re.match(r"(\d+)\.(\d+)", str(r.get("dart_sdk_version", "")))
        if not m or not d:
            continue
        fv = tuple(int(x) for x in m.groups())
        dv = (int(d.group(1)), int(d.group(2)))
        if dv < dm:
            continue
        key = fv[:2]
        if key not in best or fv > best[key][0]:
            best[key] = (fv, dv)
    if not best:
        return None
    k = min(best, key=lambda x: (best[x][1], x))
    return ".".join(str(x) for x in best[k][0])


def flutter_for_pubspec(root):
    """pilih versi Flutter yang cocok dengan project (fvm > batas bawah Dart di pubspec). 'stable' = terbaru"""
    for f in (".fvmrc", os.path.join(".fvm", "fvm_config.json"), "fvm_config.json"):
        pth = os.path.join(root, f)
        if os.path.exists(pth):
            m = re.search(r"(\d+\.\d+\.\d+)", read(pth))
            if m:
                return m.group(1)
    try:
        t = read(os.path.join(root, "pubspec.yaml"))
    except Exception:
        return "stable"
    env = re.search(r"^environment:\s*\n((?:[ \t]+.*\n?)+)", t, re.M)
    blk = env.group(1) if env else ""
    m = re.search(r"^[ \t]+sdk:\s*[\"']?([^\"'\n#]+)", blk, re.M)
    if not m:
        return "stable"
    low = re.search(r"(?:>=|\^)?\s*(\d+)\.(\d+)", m.group(1))
    if not low:
        return "stable"
    dm = (int(low.group(1)), int(low.group(2)))
    if dm[0] < 3:
        return FLUTTER_DART2
    rel = release_for_dart(dm)
    if rel:
        return rel
    for lim, ver in DART_FLUTTER:
        if dm >= lim:
            return ver
    return "stable"


def java_for_project(root):
    """JDK sesuai Gradle yang dipakai project (wrapper) - Gradle lama tidak jalan di JDK baru"""
    gv = wrapper_version(root) or gradle_for_agp(find_agp(root) or "8.0")
    v = ver_tuple(gv)
    if v < (5, 0):
        return "8"
    if v < (7, 3):
        return "11"
    return "17"


def use_java(ver):
    for k in ("JAVA_HOME_%s_X64" % ver, "JAVA_HOME_%s_arm64" % ver):
        jh = os.environ.get(k)
        if jh and os.path.isdir(jh):
            set_env("JAVA_HOME", jh)
            log("JDK dipakai:", ver, jh)
            return jh
    for c in glob.glob("/usr/lib/jvm/*%s*" % ver):
        if os.path.isdir(os.path.join(c, "bin")):
            set_env("JAVA_HOME", c)
            log("JDK dipakai:", ver, c)
            return c
    log("JDK %s tidak tersedia di runner, memakai bawaan" % ver)
    return None


INIT_GRADLE = """// dibuat otomatis oleh worker: memperbaiki repositori mati TANPA mengubah file project
def danzzFix = { repos ->
    try {
        repos.all { r ->
            if (r instanceof MavenArtifactRepository) {
                def u = r.url.toString()
                if (u.contains('jcenter.bintray.com') || u.contains('jfrog.bintray.com') || u.contains('dl.bintray.com')) {
                    r.url = 'https://repo.maven.apache.org/maven2/'
                } else if (u.startsWith('http://') && !u.contains('localhost') && !u.contains('127.0.0.1') && !u.contains('10.0.2.2')) {
                    r.url = 'https://' + u.substring(7)
                }
            }
        }
    } catch (Throwable ignored) { }
}
try { gradle.settingsEvaluated { s -> try { danzzFix(s.pluginManagement.repositories) } catch (Throwable ignored) { } } } catch (Throwable ignored) { }
allprojects {
    try { danzzFix(project.buildscript.repositories) } catch (Throwable ignored) { }
    try { danzzFix(project.repositories) } catch (Throwable ignored) { }
}
"""


def user_gradle_setup():
    """pengaturan Gradle level pengguna (~/.gradle): tidak menyentuh file project"""
    gh = os.path.join(os.path.expanduser("~"), ".gradle")
    os.makedirs(os.path.join(gh, "init.d"), exist_ok=True)
    gp = os.path.join(gh, "gradle.properties")
    old = read(gp) if os.path.exists(gp) else ""
    add = []
    for k, v in (("org.gradle.jvmargs", CFG["jvmargs"]), ("org.gradle.daemon", "false")):
        if not re.search(r"^\s*" + re.escape(k) + r"\s*=", old, re.M):
            add.append("%s=%s" % (k, v))
    if add:
        write(gp, old.rstrip("\n") + ("\n" if old else "") + "\n".join(add) + "\n")
    write(os.path.join(gh, "init.d", "danzz.gradle"), INIT_GRADLE)


def sdk_install(pkgs):
    sm = os.path.join(sdk_root(), "cmdline-tools", "latest", "bin", "sdkmanager")
    if not os.path.exists(sm):
        c = glob.glob(os.path.join(sdk_root(), "cmdline-tools", "*", "bin", "sdkmanager"))
        sm = c[0] if c else shutil.which("sdkmanager")
    if not sm or not pkgs:
        return
    sh("yes | %s %s 2>&1 | tail -4; true" % (sm, " ".join("'%s'" % p for p in sorted(pkgs))), check=False, timeout=900)


def preinstall_sdk(root):
    """pasang platform / build-tools / NDK yang diminta project (agar project lama tidak gagal 'failed to find ...')"""
    pk = set()
    for gf in gradle_files(root):
        try:
            t = read(gf)
        except Exception:
            continue
        for m in re.finditer(r"(?:compileSdk(?:Version)?|targetSdk(?:Version)?)\s*=?\s*\(?\s*(\d{2})\b", t):
            v = int(m.group(1))
            if 16 <= v <= 36 and not os.path.isdir(os.path.join(sdk_root(), "platforms", "android-%d" % v)):
                pk.add("platforms;android-%d" % v)
        for m in re.finditer(r"buildToolsVersion\s*=?\s*[\"']([\d.]+)[\"']", t):
            if not os.path.isdir(os.path.join(sdk_root(), "build-tools", m.group(1))):
                pk.add("build-tools;" + m.group(1))
        for m in re.finditer(r"ndkVersion\s*=?\s*[\"']([\d.]+)[\"']", t):
            if not os.path.isdir(os.path.join(sdk_root(), "ndk", m.group(1))):
                pk.add("ndk;" + m.group(1))
    if pk:
        fixed("SDK diminta project dipasang: " + ", ".join(sorted(pk)))
        sdk_install(pk)


def install_flutter(ver):
    """pasang Flutter versi lain (dipakai pada percobaan upgrade). ver='stable' = terbaru"""
    dst = os.path.join(os.environ.get("RUNNER_TEMP", tempfile.gettempdir()), "flutter-" + ver)
    if not os.path.isdir(os.path.join(dst, "bin")):
        rc = sh(["git", "clone", "--depth", "1", "-b", ver, "https://github.com/flutter/flutter.git", dst], check=False, timeout=900)
        if rc != 0:
            log("gagal memasang Flutter", ver)
            return False
    set_env("FLUTTER_HOME", dst)
    sh(["flutter", "--version"], check=False, timeout=600)
    sh(["flutter", "precache", "--android"], check=False, timeout=1200)
    fixed("Flutter diganti ke %s untuk percobaan berikut" % ver)
    return True


def setup_toolchain(root, flutter_project=False):
    user_gradle_setup()
    jv = java_for_project(root)
    use_java(jv)
    STATE["notes"].append("JDK %s" % jv)
    preinstall_sdk(root)

# ───────────────────────── Android toolchain ─────────────────────────
def build_tools():
    base = os.path.join(sdk_root(), "build-tools")
    if not os.path.isdir(base):
        return None
    vers = sorted(os.listdir(base), key=ver_tuple)
    return os.path.join(base, vers[-1]) if vers else None


def sdk_prepare(need_platform=None):
    sm = os.path.join(sdk_root(), "cmdline-tools", "latest", "bin", "sdkmanager")
    if not os.path.exists(sm):
        c = glob.glob(os.path.join(sdk_root(), "cmdline-tools", "*", "bin", "sdkmanager"))
        sm = c[0] if c else shutil.which("sdkmanager")
    if not sm:
        log("sdkmanager tidak ditemukan (lewati)")
        return
    sh("yes | %s --licenses > /dev/null 2>&1; true" % sm, check=False, timeout=240)
    if need_platform:
        sh("yes | %s 'platforms;android-%s' 2>&1 | tail -3; true" % (sm, need_platform), check=False, timeout=420)


def ensure_gradle(d):
    gw = os.path.join(d, "gradlew")
    if os.path.exists(gw) and not os.path.exists(os.path.join(OUT, ".use_system_gradle")) and \
            os.path.exists(os.path.join(d, "gradle", "wrapper", "gradle-wrapper.jar")):
        os.chmod(gw, 0o755)
        return "./gradlew"
    ver = wrapper_version(d) or gradle_for_agp(find_agp(d) or CFG["agp"])
    dst = os.path.join(os.environ.get("RUNNER_TEMP", tempfile.gettempdir()), "gradle-" + ver)
    exe = os.path.join(dst, "gradle-" + ver, "bin", "gradle")
    if not os.path.exists(exe):
        url = "https://services.gradle.org/distributions/gradle-%s-bin.zip" % ver
        log("unduh Gradle", ver)
        z = dst + ".zip"
        for i in range(3):
            try:
                urllib.request.urlretrieve(url, z)
                break
            except Exception as e:
                log("unduh gagal, ulang:", e)
                time.sleep(3)
        zipfile.ZipFile(z).extractall(dst)
        os.chmod(exe, 0o755)
    return exe


def keystore():
    ks = os.path.join(OUT, "w2a.jks")
    if not os.path.exists(ks):
        sh(["keytool", "-genkeypair", "-v", "-keystore", ks, "-storepass", "w2apass", "-keypass", "w2apass",
            "-alias", "w2a", "-keyalg", "RSA", "-keysize", "2048", "-validity", "10000",
            "-dname", "CN=Danzz Build, OU=Bot, O=Web2APK, C=ID"])
    return ks


def sign_apk(apk):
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


def collect_apk(search_root):
    apks = [p for p in glob.glob(os.path.join(search_root, "**", "*.apk"), recursive=True)
            if "/intermediates/" not in p and "androidTest" not in p]
    if not apks:
        return None
    signed = [p for p in apks if "unsigned" not in p]
    pool = signed or apks
    pool.sort(key=lambda p: os.path.getsize(p), reverse=True)
    return pool[0]


def finish(apk):
    if not apk:
        log("!! APK tidak ditemukan setelah build")
        raise SystemExit(3)
    shutil.copy(apk, os.path.join(OUT, "app.apk"))
    log("APK siap:", apk, os.path.getsize(apk), "bytes")


# ───────────────────────── analisis log + fix berbasis aturan ─────────────────────────
ERR_PATTERNS = [
    re.compile(r"(?:file://)?(?P<f>[\w./\\:-]*?[\w-]+\.dart):(?P<l>\d+):(?P<c>\d+):\s*(?:Error|error):\s*(?P<m>.*)"),
    re.compile(r"e:\s*(?:file://)?(?P<f>[^\s:]+\.kt):?\s*\(?(?P<l>\d+),\s*(?P<c>\d+)\)?:?\s*(?P<m>.*)"),
    re.compile(r"(?P<f>[^\s:]+\.java):(?P<l>\d+):\s*error:\s*(?P<m>.*)"),
    re.compile(r"(?P<f>[^\s:]+\.xml):(?P<l>\d+)(?::(?P<c>\d+))?[^:]*:\s*(?:error|AAPT:\s*error):?\s*(?P<m>.*)", re.I),
]


def parse_errors(text, root):
    errs, seen = [], set()
    for line in text.splitlines():
        for rx in ERR_PATTERNS:
            m = rx.search(line)
            if not m:
                continue
            f = m.group("f").replace("\\", "/")
            if root and root in f:
                f = f.split(root.rstrip("/") + "/", 1)[-1]
            f = re.sub(r"^.*?/(lib/.*)$", r"\1", f) if "/lib/" in f and not f.startswith("lib/") else f
            k = (f, m.group("l"), m.group("m")[:40])
            if k in seen:
                continue
            seen.add(k)
            errs.append({"file": f, "line": int(m.group("l")), "col": int(m.group("c") or 0) if "c" in rx.groupindex else 0,
                         "msg": m.group("m").strip()[:300]})
            break
    return errs[:40]


def apply_fixes_from_log(text, root, typ, attempt):
    """kembalikan list perbaikan yang diterapkan (kosong = tidak ada yang bisa dilakukan aturan)"""
    before = len(STATE["fixes"])
    low = text
    if re.search(r"Namespace not specified|namespace.*not.*specified|Incorrect package=.*namespace", low):
        inject_namespace(root)
        if typ == "flutter":
            fix_pub_cache_namespaces(os.path.dirname(root) if os.path.basename(root) == "android" else root)
    m = re.search(r"requires libraries and applications that\s+depend on it to compile against version (\d+)", low) or \
        re.search(r"compileSdkVersion\s*(?:is|of)?\s*(\d+)\s*or higher|compile against (?:Android SDK|version) (\d+)", low)
    if m:
        v = int([g for g in m.groups() if g][0])
        bump_sdk(root, compile_sdk=v)
        sdk_prepare(v)
    m = re.search(r"minSdkVersion (\d+) cannot be smaller than version (\d+)", low)
    if m:
        bump_sdk(root, min_sdk=int(m.group(2)))
    if re.search(r"Unsupported class file major version|Unsupported Java|invalid source release|requires Java (\d+)|Android Gradle plugin requires Java (\d+)", low):
        j = re.search(r"requires Java (\d+)", low)
        want = j.group(1) if j else "17"
        jh = os.environ.get("JAVA_HOME_%s_X64" % want)
        if jh and os.path.isdir(jh):
            set_env("JAVA_HOME", jh)
            fixed("JAVA_HOME diganti ke JDK %s" % want)
        else:
            modernize(root)
    m = (re.search(r"minimum supported gradle version is ([\d.]+)", low)
         or re.search(r"lower than flutter'?s? minimum[^\d\n]*([\d]+\.[\d.]+)", low)
         or re.search(r"requires gradle ([\d]+\.[\d.]+)", low)
         or re.search(r"minimum (?:supported )?gradle[^\d\n]*([\d]+\.[\d.]+)", low))
    if m:
        write_wrapper_props(root, m.group(1))
    if re.search(r"Could not find or load main class org\.gradle\.wrapper|gradle-wrapper\.jar", low):
        open(os.path.join(OUT, ".use_system_gradle"), "w").write("1")
        fixed("wrapper rusak -> memakai distribusi Gradle resmi")
    if re.search(r"incompatible version of Kotlin|Module was compiled with an incompatible version", low):
        modernize(root)
    if re.search(r"Could not resolve|Could not find|Could not GET|Read timed out|Connection reset|Received status code 5\d\d", low):
        ensure_gradle_common(root)
        set_env("DANZZ_REFRESH", "1")
        if re.search(r"jcenter|bintray", low):
            fixed("repo bintray/jcenter mati -> mavenCentral")
    if re.search(r"OutOfMemoryError|Java heap space|GC overhead|Metaspace", low):
        set_env("GRADLE_OPTS", "-Xmx5g")
        gp = os.path.join(root, "gradle.properties")
        t = read(gp) if os.path.exists(gp) else ""
        write(gp, t.rstrip("\n") + "\norg.gradle.jvmargs=-Xmx5g -XX:MaxMetaspaceSize=1536m -Dfile.encoding=UTF-8\n")
        fixed("memori Gradle dinaikkan 5g")
    if re.search(r"keystore|key\.properties|Keystore file .* not found|signingConfig", low):
        key_properties_fallback(root)
    if re.search(r"R8|minify|Missing classes detected|proguard", low, re.I) and attempt >= 2:
        for p in gradle_files(root):
            edit_file(p, lambda t: re.sub(r"(minifyEnabled|isMinifyEnabled)(\s*=?\s*)true", r"\1\2false", re.sub(r"(shrinkResources|isShrinkResources)(\s*=?\s*)true", r"\1\2false", t)),
                      "R8/minify dimatikan")
    if re.search(r"Android license|licenses have not been accepted|SDK location not found|failed to find (Build Tools|Platform)", low, re.I):
        sdk_prepare()
        fix_local_properties(root, typ == "flutter")
    if re.search(r"No variants found|SDK location not found|local\.properties", low):
        fix_local_properties(root, typ == "flutter")
    if re.search(r"lint|LintVital", low, re.I) and attempt >= 2:
        set_env("DANZZ_SKIP_LINT", "1")
    if attempt >= 4:
        modernize(root)
    return STATE["fixes"][before:]


def fix_pub_cache_namespaces(project_dir):
    """plugin pub-cache lama tanpa namespace (AGP 8+) -> tambahkan dari manifest plugin"""
    pc = os.path.join(project_dir, ".dart_tool", "package_config.json")
    if not os.path.exists(pc):
        return
    try:
        pk = json.load(open(pc))["packages"]
    except Exception:
        return
    for p in pk:
        uri = p.get("rootUri", "")
        if not uri.startswith("file://"):
            if uri.startswith(".."):
                path = os.path.normpath(os.path.join(project_dir, ".dart_tool", uri))
            else:
                continue
        else:
            path = uri[7:]
        for g in ("build.gradle", "build.gradle.kts"):
            gf = os.path.join(path, "android", g)
            if not os.path.exists(gf):
                continue
            t = read(gf)
            if re.search(r"\bnamespace\b", t) or not re.search(r"com\.android\.library|apply plugin: ['\"]com\.android\.library", t):
                continue
            mf = os.path.join(path, "android", "src", "main", "AndroidManifest.xml")
            if not os.path.exists(mf):
                continue
            m = re.search(r'package\s*=\s*"([\w.]+)"', read(mf))
            if not m:
                continue
            ns = 'namespace = "%s"' % m.group(1) if g.endswith("kts") else "namespace '%s'" % m.group(1)
            try:
                write(gf, re.sub(r"(\bandroid\s*\{)", r"\1\n    " + ns, t, 1))
                fixed("plugin %s: namespace %s ditambah" % (p.get("name"), m.group(1)))
            except Exception:
                pass


# ───────────────────────── autofix awal ─────────────────────────
def cmd_autofix(a):
    """percobaan 1 = APA ADANYA: hanya local.properties (wajib mesin-spesifik) + tambah yang hilang. Tidak mengedit gradle/dart."""
    root = project_root(a.src)
    typ = open(os.path.join(OUT, ".type")).read().strip() if os.path.exists(os.path.join(OUT, ".type")) else a.type
    user_gradle_setup()
    # semua local.properties (di mana pun) disesuaikan - tidak dihapus
    for dp, dn, fn in walk(a.src):
        if "local.properties" in fn:
            is_fl = typ == "flutter" and os.path.basename(dp) == "android"
            fix_local_properties(dp, is_fl)
    if typ == "flutter":
        ps = os.path.join(root, "pubspec.yaml")
        android = os.path.join(root, "android")
        os.makedirs(android, exist_ok=True)
        fix_local_properties(android, True)
        if not glob.glob(os.path.join(android, "app", "build.gradle*")) or not glob.glob(os.path.join(android, "settings.gradle*")):
            open(os.path.join(OUT, ".need_flutter_create"), "w").write("1")
            log("struktur android/ kurang -> dilengkapi (hanya MENAMBAH file yang belum ada)")
        gw = os.path.join(android, "gradlew")
        if os.path.exists(gw):
            normalize_gradlew(android)
        key_properties_fallback(root)
    else:
        fix_local_properties(root, False)
        normalize_gradlew(root)
        key_properties_fallback(root)
        open(os.path.join(OUT, ".native_root"), "w").write(root)
    log("autofix awal (tanpa mengubah gradle/dart):", len(STATE["fixes"]), "penyesuaian")


def normalize_gradlew(d):
    gw = os.path.join(d, "gradlew")
    if os.path.exists(gw):
        b = open(gw, "rb").read()
        if b"\r\n" in b:
            open(gw, "wb").write(b.replace(b"\r\n", b"\n"))
            fixed("gradlew CRLF -> LF (agar bisa dijalankan di Linux)")
        os.chmod(gw, 0o755)


# ───────────────────────── flutter ─────────────────────────
def flutter_merge_missing(root, android):
    """flutter create ke temp, lalu SALIN hanya file yang belum ada (tidak menimpa/hapus)"""
    pubspec = read(os.path.join(root, "pubspec.yaml"))
    m = re.search(r"^name:\s*([\w]+)", pubspec, re.M)
    name = m.group(1) if m else "app"
    tmp = tempfile.mkdtemp(prefix="fc_")
    proj = os.path.join(tmp, name)
    sh(["flutter", "create", "--platforms=android", "--project-name", name, "--org", "com.danzz", proj], check=False)
    src = os.path.join(proj, "android")
    if not os.path.isdir(src):
        log("flutter create gagal; lewati merge")
        return False
    added = 0
    for dp, dn, fn in os.walk(src):
        for f in fn:
            sp = os.path.join(dp, f)
            rel = os.path.relpath(sp, src)
            dp2 = os.path.join(android, rel)
            if not os.path.exists(dp2):
                os.makedirs(os.path.dirname(dp2), exist_ok=True)
                shutil.copy(sp, dp2)
                added += 1
    fixed("struktur android/ dilengkapi dari template Flutter (%d file ditambah, file lama utuh)" % added)
    return True


def flutter_migrate_android(root):
    """android legacy -> template terbaru; file lama DICADANGKAN ke android/.danzz_backup (bukan dihapus)"""
    android = os.path.join(root, "android")
    pubspec = read(os.path.join(root, "pubspec.yaml"))
    m = re.search(r"^name:\s*([\w]+)", pubspec, re.M)
    name = m.group(1) if m else "app"
    bk = os.path.join(android, ".danzz_backup")
    os.makedirs(bk, exist_ok=True)
    old_app = glob.glob(os.path.join(android, "app", "build.gradle*"))
    app_text = read(old_app[0]) if old_app else ""
    appid = (re.search(r"applicationId\s*=?\s*[\"']([\w.]+)[\"']", app_text) or [None, None])[1]
    deps = re.search(r"dependencies\s*\{(.*?)\n\}", app_text, re.S)
    for f in glob.glob(os.path.join(android, "*.gradle*")) + glob.glob(os.path.join(android, "app", "build.gradle*")):
        shutil.copy(f, os.path.join(bk, os.path.relpath(f, android).replace(os.sep, "__")))
    tmp = tempfile.mkdtemp(prefix="fm_")
    proj = os.path.join(tmp, name)
    sh(["flutter", "create", "--platforms=android", "--project-name", name, "--org", "com.danzz", proj], check=False)
    src = os.path.join(proj, "android")
    if not os.path.isdir(src):
        return False
    for rel in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradle.properties",
                os.path.join("app", "build.gradle"), os.path.join("app", "build.gradle.kts"),
                os.path.join("gradle", "wrapper", "gradle-wrapper.properties")):
        sp = os.path.join(src, rel)
        if os.path.exists(sp):
            # hapus varian lawan (Groovy vs KTS) dengan memindahkan ke backup, bukan menghapus
            for other in glob.glob(os.path.join(android, os.path.splitext(rel)[0] + ".*")):
                if other.endswith((".gradle", ".kts")) and os.path.basename(other) != os.path.basename(sp):
                    shutil.move(other, os.path.join(bk, os.path.relpath(other, android).replace(os.sep, "__")))
            os.makedirs(os.path.dirname(os.path.join(android, rel)) or android, exist_ok=True)
            shutil.copy(sp, os.path.join(android, rel))
    # kembalikan applicationId & dependensi lama
    newapp = glob.glob(os.path.join(android, "app", "build.gradle*"))[0]
    t = read(newapp)
    if appid:
        t = re.sub(r"applicationId\s*=?\s*[\"'][\w.]+[\"']", ('applicationId = "%s"' if newapp.endswith("kts") else "applicationId '%s'") % appid, t)
        t = re.sub(r"namespace\s*=?\s*[\"'][\w.]+[\"']", ('namespace = "%s"' if newapp.endswith("kts") else "namespace '%s'") % appid, t)
    if deps:
        lines = []
        for l in deps.group(1).splitlines():
            l = l.strip()
            if re.match(r"(implementation|api|compileOnly|runtimeOnly|kapt|annotationProcessor)\b", l) and "flutter" not in l:
                if newapp.endswith("kts") and not l.startswith(("implementation(", "api(")):
                    mm = re.match(r"(\w+)\s+['\"]([^'\"]+)['\"]", l)
                    if mm:
                        l = '%s("%s")' % (mm.group(1), mm.group(2))
                    else:
                        continue
                lines.append("    " + l)
        if lines:
            blk = "dependencies {\n" + "\n".join(lines) + "\n}\n"
            t = t.rstrip("\n") + "\n\n" + blk
    write(newapp, t)
    # file pendukung yang belum ada
    flutter_merge_missing(root, android)
    fix_local_properties(android, True)
    fixed("android/ dimigrasi ke template Flutter terbaru (gradle lama dicadangkan di android/.danzz_backup)")
    return True


def flutter_pub(root, upgrade=False):
    cap = []
    if upgrade:
        sh(["flutter", "pub", "upgrade", "--major-versions"], cwd=root, check=False, capture=cap)
    rc = sh(["flutter", "pub", "get"], cwd=root, check=False, capture=cap)
    return rc, "".join(cap)


def apk_failed_but_exists(root, text):
    """flutter kadang exit != 0 ('failed to produce .apk' karena flavor) padahal APK ada"""
    if re.search(r"Gradle build failed to produce an \.apk|failed to produce an \.apk file", text):
        return collect_apk(os.path.join(root, "build"))
    return None


def cmd_flutter(a):
    root = project_root(a.src)
    android = os.path.join(root, "android")
    if os.path.exists(os.path.join(OUT, ".need_flutter_create")):
        flutter_merge_missing(root, android)
        try:
            os.remove(os.path.join(OUT, ".need_flutter_create"))
        except OSError:
            pass
    fix_local_properties(android, True)
    setup_toolchain(android, True)
    if a.step == "deps":
        sh(["flutter", "--version"], cwd=root, check=False)
        sh(["flutter", "precache", "--android"], cwd=root, check=False)
        rc, out = flutter_pub(root)
        if rc != 0:
            fixed("pub get gagal -> flutter pub upgrade --major-versions")
            rc, out = flutter_pub(root, upgrade=True)
            if rc != 0:
                log("!! pub get tetap gagal (lanjut ke build untuk diagnosa)")
        fix_pub_cache_namespaces(root)
        return
    mode = "--release" if a.mode == "release" else "--debug"
    last = ""
    upgraded_flutter = False
    for attempt in range(1, CFG["max_attempts"] + 1):
        STATE["attempts"] = attempt
        log("ATTEMPT %d/%d  [%s]" % (attempt, CFG["max_attempts"], {1: "apa adanya", 2: "perbaikan dari log", 3: "perbaikan + resolusi ulang dependensi",
                                                                    4: "modernisasi", 5: "pilihan terakhir"}.get(attempt, "")))
        cap = []
        args = ["flutter", "build", "apk", mode]
        if env_extra().get("DANZZ_SKIP_LINT"):
            args.append("--android-skip-build-dependency-validation")
        rc = sh(args, cwd=root, check=False, capture=cap)
        last = "".join(cap)
        apk = collect_apk(os.path.join(root, "build", "app", "outputs")) or apk_failed_but_exists(root, last)
        if apk and (rc == 0 or apk_failed_but_exists(root, last)):
            return finish(apk)
        if attempt == CFG["max_attempts"]:
            break
        if re.search(r"unsupported Gradle project|deprecated imperative apply|Flutter Gradle plugin|v1 embedding|Build failed due to use of deleted Android v1|flutter_embedding|FlutterApplication", last, re.I):
            flutter_migrate_android(root)
        if re.search(r"version solving failed|Because .* depends on|pub get failed|requires SDK version", last, re.I):
            fixed("pub: resolusi versi gagal -> upgrade --major-versions")
            flutter_pub(root, upgrade=True)
            fix_pub_cache_namespaces(root)
        fx = apply_fixes_from_log(last, android if os.path.isdir(android) else root, "flutter", attempt)
        # TIDAK ada upgrade Flutter ke versi terbaru: versi Flutter mengikuti project (flutter_for_pubspec)
        if attempt >= 3 and os.path.isdir(os.path.join(root, "build")):
            st = os.path.join(OUT, "stash", "build_%d" % attempt)
            os.makedirs(os.path.dirname(st), exist_ok=True)
            shutil.move(os.path.join(root, "build"), st)  # dipindah, bukan dihapus
            fixed("cache build/ dipindah ke stash (bukan dihapus)")
            fx = fx or ["stash"]
        if not fx and not re.search(r"Could not|timed out|Connection|network", last, re.I) and attempt >= 2:
            log("aturan tidak punya perbaikan lagi -> serahkan ke AI bot")
            break
        time.sleep(3)
    open(os.path.join(OUT, ".failed"), "w").write("1")
    raise SystemExit(1)


# ───────────────────────── native ─────────────────────────
def gradle_args(attempt):
    a = ["--no-daemon", "--stacktrace", "--warning-mode=none", "-Dorg.gradle.jvmargs=" + CFG["jvmargs"]]
    if attempt > 1 or env_extra().get("DANZZ_REFRESH"):
        a.append("--refresh-dependencies")
    if env_extra().get("DANZZ_SKIP_LINT"):
        a += ["-x", "lint", "-x", "lintVitalRelease", "-x", "lintVitalAnalyzeRelease"]
    return a


def gradle_build(root, task, attempts_label=""):
    last = ""
    for attempt in range(1, CFG["max_attempts"] + 1):
        STATE["attempts"] = attempt
        log("ATTEMPT %d/%d" % (attempt, CFG["max_attempts"]))
        gradle = ensure_gradle(root)
        if attempt > 1:
            use_java(java_for_project(root))
        cap = []
        rc = sh([gradle, task] + gradle_args(attempt), cwd=root, check=False, capture=cap)
        last = "".join(cap)
        if rc != 0 and re.search(r"Task '.*' not found|not found in root project", last):
            alt = "assembleDebug" if "Release" in task else "assemble"
            log("task tidak ada, coba", alt)
            cap = []
            rc = sh([gradle, alt] + gradle_args(attempt), cwd=root, check=False, capture=cap)
            last = "".join(cap)
        apk = collect_apk(root)
        if rc == 0 and apk:
            return apk
        if attempt == CFG["max_attempts"]:
            break
        fx = apply_fixes_from_log(last, root, "native", attempt)
        if not fx and attempt >= 2 and not re.search(r"Could not|timed out|Connection|network", last, re.I):
            log("aturan tidak punya perbaikan lagi -> serahkan ke AI bot")
            break
        time.sleep(3)
    open(os.path.join(OUT, ".failed"), "w").write("1")
    raise SystemExit(1)


def cmd_native(a):
    root = open(os.path.join(OUT, ".native_root")).read().strip() if os.path.exists(os.path.join(OUT, ".native_root")) else project_root(a.src)
    fix_local_properties(root, False)
    setup_toolchain(root)
    sdk_prepare(CFG["compile_sdk"])
    gradle = ensure_gradle(root)
    if a.step == "deps":
        sh([gradle, "--version", "--no-daemon"], cwd=root, check=False)
        return
    task = "assembleRelease" if a.mode == "release" else "assembleDebug"
    apk = gradle_build(root, task)
    if apk and "unsigned" in os.path.basename(apk):
        apk = sign_apk(apk)
    finish(apk)


# ───────────────────────── web2apk ─────────────────────────
def pkg_from_name(name):
    s = re.sub(r"[^a-z0-9]", "", name.lower()) or "app"
    if s[0].isdigit():
        s = "a" + s
    return "com.danzz." + s[:24]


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
    if os.path.exists(os.path.join(proj, "app")) and a.step == "build":
        pass  # dibuat pada tahap deps
    else:
        shutil.rmtree(proj, ignore_errors=True)  # folder buatan worker sendiri, bukan milik user
        app = os.path.join(proj, "app")
        pkgdir = os.path.join(app, "src", "main", "java", *pkg.split("."))
        res = os.path.join(app, "src", "main", "res")
        for d in (pkgdir, os.path.join(res, "values"), os.path.join(res, "drawable")):
            os.makedirs(d)
        if cfgf.get("source") == "html":
            www = os.path.join(app, "src", "main", "assets", "www")
            os.makedirs(www)
            tmp = os.path.join(OUT, "site_raw")
            safe_extract(a.zip, tmp)
            idx = find_roots(tmp, ["index.html", "index.htm"])
            root = idx[0] if idx else tmp
            shutil.copytree(root, www, dirs_exist_ok=True)
            start = '"file:///android_asset/www/' + ("index.html" if os.path.exists(os.path.join(www, "index.html")) else "index.htm") + '"'
        else:
            url = cfgf.get("domain") or cfgf.get("url") or ""
            if not re.match(r"^https?://", url):
                raise SystemExit("URL tidak valid: " + url)
            start = json.dumps(url)
        write(os.path.join(proj, "settings.gradle.kts"),
              'pluginManagement { repositories { google(); mavenCentral(); gradlePluginPortal() } }\n'
              'dependencyResolutionManagement { repositories { google(); mavenCentral() } }\n'
              'rootProject.name = "w2a"\ninclude(":app")\n')
        write(os.path.join(proj, "build.gradle.kts"),
              'plugins {\n    id("com.android.application") version "%s" apply false\n'
              '    id("org.jetbrains.kotlin.android") version "%s" apply false\n}\n' % (CFG["agp"], CFG["kotlin"]))
        write(os.path.join(proj, "gradle.properties"),
              "org.gradle.jvmargs=%s\nandroid.useAndroidX=true\nkotlin.code.style=official\n" % CFG["jvmargs"])
        write(os.path.join(app, "build.gradle.kts"),
              'plugins {\n    id("com.android.application")\n    id("org.jetbrains.kotlin.android")\n}\n'
              'android {\n    namespace = "%s"\n    compileSdk = %d\n'
              '    defaultConfig {\n        applicationId = "%s"\n        minSdk = %d\n        targetSdk = %d\n'
              '        versionCode = %d\n        versionName = "%s"\n    }\n'
              '    buildTypes { release { isMinifyEnabled = false } }\n'
              '    compileOptions { sourceCompatibility = JavaVersion.VERSION_17; targetCompatibility = JavaVersion.VERSION_17 }\n'
              '    kotlinOptions { jvmTarget = "17" }\n}\n'
              % (pkg, CFG["compile_sdk"], pkg, CFG["min_sdk"], CFG["target_sdk"], int(cfgf.get("versionCode") or 1), cfgf.get("versionName") or "1.0"))
        write(os.path.join(app, "src", "main", "AndroidManifest.xml"), MANIFEST)
        write(os.path.join(pkgdir, "MainActivity.kt"), MAIN_KT.replace("PKG", pkg).replace("START_URL", start))
        write(os.path.join(res, "values", "strings.xml"), '<resources><string name="app_name">%s</string></resources>\n' % xml_esc(name))
        write(os.path.join(res, "values", "colors.xml"),
              '<resources><color name="colorPrimary">%s</color><color name="colorPrimaryDark">%s</color></resources>\n' % (color, darker(color)))
        write(os.path.join(res, "values", "themes.xml"),
              '<resources>\n  <style name="AppTheme" parent="android:Theme.Material.Light.NoActionBar">\n'
              '    <item name="android:statusBarColor">@color/colorPrimaryDark</item>\n'
              '    <item name="android:colorPrimary">@color/colorPrimary</item>\n'
              '    <item name="android:colorAccent">@color/colorPrimary</item>\n  </style>\n</resources>\n')
        icon = None
        for cand in ("icon.png", "icon.jpg", "icon.jpeg"):
            p = os.path.join(os.path.dirname(a.config), cand)
            if os.path.exists(p):
                icon = p
                break
        if icon:
            ext = ".png" if open(icon, "rb").read(4) == b"\x89PNG" else ".jpg"
            shutil.copy(icon, os.path.join(res, "drawable", "ic_launcher" + ext))
        else:
            write(os.path.join(res, "drawable", "ic_launcher.xml"),
                  '<shape xmlns:android="http://schemas.android.com/apk/res/android" android:shape="oval">'
                  '<solid android:color="%s"/><size android:width="96dp" android:height="96dp"/></shape>\n' % color)
    app = os.path.join(proj, "app")
    ensure_gradle_common(proj)
    fix_local_properties(proj, False)
    sdk_prepare(CFG["compile_sdk"])
    gradle = ensure_gradle(proj)
    if a.step == "deps":
        sh([gradle, "--version", "--no-daemon"], cwd=proj, check=False)
        return
    apk = gradle_build(proj, "assembleRelease" if mode == "release" else "assembleDebug")
    if apk and "unsigned" in os.path.basename(apk):
        apk = sign_apk(apk)
    finish(apk)


# ───────────────────────── context + result ─────────────────────────
KEY_FILES = ["pubspec.yaml", "android/build.gradle", "android/build.gradle.kts", "android/app/build.gradle",
             "android/app/build.gradle.kts", "android/settings.gradle", "android/settings.gradle.kts",
             "android/gradle.properties", "android/gradle/wrapper/gradle-wrapper.properties",
             "android/app/src/main/AndroidManifest.xml", "build.gradle", "build.gradle.kts", "settings.gradle",
             "settings.gradle.kts", "gradle.properties", "gradle/wrapper/gradle-wrapper.properties",
             "app/build.gradle", "app/build.gradle.kts", "app/src/main/AndroidManifest.xml"]


def read_manifest_info(root):
    info = {}
    for mf in glob.glob(os.path.join(root, "**", "AndroidManifest.xml"), recursive=True):
        if "/build/" in mf or "/.dart_tool/" in mf or "/node_modules/" in mf:
            continue
        t = read(mf)
        if "android.intent.action.MAIN" in t or "package=" in t:
            m = re.search(r'package\s*=\s*"([\w.]+)"', t)
            if m and "package" not in info:
                info["package"] = m.group(1)
            m = re.search(r'android:label\s*=\s*"([^"]+)"', t)
            if m and "label" not in info:
                info["label"] = m.group(1)
    return info


def cmd_apk(a):
    """langkah build terpadu: tipe dibaca dari out/.type hasil prepare (deteksi isi ZIP)"""
    typ = open(os.path.join(OUT, ".type")).read().strip() if os.path.exists(os.path.join(OUT, ".type")) else "native"
    a.type = typ
    return (cmd_flutter if typ == "flutter" else cmd_native)(a)


def cmd_context(a):
    if a.type in ("auto", "", None) and os.path.exists(os.path.join(OUT, ".type")):
        a.type = open(os.path.join(OUT, ".type")).read().strip()
    root = project_root(a.src) if os.path.isdir(a.src) or os.path.exists(os.path.join(OUT, ".root")) else "."
    if os.path.exists(os.path.join(OUT, ".native_root")):
        root = open(os.path.join(OUT, ".native_root")).read().strip() or root
    files = {}
    for rel in KEY_FILES:
        p = os.path.join(root, rel)
        if os.path.isfile(p) and os.path.getsize(p) < 40000:
            files[rel] = read(p)
    tail = ""
    if os.path.exists(LOG):
        tail = "".join(read(LOG).splitlines(True)[-260:])
    errs = parse_errors(read(LOG) if os.path.exists(LOG) else "", root)
    src_files, n = {}, 0
    for e in errs:
        rel = e["file"].lstrip("/")
        cand = [os.path.join(root, rel)] + glob.glob(os.path.join(root, "**", os.path.basename(rel)), recursive=True)[:3]
        for p in cand:
            if os.path.isfile(p) and "/build/" not in p and os.path.getsize(p) <= 60000 and patch_allowed(os.path.relpath(p, root)):
                r = os.path.relpath(p, root)
                if r not in src_files and n < 8:
                    src_files[r] = read(p)
                    n += 1
                break
    json.dump({"type": a.type, "files": files, "src_files": src_files, "errors": errs, "log_tail": tail,
               "fixes_applied": STATE["fixes"], "attempts": STATE["attempts"]},
              open(os.path.join(OUT, "context.json"), "w"))
    write_result(root, ok=os.path.exists(os.path.join(OUT, "app.apk")), typ=a.type)


def write_result(root, ok, typ, reason=""):
    info = read_manifest_info(root) if root and os.path.isdir(root) else {}
    apk = os.path.join(OUT, "app.apk")
    agp = find_agp(root) if root and os.path.isdir(root) else None
    res = {"ok": bool(ok), "type": typ, "mode": STATE.get("mode"), "attempts": STATE["attempts"], "fixes": STATE["fixes"][:40],
           "package": info.get("package", ""), "app_name": info.get("label", ""), "apk_size": os.path.getsize(apk) if os.path.exists(apk) else 0,
           "agp": agp or "", "gradle": (wrapper_version(root) if root and os.path.isdir(root) else "") or "",
           "notes": STATE["notes"], "seconds": int(time.time() - T0), "reason": reason}
    json.dump(res, open(os.path.join(OUT, "result.json"), "w"))


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("prepare"); p.add_argument("--zip", required=True); p.add_argument("--out", required=True); p.add_argument("--type", default="auto"); p.set_defaults(f=cmd_prepare)
    p = sp.add_parser("autofix"); p.add_argument("--type", default="auto"); p.add_argument("--src", required=True); p.set_defaults(f=cmd_autofix)
    p = sp.add_parser("flutter"); p.add_argument("--src", required=True); p.add_argument("--mode", default="release"); p.add_argument("--step", default="build"); p.set_defaults(f=cmd_flutter)
    p = sp.add_parser("native"); p.add_argument("--src", required=True); p.add_argument("--mode", default="release"); p.add_argument("--step", default="build"); p.set_defaults(f=cmd_native)
    p = sp.add_parser("web"); p.add_argument("--config", required=True); p.add_argument("--zip", default=""); p.add_argument("--mode", default="release"); p.add_argument("--step", default="build"); p.set_defaults(f=cmd_web)
    p = sp.add_parser("apk"); p.add_argument("--src", required=True); p.add_argument("--mode", default="release"); p.add_argument("--step", default="build"); p.set_defaults(f=cmd_apk)
    p = sp.add_parser("context"); p.add_argument("--type", default="auto"); p.add_argument("--src", default="work"); p.set_defaults(f=cmd_context)
    a = ap.parse_args()
    STATE["type"] = a.type if hasattr(a, "type") else "web"
    STATE["mode"] = getattr(a, "mode", "release")
    # state lintas langkah (tiap langkah = proses terpisah)
    sp_ = os.path.join(OUT, ".state.json")
    if os.path.exists(sp_):
        try:
            s = json.load(open(sp_))
            STATE["fixes"] = s.get("fixes", [])
            STATE["attempts"] = s.get("attempts", 0)
            STATE["notes"] = s.get("notes", [])
        except Exception:
            pass
    try:
        a.f(a)
    except SystemExit as e:
        json.dump({k: STATE[k] for k in ("fixes", "attempts", "notes")}, open(sp_, "w"))
        raise
    json.dump({k: STATE[k] for k in ("fixes", "attempts", "notes")}, open(sp_, "w"))


if __name__ == "__main__":
    main()
