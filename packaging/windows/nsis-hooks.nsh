; NSIS installer hooks for Torra (Tauri bundle.windows.nsis.installerHooks).
; Tauri includes this file and calls these macros if defined.
; Keep them side-effect-light: per-user install (installMode currentUser),
; so $INSTDIR is under %LOCALAPPDATA% and no admin rights are involved.
; User state lives in %USERPROFILE%\.torra and is intentionally NOT
; removed on uninstall.

!macro NSIS_HOOK_PREINSTALL
  ; Nothing to migrate yet. Reserved for future data-dir migrations.
!macroend

!macro NSIS_HOOK_POSTINSTALL
  ; Create the state directory up front so first launch does not race
  ; the sidecar creating it.
  CreateDirectory "$PROFILE\.torra"
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  ; The torra-server sidecar may still be running and lock its binary.
  ; Ask Windows to close it; ignore failure (user may not be running it).
  nsExec::ExecToLog 'taskkill /IM torra-server.exe /F'
  Pop $0
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  ; Deliberately keep $PROFILE\.torra (library/settings/accounts).
!macroend
