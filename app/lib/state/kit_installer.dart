import 'dart:convert';
import 'dart:io';

import 'package:dio/dio.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../api/hub_active_runs_api.dart';
import '../core/config/build_info.dart';
import '../core/platform/app_platform.dart';
import 'app_providers.dart' show dioProvider;
import 'app_updater.dart';
import 'host_actions.dart';
import 'host_kit_providers.dart';
import 'mcp_kit_providers.dart';
import 'runner_kit_providers.dart';

/// 從 GitHub Release 下載並安裝三種 kit。
///
/// ## 這一層做的事很窄
///
/// 下載、解壓、找到 python、**呼叫那一包自己的 `install.py`**、把它印出來的
/// 結果讀回來。venv 建立、`.env` 產生、排程工作註冊一律留在 `install.py`
/// 裡——**不做第二套安裝器**。兩份安裝邏輯會在某次改動後分岔，而分岔的
/// 那一刻沒有任何地方報錯。
///
/// ## 版本錨在 App 自己身上
///
/// 查的是 `releases/tags/v<App 版本>`，不是 latest。理由是「App 與 kit 要
/// 對得起來」：latest 會讓一份三個月前的 App 裝上今天的 kit，而那兩邊的
/// 契約未必還相容。查不到（dev build 沒有對應 Release）就**停用按鈕並說
/// 明白**，不偷偷退到別的版本。
enum KitId { hub, mcp, runner }

extension KitIdInfo on KitId {
  /// Release 上的資產名。
  String get assetName => switch (this) {
        KitId.hub => 'chatroom-hub-kit.zip',
        KitId.mcp => 'chatroom-mcp-kit.zip',
        KitId.runner => 'chatroom-runner-kit.zip',
      };

  /// 解壓到 `%LOCALAPPDATA%/UEP/Chatroom/<這個>/`。
  String get dirName => switch (this) {
        KitId.hub => 'hub-kit',
        KitId.mcp => 'mcp-kit',
        KitId.runner => 'runner-kit',
      };

  /// repo 裡打包這一包的腳本。查不到 Release 時（dev build）畫面要講得出
  /// 「那我該做什麼」——答案是自己打包，而不是一句「請用安裝包」。
  String get buildScript => switch (this) {
        KitId.hub => 'host-kit/build.py',
        KitId.mcp => 'install-kit/build.py',
        KitId.runner => 'runner-kit/build.py',
      };
}

/// 安裝位置不能用的理由。**安裝前就要擋下來**：解壓到一半才發現寫不進去的
/// 話，磁碟上會留下半包東西，而畫面只講得出一句沒有指向的「安裝失敗」。
enum KitPathProblem { empty, relative, missingRoot, notWritable }

/// 這個安裝位置現在寫得進去嗎。可以就回 `null`。
Future<KitPathProblem?> checkKitInstallPath(String path) async {
  final text = path.trim();
  if (text.isEmpty) return KitPathProblem.empty;
  if (!isAbsoluteKitPath(text)) return KitPathProblem.relative;
  // 往上找第一個真的存在的資料夾：底下幾層還不存在沒關係（解壓時會建），
  // 但整條路連磁碟機都不在時，往下建幾層都沒有用。
  var dir = Directory(text);
  while (!await dir.exists()) {
    final parent = dir.parent;
    if (parent.path == dir.path) return KitPathProblem.missingRoot;
    dir = parent;
  }
  // 可不可寫**只有真的寫一次才知道**：唯讀磁碟、沒有權限的資料夾、被政策
  // 鎖住的路徑，從屬性上都看不出來。
  final probe = File('${dir.path}${Platform.pathSeparator}'
      '.chatroom-write-probe-${DateTime.now().microsecondsSinceEpoch}');
  try {
    await probe.writeAsString('');
  } on Object {
    return KitPathProblem.notWritable;
  } finally {
    try {
      if (await probe.exists()) await probe.delete();
    } on Object {
      // 探針刪不掉不影響判斷，不要讓它蓋掉結果
    }
  }
  return null;
}

/// 絕對路徑嗎（Windows 的磁碟機、UNC 的雙反斜線，以及 POSIX 的 `/`）。
bool isAbsoluteKitPath(String path) {
  if (path.startsWith('/') || path.startsWith(r'\\')) return true;
  return RegExp(r'^[A-Za-z]:[\\/]').hasMatch(path);
}

/// GitHub 上的來源。公開 repo，所以不帶任何憑證——**也不可以帶**：
/// App 手上那個 token 是 Hub 的，送到 GitHub 等於把它交給一個無關的服務。
const String kKitReleaseRepo = 'Unforgettableeternalproject/Chatroom';

