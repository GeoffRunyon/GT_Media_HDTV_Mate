; Inno Setup 6 script for GTMEDIA HD TV Mate Windows 11 single-EXE installer.
; Build via:
;   Public:             powershell -ExecutionPolicy Bypass -File ".\windows\installer\build_installer.ps1"
;   Private All-in-One: powershell -ExecutionPolicy Bypass -File ".\windows\installer\build_installer.ps1" -PrivateAllInOne

#ifndef AppName
  #define AppName "GTMEDIA HD TV Mate"
#endif
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif
#ifndef VariantLabel
  #define VariantLabel ""
#endif
#ifndef OutputBaseFilename
  #define OutputBaseFilename "GTMedia_HDTV_Mate_Setup_1.0.0"
#endif
#ifndef StageDir
  #define StageDir "stage"
#endif
#define AppPublisher "GTMEDIA HDTV Mate Open Driver Project"

[Setup]
AppId={{B6A42D31-51E7-4A89-9D82-8A13F9C01099}
AppName={#AppName}{#VariantLabel}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
OutputDir=out
OutputBaseFilename={#OutputBaseFilename}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName={#AppName}{#VariantLabel}
CloseApplications=yes

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{group}\Setup Check"; Filename: "powershell.exe"; Parameters: "-NoExit -ExecutionPolicy Bypass -File ""{app}\windows\setup_check.ps1"""
Name: "{group}\Start Daemon (Background)"; Filename: "powershell.exe"; Parameters: "-ExecutionPolicy Bypass -File ""{app}\windows\winusb_service\start_daemon.ps1"" -Background"
Name: "{group}\Stop Daemon"; Filename: "powershell.exe"; Parameters: "-ExecutionPolicy Bypass -File ""{app}\windows\winusb_service\start_daemon.ps1"" -Stop"
Name: "{group}\Bind WinUSB Driver (Zadig)"; Filename: "{app}\windows\winusb_inf\zadig.exe"; Check: FileExists(ExpandConstant('{app}\windows\winusb_inf\zadig.exe'))
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"

[Code]
function GetInstallArgs(Param: String): String;
begin
  Result := '-NoProfile -ExecutionPolicy Bypass -File "' + ExpandConstant('{app}\gtmedia_install.ps1') + '" -InstallDir "' + ExpandConstant('{app}') + '"';
  if WizardSilent() then
    Result := Result + ' -Quiet';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  StopScript: String;
  ResultCode: Integer;
begin
  Result := '';
  StopScript := ExpandConstant('{app}\windows\winusb_service\start_daemon.ps1');
  if FileExists(StopScript) then
  begin
    Exec('powershell.exe', '-NoProfile -ExecutionPolicy Bypass -File "' + StopScript + '" -Stop', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;
  Exec('taskkill.exe', '/F /IM tuner_daemon.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

[Run]
Filename: "powershell.exe"; Parameters: "{code:GetInstallArgs}"; StatusMsg: "Registering DirectShow devices, installing codecs, and configuring WinUSB..."; Flags: runhidden waituntilterminated
Filename: "powershell.exe"; Parameters: "-NoExit -ExecutionPolicy Bypass -File ""{app}\windows\setup_check.ps1"""; Description: "Run prerequisite & driver setup check now"; Flags: postinstall nowait skipifsilent

[UninstallRun]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\windows\winusb_service\start_daemon.ps1"" -Stop"; Flags: runhidden waituntilterminated; RunOnceId: "StopDaemon"
Filename: "{sys}\regsvr32.exe"; Parameters: "/u /s ""{app}\windows\directshow_capture\build\x64\gtmedia_dshow.dll"""; Flags: runhidden waituntilterminated; RunOnceId: "UnregX64"
Filename: "{syswow64}\regsvr32.exe"; Parameters: "/u /s ""{app}\windows\directshow_capture\build\x86\gtmedia_dshow.dll"""; Flags: runhidden waituntilterminated; RunOnceId: "UnregX86"
