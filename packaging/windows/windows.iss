; Inno Setup script — 3monkey_vision host (user-level install, no admin).
; Build on Windows AFTER host.spec produced dist\3monkey_vision\:
;   iscc packaging\windows\windows.iss
; Unsigned preview until the owner decides on signing.

#define MyAppName "3monkey_vision"
#define MyAppVersion "0.1.0"
#define MyAppExeName "3monkey_vision.exe"

[Setup]
AppId={{8F4A6C21-3B7D-4E58-9A2C-3MONKEYVISION01}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
OutputDir=..\..\dist
OutputBaseFilename=3monkey-vision-setup-{#MyAppVersion}
Compression=lzma2
SolidCompression=yes
PrivilegesRequired=lowest
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
UninstallDisplayIcon={app}\{#MyAppExeName}

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
; onedir bundle produced by PyInstaller (host.spec) — GUI + host runtime
Source: "..\..\dist\3monkey_vision\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; agent-side MCP bridge (bridge.spec) — the autonomous agent-connect package
Source: "..\..\dist\3monkey_mcp_bridge\*"; DestDir: "{app}\mcp-bridge"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; foreground supervisor only — nothing to stop; no service, no autostart