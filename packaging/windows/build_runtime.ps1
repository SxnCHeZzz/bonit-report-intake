param(
  [Parameter(Mandatory)][string]$Vcpkg,
  [Parameter(Mandatory)][string]$Work,
  [Parameter(Mandatory)][string]$Native,
  [Parameter(Mandatory)][string]$Licenses
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

function Get-Source([string]$Url, [string]$Sha256) {
  $file = Join-Path $Work ([IO.Path]::GetFileName($Url))
  Invoke-WebRequest $Url -OutFile $file
  if ((Get-FileHash $file -Algorithm SHA256).Hash -ne $Sha256) {
    throw "Unexpected SHA-256 for $Url"
  }
  tar -xf $file -C $Work
}

New-Item -ItemType Directory -Force -Path $Work, $Native, $Licenses | Out-Null
$pythonHome = python -c 'import sys; print(sys.base_prefix)'
$pythonVersion = python -c 'import platform; print(platform.python_version())'
if ($pythonVersion -ne '3.14.10') { throw "Unexpected build Python $pythonVersion" }

# SQLite publishes SHA3-256 for its x64 DLL at https://sqlite.org/download.html.
$sqlite = Join-Path $Work 'sqlite.zip'
Invoke-WebRequest 'https://www.sqlite.org/2026/sqlite-dll-win-x64-3550000.zip' -OutFile $sqlite
$sqliteHash = python -c 'import hashlib,sys; print(hashlib.sha3_256(open(sys.argv[1], "rb").read()).hexdigest())' $sqlite
if ($sqliteHash -ne '5f7a30b2c16df8173222e9f2d32713ee894c0b8bc71e378d5880043ed3820a14') {
  throw 'Unexpected SHA3-256 for SQLite'
}
Expand-Archive $sqlite (Join-Path $Work 'sqlite')
Copy-Item "$Work\sqlite\sqlite3.dll" "$pythonHome\DLLs\sqlite3.dll"

# CPython's x64 _ssl and _hashlib import lib{ssl,crypto}-3.dll. Apply the suffix
# change before linking so the rebuilt libssl imports that libcrypto name too.
$overlay = Join-Path $Work 'ports'
New-Item -ItemType Directory -Path $overlay | Out-Null
$opensslPort = Join-Path $overlay 'openssl'
Copy-Item "$Vcpkg\ports\openssl" $opensslPort -Recurse
Copy-Item "$PSScriptRoot\openssl-cpython-dll-names.patch" $opensslPort
$portfile = Join-Path $opensslPort 'portfile.cmake'
$recipe = Get-Content -LiteralPath $portfile -Raw
$patchList = [regex]'(?m)^    PATCHES[ \t]*\r?$'
if ($patchList.Matches($recipe).Count -ne 1) { throw 'The vcpkg OpenSSL recipe layout changed' }
$recipe = $patchList.Replace($recipe, "    PATCHES`n        openssl-cpython-dll-names.patch")
Set-Content -LiteralPath $portfile -Value $recipe -Encoding utf8NoBOM -NoNewline

$vcpkgInstall = Join-Path $Work 'installed'
$triplet = 'x64-windows-release'
$base = Join-Path $vcpkgInstall $triplet
$ports = @('openssl', 'zlib', 'bzip2', 'lz4', 'liblzma', 'zstd', 'tesseract[core]') | ForEach-Object { "${_}:$triplet" }
& "$Vcpkg\bootstrap-vcpkg.bat" -disableMetrics
& "$Vcpkg\vcpkg.exe" install @ports --host-triplet x64-windows `
  "--overlay-ports=$overlay" "--overlay-triplets=$PSScriptRoot" "--x-install-root=$vcpkgInstall"
foreach ($dll in @('libcrypto-3.dll', 'libssl-3.dll')) {
  if (-not (Test-Path "$pythonHome\DLLs\$dll")) { throw "Python DLL location changed: $dll" }
  Copy-Item "$base\bin\$dll" "$pythonHome\DLLs\$dll"
}
$linkedOpenSSL = python -c 'import hashlib, ssl; hashlib.sha256(b"Bonit"); print(ssl.OPENSSL_VERSION)'
if ($linkedOpenSSL -notmatch '^OpenSSL 3\.5\.10\s') { throw "CPython loaded an unexpected OpenSSL: $linkedOpenSSL" }
Get-ChildItem "$base\bin\*.dll" | Where-Object { $_.Name -notmatch '^lib(crypto|ssl)-' } |
  Copy-Item -Destination $Native
Copy-Item "$base\tools\tesseract\tesseract.exe" $Native
& "$Native\tesseract.exe" --version
Get-ChildItem "$base\share" -Directory | ForEach-Object {
  $copyright = Join-Path $_.FullName 'copyright'
  if (Test-Path $copyright) { Copy-Item $copyright "$Licenses\$($_.Name).txt" }
}

# Build the upstream release with the existing compression features and Windows CNG.
Get-Source 'https://github.com/libarchive/libarchive/releases/download/v3.8.11/libarchive-3.8.11.tar.gz' `
  '900fe9fc7237c2b04f090f3c3648de8fe597525771f5035016537ce2d667d12b'
$archiveSource = Join-Path $Work 'libarchive-3.8.11'
$archiveBuild = Join-Path $Work 'archive-build'
cmake -S $archiveSource -B $archiveBuild -A x64 `
  "-DCMAKE_TOOLCHAIN_FILE=$Vcpkg/scripts/buildsystems/vcpkg.cmake" `
  "-DVCPKG_TARGET_TRIPLET=$triplet" "-DVCPKG_INSTALLED_DIR=$vcpkgInstall" "-DVCPKG_OVERLAY_TRIPLETS=$PSScriptRoot" `
  -DENABLE_ZLIB=ON -DENABLE_BZip2=ON -DENABLE_LZ4=ON -DENABLE_LZMA=ON -DENABLE_ZSTD=ON `
  -DCMAKE_REQUIRE_FIND_PACKAGE_ZLIB=ON -DCMAKE_REQUIRE_FIND_PACKAGE_BZip2=ON `
  -DCMAKE_REQUIRE_FIND_PACKAGE_LibLZMA=ON `
  -DBUILD_SHARED_LIBS=ON -DENABLE_CNG=ON -DENABLE_OPENSSL=OFF -DENABLE_MBEDTLS=OFF -DENABLE_NETTLE=OFF `
  -DENABLE_LIBXML2=OFF -DENABLE_WIN32_XMLLITE=OFF -DENABLE_EXPAT=OFF -DENABLE_ICONV=OFF `
  -DENABLE_LIBB2=OFF -DENABLE_LZO=OFF -DENABLE_PCREPOSIX=OFF -DENABLE_PCRE2POSIX=OFF `
  -DPOSIX_REGEX_LIB=NONE -DENABLE_ACL=OFF -DENABLE_XATTR=OFF `
  -DENABLE_TEST=OFF -DENABLE_TAR=OFF -DENABLE_CPIO=OFF -DENABLE_CAT=OFF -DENABLE_UNZIP=OFF
cmake --build $archiveBuild --config Release --target archive --parallel
$archiveDll = @(Get-ChildItem $archiveBuild -Recurse -Filter '*archive.dll' -File)
if ($archiveDll.Count -ne 1) { throw 'Expected one libarchive DLL' }
Copy-Item $archiveDll[0].FullName (Join-Path $Native 'archive.dll')
Copy-Item "$archiveSource\COPYING" "$Licenses\libarchive.txt"
Copy-Item "$archiveSource\libarchive\archive_blake2.h" "$Licenses\libarchive-blake2.txt"

# Rebuild only pyexpat against Expat 2.11.0 using CPython's Windows project and
# the import library of the same official CPython release used by PyInstaller.
Get-Source 'https://www.python.org/ftp/python/3.14.10/Python-3.14.10.tgz' `
  '9e4996c19ae5a3df31f10c37723661f71d3455d73bd005f79df7098e5cc13192'
Get-Source 'https://github.com/libexpat/libexpat/releases/download/R_2_11_0/expat-2.11.0.tar.gz' `
  'b3e3fcbb629e4d357a9cc0af5b146b85959bcf1cefe87e529d2c0a9234be737f'
$expatSource = Join-Path $Work 'expat-2.11.0'
$expatBuild = Join-Path $Work 'expat-build'
cmake -S $expatSource -B $expatBuild -A x64 -DEXPAT_SHARED_LIBS=OFF -DEXPAT_MSVC_STATIC_CRT=OFF `
  -DEXPAT_DTD=ON -DEXPAT_NS=ON -DEXPAT_BUILD_TOOLS=OFF -DEXPAT_BUILD_TESTS=OFF `
  -DEXPAT_BUILD_EXAMPLES=OFF -DEXPAT_BUILD_DOCS=OFF -DEXPAT_BUILD_PKGCONFIG=OFF
cmake --build $expatBuild --config Release --target expat --parallel
$expatLibrary = @(Get-ChildItem $expatBuild -Recurse -Filter '*expat*.lib' -File)
if ($expatLibrary.Count -ne 1) { throw 'Expected one static Expat library' }
$cpython = Join-Path $Work "Python-$pythonVersion"
$pyexpatProject = Join-Path $cpython 'PCbuild\pyexpat.vcxproj'
[xml]$project = Get-Content -Raw $pyexpatProject
$ns = [Xml.XmlNamespaceManager]::new($project.NameTable)
$ns.AddNamespace('ms', $project.DocumentElement.NamespaceURI)
$expatNodes = $project.SelectNodes('//ms:ClCompile[starts-with(@Include, "..\Modules\expat\")]', $ns)
if ($expatNodes.Count -eq 0) { throw 'CPython pyexpat project layout changed' }
foreach ($node in $expatNodes) { $null = $node.ParentNode.RemoveChild($node) }
$core = $project.SelectSingleNode('//ms:ProjectReference[@Include="pythoncore.vcxproj"]', $ns)
$null = $core.ParentNode.RemoveChild($core)
$compileOptions = $project.SelectSingleNode('//ms:ItemDefinitionGroup', $ns)
$link = $project.CreateElement('Link', $project.DocumentElement.NamespaceURI)
$dependencies = $project.CreateElement('AdditionalDependencies', $project.DocumentElement.NamespaceURI)
$dependencies.InnerText = "$($expatLibrary[0].FullName);python314.lib;%(AdditionalDependencies)"
$null = $link.AppendChild($dependencies)
$null = $compileOptions.AppendChild($link)
$project.Save($pyexpatProject)
Copy-Item "$expatSource\lib\expat.h", "$expatSource\lib\expat_external.h" "$cpython\Modules\expat"
$pyexpatBuild = Join-Path $Work 'pyexpat-build'
New-Item -ItemType Directory -Path $pyexpatBuild | Out-Null
Copy-Item "$pythonHome\libs\python314.lib" $pyexpatBuild
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$msbuild = & $vswhere -latest -products '*' -requires Microsoft.Component.MSBuild `
  -find 'MSBuild\Current\Bin\amd64\MSBuild.exe' | Select-Object -First 1
if (-not $msbuild) { throw 'Visual Studio MSBuild is missing' }
& $msbuild $pyexpatProject /m /p:Configuration=Release /p:Platform=x64 "/p:OutDir=$pyexpatBuild\" /verbosity:minimal
$pyexpat = @(Get-ChildItem $pyexpatBuild -Filter 'pyexpat*.pyd' -File)
if ($pyexpat.Count -ne 1) { throw 'Expected one pyexpat module' }
Copy-Item $pyexpat[0].FullName "$pythonHome\DLLs\pyexpat.pyd"
Copy-Item "$expatSource\COPYING" "$Licenses\Expat.txt"
Copy-Item "$pythonHome\LICENSE.txt" "$Licenses\Python.txt"
