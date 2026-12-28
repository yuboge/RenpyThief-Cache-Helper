param([string]$GameExe)
$ErrorActionPreference = 'Stop'
if (-not $GameExe) { Read-Host "Drag or paste game EXE path"; exit }
$GameExe = $GameExe.Trim('"')
if (-not (Test-Path $GameExe)) { Write-Host "Game EXE not found."; Read-Host; exit }
$baseDir = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $baseDir 'GameLauncher.exe'
$name = [System.IO.Path]::GetFileNameWithoutExtension($GameExe)
$desk = [Environment]::GetFolderPath('Desktop')
$lnkPath = Join-Path $desk ("一键汉化 " + $name + ".lnk")
$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut($lnkPath)
$sc.TargetPath = $launcher
$sc.Arguments = '"' + $GameExe + '"'
$sc.WorkingDirectory = $baseDir
$sc.IconLocation = $GameExe + ',0'
$sc.Description = '一键汉化并自动启用本地缓存（主程序官方原版不动，更新不失效）'
$sc.Save()
Write-Host ("已生成桌面图标: " + $lnkPath) -ForegroundColor Green
Write-Host "以后直接双击桌面该图标即可自动拉起汉化工具和缓存助手！"
Read-Host "按回车键退出"
