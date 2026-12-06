@echo off
rem Adds a shortcut to your Startup folder so the notification center runs hidden at login.
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\GoogleHomeNotify.lnk'); $s.TargetPath='%~dp0start_hidden.vbs'; $s.WorkingDirectory='%~dp0'; $s.Save()"
echo Auto-start installed. Remove it by deleting GoogleHomeNotify in shell:startup
pause
