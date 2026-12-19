; Inno Setup script for HERMES Windows installer (.exe).
; Built from the exact verified stage directory produced by build-msi.ps1.
#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif
#ifndef StageDir
  #define StageDir "out\stage"
#endif
#ifndef OutDir
  #define OutDir "out"
#endif
#ifndef RepoRoot
  #define RepoRoot "..\..\.."
#endif

[Setup]
AppId={{8CE23E8A-4ACA-422D-93C7-FC73103F1D20}
AppName=HERMES
AppVersion={#MyAppVersion}
AppPublisher=HERMES
AppPublisherURL=https://github.com/anshcodes22/hermes
AppSupportURL=https://github.com/anshcodes22/hermes/issues
DefaultDirName={autopf}\Hermes
DefaultGroupName=HERMES
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutDir}
OutputBaseFilename=Hermes-windows-x64
SetupIconFile={#RepoRoot}\assets\hermes-favicon.ico
UninstallDisplayIcon={app}\hermes-favicon.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
DisableProgramGroupPage=yes

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#RepoRoot}\assets\hermes-favicon.ico"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\HERMES"; Filename: "{app}\hermes.cmd"; WorkingDir: "{app}"; IconFilename: "{app}\hermes-favicon.ico"
Name: "{autodesktop}\HERMES"; Filename: "{app}\hermes.cmd"; WorkingDir: "{app}"; IconFilename: "{app}\hermes-favicon.ico"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Create a &Desktop shortcut"; GroupDescription: "Shortcuts:"

[Run]
Filename: "{app}\hermes.cmd"; Description: "Launch HERMES Setup"; Flags: nowait postinstall skipifsilent
