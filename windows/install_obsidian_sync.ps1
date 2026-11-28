# install_obsidian_sync.ps1 - Syncthing + SSH tunnel for the Obsidian vault on Windows 10.
# Run from the folder you copied from the VPS:
#   powershell -noprofile -executionpolicy bypass -file .\install_obsidian_sync.ps1
#   add -Manual on a PC where the tunnel must NOT start at logon.
# No admin rights needed. Does not touch HermesTunnel (9119). ASCII only.
param([switch]$Manual)

$src  = $PSScriptRoot
$dir  = "$env:USERPROFILE\obsidian-sync"
$home2 = "$dir\st-home"
$st   = "$dir\syncthing\syncthing.exe"
$vpsId = "JBCQPWV-GNRTBEM-NXEMMTT-CZKOLBM-ERBMBU2-R32HP7F-4EJ6QQ3-37VVKQQ"
$stignore = @(".git", ".trash", ".obsidian/workspace.json", ".obsidian/workspaces.json", ".obsidian/cache",
              "(?d)Thumbs.db", "(?d)desktop.ini", "~*", "*.tmp")

function Step($t) { Write-Host ""; Write-Host "=== $t" }
function Fail($t) { Write-Host "ERROR: $t"; exit 1 }

Step "1. ssh key works?"
cmd /c "ssh -p 2091 -o BatchMode=yes -o ConnectTimeout=10 hermes@<VPS_IP> true >nul 2>&1"
if ($LASTEXITCODE -ne 0) { Fail "key auth failed (exit $LASTEXITCODE)" }
Write-Host "OK"

Step "2. ports 22001 (tunnel) and 8384/22000 (local syncthing) free?"
foreach ($p in 22001, 8384, 22000) {
    if (netstat -ano | Select-String ":$p\s.*LISTENING") { Fail "port $p already in use - another Syncthing or tunnel is running" }
}
if (Test-Path "$home2\config.xml") { Fail "$home2\config.xml exists - already installed. Nothing changed." }
Write-Host "OK"

Step "3. files"
New-Item -ItemType Directory -Force -Path $dir | Out-Null
Copy-Item "$src\obsidian-sync-tunnel.ps1" "$dir\obsidian-sync-tunnel.ps1" -Force
Expand-Archive -Path "$src\syncthing-windows-amd64-v2.1.7.zip" -DestinationPath "$dir\tmp-unzip" -Force
New-Item -ItemType Directory -Force -Path "$dir\syncthing" | Out-Null
Copy-Item "$dir\tmp-unzip\syncthing-windows-amd64-v2.1.7\syncthing.exe" $st -Force
Remove-Item "$dir\tmp-unzip" -Recurse -Force
Write-Host "OK: $st"

Step "4. tunnel task ObsidianSyncTunnel"
Unregister-ScheduledTask -TaskName "ObsidianSyncTunnel" -Confirm:$false -ErrorAction SilentlyContinue
$a = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$dir\obsidian-sync-tunnel.ps1`""
$s = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 3650)
if ($Manual) { Register-ScheduledTask -TaskName "ObsidianSyncTunnel" -Action $a -Settings $s | Out-Null }
else { Register-ScheduledTask -TaskName "ObsidianSyncTunnel" -Action $a -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME) -Settings $s | Out-Null }
Start-ScheduledTask -TaskName "ObsidianSyncTunnel"
Start-Sleep -Seconds 8
if (-not (netstat -ano | Select-String ":22001\s.*LISTENING")) { Fail "22001 not listening. Log: $dir\tunnel.log" }
Write-Host "OK: 127.0.0.1:22001 listening"

Step "5. syncthing config (home $home2)"
cmd /c "`"$st`" generate --home=`"$home2`" --no-port-probing >`"$dir\generate.log`" 2>&1"
if (-not (Test-Path "$home2\config.xml")) { Fail "generate failed, see $dir\generate.log" }

Step "6. syncthing task ObsidianSyncthing (at logon, hidden)"
Unregister-ScheduledTask -TaskName "ObsidianSyncthing" -Confirm:$false -ErrorAction SilentlyContinue
$cmd = "& '$st' serve --home '$home2' --no-browser --no-restart *>> '$dir\syncthing.log'"
$a2 = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -Command `"$cmd`""
$t2 = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
Register-ScheduledTask -TaskName "ObsidianSyncthing" -Action $a2 -Trigger $t2 -Settings $s | Out-Null
Start-ScheduledTask -TaskName "ObsidianSyncthing"
$ok = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 2
    try { $h = Invoke-RestMethod -Uri "http://127.0.0.1:8384/rest/noauth/health" -TimeoutSec 3; if ($h.status -eq "OK") { $ok = $true; break } } catch { }
}
if (-not $ok) { Fail "syncthing API not up, see $dir\syncthing.log" }
Write-Host "OK: syncthing running"

Step "7. hardening + VPS device + sync-test folder"
$key = ([xml](Get-Content "$home2\config.xml" -Raw)).configuration.gui.apikey
$hdr = @{ "X-API-Key" = $key }
function Api($method, $path, $obj) {
    $body = [Text.Encoding]::UTF8.GetBytes(($obj | ConvertTo-Json -Depth 8))
    Invoke-RestMethod -Method $method -Uri "http://127.0.0.1:8384$path" -Headers $hdr -ContentType "application/json; charset=utf-8" -Body $body
}
Api "Patch" "/rest/config/options" @{ globalAnnounceEnabled = $false; localAnnounceEnabled = $false; relaysEnabled = $false;
    natEnabled = $false; urAccepted = -1; crashReportingEnabled = $false; startBrowser = $false; announceLANAddresses = $false;
    listenAddresses = @("tcp://127.0.0.1:22000") } | Out-Null
Api "Put" "/rest/config/devices/$vpsId" @{ deviceID = $vpsId; name = "vps"; addresses = @("tcp://127.0.0.1:22001"); autoAcceptFolders = $false } | Out-Null
$testDir = "$dir\sync-test"
New-Item -ItemType Directory -Force -Path $testDir | Out-Null
Set-Content -Path "$testDir\.stignore" -Value $stignore -Encoding Ascii
$ver = @{ type = "staggered"; params = @{ maxAge = "2592000"; cleanInterval = "3600" }; cleanupIntervalS = 3600 }
Api "Put" "/rest/config/folders/sync-test" @{ id = "sync-test"; label = "sync-test"; path = $testDir; type = "sendreceive";
    devices = @(@{ deviceID = $vpsId }); fsWatcherEnabled = $true; versioning = $ver } | Out-Null
$opt = Invoke-RestMethod -Uri "http://127.0.0.1:8384/rest/config/options" -Headers $hdr
Write-Host ("global=" + $opt.globalAnnounceEnabled + " local=" + $opt.localAnnounceEnabled + " relays=" + $opt.relaysEnabled + " listen=" + ($opt.listenAddresses -join ","))

Step "8. this PC device ID - send it to the chat"
$me = (Invoke-RestMethod -Uri "http://127.0.0.1:8384/rest/system/status" -Headers $hdr).myID
Set-Content -Path "$dir\device-id.txt" -Value $me -Encoding Ascii
Write-Host "DEVICE-ID: $me"
Write-Host "Done. GUI: http://127.0.0.1:8384  Logs: $dir"
