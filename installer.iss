; 速影 SwiftClip（视频下载器）安装脚本 —— Inno Setup 6
; 用法：先运行 pyinstaller build.spec --distpath outputs\dist-v2，
;       再用 Inno Setup 6 的 ISCC 编译本脚本：
;       "C:\...\ISCC.exe" installer.iss
; 产物：outputs\installer\VideoDownloader-Setup-<version>.exe

#define MyAppName "速影 SwiftClip"
#define MyAppVersion "2.1.2"
#define MyAppPublisher "SwiftClip"
#define MyAppExeName "VideoDownloader.exe"
#define MyDistDir "outputs\dist-v2\VideoDownloader"

[Setup]
; AppId 保持不变：新版本安装时直接覆盖升级旧安装，无需卸载
AppId={{8F6C9E21-4B37-4B4E-9C2D-7A5E0F4B9D31}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\VideoDownloader
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=outputs\installer
OutputBaseFilename=VideoDownloader-Setup-{#MyAppVersion}
SetupIconFile=app.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："

[Files]
; 打包产物整体安装（内置 yt-dlp / PyQt5 / ffmpeg / node / curl_cffi，用户零安装）
Source: "{#MyDistDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即运行{#MyAppName}"; Flags: nowait postinstall skipifsilent
