# Registra en el Programador de tareas de Windows la actualización automática de
# ArgStats: corre project\scripts\programador.py cada hora mientras la sesión
# está iniciada (el scraping abre Chrome, necesita el escritorio). El programador
# casi siempre sale enseguida: solo trabaja cuando el calendario de los torneos
# lo pide (ver el docstring de programador.py).
#   powershell -ExecutionPolicy Bypass -File .\programar_tarea.ps1
#   Para sacarla: Unregister-ScheduledTask -TaskName "ArgStats - actualizar" -Confirm:$false

$root = $PSScriptRoot
$python = Join-Path $root "project\.venv\Scripts\pythonw.exe"
$script = Join-Path $root "project\scripts\programador.py"

$accion = New-ScheduledTaskAction -Execute $python -Argument "`"$script`"" -WorkingDirectory (Join-Path $root "project")
$disparador = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Hours 1)
$opciones = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 6)
$usuario = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName "ArgStats - actualizar" -Action $accion -Trigger $disparador `
    -Settings $opciones -Principal $usuario -Force `
    -Description "Actualiza ArgStats desde FotMob según el calendario de los torneos y publica la base." | Out-Null

Get-ScheduledTask -TaskName "ArgStats - actualizar" | Select-Object TaskName, State
