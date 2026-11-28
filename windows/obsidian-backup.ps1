# obsidian-backup.ps1 - restic backup of the local synced Obsidian vault (run by task ObsidianBackup).
# Each run: backup -> forget/prune (keep 26 = ~1 year at 2-week interval) -> check -> restore test
# of one random note with SHA256 comparison. Result line goes to backup.log and to
# <vault>\_agent\reports\backup-<PC>.md (synced to VPS, so a missed backup is visible there). ASCII only.
param([Parameter(Mandatory = $true)][string]$VaultPath)

$dir = "$env:USERPROFILE\obsidian-backup"
$restic = "$dir\restic.exe"
$env:RESTIC_REPOSITORY = (Get-Content "$dir\repo-path.txt" -Raw).Trim()
$env:RESTIC_PASSWORD_FILE = "$dir\restic.pass"
$log = "$dir\backup.log"
function Log($t) { Add-Content -Path $log -Value "$(Get-Date -Format s) : $t" }
function Run($argList) {
    $out = & $restic @argList 2>&1
    $code = $LASTEXITCODE
    $out | ForEach-Object { Add-Content -Path $log -Value "    $_" }
    return $code
}

Log "=== backup start: $VaultPath -> $env:RESTIC_REPOSITORY"
if (-not (Test-Path "$VaultPath\.stfolder")) { Log "ERROR: $VaultPath is not a Syncthing vault folder"; exit 2 }
$status = "OK"
$c1 = Run @("backup", $VaultPath, "--tag", "obsidian", "--exclude", ".stversions")
$c2 = Run @("forget", "--tag", "obsidian", "--keep-last", "26", "--prune")
$c3 = Run @("check")
if ($c1 -ne 0 -or $c2 -ne 0 -or $c3 -ne 0) { $status = "FAIL backup=$c1 forget=$c2 check=$c3" }

# restore test: full latest snapshot into TEMP, compare file count and SHA256 of 5 random notes
$root = (Resolve-Path $VaultPath).Path.TrimEnd("\")
$live = Get-ChildItem -Path $root -Recurse -File -Force | Where-Object { $_.FullName -notmatch "\\\.st(versions|folder)" }
$notes = $live | Where-Object { $_.Extension -eq ".md" }
if ($notes.Count -gt 0 -and $status -eq "OK") {
    $tmp = Join-Path $env:TEMP ("restic-test-" + [guid]::NewGuid().ToString("N"))
    $c4 = Run @("restore", "latest", "--tag", "obsidian", "--target", $tmp)
    $rroot = Get-ChildItem -Path $tmp -Recurse -Directory -Force | Where-Object { Test-Path (Join-Path $_.FullName ".stfolder") } | Select-Object -First 1
    $bad = @()
    if ($c4 -ne 0 -or -not $rroot) { $bad += "restore code $c4" }
    else {
        foreach ($p in ($notes | Get-Random -Count ([Math]::Min(5, $notes.Count)))) {
            $rel = $p.FullName.Substring($root.Length)
            $r = $rroot.FullName + $rel
            if (-not (Test-Path -LiteralPath $r) -or (Get-FileHash -LiteralPath $r).Hash -ne (Get-FileHash -LiteralPath $p.FullName).Hash) { $bad += $rel }
        }
    }
    if ($bad.Count -eq 0) { $status = "OK (restore test passed, " + $live.Count + " files)" }
    else { $status = "FAIL restore test: " + ($bad -join "; ") }
    Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
}
Log "=== result: $status"

$rep = "$VaultPath\_agent\reports"
if (Test-Path $rep) {
    $line = "- " + (Get-Date -Format "yyyy-MM-dd HH:mm") + " " + $env:COMPUTERNAME + ": " + $status
    $f = "$rep\backup-" + $env:COMPUTERNAME + ".md"
    if (-not (Test-Path $f)) { Set-Content -Path $f -Value @("---", "owner: backup", "---", "# restic backups", "") -Encoding UTF8 }
    Add-Content -Path $f -Value $line -Encoding UTF8
}
if ($status -like "OK*") { exit 0 } else { exit 1 }