/// 這份 App 對應的 Release tag：`v1.2.5`，熱修版為 `v1.2.5-hotfix1`，
/// RC 為 `v1.2.9-rc1`。
///
/// 組法與 App 自更新共用 [AppVersion.toString]；認不得的版號（dev build）
/// 照原樣加 `v`，維持查不到的行為。
String kitReleaseTag(String version, {int hotfix = 0, int rc = 0}) {
  final parsed = AppVersion.tryParse(version);
  if (parsed == null) return 'v$version';
  return AppVersion(parsed.major, parsed.minor, parsed.patch, hotfix, rc)
      .toString();
}

String kitReleaseApiUrl(String version, {int hotfix = 0, int rc = 0}) =>
    'https://api.github.com/repos/$kKitReleaseRepo/releases/tags/'
    '${kitReleaseTag(version, hotfix: hotfix, rc: rc)}';

/// 一份 Release。
@immutable
class KitRelease {
  const KitRelease(
      {required this.tag,
      required this.assets,
      this.publishedAt,
      this.commit = ''});

  /// 這個 tag 指向的 commit；**取不到就是空字串**，比對時退回版本字串。
  /// Release 的 JSON 不帶它，由 `kitReleaseProvider` 補上。
  final String commit;

  KitRelease withCommit(String commit) => KitRelease(
      tag: tag, assets: assets, publishedAt: publishedAt, commit: commit);

  /// Release 的發布時間；取不到是 `null`。
  final DateTime? publishedAt;

  /// `v1.2.3`。
  final String tag;

  /// 資產名 → 下載網址。
  final Map<String, String> assets;

  /// 去掉開頭 `v` 的版本號。
  String get version => tag.startsWith('v') ? tag.substring(1) : tag;

  String? assetFor(KitId kit) => assets[kit.assetName];

  /// GitHub 的 JSON → 這個。認不得就回 `null`（不編一個空的出來）。
  static KitRelease? fromJson(Object? json) {
    if (json is! Map) return null;
    final tag = (json['tag_name'] as String?) ?? '';
    if (tag.isEmpty) return null;
    final assets = <String, String>{};
    final raw = json['assets'];
    if (raw is List) {
      for (final item in raw) {
        if (item is! Map) continue;
        final name = (item['name'] as String?) ?? '';
        final url = (item['browser_download_url'] as String?) ?? '';
        if (name.isEmpty || url.isEmpty) continue;
        assets[name] = url;
      }
    }
    return KitRelease(
        tag: tag, assets: assets, publishedAt: parseReleaseTime(json));
  }
}

/// 已裝的那包與 Release 是不是**同一個 build**。
///
/// - 兩邊都有 commit（且都不是 `-dirty`）：只比 commit，前綴相符即同一個。
///   hotfix 不動 `APP_VERSION`，Hub／Runner 的 `_build.json` 版本字串在 1.2.8
///   與 1.2.8-hotfix2 之間完全相同，只有 commit 分得出來。
/// - 缺任何一邊的 commit：比完整版本字串（含 `-hotfix<n>`，不剝）。
/// - 判不出來（任一邊空、含 `-dirty`）一律回 `false`：寧可多給一次更新，
///   也不擋住真正需要的更新。
///
/// 已裝字串可以是 `1.2.8+f000c9b8dced`（`_build.json` 組出來的）或
/// `1.2.8-hotfix1 f000c9b8dced`（`VERSION.txt` 的格式）。
bool isSameKitBuild(String installed, KitRelease release) {
  final (installedVersion, installedCommit) = _splitBuildId(installed);
  final releaseVersion = release.version.trim();
  if (installedVersion.isEmpty || releaseVersion.isEmpty) return false;
  final releaseCommit = release.commit.trim();
  if (installedCommit.endsWith('-dirty') || releaseCommit.endsWith('-dirty')) {
    return false;
  }
  if (installedCommit.isNotEmpty && releaseCommit.isNotEmpty) {
    // 短 hash 長度不一，用前綴比；太短的前綴不可信
    final short = installedCommit.length <= releaseCommit.length
        ? installedCommit
        : releaseCommit;
    final long = identical(short, installedCommit) ? releaseCommit : installedCommit;
    return short.length >= 7 && long.startsWith(short);
  }
  return installedVersion == releaseVersion;
}

(String, String) _splitBuildId(String raw) {
  final text = raw.trim();
  if (text.isEmpty) return ('', '');
  final plus = text.indexOf('+');
  if (plus >= 0) {
    return (text.substring(0, plus).trim(), text.substring(plus + 1).trim());
  }
  final parts = text.split(RegExp(r'\s+'));
  return (parts.first, parts.length > 1 ? parts[1] : '');
}

/// HTTP 取用。測試換成 fake——**不打真網路**。
abstract class KitHttpClient {
  /// 回傳 `(狀態碼, 解析後的 JSON)`。
  Future<(int, Object?)> getJson(String url);

