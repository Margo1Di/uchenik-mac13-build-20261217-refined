; Включается hooks.nsi после определения стандартного process.nsh Tauri.
; Ранний reinstall-путь требует отдельной проверки ДО вызова старого uninstaller:
; PREINSTALL/PREUNINSTALL нового выпуска не защищают код старого выпуска.
; Сигнатура штатного макроса сохранена, принудительного завершения больше нет.
!ifmacrodef CheckIfAppIsRunning
  !macroundef CheckIfAppIsRunning
!endif
!macro CheckIfAppIsRunning executablePath productName
  !insertmacro UCHENIK_REQUIRE_FILE_CLOSED "${executablePath}"
!macroend
