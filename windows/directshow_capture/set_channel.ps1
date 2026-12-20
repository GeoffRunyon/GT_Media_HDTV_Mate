param(
    [Parameter(Position = 0)]
    [string]$Channel,
    [string]$BaseUrl = "http://127.0.0.1:5004",
    [string]$AudioLang = "",
    [int]$AudioPid = -1,
    [int]$Captions = -1,
    [int]$CaptionChannel = 0,
    [int]$CenterCaptions = -1,
    [switch]$List
)

$ErrorActionPreference = "Stop"
$regPath = "HKCU:\Software\GTMediaHDTVMate"

if ($List -or ([string]::IsNullOrWhiteSpace($Channel) -and $AudioLang -eq "" -and $AudioPid -lt 0 -and $Captions -lt 0 -and $CaptionChannel -le 0 -and $CenterCaptions -lt 0)) {
    try {
        $lineup = Invoke-RestMethod "$BaseUrl/lineup.json" -TimeoutSec 3
        Write-Host "Available channels from $BaseUrl/lineup.json:" -ForegroundColor Cyan
        $lineup | ForEach-Object { "{0,-8} {1}" -f $_.GuideNumber, $_.GuideName }
    } catch {
        Write-Host "Daemon not reachable at $BaseUrl (start windows\winusb_service\start_daemon.ps1 first)." -ForegroundColor Yellow
    }
    if (Test-Path $regPath) {
        $props = Get-ItemProperty $regPath -ErrorAction SilentlyContinue
        if ($props.Channel) { Write-Host "`nCurrent channel: $($props.Channel) | AudioLang: $($props.AudioLang) | AudioPid: $($props.AudioPid) | Captions: $($props.Captions)" -ForegroundColor Green }
        if ($props.AudioTracks) { Write-Host "Audio tracks on current channel: $($props.AudioTracks)" -ForegroundColor Cyan }
    }
    exit 0
}

if (-not (Test-Path $regPath)) {
    New-Item -Path $regPath -Force | Out-Null
}
New-ItemProperty -Path $regPath -Name "BaseUrl" -Value $BaseUrl -PropertyType String -Force | Out-Null
if (-not [string]::IsNullOrWhiteSpace($Channel)) {
    New-ItemProperty -Path $regPath -Name "Channel" -Value $Channel -PropertyType String -Force | Out-Null
}
if ($PSBoundParameters.ContainsKey("AudioLang")) {
    New-ItemProperty -Path $regPath -Name "AudioLang" -Value $AudioLang -PropertyType String -Force | Out-Null
}
if ($AudioPid -ge 0) {
    New-ItemProperty -Path $regPath -Name "AudioPid" -Value $AudioPid -PropertyType DWord -Force | Out-Null
}
if ($Captions -ge 0) {
    New-ItemProperty -Path $regPath -Name "Captions" -Value ([int]($Captions -ne 0)) -PropertyType DWord -Force | Out-Null
}
if ($CaptionChannel -eq 1 -or $CaptionChannel -eq 2) {
    New-ItemProperty -Path $regPath -Name "CaptionChannel" -Value $CaptionChannel -PropertyType DWord -Force | Out-Null
}
if ($CenterCaptions -ge 0) {
    New-ItemProperty -Path $regPath -Name "CenterCaptions" -Value ([int]($CenterCaptions -ne 0)) -PropertyType DWord -Force | Out-Null
}
Write-Host "Updated GTMEDIA HD TV Mate settings (Channel=$Channel AudioLang=$AudioLang AudioPid=$AudioPid Captions=$Captions CC=$CaptionChannel Center=$CenterCaptions)" -ForegroundColor Green
