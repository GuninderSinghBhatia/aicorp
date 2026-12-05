; AI Corp desktop installer (Inno Setup 6). Built by packaging\build.ps1:
;   ISCC /DAppVersion=0.1.0 /DStageDir=...\build\stage /O...\dist installer.iss
; Per-user, no admin rights. The install dir is replaced on upgrade; the data dir
; (%LOCALAPPDATA%\AI Corp) is never touched except by the opt-in uninstall checkbox.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef StageDir
  #define StageDir "build\stage"
#endif

[Setup]
AppId={{E18E368C-FAB6-4271-B502-D11E53443E5B}
AppName=AI Corp
AppVersion={#AppVersion}
AppVerName=AI Corp {#AppVersion}
AppPublisher=AI Corp
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\AI Corp
DisableDirPage=auto
DisableProgramGroupPage=yes
UsePreviousAppDir=yes
AppMutex=Local\AICorpDesktop
SetupMutex=Local\AICorpDesktopSetup
OutputBaseFilename=AI-Corp-Setup-{#AppVersion}
SetupIconFile={#StageDir}\app.ico
UninstallDisplayIcon={app}\AI Corp.exe
UninstallDisplayName=AI Corp
Compression=lzma2/ultra64
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
WizardStyle=modern
CloseApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[InstallDelete]
; Upgrade: replace the bundled runtime wholesale so no stale packages linger.
Type: filesandordirs; Name: "{app}\runtime"

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Dirs]
Name: "{localappdata}\AI Corp\workspaces"; Flags: uninsneveruninstall

[Icons]
Name: "{autoprograms}\AI Corp"; Filename: "{app}\AI Corp.exe"; IconFilename: "{app}\app.ico"
Name: "{autoprograms}\AI Corp projects"; Filename: "{localappdata}\AI Corp\workspaces"
Name: "{autodesktop}\AI Corp"; Filename: "{app}\AI Corp.exe"; IconFilename: "{app}\app.ico"; Tasks: desktopicon

[Run]
Filename: "{app}\AI Corp.exe"; Description: "Launch AI Corp"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; Files Python writes next to itself at run time (bytecode caches).
Type: filesandordirs; Name: "{app}\runtime"

[Code]
var
  DeleteData: Boolean;  { the owner ticked "Also delete my projects and history" }

{ Asked after Inno's own "Are you sure?" so the owner answers one question at a time.
  Closing the box keeps the data (the safe answer). Silent uninstalls never delete data. }
procedure AskDeleteData();
var
  Form: TSetupForm;
  Msg: TNewStaticText;
  DeleteDataBox: TNewCheckBox;
  OkButton: TNewButton;
begin
  DeleteData := False;
  if UninstallSilent then
    Exit;
  Form := CreateCustomForm(ScaleX(420), ScaleY(150), False, True);
  try
    Form.Caption := 'Uninstall AI Corp';

    Msg := TNewStaticText.Create(Form);
    Msg.Parent := Form;
    Msg.Left := ScaleX(16);
    Msg.Top := ScaleY(16);
    Msg.Width := Form.ClientWidth - ScaleX(32);
    Msg.AutoSize := False;
    Msg.WordWrap := True;
    Msg.Height := ScaleY(36);
    Msg.Caption := 'Your projects and history stay on this computer unless you tick the box.';

    DeleteDataBox := TNewCheckBox.Create(Form);
    DeleteDataBox.Parent := Form;
    DeleteDataBox.Left := ScaleX(16);
    DeleteDataBox.Top := ScaleY(60);
    DeleteDataBox.Width := Form.ClientWidth - ScaleX(32);
    DeleteDataBox.Height := ScaleY(20);
    DeleteDataBox.Caption := 'Also delete my projects and history';
    DeleteDataBox.Checked := False;

    OkButton := TNewButton.Create(Form);
    OkButton.Parent := Form;
    OkButton.Caption := 'Continue';
    OkButton.Width := ScaleX(90);
    OkButton.Height := ScaleY(26);
    OkButton.Left := Form.ClientWidth - ScaleX(16 + 90);
    OkButton.Top := Form.ClientHeight - ScaleY(16 + 26);
    OkButton.ModalResult := mrOk;
    OkButton.Default := True;

    DeleteData := (Form.ShowModal() = mrOk) and DeleteDataBox.Checked;
  finally
    Form.Free();
  end;
end;

{ Delete the desktop app's Windows Credential Manager entries: keyring stores them under the
  target "aicorp-desktop" or "<user>@aicorp-desktop". The dev setup's "aicorp" entries are
  never matched. }
procedure DeleteDesktopCredentials();
var
  ListFile, Line, Target: String;
  Lines: TArrayOfString;
  I, P, Code: Integer;
begin
  ListFile := ExpandConstant('{tmp}\aicorp-creds.txt');
  if not Exec(ExpandConstant('{cmd}'), '/C cmdkey /list > "' + ListFile + '"', '', SW_HIDE, ewWaitUntilTerminated, Code) then
    Exit;
  if not LoadStringsFromFile(ListFile, Lines) then
    Exit;
  for I := 0 to GetArrayLength(Lines) - 1 do
  begin
    Line := Trim(Lines[I]);
    P := Pos('target=', Lowercase(Line));
    if P > 0 then
    begin
      Target := Copy(Line, P + Length('target='), MaxInt);
      if (CompareText(Target, 'aicorp-desktop') = 0) or
         ((Length(Target) > Length('@aicorp-desktop')) and
          (CompareText(Copy(Target, Length(Target) - Length('@aicorp-desktop') + 1, MaxInt), '@aicorp-desktop') = 0)) then
      begin
        Log('Deleting credential ' + Target);
        Exec(ExpandConstant('{sys}\cmdkey.exe'), '/delete:"' + Target + '"', '', SW_HIDE, ewWaitUntilTerminated, Code);
      end;
    end;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    AskDeleteData();
  if (CurUninstallStep = usPostUninstall) and DeleteData then
  begin
    Log('Deleting ' + ExpandConstant('{localappdata}\AI Corp'));
    DelTree(ExpandConstant('{localappdata}\AI Corp'), True, True, True);
    DeleteDesktopCredentials();
  end;
end;