  /// 下載到本機檔案。`onProgress` 的 total 可能是 -1（伺服器沒給長度）。
  Future<void> download(
    String url,
    String savePath, {
    void Function(int received, int total)? onProgress,
  });
}

class DioKitHttpClient implements KitHttpClient {
  DioKitHttpClient([Dio? dio]) : _dio = dio ?? Dio();

  /// 🔴 **另開一個 Dio。** App 那顆帶著 Hub 的 baseUrl 與 Authorization
  /// header，拿它去打 GitHub 等於把 Hub 的 token 送給 GitHub。
  final Dio _dio;

  @override
  Future<(int, Object?)> getJson(String url) async {
    final res = await _dio.get<Object?>(
      url,
      options: Options(
        responseType: ResponseType.json,
        headers: const {'Accept': 'application/vnd.github+json'},
        // 404 是正常答案（這一版沒發 Release），不是例外
        validateStatus: (code) => code != null && code < 500,
      ),
    );
    return (res.statusCode ?? 0, res.data);
  }

  @override
  Future<void> download(
    String url,
    String savePath, {
    void Function(int received, int total)? onProgress,
  }) =>
      _dio.download(url, savePath, onReceiveProgress: onProgress);
}

/// Windows 解 zip 的 `powershell` 參數。
///
/// 先把 `PSModulePath` 收回 Windows PowerShell 5.1 自己的 `$PSHOME\Modules`，
/// 再設 `$ErrorActionPreference = 'Stop'`：
/// - 從 pwsh 7 啟動時，子進程繼承到 PS7 的 `PSModulePath`，5.1 會載到
///   PS7 目錄下的 `Microsoft.PowerShell.Archive`；CI 上它呼叫 .NET Framework
///   沒有的三參數 `ExtractToDirectory`，只報 non-terminating 錯誤、什麼都沒解、
///   結束碼 0。
/// - `Stop` 讓任何解壓錯誤變成非零結束碼，由呼叫端歸類成 extract 失敗。
List<String> windowsExpandArchiveArguments(String zipPath, String target) => [
      '-NoProfile',
      '-Command',
      '\$ErrorActionPreference = \'Stop\'; '
          '\$env:PSModulePath = "\$PSHOME\\Modules"; '
          'Expand-Archive -LiteralPath "$zipPath" '
          '-DestinationPath "$target" -Force',
    ];

/// 子進程。測試換成 fake。
abstract class KitProcessRunner {
  Future<ProcessResult> run(
    String executable,
    List<String> arguments, {
    String? workingDirectory,
  });
}

class SystemKitProcessRunner implements KitProcessRunner {
  const SystemKitProcessRunner();

  @override
  Future<ProcessResult> run(
    String executable,
    List<String> arguments, {
    String? workingDirectory,
  }) =>
      Process.run(
        executable,
        arguments,
        workingDirectory: workingDirectory,
        // Windows 要靠 shell 解析 `py`、`powershell` 這類名字；POSIX 直接 exec：
        // `runInShell` 在那邊只是把參數用空白接起來丟給 /bin/sh，路徑有空白
        // （`~/Library/Application Support/...`）就會被拆開
        runInShell: Platform.isWindows,
        // ⚠️ encoding 一定要設：不設的話 Windows 上拿回來的是被系統碼頁
        // 解讀過的位元組，安裝器講的每一句中文都變成亂碼——而它的輸出
        // 正是「到底成功了沒」的唯一來源。
        // allowMalformed：本機化的 PowerShell 錯誤訊息不一定是合法 UTF-8，
        // 嚴格解碼會丟 FormatException 蓋掉真正的錯誤內容
        stdoutEncoding: const Utf8Codec(allowMalformed: true),
        stderrEncoding: const Utf8Codec(allowMalformed: true),
      );
}

/// 找到的 Python 3.12。
@immutable
class PythonExe {
  const PythonExe({required this.executable, this.prefixArgs = const []});

  final String executable;

  /// `py -3.12` 這種要帶的前置參數。
  final List<String> prefixArgs;

  List<String> argsFor(List<String> rest) => [...prefixArgs, ...rest];

  @override
  String toString() => [executable, ...prefixArgs].join(' ');
}

