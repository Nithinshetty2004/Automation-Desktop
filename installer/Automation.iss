#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif
#ifndef MyBuildNumber
  #define MyBuildNumber "1"
#endif

#define MyAppName "Automation"
#define MyAppPublisher "Automation"
#define MyAppExeName "Automation.exe"
#define MyDataDir "{localappdata}\Automation\data"

[Setup]
AppId={{8E9B7421-A37D-4C2E-9F1A-1B6D028A7C91}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\{#MyAppName}
DisableDirPage=no
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\release
OutputBaseFilename=Automation-Setup
SetupIconFile=..\resources\icons\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
VersionInfoVersion={#MyAppVersion}.{#MyBuildNumber}
VersionInfoProductName={#MyAppName}
VersionInfoProductVersion={#MyAppVersion}
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Dirs]
Name: "{#MyDataDir}"; Flags: uninsneveruninstall
Name: "{#MyDataDir}\downloads"; Flags: uninsneveruninstall
Name: "{#MyDataDir}\returned_data"; Flags: uninsneveruninstall
Name: "{#MyDataDir}\crops"; Flags: uninsneveruninstall
Name: "{#MyDataDir}\chrome_profile"; Flags: uninsneveruninstall
Name: "{#MyDataDir}\logs"; Flags: uninsneveruninstall
Name: "{#MyDataDir}\backups"; Flags: uninsneveruninstall
Name: "{#MyDataDir}\access"; Flags: uninsneveruninstall
Name: "{#MyDataDir}\control"; Flags: uninsneveruninstall
Name: "{#MyDataDir}\captcha"; Flags: uninsneveruninstall

[Files]
; Compiled self-contained application binaries & bundled static resources ONLY (never source .env or user data)
Source: "..\dist\Automation\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; Seed default non-secret .env template ONLY on fresh installs where data\.env does not exist
Source: "..\config\.env.example"; DestDir: "{#MyDataDir}"; DestName: ".env"; Flags: onlyifdoesntexist uninsneveruninstall

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\resources\icons\icon.ico"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\resources\icons\icon.ico"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
