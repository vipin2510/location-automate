# Build a portable Windows ZIP without copying machine-specific credentials,
# TLS private keys, user numbers, messages, or runtime state.
$ErrorActionPreference = 'Stop'
$src = Split-Path -Parent $MyInvocation.MyCommand.Path
$stage = Join-Path $env:TEMP 'location-tool-pkg'
$root = Join-Path $stage 'location-tool'
$zip = Join-Path $src 'location-tool-installer.zip'

if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
New-Item -ItemType Directory -Path $root -Force | Out-Null

# Start from templates. Never distribute the developer's real config or SIM routes.
$required = @('sms_tool.py', 'operator_lookup.py', 'workflow_store.py', 'workflow_api.py', 'workflow_admin.py', 'create_sample.py', 'diag_send.py', 'setup_webhook.py',
              'requirements.txt', 'README.md', 'INSTALL.txt', 'BUGFIX_REPORT.md', 'HARDWARE_TEST_CHECKLIST.md', 'PHASE2_CHANGELOG.md', 'Start SMS Tool.bat',
              'Fix Replies (run once per PC).bat')
foreach ($f in $required) {
  $p = Join-Path $src $f
  if (-not (Test-Path $p)) { throw "Required project file missing: $f" }
  Copy-Item $p (Join-Path $root $f)
}
Copy-Item (Join-Path $src 'config.example.json') (Join-Path $root 'config.json')
Copy-Item (Join-Path $src 'operators.example.csv') (Join-Path $root 'operators.csv')
Copy-Item (Join-Path $src 'dashboard') (Join-Path $root 'dashboard') -Recurse

# Ship a clean data file so the recipient starts with no real user data.
'mobile,operator,target_num,message,status,sent_at,reply,reply_at,lat,long,maps_link,request_id,requester_mobile,assignment_code' |
  Out-File -FilePath (Join-Path $root 'messages.csv') -Encoding utf8

# Bundle Electron and node_modules for the portable launcher.
$elecSrc = Join-Path $src 'electron'
$elecDst = Join-Path $root 'electron'
$electronExe = Join-Path $elecSrc 'node_modules\electron\dist\electron.exe'
if (-not (Test-Path $electronExe)) {
  throw "Electron runtime missing. Run 'npm ci' in $elecSrc before building the portable ZIP."
}
robocopy $elecSrc $elecDst /E `
  /XD '__pycache__' (Join-Path $elecSrc 'dist') (Join-Path $elecSrc 'build-extra') `
  /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "Robocopy failed with exit code $LASTEXITCODE" }

if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Path $root -DestinationPath $zip -CompressionLevel Optimal
$mb = [math]::Round((Get-Item $zip).Length / 1MB, 1)
Write-Output "BUILT: $zip ($mb MB)"
Write-Output 'Package uses example configuration and contains no private TLS key or real user data.'