/// 這個平台找 Python 3.12+ 要試的候選，依序。
///
/// Windows 的順序不動（`py` 啟動器優先）。POSIX 先試 3.12 專用名，再試
/// `python3`／`python`；macOS 另外把常見的絕對路徑排在前面——從 Finder 或
/// Dock 開的 App 拿到的 PATH 只有 `/usr/bin:/bin:/usr/sbin:/sbin`，找不到
/// Homebrew 與 python.org 裝的直譯器。`/usr/bin/python3` 刻意不列：那是個
/// 轉接殼，沒裝 Command Line Tools 時執行它會跳出安裝視窗。
List<PythonExe> pythonCandidatesFor(AppPlatform platform) {
  switch (platform) {
    case AppPlatform.windows:
      return const [
        PythonExe(executable: 'py', prefixArgs: ['-3']),
        PythonExe(executable: 'python3'),
        PythonExe(executable: 'python'),
      ];
    case AppPlatform.macos:
      return const [
        PythonExe(executable: '/opt/homebrew/bin/python3.12'),
        PythonExe(executable: '/opt/homebrew/bin/python3.13'),
        PythonExe(executable: '/opt/homebrew/bin/python3'),
        PythonExe(executable: '/usr/local/bin/python3.12'),
        PythonExe(executable: '/usr/local/bin/python3.13'),
        PythonExe(executable: '/usr/local/bin/python3'),
        PythonExe(
            executable:
                '/Library/Frameworks/Python.framework/Versions/3.13/bin/python3'),
        PythonExe(
            executable:
                '/Library/Frameworks/Python.framework/Versions/3.12/bin/python3'),
        PythonExe(executable: 'python3.12'),
        PythonExe(executable: 'python3'),
        PythonExe(executable: 'python'),
      ];
    case AppPlatform.linux:
      return const [
        PythonExe(executable: 'python3.12'),
        PythonExe(executable: 'python3.13'),
        PythonExe(executable: 'python3'),
        PythonExe(executable: 'python'),
      ];
  }
}

/// 解 zip 的 Python 小程式（POSIX 用）。**要保留執行位元**：kit 的 `.sh` 是
/// 以 `external_attr` 高 16 位記 0o755 打包的，`Expand-Archive` 與
/// `zipfile.extractall` 都不會把它還原，解出來的 `.sh` 會沒有 x 權限。
/// 也擋 zip-slip（解出路徑不在目標目錄內就整個放棄）。
///
/// 用 kit 安裝本來就必須有的 Python 來解，不另外依賴 `unzip` 或 `ditto`。
const String kZipExtractScript = r'''
import os, stat, sys, zipfile

zip_path, target = sys.argv[1], sys.argv[2]
root = os.path.realpath(target)
os.makedirs(root, exist_ok=True)
with zipfile.ZipFile(zip_path) as z:
    for info in z.infolist():
        dest = os.path.realpath(os.path.join(root, info.filename))
        if dest != root and not dest.startswith(root + os.sep):
            sys.exit("unsafe path in zip: " + info.filename)
        z.extract(info, root)
        mode = (info.external_attr >> 16) & 0o7777
        if mode and not info.is_dir() and not stat.S_ISLNK(info.external_attr >> 16):
            os.chmod(dest, mode | stat.S_IRUSR | stat.S_IWUSR)
''';

/// 安裝走到哪一步。
enum KitInstallPhase { idle, checking, downloading, extracting, installing, done, failed }

/// 安裝失敗的原因分類——UI 要據此決定顯示什麼（例如缺 Python 要給下載連結）。
enum KitInstallFailure {
  /// Release 裡沒有這包的資產。
  assetMissing,

  /// 這台機器沒有 Python 3.12。
  pythonMissing,
  download,
  extract,

  /// 安裝器跑了但沒有回報成功（含「沒印 RESULT」）。
  installer,

  /// Hub 上還有進行中的 run，沒有停 Hub。`detail` 是 run 數量。
  hubBusy,
}

@immutable
class KitInstallError implements Exception {
  const KitInstallError(this.reason, [this.detail = '']);

  final KitInstallFailure reason;
  final String detail;

  @override
  String toString() => detail.isEmpty ? '$reason' : detail;
}

/// 安裝器印回來的那一行。
///
/// 共用欄位 `ok`／`kit`／`registry`／`kit_root`／`version`／`commit`／
/// `installed_at`，失敗時 `ok=false` 帶 `error`（exit code 1，stderr 有原因）。
/// 每一包還有自己的欄位，留在 [raw] 裡——**這一層不替它們取名**，那會讓
/// 每加一個欄位就要改這裡。
@immutable
class KitInstallResult {
  const KitInstallResult({
    required this.ok,
    this.error = '',
    this.version = '',
    this.commit = '',
    this.kitRoot = '',
    this.raw = const {},
  });

  final bool ok;
  final String error;

  /// 裝上去的那一包的版本（登錄檔裡叫 `kit_version`；RESULT 裡是 `version`）。
  final String version;
  final String commit;
  final String kitRoot;
  final Map<String, dynamic> raw;

  /// runner-kit：設定檔原本就在，安裝器**沒有覆寫**它。
  /// 這件事要講出來——不講的話，人會以為剛才填的 Hub 位址生效了。
  bool get configKept => raw['config_written'] == false;
}

