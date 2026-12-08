param(
  [Parameter(Mandatory)][string]$Previous,
  [Parameter(Mandatory)][string]$Installer,
  [Parameter(Mandatory)][string]$Work,
  [Parameter(Mandatory)][string]$Tag,
  [Parameter(Mandatory)][string]$Version,
  [Parameter(Mandatory)][string]$Python
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

function Install-Bonit([string]$Setup) {
  $process = Start-Process $Setup -ArgumentList @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', "`"/DIR=$installDir`"") `
    -PassThru -Wait
  if ($process.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $application)) {
    throw "Installing $Setup failed with exit code $($process.ExitCode)"
  }
}

function Wait-Bonit($Process) {
  for ($attempt = 0; $attempt -lt 30; $attempt++) {
    if ($Process.HasExited) { throw "Bonit exited with code $($Process.ExitCode)" }
    try {
      $health = Invoke-RestMethod "$url/api/health" -TimeoutSec 2
      if ($health.app -eq 'bonit-report-intake') { return }
    } catch { }
    Start-Sleep -Seconds 1
  }
  throw 'Bonit could not start using the retained profile'
}

function Stop-Bonit($Process) {
  if (-not $Process.HasExited) { Stop-Process -Id $Process.Id }
  $Process.WaitForExit()
}

function File-Hashes([string]$Folder) {
  Get-ChildItem -LiteralPath $Folder -Force -Recurse -File | Sort-Object FullName | ForEach-Object {
    $hash = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash
    "$([IO.Path]::GetRelativePath($Folder, $_.FullName)) $hash"
  }
}

function Get-FileIds($Letter) {
  @($Letter.files | ForEach-Object { $_.id } | Sort-Object) -join ','
}

$installer = (Resolve-Path -LiteralPath $Installer).Path
$previous = (Resolve-Path -LiteralPath $Previous).Path
$installDir = Join-Path $Work 'install'
$application = Join-Path $installDir 'Bonit.exe'
$env:LOCALAPPDATA = Join-Path $Work 'profile'
$env:BROWSER = 'cmd /c rem %s'
$env:PATH = "$env:SystemRoot\System32;$env:SystemRoot"
$workspace = Join-Path $env:LOCALAPPDATA 'Bonit Workspace'
$storage = Join-Path $Work 'documents'
$config = Join-Path $workspace 'server.json'
$message = Join-Path $Work 'fixture.eml'
$url = 'http://127.0.0.1:18766'
New-Item -ItemType Directory -Force -Path $storage, $workspace | Out-Null
@{ port = 18766; storage = $storage } | ConvertTo-Json | Set-Content $config -Encoding utf8NoBOM
@'
From: fixture@example.test
Subject: Upgrade smoke check
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="fixture"

--fixture
Content-Type: text/plain

Synthetic message for the installer upgrade check.
--fixture
Content-Type: text/csv; name="fixture.csv"
Content-Disposition: attachment; filename="fixture.csv"
Content-Transfer-Encoding: base64

Y29kZSx2YWx1ZQ0KMSxib25pdA0K
--fixture--
'@ | Set-Content $message -Encoding ascii

