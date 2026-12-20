; Inno Setup 6 script for GTMEDIA HD TV Mate Windows 11 single-EXE installer.
; Build via: powershell -ExecutionPolicy Bypass -File ".\windows\installer\build_installer.ps1"
; (Requires Inno Setup 6: winget install JRSoftware.InnoSetup)

#define AppName "GTMEDIA HD TV Mate"
#define AppVersion "1.0.0"
#define AppPublisher "GTMEDIA HDTV Mate Open Driver Project"
#define StageDir "stage"

[Setup]
AppId={{B6A42D31-51E7-4A89-9D82-8A13F9C01099}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
OutputDir=out
OutputBaseFilename=GTMedia_HDTV_Mate_Setup_{#AppVersion}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName={#AppName}

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{group}\Setup Check"; Filename: "powershell.exe"; Parameters: "-NoExit -ExecutionPolicy Bypass -File ""{app}\windows\setup_check.ps1"""
Name: "{group}\Start Daemon (Background)"; Filename: "powershell.exe"; Parameters: "-ExecutionPolicy Bypass -File ""{app}\windows\winusb_service\start_daemon.ps1"" -Background"
Name: "{group}\Stop Daemon"; Filename: "powershell.exe"; Parameters: "-ExecutionPolicy Bypass -File ""{app}\windows\winusb_service\start_daemon.ps1"" -Stop"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"

[Run]
Filename: "powershell.exe"; Parameters: "-ExecutionPolicy Bypass -File ""{app}\gtmedia_install.ps1"" -InstallDir ""{app}"" -Quiet"; StatusMsg: "Setting up Python venv and registering DirectShow capture devices..."; Flags: runhidden waituntilterminated
Filename: "powershell.exe"; Parameters: "-NoExit -ExecutionPolicy Bypass -File ""{app}\windows\setup_check.ps1"""; Description: "Run prerequisite & driver setup check now"; Flags: postinstall nowait skipifsilent

[UninstallRun]
Filename: "powershell.exe"; Parameters: "-ExecutionPolicy Bypass -File ""{app}\windows\winusb_service\start_daemon.ps1"" -Stop"; Flags: runhidden waituntilterminated; RunOnceId: "StopDaemon"
Filename: "{sys}\regsvr32.exe"; Parameters: "/u /s ""{app}\windows\directshow_capture\build\x64\gtmedia_dshow.dll"""; Flags: runhidden waituntilterminated; RunOnceId: "UnregX64"
Filename: "{syswow64}\regsvr32.exe"; Parameters: "/u /s ""{app}\windows\directshow_capture\build\x86\gtmedia_dshow.dll"""; Flags: runhidden waituntilterminated; RunOnceId: "UnregX86"