/// 從安裝器的 stdout 裡撈 `RESULT {json}` 那一行。
///
/// 🔴 **撈不到要當成失敗**，不可以回一個「成功但沒有細節」的結果
/// （與 `parseScriptResult` 同一個態度）：安裝器在 Windows 主控台可能吐出
/// 編碼壞掉的字、或在 stderr 留下 traceback，那時 stdout 不是我們要的東西
/// ——把它當成功的話，使用者會看到綠色的「安裝完成」，磁碟上什麼都沒有。
///
/// 取**最後**一行 `RESULT`：安裝器的進度輸出裡若混進別的 RESULT 字樣，
/// 契約講的是「最後印一行」。
KitInstallResult? parseInstallResult(String stdout) {
  Map<String, dynamic>? found;
  for (final line in const LineSplitter().convert(stdout)) {
    final text = line.trim();
    if (!text.startsWith('RESULT ')) continue;
    try {
      final decoded = jsonDecode(text.substring('RESULT '.length).trim());
      if (decoded is Map) found = decoded.cast<String, dynamic>();
    } on FormatException {
      // 壞掉的那一行當作沒有——前面若有好的就用前面那份
      continue;
    }
  }
  if (found == null) return null;
  return KitInstallResult(
    ok: found['ok'] == true,
    error: '${found['error'] ?? ''}',
    version: '${found['version'] ?? ''}',
    commit: '${found['commit'] ?? ''}',
    kitRoot: '${found['kit_root'] ?? ''}',
    raw: found,
  );
}

/// kit 解壓後的固定位置。
///
/// 三個平台的位置見 [chatroomInstallRoot]，與 Python 端是同一個契約。
String kitInstallRoot(
        [Map<String, String>? environment, AppPlatform? platform]) =>
    chatroomInstallRoot(platform: platform, environment: environment);

/// 下載、解壓、呼叫 `install.py`。
class KitInstaller {
  KitInstaller({
    required this.http,
    required this.processRunner,
    required this.installRoot,
    DateTime Function()? clock,
    AppPlatform? platform,
  })  : _clock = clock ?? DateTime.now,
        _platform = platform ?? detectAppPlatform() ?? AppPlatform.windows;

  final KitHttpClient http;
  final KitProcessRunner processRunner;

  /// 三包解壓的父目錄。
  final String installRoot;

  final DateTime Function() _clock;

  /// 路徑、候選與解壓方式跟著它走。測試注入來覆蓋另一個平台的分支。
  final AppPlatform _platform;

  String get _sep => _platform.sep;

  /// 這一包預設裝在哪。安裝欄位的預設值就是它——**不另外算一份**，
  /// 兩邊各算一次的話，畫面上寫的位置與實際解壓的位置會分岔。
  String defaultTargetFor(KitId kit) => '$installRoot$_sep${kit.dirName}';

  /// 查這一版的 Release。**404 回 `null`**——那是「這份 App 沒有對應的
  /// Release」，不是錯誤，也不退到 latest。
  Future<KitRelease?> fetchRelease(String version,
      {int hotfix = 0, int rc = 0}) async {
    final (status, body) =
        await http.getJson(kitReleaseApiUrl(version, hotfix: hotfix, rc: rc));
    if (status != 200) return null;
    return KitRelease.fromJson(body);
  }

  /// 找 Python 3.12 以上。找不到回 `null`——**不代裝**。
  ///
  /// 三包安裝器的 `check_python()` 判的是下限（3.12+，3.13／3.14 實測可用），
  /// 這裡的判準要跟它一致，否則會出現「App 說沒有 Python，安裝器卻裝得動」。
  Future<PythonExe?> findPython() async {
    for (final candidate in pythonCandidatesFor(_platform)) {
      try {
        final r = await processRunner
            .run(candidate.executable, candidate.argsFor(['--version']));
        if (r.exitCode != 0) continue;
        final text = '${r.stdout}${r.stderr}';
        // `python` 可能是任何一版——低於 3.12 就往下一個找，不假裝它可以用
        if (_pythonAtLeast312(text)) return candidate;
      } on Object {
        continue;
      }
    }
    return null;
  }

  static bool _pythonAtLeast312(String versionText) {
    final m = RegExp(r'Python\s+(\d+)\.(\d+)\.').firstMatch(versionText);
    if (m == null) return false;
    final major = int.parse(m.group(1)!);
    final minor = int.parse(m.group(2)!);
    return major > 3 || (major == 3 && minor >= 12);
  }

