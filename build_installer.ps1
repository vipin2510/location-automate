# Builds location-tool-installer.zip — a self-contained package for another
# Windows PC (bundled Electron runtime included; Python still required there).
$ErrorActionPreference = 'Stop'
$src   = 'D:\location-automate'
$stage = Join-Path $env:TEMP 'location-tool-pkg'
$root  = Join-Path $stage 'location-tool'
$zip   = Join-Path $src 'location-tool-installer.zip'

if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
New-Item -ItemType Directory -Path $root | Out-Null

# Top-level files to ship as-is.
$files = @(
  'sms_tool.py','operator_lookup.py','create_sample.py','setup_webhook.py',
  'operators.csv','requirements.txt','README.md','INSTALL.txt',
  'Start SMS Tool.bat','Fix Replies (run once per PC).bat','config.json',
  'server.crt','server.key','server.csr','csr.json','demo.mp4'
)
foreach ($f in $files) {
  $p = Join-Path $src $f
  if (Test-Path $p) { Copy-Item $p (Join-Path $root $f) }
}

# Ship a clean messages.csv (headers only) so the new PC starts empty.
'mobile,operator,target_num,message,status,sent_at,reply,reply_at,lat,long,maps_link' |
  Out-File -FilePath (Join-Path $root 'messages.csv') -Encoding utf8

# Bundle the Electron app (incl. node_modules so it runs without npm).
# Exclude the build output and packaging-only staging by FULL PATH so we don't
# accidentally drop node_modules\electron\dist (the bundled Electron runtime).
$elecSrc = Join-Path $src 'electron'
$elecDst = Join-Path $root 'electron'
robocopy $elecSrc $elecDst /E `
  /XD '__pycache__' (Join-Path $elecSrc 'dist') (Join-Path $elecSrc 'build-extra') `
  /NFL /NDL /NJH /NJS /NP | Out-Null

# Zip it.
if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Path $root -DestinationPath $zip -CompressionLevel Optimal

$mb = [math]::Round((Get-Item $zip).Length / 1MB, 1)
Write-Output "BUILT: $zip ($mb MB)"
