param(
    [string]$PiAddress = '192.168.1.3',
    [string]$PiUser = 'aicorei467',
    [string]$PiPassword = '12345678'
)
$ErrorActionPreference = 'Stop'

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PiBundle = Join-Path $ProjectRoot 'Raspberry Pi Version'
$PiVisionPath = Join-Path $PiBundle 'config\vision.json'
$SshDir = Join-Path $env:USERPROFILE '.ssh'
$KeyPath = Join-Path $SshDir 'id_ed25519'
$PubKeyPath = "$KeyPath.pub"

if (-not (Test-Path -LiteralPath $PiBundle -PathType Container)) {
    throw "Raspberry Pi bundle not found: $PiBundle"
}
foreach ($tool in @('ssh.exe', 'scp.exe')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "$tool was not found. Enable the Windows OpenSSH Client, then run this script again."
    }

}

Write-Host 'Chess Arm Raspberry Pi incremental update' -ForegroundColor Cyan
Write-Host 'This transfer updates application code only. It preserves the existing Stockfish binary and Pi calibration.'
$SshTarget = "${PiUser}@${PiAddress}"

# Common non-interactive SSH options: accept new host keys automatically and
# never fall back to a password prompt (key auth is set up below).
$SshCommonArgs = @('-o', 'StrictHostKeyChecking=accept-new', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=12')

function Test-PiSsh {
    & ssh.exe @($SshCommonArgs + @($SshTarget, 'printf ok')) 2>$null
    return ($LASTEXITCODE -eq 0)
}

function Install-PiSshKey {
    # 1) Local key pair: generate once, reuse forever.
    if (-not (Test-Path -LiteralPath $KeyPath)) {
        New-Item -ItemType Directory -Force -Path $SshDir | Out-Null
        & ssh-keygen.exe -t ed25519 -N '""' -C chess-arm-deploy -f $KeyPath | Out-Null
        if ($LASTEXITCODE -ne 0 -and -not (Test-Path -LiteralPath $KeyPath)) {
            throw 'Could not create the deploy SSH key.'
        }
    }
    $PubKey = (Get-Content -LiteralPath $PubKeyPath -Raw).Trim()
    $AppendCommand = "mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys && grep -qxF '$PubKey' ~/.ssh/authorized_keys || echo '$PubKey' >> ~/.ssh/authorized_keys; chmod 600 ~/.ssh/authorized_keys"

    # 2) Install the public key with plink (bundled in tools\, or on PATH).
    #    plink authenticates with the password parameter non-interactively;
    #    piping "y" answers the one-time host-key confirmation prompt.
    $LocalPlink = Join-Path $ProjectRoot 'tools\plink.exe'
    $Plink = if (Test-Path -LiteralPath $LocalPlink) { $LocalPlink } else { (Get-Command plink.exe -ErrorAction SilentlyContinue).Source }
    if ($Plink) {
        "y`n" | & $Plink -ssh -pw $PiPassword $SshTarget $AppendCommand
        if ((Test-PiSsh)) { return }
    }

    # 3) Download plink once when it is missing, then retry step 2.
    if (-not $Plink) {
        Write-Host 'Downloading plink (one-time setup)...' -ForegroundColor Yellow
        New-Item -ItemType Directory -Force -Path (Join-Path $ProjectRoot 'tools') | Out-Null
        foreach ($Url in @(
            'https://the.earth.li/~sgtatham/putty/latest/w64/plink.exe',
            'https://www.chiark.greenend.org.uk/~sgtatham/putty/latest/w64/plink.exe'
        )) {
            try {
                Invoke-WebRequest -Uri $Url -OutFile $LocalPlink -UseBasicParsing -TimeoutSec 120
                break
            } catch {
                continue
            }
        }
        if (Test-Path -LiteralPath $LocalPlink) {
            "y`n" | & $LocalPlink -ssh -pw $PiPassword $SshTarget $AppendCommand
            if ((Test-PiSsh)) { return }
        }
    }

    # 4) Last resort: one interactive password entry, only on the first run.
    Write-Host 'One-time setup: installing the deploy SSH key (enter the Pi password once; future runs need nothing).' -ForegroundColor Yellow
    & ssh.exe -o StrictHostKeyChecking=accept-new $SshTarget $AppendCommand
    if ($LASTEXITCODE -ne 0) { throw 'Could not install the deploy SSH key on the Pi.' }
}

if (-not (Test-PiSsh)) {
    Install-PiSshKey
    if (-not (Test-PiSsh)) {
        throw 'Key-based SSH to the Pi still fails. Check the IP, username, and Pi password, then run this script again.'
    }
}
Write-Host "Passwordless SSH to $SshTarget verified." -ForegroundColor Green

Write-Host "`nStep 1/4: Finding the Pi home folder and existing installation..." -ForegroundColor Yellow
$RemoteHomeOutput = & ssh.exe @($SshCommonArgs + @($SshTarget, 'printf %s "$HOME"'))
if ($LASTEXITCODE -ne 0) { throw 'SSH connection failed. Check the IP, username, network, and key setup.' }
$RemoteHome = ($RemoteHomeOutput -join '').Trim()
if (-not $RemoteHome.StartsWith('/')) { throw "Could not determine the Pi user's home folder: $RemoteHome" }
$RemoteProject = "$RemoteHome/chess-arm-pi"
$RemoteProjectExists = & ssh.exe @($SshCommonArgs + @($SshTarget, "test -d '$RemoteProject' && printf yes"))
if (($RemoteProjectExists -join '').Trim() -ne 'yes') {
    throw "Existing Pi installation was not found at $RemoteProject. This update will not replace or delete a project folder."
}

Write-Host "`nStep 2/4: Copying the application files (Stockfish is excluded)..." -ForegroundColor Yellow
& ssh.exe @($SshCommonArgs + @($SshTarget, "mkdir -p '$RemoteProject/web' '$RemoteProject/config' '$RemoteProject/vision'"))
if ($LASTEXITCODE -ne 0) { throw 'Could not prepare the existing Pi project folder.' }
$RemoteDestination = "${SshTarget}:${RemoteProject}/"
& scp.exe @($SshCommonArgs + @(
    (Join-Path $PiBundle 'pi_web.py'),
    (Join-Path $PiBundle 'pi_terminal.py'),
    (Join-Path $PiBundle 'install-pi.sh'),
    $RemoteDestination))
if ($LASTEXITCODE -ne 0) { throw 'Could not copy the Pi application modules.' }
& scp.exe @($SshCommonArgs + @(
    (Join-Path $PiBundle 'vision\vision_camera.py'),
    (Join-Path $PiBundle 'vision\detector.py'),
    "${SshTarget}:${RemoteProject}/vision/"))
if ($LASTEXITCODE -ne 0) { throw 'Could not copy the updated camera and occupancy modules.' }
& scp.exe @($SshCommonArgs + @('-r', (Join-Path $PiBundle 'web'), $RemoteDestination))
if ($LASTEXITCODE -ne 0) { throw 'Could not copy the updated Pi web page.' }
$CacheCleanup = "rm -f '$RemoteProject/vision_camera.py'; find '$RemoteProject' -type d -name __pycache__ -prune -exec rm -rf {} +"
& ssh.exe @($SshCommonArgs + @($SshTarget, $CacheCleanup))
if ($LASTEXITCODE -ne 0) { throw 'Could not clear stale Python bytecode from the updated Pi modules.' }

Write-Host "`nStep 3/4: Verifying the saved Pi calibration (colors now refresh automatically)..." -ForegroundColor Yellow
$PiVision = Get-Content -LiteralPath $PiVisionPath -Raw | ConvertFrom-Json
$CornersJson = ConvertTo-Json -InputObject $PiVision.calibration.manual_corners -Depth 6 -Compress
$CornersBase64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($CornersJson))
$RemoteConfigScript = @"
import base64, json
from pathlib import Path
p = Path.home() / 'chess-arm-pi' / 'config' / 'vision.json'
d = json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}
d.setdefault('calibration', {})
# Board corner calibration stays device-specific. Occupancy floor colors are
# no longer copied from Windows: the detector now re-estimates them from the
# board every time it commits a new baseline frame.
if not isinstance(d['calibration'].get('manual_corners'), dict):
    d['calibration']['manual_corners'] = json.loads(base64.b64decode('$CornersBase64'))
d['verify_stockfish_moves'] = True
p.write_text(json.dumps(d, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
print('Kept Raspberry Pi board calibration; occupancy colors now refresh automatically.')
"@
$RemoteConfigBase64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($RemoteConfigScript))
$RemoteConfigCommand = "printf %s $RemoteConfigBase64 | base64 -d | python3 -"
& ssh.exe @($SshCommonArgs + @($SshTarget, $RemoteConfigCommand))
if ($LASTEXITCODE -ne 0) { throw 'Could not verify the saved Pi calibration.' }

Write-Host "`nStep 4/4: Restarting the existing dashboard service..." -ForegroundColor Yellow
& ssh.exe @($SshCommonArgs + @($SshTarget, 'sudo systemctl restart chess-arm-dashboard && sleep 2 && sudo systemctl is-active chess-arm-dashboard'))
if ($LASTEXITCODE -ne 0) { throw 'Files were updated, but the dashboard service did not restart successfully.' }

Write-Host "`nUpdate finished. Open http://${PiAddress}:8765 from a device on the same network." -ForegroundColor Green
Write-Host 'The Pi kept its installed Stockfish engine, servo configuration, and board edge calibration.'