  /// 走完一次安裝。
  ///
  /// `extraArgs` 是那一包自己的參數（Hub 位址、token…），由呼叫端決定；
  /// 這裡只負責把 `--yes` 擺在最前面。
  ///
  /// `targetDir` 是解壓到哪（省略＝[defaultTargetFor]）。三包的安裝器對位置
  /// 的態度不同：host-kit 與 mcp-kit 是**原地安裝**（`install.py` 以自己所在
  /// 的位置為 kit 根），runner-kit 會再搬一次，所以要把同一個位置用 `--dir`
  /// 告訴它——**這件事留在這一層**，讓解壓位置與安裝位置不可能分岔。
  Future<KitInstallResult> install(
    KitId kit, {
    required KitRelease release,
    String? targetDir,
    List<String> extraArgs = const [],
    void Function(KitInstallPhase phase, double progress)? onProgress,
  }) async {
    final url = release.assetFor(kit);
    if (url == null || url.isEmpty) {
      throw KitInstallError(KitInstallFailure.assetMissing, kit.assetName);
    }

    onProgress?.call(KitInstallPhase.checking, 0);
    final python = await findPython();
    if (python == null) {
      throw const KitInstallError(KitInstallFailure.pythonMissing);
    }

    final downloads = Directory('$installRoot$_sep.downloads');
    final zipPath = '${downloads.path}$_sep${kit.assetName}';
    try {
      await downloads.create(recursive: true);
      onProgress?.call(KitInstallPhase.downloading, 0);
      try {
        await http.download(url, zipPath, onProgress: (received, total) {
          onProgress?.call(
            KitInstallPhase.downloading,
            total > 0 ? received / total : 0,
          );
        });
      } on Object catch (e) {
        throw KitInstallError(KitInstallFailure.download, '$e');
      }

      onProgress?.call(KitInstallPhase.extracting, 0);
      final dir = (targetDir == null || targetDir.trim().isEmpty)
          ? defaultTargetFor(kit)
          : targetDir.trim();
      final target = await _extract(dir, zipPath, python);
      final dirArgs =
          kit == KitId.runner ? <String>['--dir', target] : const <String>[];

      onProgress?.call(KitInstallPhase.installing, 0);
      final script = await _findInstallScript(target);
      if (script == null) {
        throw KitInstallError(
            KitInstallFailure.installer, '$target$_sep' 'install.py');
      }
      final ProcessResult run;
      try {
        run = await processRunner.run(
          python.executable,
          python.argsFor([script.path, '--yes', ...dirArgs, ...extraArgs]),
          workingDirectory: script.parent.path,
        );
      } on Object catch (e) {
        throw KitInstallError(KitInstallFailure.installer, '$e');
      }
      final result = parseInstallResult('${run.stdout}');
      if (result == null) {
        final err = '${run.stderr}'.trim();
        throw KitInstallError(
          KitInstallFailure.installer,
          err.isNotEmpty ? err : '${run.stdout}'.trim(),
        );
      }
      if (!result.ok) {
        throw KitInstallError(KitInstallFailure.installer, result.error);
      }
      onProgress?.call(KitInstallPhase.done, 1);
      return result;
    } finally {
      // 🔴 清理放 finally：中途炸掉時那個半份 zip 仍然要走。
      try {
        final f = File(zipPath);
        if (await f.exists()) await f.delete();
      } on Object {
        // 刪不掉不影響安裝結果，不要讓它蓋掉真正的錯誤
      }
    }
  }

  /// 解壓到指定的位置；已存在的先備份成 `.bak-<時間>`。
  ///
  /// Windows 用 PowerShell 的 `Expand-Archive`，不拉一個解壓套件進來：少一個
  /// 依賴就少一次 Windows build 出事的機會。POSIX 走 [kZipExtractScript]
  /// （保留執行位元）。
  Future<String> _extract(String dir, String zipPath, PythonExe python) async {
    final target = Directory(dir);
    try {
      if (await target.exists()) {
        final stamp = _stamp(_clock());
        await target.rename('${target.path}.bak-$stamp');
      }
      await target.create(recursive: true);
      final r = _platform.isPosix
          ? await processRunner.run(python.executable,
              python.argsFor(['-c', kZipExtractScript, zipPath, target.path]))
          : await processRunner.run('powershell',
              windowsExpandArchiveArguments(zipPath, target.path));
      if (r.exitCode != 0) {
        throw KitInstallError(
            KitInstallFailure.extract, '${r.stderr}'.trim());
      }
    } on KitInstallError {
      rethrow;
    } on Object catch (e) {
      throw KitInstallError(KitInstallFailure.extract, '$e');
    }
    return target.path;
  }

  /// `install.py` 在解壓出來的哪裡。
  ///
  /// 三包的 `build.py` 都用 `f.relative_to(DIST)` 寫 zip，所以裡面帶一層
  /// `chatroom-*-kit/`；但別假設它永遠如此——根目錄也找一次。
  Future<File?> _findInstallScript(String target) async {
    final direct = File('$target$_sep' 'install.py');
    if (await direct.exists()) return direct;
    try {
      await for (final entry in Directory(target).list()) {
        if (entry is! Directory) continue;
        final nested = File('${entry.path}$_sep' 'install.py');
        if (await nested.exists()) return nested;
      }
    } on Object {
      return null;
    }
    return null;
  }

