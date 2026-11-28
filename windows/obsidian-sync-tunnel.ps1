# obsidian-sync-tunnel.ps1 - SSH tunnel for Syncthing (local 127.0.0.1:22001 -> VPS 127.0.0.1:22000).
# Separate from HermesTunnel (9119) so a failure here never kills the Desktop tunnel.
# Started by Task Scheduler (see install_obsidian_sync.ps1). ASCII only.

$dir = "$env:USERPROFILE\obsidian-sync"
$log = "$dir\tunnel.log"
$sshArgs = @(
    "-N",
    "-L", "127.0.0.1:22001:127.0.0.1:22000",
    "-p", "2091",
    "-o", "ExitOnForwardFailure=yes",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=4",
    "-o", "TCPKeepAlive=yes",
    "-o", "IPQoS=throughput",
    "-o", "ConnectTimeout=15",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "BatchMode=yes",
    "hermes@<VPS_IP>"
)

while ($true) {
    Add-Content -Path $log -Value "$(Get-Date -Format s) : starting sync tunnel"
    & ssh @sshArgs 2>&1 | ForEach-Object { Add-Content -Path $log -Value "$(Get-Date -Format s) : ssh: $_" }
    Add-Content -Path $log -Value "$(Get-Date -Format s) : ssh exited (code $LASTEXITCODE), reconnect in 10s"
    Start-Sleep -Seconds 10
}
