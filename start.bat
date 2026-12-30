@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$ready=$false; try { Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8788/api/status' -TimeoutSec 1 | Out-Null; $ready=$true } catch {}; if (-not $ready) { $python=(Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source; if (-not $python) { $python=(Get-Command python.exe -ErrorAction Stop).Source }; New-Item -ItemType Directory -Force 'data' | Out-Null; $out=Join-Path $PWD 'data\server.stdout.log'; $err=Join-Path $PWD 'data\server.stderr.log'; Start-Process -FilePath $python -ArgumentList '-u','server.py' -WorkingDirectory $PWD -WindowStyle Hidden -RedirectStandardOutput $out -RedirectStandardError $err; Start-Sleep -Seconds 2 }; Start-Process 'http://127.0.0.1:8788'"
exit /b 0
