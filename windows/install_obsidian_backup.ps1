# install_obsidian_backup.ps1 - restic every 2 weeks on THIS PC (HP laptop), repository on this PC.
#   powershell -noprofile -executionpolicy bypass -file .\install_obsidian_backup.ps1 -VaultPath D:/Obsidian/Vault -RepoPath D:/Backups/restic-obsidian
# Repository is outside the VPS, so the VPS agent cannot delete backups. ASCII only.
# IMPORTANT: copy restic.pass to a password manager / USB stick. Without it the backups are unreadable.
param(
    [Parameter(Mandatory = $true)][string]$VaultPath,
    [Parameter(Mandatory = $true)][string]$RepoPath
)

$src = $PSScriptRoot
$dir = "$env:USERPROFILE\obsidian-backup"
function Fail($t) { Write-Host "ERROR: $t"; exit 1 }

Write-Host "=== 1. checks"
if (-not (Test-Path "$VaultPath\.stfolder")) { Fail "$VaultPath is not a Syncthing vault folder (no .stfolder). Run after the vault is synced." }
if ((Resolve-Path $VaultPath).Path.TrimEnd("\") -eq $RepoPath.Replace("/", "\").TrimEnd("\")) { Fail "repo must not be the vault" }
if ($RepoPath.Replace("/", "\").StartsWith((Resolve-Path $VaultPath).Path)) { Fail "repo must be OUTSIDE the vault (otherwise it is synced)" }
New-Item -ItemType Directory -Force -Path $dir | Out-Null

Write-Host "=== 2. restic.exe"
Expand-Archive -Path "$src\restic_0.20.0_windows_amd64.zip" -DestinationPath "$dir\tmp-unzip" -Force
Copy-Item "$dir\tmp-unzip\restic_0.20.0_windows_amd64.exe" "$dir\restic.exe" -Force
Remove-Item "$dir\tmp-unzip" -Recurse -Force
Copy-Item "$src\obsidian-backup.ps1" "$dir\obsidian-backup.ps1" -Force
& "$dir\restic.exe" version

Write-Host "=== 3. password + repository"
if (-not (Test-Path "$dir\restic.pass")) {
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    Set-Content -Path "$dir\restic.pass" -Value ([Convert]::ToBase64String($bytes)) -Encoding Ascii -NoNewline
    Write-Host "NEW password file: $dir\restic.pass  -> copy it to a safe place NOW"
}
Set-Content -Path "$dir\repo-path.txt" -Value $RepoPath -Encoding Ascii
$env:RESTIC_REPOSITORY = $RepoPath
$env:RESTIC_PASSWORD_FILE = "$dir\restic.pass"
if (-not (Test-Path "$RepoPath\config")) {
    cmd /c "`"$dir\restic.exe`" init >`"$dir\init.log`" 2>&1"
    if ($LASTEXITCODE -ne 0) { Fail "restic init failed, see $dir\init.log" }
}
Write-Host "OK: repository $RepoPath"

Write-Host "=== 4. task ObsidianBackup (every 2 weeks, Sunday 20:00, catch up if missed)"
Unregister-ScheduledTask -TaskName "ObsidianBackup" -Confirm:$false -ErrorAction SilentlyContinue
$a = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$dir\obsidian-backup.ps1`" -VaultPath `"$VaultPath`""
$t = New-ScheduledTaskTrigger -Weekly -WeeksInterval 2 -DaysOfWeek Sunday -At "20:00"
$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2)
Register-ScheduledTask -TaskName "ObsidianBackup" -Action $a -Trigger $t -Settings $s | Out-Null

Write-Host "=== 5. first run now"
Start-ScheduledTask -TaskName "ObsidianBackup"
for ($i = 0; $i -lt 60; $i++) { Start-Sleep -Seconds 5; if ((Get-ScheduledTask -TaskName "ObsidianBackup").State -ne "Running") { break } }
Get-Content "$dir\backup.log" -Tail 3
Write-Host "Done. Log: $dir\backup.log"
