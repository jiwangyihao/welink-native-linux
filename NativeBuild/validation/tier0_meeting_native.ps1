<##
Read-only native Windows observation. Called by run_tier0_meeting.py collect.
No focus, keyboard, mouse, camera, microphone, permission or default-device APIs.
PrintWindow failure has no desktop-capture fallback. The parent owns execution.
##>
param(
    [Parameter(Mandatory=$true)][string]$Request,
    [Parameter(Mandatory=$true)][string]$OutDirectory
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$r = Get-Content -LiteralPath $Request -Raw -Encoding UTF8 | ConvertFrom-Json
if ($r.schema -ne 'tier0-meeting-request/v1' -or $r.collector -ne 'windows-native') { throw 'Wrong request schema/collector' }
if ($r.seconds -lt 1 -or $r.seconds -gt 30) { throw 'Native observation requires a finite 1..30 second interval' }
$identity = $r.identity.process
$processId = [int]$identity.pid
$window = [IntPtr]([long]$r.hwnd)
if ($window -eq [IntPtr]::Zero) { throw 'An explicit owned HWND is required' }
if (!(Test-Path -LiteralPath $OutDirectory -PathType Container)) { throw 'Caller must create a fresh output directory' }
Add-Type -AssemblyName System.Drawing,UIAutomationClient,UIAutomationTypes
Add-Type -ReferencedAssemblies System.Drawing @'
using System;
using System.Runtime.InteropServices;
public static class Tier0OwnedWindow {
    [StructLayout(LayoutKind.Sequential)] public struct Rect { public int Left, Top, Right, Bottom; }
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out Rect r);
    [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr dc, uint flags);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("user32.dll")] public static extern bool IsWindow(IntPtr h);
}
'@
$null = [Tier0OwnedWindow]::SetProcessDPIAware()
function Assert-OwnedWindow {
    $app = Get-Process -Id $processId
    if ($app.Path -ne $identity.executable -or $app.StartTime.ToUniversalTime().ToString('o') -ne $identity.start_id) {
        throw 'App PID/start/executable identity changed'
    }
    if ((Get-FileHash -LiteralPath $app.Path -Algorithm SHA256).Hash.ToLowerInvariant() -ne $identity.executable_sha256) {
        throw 'App executable changed'
    }
    [uint32]$owner = 0
    $thread = [Tier0OwnedWindow]::GetWindowThreadProcessId($window, [ref]$owner)
    if ($thread -eq 0 -or $owner -ne $processId -or ![Tier0OwnedWindow]::IsWindow($window)) { throw 'HWND owner changed' }
}
function Save-NewJson([string]$Path, $Value) {
    $text = $Value | ConvertTo-Json -Depth 18
    $bytes = [Text.UTF8Encoding]::new($false).GetBytes($text + "`n")
    $stream = [IO.File]::Open($Path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try { $stream.Write($bytes, 0, $bytes.Length); $stream.Flush($true) } finally { $stream.Dispose() }
}
$frames = @()
for ($index = 0; $index -lt 2; $index++) {
    if ($index -gt 0) { Start-Sleep -Milliseconds ([int]($r.seconds * 1000)) }
    Assert-OwnedWindow
    $rect = New-Object Tier0OwnedWindow+Rect
    if (![Tier0OwnedWindow]::GetWindowRect($window, [ref]$rect)) { throw 'Window geometry unavailable' }
    $width = $rect.Right - $rect.Left
    $height = $rect.Bottom - $rect.Top
    if ($width -lt 16 -or $height -lt 16 -or $width -gt 8192 -or $height -gt 8192) { throw 'Window geometry outside bounded collector' }
    $bitmap = New-Object Drawing.Bitmap $width,$height,([Drawing.Imaging.PixelFormat]::Format24bppRgb)
    $graphics = [Drawing.Graphics]::FromImage($bitmap)
    $dc = $graphics.GetHdc()
    try { $painted = [Tier0OwnedWindow]::PrintWindow($window, $dc, 2) }
    finally { $graphics.ReleaseHdc($dc); $graphics.Dispose() }
    $at = ([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()) / 1000.0
    $name = 'window-' + $index + '.bmp'
    try {
        if (!$painted) { throw 'PrintWindow failed; no screen/focus fallback' }
        $stream = [IO.File]::Open((Join-Path $OutDirectory $name), [IO.FileMode]::CreateNew)
        try { $bitmap.Save($stream, [Drawing.Imaging.ImageFormat]::Bmp) } finally { $stream.Dispose() }
    } finally { $bitmap.Dispose() }
    Assert-OwnedWindow
    $uia = @()
    $uiaError = $null
    try {
        $element = [Windows.Automation.AutomationElement]::FromHandle($window)
        if ($element.Current.ProcessId -ne $processId) { throw 'UIA root owner mismatch' }
        $all = $element.FindAll([Windows.Automation.TreeScope]::Descendants, [Windows.Automation.Condition]::TrueCondition)
        if ($all.Count -gt 2000) { throw 'UIA tree exceeds bounded 2000-element capture' }
        foreach ($entry in $all) {
            $current = $entry.Current
            $uia += [ordered]@{ name=$current.Name; automation_id=$current.AutomationId;
                control_type=$current.ControlType.ProgrammaticName; process_id=$current.ProcessId;
                offscreen=$current.IsOffscreen }
        }
    } catch { $uiaError = $_.Exception.Message }
    $treeName = 'uia-' + $index + '.json'
    Save-NewJson (Join-Path $OutDirectory $treeName) ([ordered]@{ at=$at; pid=$processId; hwnd=$window.ToInt64(); elements=$uia; error=$uiaError })
    $frames += [ordered]@{ path=$name; uia_path=$treeName; at=$at; pid=$processId; hwnd=$window.ToInt64();
        process_start=$identity.start_id; width=$width; height=$height; print_window_reported=$true }
}
Assert-OwnedWindow
Save-NewJson (Join-Path $OutDirectory 'native.json') ([ordered]@{
    schema='tier0-native-capture/v1'; frames=$frames; input_sent=$false; foreground_changed=$false;
    media_opened=$false; peer_acceptance=$false; membership_inferred=$false;
    note='Actual owned window captures. A black/stale painting or UIA failure is not peer proof; human source/roster review remains mandatory.'
})
