@echo off
rem ------------------------------------------------------------------
rem Power Supply ATE - stop the XML transfer service and remove its
rem Task Scheduler entry. Run it before replacing the program files with
rem a new version (a running PowerSupply_ATE_XmlTransfer.exe cannot be overwritten),
rem or to uninstall. Close the Power Supply ATE first (it restarts the service
rem if it finds it stopped). Right-click > Run as administrator.
rem ------------------------------------------------------------------
setlocal
schtasks /End /TN "PowerSupply ATE XML Transfer" >nul 2>&1
taskkill /IM PowerSupply_ATE_XmlTransfer.exe /F >nul 2>&1
schtasks /Delete /TN "PowerSupply ATE XML Transfer" /F
echo.
echo The XML transfer service is stopped. XML reports still in data\results\XML\Pending
echo will be sent the next time the service runs.
pause
