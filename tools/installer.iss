; OPS-07: установщик Windows для TorrAi (Inno Setup 6).
; Сборка: powershell -File tools/build_installer.ps1
; Требует предварительно собранный dist\TorrAi\TorrAi.exe (OPS-03).

#define MyAppName "TorrAi"
#define MyAppVersion "0.2.0"
#define MyAppExeName "TorrAi.exe"

[Setup]
AppId={{B3F1D9A2-7C4E-4A1B-9E2D-5F6A7B8C9D0E}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher=TorrAi contributors
DefaultDirName={autopf}\TorrAi
DefaultGroupName=TorrAi
DisableProgramGroupPage=yes
LicenseFile=
OutputDir=..\dist
OutputBaseFilename=TorrAi-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\{#MyAppExeName}

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"
Name: "ru"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked

[Files]
Source: "..\dist\TorrAi\TorrAi.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\TorrAi\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent
