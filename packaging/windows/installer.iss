#ifndef BuildVersion
  #error BuildVersion is required
#endif

[Setup]
AppId={{FCEDBB12-762C-4D9A-87ED-251ADD60DDA0}
AppName=Приём отчётности
AppVersion={#BuildVersion}
DefaultDirName={localappdata}\Programs\Bonit Report Intake
DefaultGroupName=Приём отчётности
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
MinVersion=10.0.17763
UninstallDisplayIcon={app}\Bonit.exe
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

[Icons]
Name: "{userprograms}\Приём отчётности"; Filename: "{app}\Bonit.exe"; WorkingDir: "{app}"
Name: "{userdesktop}\Приём отчётности"; Filename: "{app}\Bonit.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\Bonit.exe"; Description: "Открыть «Приём отчётности»"; Flags: nowait postinstall skipifsilent
