param(
  [long]$WindowId = 0,
  [int]$ProcessId = 0
)

$ErrorActionPreference = "Stop"

Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class Win32Focus {
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool ShowWindowAsync(IntPtr hWnd, int nCmdShow);
  [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr dwExtraInfo);
  public const int SW_RESTORE = 9;
  public const byte VK_MENU = 0x12;
  public const uint KEYEVENTF_KEYUP = 0x0002;
}
"@

if ($WindowId -eq 0) {
  if ($ProcessId -eq 0) {
    throw "Need WindowId or Pid."
  }

  $proc = Get-Process -Id $ProcessId -ErrorAction Stop
  $WindowId = [int64]$proc.MainWindowHandle
  if ($WindowId -eq 0) {
    throw "Could not resolve a visible main window for pid $ProcessId."
  }
}

$hwnd = [IntPtr]$WindowId
$previous = [Win32Focus]::GetForegroundWindow().ToInt64()
if ([Win32Focus]::IsIconic($hwnd)) {
  [Win32Focus]::ShowWindowAsync($hwnd, [Win32Focus]::SW_RESTORE) | Out-Null
}

# Tapping Alt first is the cheap Windows-approved way to bypass foreground-lock.
[Win32Focus]::keybd_event([Win32Focus]::VK_MENU, 0, 0, [UIntPtr]::Zero)
Start-Sleep -Milliseconds 50
$ok = [Win32Focus]::SetForegroundWindow($hwnd)
Start-Sleep -Milliseconds 50
[Win32Focus]::keybd_event([Win32Focus]::VK_MENU, 0, [Win32Focus]::KEYEVENTF_KEYUP, [UIntPtr]::Zero)
$current = [Win32Focus]::GetForegroundWindow().ToInt64()

[pscustomobject]@{
  ok = $ok
  pid = $ProcessId
  previous_fg_hwnd = $previous
  now_fg_hwnd = $current
  requested_hwnd = $WindowId
} | ConvertTo-Json -Compress
