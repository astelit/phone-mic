# Builds android\build\PhoneMic.apk without Gradle, using the toolchain in
# android\.toolchain (a JDK 17 and the Android SDK platform + build tools).
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$tc = Join-Path $root '.toolchain'
$sdk = Join-Path $tc 'sdk'
$bt = Join-Path $sdk 'build-tools\34.0.0'
$androidJar = Join-Path $sdk 'platforms\android-34\android.jar'
$env:JAVA_HOME = Join-Path $tc 'jdk'
$env:Path = "$env:JAVA_HOME\bin;$env:Path"
$out = Join-Path $root 'build'

function Invoke-Tool {
    # Runs a native tool and stops the build if it fails.
    param([string]$Exe, [string[]]$ToolArgs)
    & $Exe @ToolArgs
    if ($LASTEXITCODE -ne 0) { throw "$(Split-Path $Exe -Leaf) failed with exit code $LASTEXITCODE" }
}

if (Test-Path $out) { Remove-Item $out -Recurse -Force }
New-Item -ItemType Directory -Force "$out\gen", "$out\classes", "$out\dex" | Out-Null

# 1. Resources and manifest -> base APK + R.java
Invoke-Tool "$bt\aapt2.exe" @('compile', '--dir', "$root\res", '-o', "$out\res.zip")
Invoke-Tool "$bt\aapt2.exe" @('link', '-o', "$out\base.apk", '-I', $androidJar,
    '--manifest', "$root\AndroidManifest.xml", '--java', "$out\gen",
    '--min-sdk-version', '26', '--target-sdk-version', '34',
    '--version-code', '5', '--version-name', '1.2.2', "$out\res.zip")

# 2. Java -> classes
$sources = @(Get-ChildItem "$root\src", "$out\gen" -Recurse -Filter *.java | ForEach-Object { $_.FullName })
Invoke-Tool "$env:JAVA_HOME\bin\javac.exe" (@('-encoding', 'UTF-8', '-source', '11', '-target', '11',
    '-Xlint:-options', '-classpath', $androidJar, '-d', "$out\classes") + $sources)

# 3. classes -> dex
$classes = @(Get-ChildItem "$out\classes" -Recurse -Filter *.class | ForEach-Object { $_.FullName })
Invoke-Tool "$bt\d8.bat" (@('--release', '--lib', $androidJar, '--min-api', '26', '--output', "$out\dex") + $classes)

# 4. Put the dex into the APK, align, sign
Copy-Item "$out\base.apk" "$out\unaligned.apk"
Invoke-Tool "$env:JAVA_HOME\bin\jar.exe" @('-uf', "$out\unaligned.apk", '-C', "$out\dex", 'classes.dex')
Invoke-Tool "$bt\zipalign.exe" @('-f', '4', "$out\unaligned.apk", "$out\aligned.apk")

$keystore = Join-Path $tc 'debug.keystore'
if (-not (Test-Path $keystore)) {
    Invoke-Tool "$env:JAVA_HOME\bin\keytool.exe" @('-genkeypair', '-keystore', $keystore,
        '-storepass', 'android', '-keypass', 'android', '-alias', 'phonemic', '-keyalg', 'RSA',
        '-keysize', '2048', '-validity', '10000', '-dname', 'CN=PhoneMic local build')
}
Invoke-Tool "$bt\apksigner.bat" @('sign', '--ks', $keystore, '--ks-pass', 'pass:android',
    '--key-pass', 'pass:android', '--out', "$out\PhoneMic.apk", "$out\aligned.apk")
Invoke-Tool "$bt\apksigner.bat" @('verify', "$out\PhoneMic.apk")

Get-Item "$out\PhoneMic.apk" | Select-Object Name, Length, LastWriteTime