  static String _stamp(DateTime at) {
    String two(int v) => v.toString().padLeft(2, '0');
    return '${at.year}${two(at.month)}${two(at.day)}'
        '-${two(at.hour)}${two(at.minute)}${two(at.second)}';
  }
}

/// 這台機器裝不裝得了 kit：桌面三平台都行，手機不行——在手機上畫一顆
/// 按不動的「安裝」，比沒有那顆按鈕更糟。
///
/// 要分辨是哪個平台的地方看 [appPlatformProvider]；這個只回答「有沒有」。
/// 做成 provider 而不是直接讀 `Platform`：測試要能兩邊都測，而
/// `Platform.isWindows` 在測試裡是跑測試那台機器的事實，不是被測的條件。
final kitInstallSupportedProvider =
    Provider<bool>((ref) => ref.watch(appPlatformProvider) != null);

final kitHttpClientProvider =
    Provider<KitHttpClient>((ref) => DioKitHttpClient());

final kitProcessRunnerProvider =
    Provider<KitProcessRunner>((ref) => const SystemKitProcessRunner());

final kitInstallerProvider = Provider<KitInstaller>((ref) => KitInstaller(
      http: ref.watch(kitHttpClientProvider),
      processRunner: ref.watch(kitProcessRunnerProvider),
      installRoot: kitInstallRoot(null, ref.watch(appPlatformProvider)),
      platform: ref.watch(appPlatformProvider),
    ));

/// 這份 App 對應的 Release。
///
/// `null` ＝**這一版沒有對應的 Release**（dev build，或那一版根本沒發）。
/// 那時安裝按鈕停用並說明白，不退到 latest：latest 會讓一份舊 App 裝上
/// 今天的 kit，而兩邊的契約未必還相容。
final kitReleaseProvider = FutureProvider<KitRelease?>((ref) async {
  try {
    final found = await ref
        .watch(kitInstallerProvider)
        .fetchRelease(BuildInfo.current.version,
            hotfix: BuildInfo.current.hotfix, rc: BuildInfo.current.rc);
    // 這份 App 就是從那個 tag 的 commit 打出來的（release.yml 四個產物同一顆
    // commit），所以 tag 的 commit ＝ App 自己的 commit。-dirty 對不回任何
    // commit，不當作身分
    final appCommit = BuildInfo.current.commit;
    if (found == null || appCommit.isEmpty || BuildInfo.current.isDirty) {
      return found;
    }
    return found.withCommit(appCommit);
  } on Object {
    // 連不到 GitHub 與「沒有這一版」在畫面上是同一件事：按鈕按不得。
    return null;
  }
});

/// 這台機器上找不找得到 Python 3.12。
final kitPythonProvider = FutureProvider<PythonExe?>(
    (ref) => ref.watch(kitInstallerProvider).findPython());

/// python.org 的下載頁——**App 不代裝直譯器**。
const String kPythonDownloadUrl = 'https://www.python.org/downloads/';

/// 執行器手上還有沒有 run。
///
/// 讀的是執行器自己落地的 `state.json`（`loop.py:_persist_active` 在 spawn
/// 與結束的當下就寫）。**讀不到回 `false`**：這一格的用途是「擋住更新」，
/// 而把「不知道」擋成「忙碌中」會讓一台早就空著的機器永遠更新不了。
/// 真的忙的話，覆蓋檔案的後果由 `install.py` 與執行器自己承擔——那與人手
/// 跑安裝器是同一個處境。
final runnerBusyProvider = FutureProvider<bool>((ref) async {
  final cfg = await ref.watch(runnerConfigProvider.future);
  if (cfg == null) return false;
  final file = runnerStateFileFor(cfg);
  if (file == null) return false;
  try {
    if (!await file.exists()) return false;
    final json = jsonDecode(await file.readAsString());
    if (json is! Map) return false;
    final ids = json['active_run_ids'];
    return ids is List && ids.isNotEmpty;
  } on Object {
    return false;
  }
});

/// 查 Hub 進行中 run 的 API。測試換成 fake。
final hubActiveRunsApiProvider =
    Provider((ref) => HubActiveRunsApi(ref.watch(dioProvider)));

/// 一包 kit 現在的安裝狀態。
@immutable
class KitInstallState {
  const KitInstallState({
    this.phase = KitInstallPhase.idle,
    this.progress = 0,
    this.failure,
    this.detail = '',
    this.result,
  });

  final KitInstallPhase phase;

  /// 下載進度 0..1；其餘階段沒有意義。
  final double progress;

