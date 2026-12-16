@echo off
chcp 65001 >nul
:: 以管理员身份运行：放行局域网远程控制所需端口
netsh advfirewall firewall delete rule name="LanRemote TCP" >nul 2>&1
netsh advfirewall firewall delete rule name="LanRemote UDP" >nul 2>&1
netsh advfirewall firewall add rule name="LanRemote TCP" dir=in action=allow protocol=TCP localport=19520-19550
netsh advfirewall firewall add rule name="LanRemote UDP" dir=in action=allow protocol=UDP localport=19521
echo 防火墙规则已添加（TCP 19520-19550 / UDP 19521）
pause
