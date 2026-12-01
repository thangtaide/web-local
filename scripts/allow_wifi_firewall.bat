@echo off
setlocal
chcp 65001 >nul
echo Đang mở quyền kết nối cổng 8080 trong mạng Wi-Fi nội bộ (cần quyền Administrator)...
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "Start-Process powershell.exe -Verb RunAs -Wait -ArgumentList '-NoProfile -ExecutionPolicy Bypass -Command \"Remove-NetFirewallRule -DisplayName ''Manga Reader Wi-Fi (8080)'' -ErrorAction SilentlyContinue; New-NetFirewallRule -DisplayName ''Manga Reader Wi-Fi (8080)'' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8080 -RemoteAddress LocalSubnet -Profile Any | Out-Null; Write-Host ''Đã mở cổng 8080 cho điện thoại trong cùng mạng Wi-Fi!'' -ForegroundColor Green; Start-Sleep -Seconds 2\"'"