Install-Bonit $previous
$appVersion = (Get-Item $application).VersionInfo.ProductVersion
# The digest-pinned v0.2.3 executable predates the Windows version resource.
if (($Tag -ne 'v0.2.3' -or $appVersion) -and "v$appVersion" -ne $Tag) {
  throw "Expected to seed the published $Tag installer, found $appVersion"
}
$headers = @{ 'X-Bonit-Request' = 'workspace' }
$credentials = @{ email = 'fixture@example.test'; password = 'Fixture only 123!'; setup = $true }
$server = Start-Process $application -PassThru
try {
  Wait-Bonit $server
  Invoke-RestMethod "$url/api/login" -Method Post -Headers $headers -ContentType 'application/json' `
    -Body ($credentials | ConvertTo-Json) -SessionVariable previousSession | Out-Null
  $headers['X-File-Name'] = 'fixture.eml'
  $letter = Invoke-RestMethod "$url/api/eml" -Method Post -Headers $headers -ContentType 'message/rfc822' `
    -InFile $message -WebSession $previousSession
  $detail = Invoke-RestMethod "$url/api/letters/$($letter.id)" -WebSession $previousSession
  $attachment = $detail.files | Where-Object { $_.name -eq 'fixture.csv' -and $_.state -eq 'stored' }
  if (-not $attachment -or $detail.files.Count -ne 2) { throw "The $Tag profile was not seeded with the attachment and original" }
  $fileIds = Get-FileIds $detail
  Invoke-WebRequest "$url/api/files/$($attachment.id)/source" -WebSession $previousSession `
    -OutFile (Join-Path $Work 'before.csv')
} finally {
  Stop-Bonit $server
}
$oldDocuments = @(File-Hashes $storage)
if ($oldDocuments.Count -lt 2) { throw 'The old profile did not save both fixture files' }
$configHash = (Get-FileHash -LiteralPath $config -Algorithm SHA256).Hash

Install-Bonit $installer
if ((Get-Item $application).VersionInfo.ProductVersion -ne $Version) {
  throw "The $Tag upgrade did not install Bonit $Version"
}
if (Test-Path -LiteralPath (Join-Path $installDir '_internal\python313.dll')) {
  throw 'The upgrade retained Python 3.13'
}
$server = Start-Process $application -PassThru
try {
  Wait-Bonit $server
  $credentials.setup = $false
  Invoke-RestMethod "$url/api/login" -Method Post -Headers $headers -ContentType 'application/json' `
    -Body ($credentials | ConvertTo-Json) -SessionVariable upgradedSession | Out-Null
  $upgraded = Invoke-RestMethod "$url/api/letters/$($letter.id)" -WebSession $upgradedSession
  if ($upgraded.id -ne $letter.id -or (Get-FileIds $upgraded) -ne $fileIds) {
    throw "The upgrade from $Tag changed fixture identifiers"
  }
  Invoke-WebRequest "$url/api/files/$($attachment.id)/source" -WebSession $upgradedSession `
    -OutFile (Join-Path $Work 'after.csv')
  if ((Get-FileHash "$Work\before.csv").Hash -ne (Get-FileHash "$Work\after.csv").Hash) {
    throw "The upgrade from $Tag changed the fixture attachment"
  }
  Invoke-RestMethod "$url/api/registry-backup" -Method Post -Headers $headers -ContentType 'application/json' `
    -Body '{}' -WebSession $upgradedSession | Out-Null
} finally {
  Stop-Bonit $server
}
if ((Get-FileHash -LiteralPath $config -Algorithm SHA256).Hash -ne $configHash) {
  throw "The upgrade from $Tag changed launch settings"
}
$newDocuments = @(File-Hashes $storage)
if (@($oldDocuments | Where-Object { $_ -cnotin $newDocuments }).Count -ne 0) {
  throw "The upgrade from $Tag changed or removed files in the document store"
}

@'
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

workspace = Path(sys.argv[1])
for name in ('register.sqlite3', 'web-access.sqlite3'):
    files = list(workspace.rglob(name))
    if not files:
        raise SystemExit(f'Missing upgraded database: {name}')
    for path in files:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or db.execute('PRAGMA foreign_key_check').fetchall():
                raise SystemExit(f'Database integrity check failed: {path.name}')
            if name == 'register.sqlite3' and db.execute('PRAGMA journal_mode').fetchone() != ('wal',):
                raise SystemExit('Upgraded registry has WAL disabled')
'@ | & $python - $workspace

$beforeProfileRemoval = @(File-Hashes $workspace)
$beforeDocumentRemoval = @(File-Hashes $storage)
$uninstaller = @(Get-ChildItem $installDir -Filter 'unins*.exe' -File)
if ($uninstaller.Count -ne 1) { throw 'Expected one uninstaller' }
$removed = Start-Process $uninstaller[0].FullName -ArgumentList @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART') -PassThru -Wait
if ($removed.ExitCode -ne 0 -or (Test-Path -LiteralPath $application)) {
  throw "Uninstalling the upgraded $Tag installation failed with exit code $($removed.ExitCode)"
}
if (Compare-Object $beforeProfileRemoval @(File-Hashes $workspace)) { throw 'Removal changed the local profile' }
if (Compare-Object $beforeDocumentRemoval @(File-Hashes $storage)) { throw 'Removal changed the document store' }
"$Tag upgrade and removal verified: account, settings, original, attachment, identifiers, SQLite integrity and WAL."
