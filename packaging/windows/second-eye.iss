#ifndef AppVersion
  #error AppVersion must be supplied by build-windows.ps1
#endif
#ifndef SourceDir
  #error SourceDir must point to the frozen SecondEye directory
#endif
#ifndef OutputDir
  #error OutputDir must point to the artifact directory
#endif

[Setup]
AppId={{A08F4097-98D7-41F6-B5A9-470C5FF316CE}
AppName=SecondEye
AppVersion={#AppVersion}
AppPublisher=comui
AppPublisherURL=https://github.com/Comui520/second-eye
DefaultDirName={localappdata}\Programs\SecondEye
DefaultGroupName=SecondEye
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
AppMutex=Local\SecondEye
CloseApplications=yes
RestartApplications=no
DisableProgramGroupPage=yes
DisableDirPage=auto
UninstallDisplayIcon={app}\SecondEye.exe
OutputDir={#OutputDir}
OutputBaseFilename=SecondEye-v{#AppVersion}-windows-x64-setup
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
SetupLogging=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\SecondEye"; Filename: "{app}\SecondEye.exe"
Name: "{autodesktop}\SecondEye"; Filename: "{app}\SecondEye.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\SecondEye.exe"; Description: "Launch SecondEye"; Flags: nowait postinstall skipifsilent

; User databases, profiles and logs are created by the application under
; LocalAppData\SecondEye and are retained across upgrades and uninstallation.
