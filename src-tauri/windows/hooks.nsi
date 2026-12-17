; Установщик не владеет процессами приложения и не завершает их по PID/имени.
; До замены/удаления файлов человек штатно выходит из Ученика и MCP-клиентов.
; Ошибка проверки блокирует операцию; данные и instance.json не читаются.
!macro UCHENIK_REQUIRE_FILE_CLOSED executablePath
  !insertmacro RestartManager_StartSession $R6
  StrCpy $R5 1
  ${If} $R6 != ""
    !insertmacro RestartManager_RegisterFile $R6 "${executablePath}"
    ${If} $0 = 0
      ; Только список удерживающих файл процессов. RmShutdown не вызывается.
      StrCpy $1 0
      StrCpy $2 0
      StrCpy $3 0
      System::Call 'RSTRTMGR::RmGetList(p $R6, *i .r1, *i .r2, p 0, *i .r3) i .r0'
      ${If} $0 = 0
      ${AndIf} $2 = 0
        StrCpy $R5 0
      ${EndIf}
    ${EndIf}
    !insertmacro RestartManager_EndSession $R6
  ${EndIf}
  ${If} $R5 != 0
    MessageBox MB_OK|MB_ICONSTOP "Файл Ученика используется или проверить его не удалось. Закрой Ученик и подключённые к нему клиенты, затем повтори. Процессы принудительно не остановлены." /SD IDOK
    Abort
  ${EndIf}
!macroend

!macro UCHENIK_REQUIRE_CLOSED
  ClearErrors
  InitPluginsDir
  StrCpy $R9 "$PLUGINSDIR\uchenik-closed.ps1"
  ${If} ${Errors}
    MessageBox MB_OK|MB_ICONSTOP "Не удалось проверить, закрыт ли Ученик. Установка или удаление остановлены."
    Abort
  ${EndIf}
  ClearErrors
  FileOpen $R8 $R9 w
  ${If} ${Errors}
    MessageBox MB_OK|MB_ICONSTOP "Не удалось подготовить проверку. Установка или удаление остановлены."
    Abort
  ${EndIf}
  FileWrite $R8 "param([Parameter(Mandatory=$$true)][string]$$InstallDir)$\r$\n"
  FileWrite $R8 "$$ErrorActionPreference = 'Stop'$\r$\n"
  FileWrite $R8 "try {$\r$\n"
  FileWrite $R8 "  $$dirs = New-Object System.Collections.Generic.List[string]$\r$\n"
  FileWrite $R8 "  $$dirs.Add([IO.Path]::GetFullPath($$InstallDir).TrimEnd('\') + '\')$\r$\n"
  FileWrite $R8 "  if (-not $$env:LOCALAPPDATA) { exit 3 }$\r$\n"
  FileWrite $R8 "  $$dirs.Add(([IO.Path]::GetFullPath((Join-Path $$env:LOCALAPPDATA 'Uchenik'))).TrimEnd('\') + '\')$\r$\n"
  FileWrite $R8 "  $$oldName = -join ([char]0x0423,[char]0x0447,[char]0x0435,[char]0x043D,[char]0x0438,[char]0x043A)$\r$\n"
  FileWrite $R8 "  $$dirs.Add(([IO.Path]::GetFullPath((Join-Path $$env:LOCALAPPDATA $$oldName))).TrimEnd('\') + '\')$\r$\n"
  FileWrite $R8 "  foreach ($$w in (Get-CimInstance Win32_Process -ErrorAction Stop)) {$\r$\n"
  FileWrite $R8 "    if ($$w.Name -notmatch '^(uchenik|uchenik-core)(-[a-z0-9-]+)?\.exe$$') { continue }$\r$\n"
  FileWrite $R8 "    if (-not $$w.ExecutablePath) { exit 3 }$\r$\n"
  FileWrite $R8 "    $$exe = [IO.Path]::GetFullPath($$w.ExecutablePath)$\r$\n"
  FileWrite $R8 "    foreach ($$d in $$dirs) {$\r$\n"
  FileWrite $R8 "      if ($$exe.StartsWith($$d, [System.StringComparison]::OrdinalIgnoreCase)) { exit 2 }$\r$\n"
  FileWrite $R8 "    }$\r$\n"
  FileWrite $R8 "  }$\r$\n"
  FileWrite $R8 "  exit 0$\r$\n"
  FileWrite $R8 "} catch { exit 3 }$\r$\n"
  FileClose $R8
  ${If} ${Errors}
    MessageBox MB_OK|MB_ICONSTOP "Не удалось сохранить проверку. Установка или удаление остановлены."
    Abort
  ${EndIf}
  ClearErrors
  ExecWait '"$WINDIR\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "$R9" -InstallDir "$INSTDIR"' $R7
  ${If} ${Errors}
    MessageBox MB_OK|MB_ICONSTOP "Не удалось проверить работающие приложения. Установка или удаление остановлены."
    Abort
  ${EndIf}
  ${If} $R7 != 0
    MessageBox MB_OK|MB_ICONSTOP "Ученик ещё работает или его состояние не удалось проверить. Выбери «Выход» в Ученике и закрой подключённые к нему MCP-клиенты. Затем повтори установку или удаление. Процессы принудительно не остановлены."
    Abort
  ${EndIf}
!macroend

!macro NSIS_HOOK_PREINSTALL
  ; Tauri определяет свой process.nsh после hooks, поэтому заменяем перед вызовом.
  !include "${TAURIDIR}\windows\closed-check.nsh"
  StrCpy $INSTDIR "$LOCALAPPDATA\Uchenik"
  !insertmacro UCHENIK_REQUIRE_CLOSED
  !insertmacro UCHENIK_REQUIRE_FILE_CLOSED "$INSTDIR\${MAINBINARYNAME}.exe"
  !insertmacro UCHENIK_REQUIRE_FILE_CLOSED "$INSTDIR\uchenik-core.exe"
  SetOutPath $INSTDIR
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  !include "${TAURIDIR}\windows\closed-check.nsh"
  !insertmacro UCHENIK_REQUIRE_CLOSED
  !insertmacro UCHENIK_REQUIRE_FILE_CLOSED "$INSTDIR\${MAINBINARYNAME}.exe"
  !insertmacro UCHENIK_REQUIRE_FILE_CLOSED "$INSTDIR\uchenik-core.exe"
!macroend
