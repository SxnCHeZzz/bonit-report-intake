#ifndef BuildVersion
  #error BuildVersion is required
#endif

[Setup]
AppId={{FCEDBB12-762C-4D9A-87ED-251ADD60DDA0}
AppName=Приём отчётности
AppVersion={#BuildVersion}
VersionInfoVersion={#BuildVersion}
VersionInfoProductVersion={#BuildVersion}
#ifdef PreviewBuild
AppVerName=Приём отчётности {#BuildVersion} (предварительная сборка)
#endif
DefaultDirName={localappdata}\Programs\Bonit Report Intake
DefaultGroupName=Приём отчётности
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
MinVersion=10.0.17763
SetupIconFile=..\..\bonit\web_static\bonit.ico
UninstallDisplayIcon={app}\bonit-app.ico
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no
WizardStyle=modern
Compression=lzma2
SolidCompression=yes
OutputDir=..\..\dist\installer
OutputBaseFilename=Bonit-Setup-x64

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "Создать ярлык на рабочем столе"

[Files]
Source: "..\..\dist\Bonit\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\..\bonit\web_static\bonit.ico"; DestDir: "{app}"; DestName: "bonit-app.ico"; Flags: ignoreversion

[InstallDelete]
; Inno Setup otherwise keeps the unused Python 3.13 runtime during an upgrade.
Type: files; Name: "{app}\_internal\python313.dll"
; Replace the trust key with exactly what is provided by this build.
Type: files; Name: "{app}\_internal\bonit\update-key.pem"

[Icons]
Name: "{userprograms}\Приём отчётности"; Filename: "{app}\Bonit.exe"; WorkingDir: "{app}"; IconFilename: "{app}\bonit-app.ico"
Name: "{userdesktop}\Приём отчётности"; Filename: "{app}\Bonit.exe"; WorkingDir: "{app}"; IconFilename: "{app}\bonit-app.ico"; Check: KeepDesktopShortcut

[Run]
Filename: "{app}\Bonit.exe"; Description: "Открыть «Приём отчётности»"; Flags: nowait postinstall skipifsilent

[Code]
function KeepDesktopShortcut: Boolean;
begin
  Result := WizardIsTaskSelected('desktopicon') or
    FileExists(ExpandConstant('{userdesktop}\Приём отчётности.lnk'));
end;
