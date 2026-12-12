# Registra en el Programador de tareas de Windows la copia diaria del respaldo de la VM
# a la PC (servidor\traer_base.py): la base maestra queda también fuera del servidor.
# Corre a las 11 y, si la PC estaba apagada, apenas se prende. Solo baja el archivo:
# no toca la base local de Docker (para eso, traer_base.py --restaurar a mano).
#   powershell -ExecutionPolicy Bypass -File .\programar_traer_base.ps1
#   Para sacarla: Unregister-ScheduledTask -TaskName "ArgStats - traer respaldo" -Confirm:$false

$root = $PSScriptRoot
$python = Join-Path $root "project\.venv\Scripts\pythonw.exe"
$script = Join-Path $root "servidor\traer_base.py"

$accion = New-ScheduledTaskAction -Execute $python -Argument "`"$script`"" -WorkingDirectory $root
$disparador = New-ScheduledTaskTrigger -Daily -At 11:00
$opciones = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 30)
$usuario = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName "ArgStats - traer respaldo" -Action $accion -Trigger $disparador `
    -Settings $opciones -Principal $usuario -Force `
    -Description "Baja a la PC el último respaldo diario de la base de ArgStats que se hace en la VM." | Out-Null

Get-ScheduledTask -TaskName "ArgStats - traer respaldo" | Select-Object TaskName, State