  final KitInstallFailure? failure;
  final String detail;
  final KitInstallResult? result;

  bool get busy =>
      phase == KitInstallPhase.checking ||
      phase == KitInstallPhase.downloading ||
      phase == KitInstallPhase.extracting ||
      phase == KitInstallPhase.installing;
}

/// 三包各自一格。
///
/// 分格存是因為三包可以各裝各的，而「這一顆按鈕現在能不能按」只看自己
/// 那一格——合起來看的話，裝 MCP 的時候 Hub 的按鈕也會變成「安裝中」。
class KitInstalls extends Notifier<Map<KitId, KitInstallState>> {
  @override
  Map<KitId, KitInstallState> build() => const {};

  KitInstallState of(KitId kit) => state[kit] ?? const KitInstallState();

  void _set(KitId kit, KitInstallState value) =>
      state = {...state, kit: value};

  /// 跑一次安裝／更新。成功後 invalidate 對應的 kit provider，分頁跟著更新。
  Future<void> install(
    KitId kit, {
    required KitRelease release,
    String? targetDir,
    List<String> extraArgs = const [],
  }) async {
    if (of(kit).busy) return;
    _set(kit, const KitInstallState(phase: KitInstallPhase.checking));
    try {
      final result = await ref.read(kitInstallerProvider).install(
            kit,
            release: release,
            targetDir: targetDir,
            extraArgs: extraArgs,
            onProgress: (phase, progress) =>
                _set(kit, KitInstallState(phase: phase, progress: progress)),
          );
      _set(
        kit,
        KitInstallState(
            phase: KitInstallPhase.done, progress: 1, result: result),
      );
      _refresh(kit);
    } on KitInstallError catch (e) {
      _set(
        kit,
        KitInstallState(
          phase: KitInstallPhase.failed,
          failure: e.reason,
          detail: e.detail,
        ),
      );
    } on Object catch (e) {
      _set(
        kit,
        KitInstallState(
          phase: KitInstallPhase.failed,
          failure: KitInstallFailure.installer,
          detail: '$e',
        ),
      );
    }
  }

  /// Hub 的安裝／更新。
  ///
  /// Hub 的更新要**先停再裝**：覆蓋一個正在跑的 Hub 的檔案，壞的是所有
  /// 連著它的人。停完才裝，裝成功才起回來——失敗時那一包可能是半份的，
  /// 起它只會多一個壞掉的進程。
  ///
  /// 🔴 一律 `--no-tunnel`：預設會去抓 40MB 的 cloudflared，而那是「要不要
  /// 讓內網外連進來」這個**另一個決定**的工具。
  Future<void> installHub({
    required KitRelease release,
    required String targetDir,
    required bool restart,
  }) async {
    if (of(KitId.hub).busy) return;

    // 🔴 進行中工作的保護：停 Hub 之前先問。有 run 就不動，講出原因；
    // 問不出來（`null`）照常繼續——重連提示已經在內文警告過，手動更新是
    // 使用者自己按的。
    _set(KitId.hub, const KitInstallState(phase: KitInstallPhase.checking));
    final runs = await checkHubActiveRuns();
    if (runs != null && runs.busy) {
      _set(
        KitId.hub,
        KitInstallState(
          phase: KitInstallPhase.failed,
          failure: KitInstallFailure.hubBusy,
          detail: '${runs.count}',
        ),
      );
      return;
    }
    _set(KitId.hub, const KitInstallState());

    final actions = restart ? ref.read(hostActionsProvider) : null;
    if (actions != null) await actions.stopHub();

    await install(KitId.hub,
        release: release,
        targetDir: targetDir,
        extraArgs: const ['--no-tunnel']);

    if (!restart) return;
    if (of(KitId.hub).phase != KitInstallPhase.done) return;
    final after = ref.read(hostActionsProvider);
    if (after != null) await after.service('start');
  }

  /// Hub 上進行中的 run。`null`＝無法確認。重連提示與 [installHub]
  /// 共用這一個入口。
  Future<HubActiveRuns?> checkHubActiveRuns() =>
      ref.read(hubActiveRunsApiProvider).check();

  void _refresh(KitId kit) {
    switch (kit) {
      case KitId.hub:
        ref.invalidate(hostKitProvider);
        ref.invalidate(hostEnvProvider);
      case KitId.mcp:
        ref.invalidate(mcpKitProvider);
        ref.invalidate(mcpEnvProvider);
        ref.invalidate(mcpBridgeVersionProvider);
      case KitId.runner:
        ref.invalidate(runnerKitProvider);
        ref.invalidate(runnerConfigProvider);
        ref.invalidate(runnerVersionProvider);
    }
  }
}

final kitInstallsProvider =
    NotifierProvider<KitInstalls, Map<KitId, KitInstallState>>(
        KitInstalls.new);
