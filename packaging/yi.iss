#define AppVersion "0.2.0"
[Setup]
AppId={{C891E846-C295-4A52-918A-1E56BFE778C5}
AppName=译阅
AppVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\Yi
DefaultGroupName=译阅
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.19041
OutputDir=..\dist\installer
OutputBaseFilename=Yi-Setup-{#AppVersion}-windows-x64
Compression=lzma2/fast
SolidCompression=yes
LZMAUseSeparateProcess=yes
CloseApplications=yes
RestartApplications=no
UninstallDisplayIcon={app}\YiLauncher.exe
WizardStyle=modern
[Languages]
Name: "chinesesimp"; MessagesFile: "ChineseSimplified.isl"
[Files]
Source: "..\dist\Yi\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: "prerequisites\*"
Source: "..\dist\Yi\prerequisites\MicrosoftEdgeWebView2RuntimeInstallerX64.exe"; DestDir: "{tmp}"; Flags: deleteafterinstall
[Icons]
Name: "{autodesktop}\译阅"; Filename: "{app}\YiLauncher.exe"
Name: "{group}\译阅"; Filename: "{app}\YiLauncher.exe"
Name: "{group}\卸载译阅"; Filename: "{uninstallexe}"
[Run]
Filename: "{tmp}\MicrosoftEdgeWebView2RuntimeInstallerX64.exe"; Parameters: "/silent /install"; StatusMsg: "正在准备界面运行环境…"; Flags: waituntilterminated
Filename: "{app}\YiLauncher.exe"; Description: "启动译阅"; Flags: nowait postinstall skipifsilent

[Code]
procedure StopExistingApplication();
var
  ExitCode: Integer;
begin
  if FileExists(ExpandConstant('{app}\yi.exe')) then
    Exec(ExpandConstant('{app}\yi.exe'), 'stop', '', SW_HIDE, ewWaitUntilTerminated, ExitCode);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopExistingApplication();
  Result := '';
end;

function InitializeUninstall(): Boolean;
begin
  StopExistingApplication();
  Result := True;
end;
