# Frees disk space after you finish a video: deletes downloaded sources, clips, captions, previews and transcripts in data\. Keeps speech models, YouTube cookies and your settings.
param([switch]$Yes)

$data = if ($env:NEONCLIPPING_DATA_DIR) { $env:NEONCLIPPING_DATA_DIR } else { Join-Path $PSScriptRoot 'data' }
if (-not (Test-Path -LiteralPath $data)) { Write-Host "data folder not found: $data"; exit 0 }

# A running app may be writing a clip right now: never delete under it.
$ports = if ($env:NEONCLIPPING_PORT) { @($env:NEONCLIPPING_PORT) } else { 8770, 8771 }
foreach ($port in $ports) {
    $up = $false
    try { Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$port/healthz" -TimeoutSec 2 | Out-Null; $up = $true } catch {}
    if ($up) { Write-Host "NeonClipping is still running (port $port). Close its window first, then run this again." -ForegroundColor Yellow; exit 1 }
}

# Everything in data\ that is NOT on this list is video work and gets deleted.
$keep = 'models', 'preferences', 'assets', 'creators.store', 'feedback.jsonl', 'weights.json', 'phone.json',
        'ytdl.json', 'youtube_cookies.txt', 'report.json', 'errors.log', '.ytdlp_checked', 'jobs.sqlite3*', 'autopost'
# Clips autopost has not posted yet must survive.
$global:LASTEXITCODE = 1  # a missing python.exe must never look like success
$waiting = @(& "$PSScriptRoot\.venv\Scripts\python.exe" "$PSScriptRoot\autopost.py" keep-list)
if (-not $? -or $LASTEXITCODE -ne 0) { Write-Host 'Could not ask autopost which clips are still waiting; nothing deleted.' -ForegroundColor Red; exit 1 }
$rows = Get-ChildItem -LiteralPath $data -Force | Where-Object { $n = $_.Name; -not ($keep | Where-Object { $n -like $_ }) -and $waiting -notcontains $n } | ForEach-Object {
    $bytes = if ($_.PSIsContainer) { (Get-ChildItem -LiteralPath $_.FullName -Recurse -File -Force | Measure-Object Length -Sum).Sum } else { $_.Length }
    [pscustomobject]@{ Path = $_.FullName; Kind = $(if ($_.PSIsContainer) { 'folder' } elseif ($_.Extension) { $_.Extension } else { 'other' }); Bytes = [double]$bytes }
}
if (-not $rows) { Write-Host 'Nothing to delete. The data folder is already clean.'; exit 0 }

$total = ($rows | Measure-Object Bytes -Sum).Sum
Write-Host "This will be deleted ($data):"
$rows | Group-Object Kind | Sort-Object Name | ForEach-Object {
    Write-Host ('  {0,-12} {1,5} items {2,10} MB' -f $_.Name, $_.Count, [math]::Round(($_.Group | Measure-Object Bytes -Sum).Sum / 1MB, 1))
}
Write-Host ('  TOTAL: {0} MB' -f [math]::Round($total / 1MB, 1))
Write-Host '  Kept: speech models, YouTube cookies, caption/brand settings, creators list, ratings.'

if (-not $Yes -and (Read-Host 'Delete all of this? (y/n)') -notmatch '^[yY]') { Write-Host 'Nothing deleted.'; exit 0 }

$rows | ForEach-Object { Remove-Item -LiteralPath $_.Path -Recurse -Force -ErrorAction SilentlyContinue }
$left = ($rows | Where-Object { Test-Path -LiteralPath $_.Path } | Measure-Object Bytes -Sum).Sum
Write-Host ('Done: {0} MB freed.' -f [math]::Round(($total - $left) / 1MB, 1)) -ForegroundColor Green
if ($left) { Write-Host 'Some files could not be removed (another program is using them). Restart the PC and run this again.' -ForegroundColor Yellow }
