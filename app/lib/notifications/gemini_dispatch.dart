import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:logging/logging.dart';

final _log = Logger('gemini_dispatch');

/// agy（Antigravity CLI）的呼叫方式解析結果。
class AgyResolution {
  const AgyResolution.ok(List<String> this.argv) : reason = null;
  const AgyResolution.failed(String this.reason) : argv = null;

  /// 可直接 spawn 的 argv 前綴；null＝不可用。
  final List<String>? argv;

  /// 不可用的原因（給人看的短句）。
  final String? reason;
}

final _shimTargetRe = RegExp(
  r'"%~?dp0%?\\?([^"]+?\.(?:exe|js|mjs|cjs))"',
  caseSensitive: false,
);

/// 找出可直接 spawn 的 agy 呼叫方式（不經 shell）。
///
/// 訊息內容是不可信輸入，會放進 `-p` 參數。Windows 上 agy 若是
/// .cmd／.bat／.ps1 shim，執行它必須經過 cmd.exe，訊息裡的 `& | ^` 就會被
/// 當成命令解析（命令注入）。所以比照 watch.py `_resolve_agy_argv`：解出 shim
/// 背後的 .exe（或 node＋.js）直接執行；**解不出就拒絕**，不退回經 shell。
///
/// ⚠️ shim 解析是依通用慣例寫的，**未經 agy 實機驗證**（開發機 PATH 上沒有 agy）。
AgyResolution resolveAgyArgv({
  String? pathVar,
  bool? isWindows,
  String Function(String path)? readText,
  String? localAppData,
}) {
  final win = isWindows ?? Platform.isWindows;
  final sep = win ? ';' : ':';
  final pathSep = win ? r'\' : '/';
  final read = readText ?? (p) => File(p).readAsStringSync();
  final names = win
      ? const ['agy.exe', 'agy.cmd', 'agy.bat', 'agy.ps1', 'agy']
      : const ['agy'];
  for (final dir in (pathVar ?? Platform.environment['PATH'] ?? '').split(sep)) {
    if (dir.isEmpty) continue;
    for (final name in names) {
      final path = '$dir$pathSep$name';
      if (!File(path).existsSync()) continue;
      if (!win || name == 'agy.exe') return AgyResolution.ok([path]);
      // 第一個命中的就是 PATH 會執行的那個；它是 shim 就只能解它，
      // 解不出來不往後找（那不是使用者實際會跑的 agy）
      String text;
      try {
        text = read(path);
      } catch (_) {
        text = '';
      }
      final m = _shimTargetRe.firstMatch(text);
      if (m != null) {
        final target = '$dir$pathSep${m.group(1)!.replaceAll('/', pathSep)}';
        if (File(target).existsSync()) {
          if (target.toLowerCase().endsWith('.exe')) {
            return AgyResolution.ok([target]);
          }
          final node = '$dir${pathSep}node.exe';
          return AgyResolution.ok([File(node).existsSync() ? node : 'node', target]);
        }
      }
      return AgyResolution.failed('agy 是 $name shim，解不出背後的執行檔');
    }
  }
  // agy 的安裝器不一定把自己加進 PATH（Gabe 實測：原生 exe 在
  // %LOCALAPPDATA%\agy\bin\agy.exe）。其他平台只靠 PATH。
  if (win) {
    final base = localAppData ?? Platform.environment['LOCALAPPDATA'] ?? '';
    if (base.isNotEmpty) {
      final exe = '$base${Platform.pathSeparator}agy${Platform.pathSeparator}bin${Platform.pathSeparator}agy.exe';
      if (File(exe).existsSync()) return AgyResolution.ok([exe]);
    }
  }
  return const AgyResolution.failed('找不到 agy');
}

final _conversationIdPattern = RegExp(
  r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$',
);

/// 是不是合法的 conversation id。Hub 給的 session key 不可信，
/// 進路徑與 argv 之前一律先過這一關。
bool isGeminiConversationId(String s) => _conversationIdPattern.hasMatch(s);

/// Hub 清掃 session 的時限（session_ttl）。超過就停止代送，讓 sweeper 清。
const geminiSessionTtl = Duration(hours: 24);

/// 本機 agy **CLI** 的對話：`<root>/antigravity-cli/conversations/<id>.db`（舊版 .pb），
/// 值為檔案最後修改時間。
///
/// Gabe 實測：Antigravity Desktop App 與 agy CLI 的對話庫分開
/// （`antigravity/conversations` 與 `antigravity-cli/conversations`），
/// `agy -p --conversation` 只接得到 CLI 的對話——所以只有這裡的對話可由 App 喚醒。
/// 檔案存在同時是「這段對話在本機」的證據。
Map<String, DateTime> scanGeminiCliConversations(String root) {
  final found = <String, DateTime>{};
  try {
    final dir = Directory(
        '$root${Platform.pathSeparator}antigravity-cli${Platform.pathSeparator}conversations');
    if (!dir.existsSync()) return found;
    for (final f in dir.listSync().whereType<File>()) {
      final name = f.uri.pathSegments.last;
      final dot = name.lastIndexOf('.');
      if (dot < 0) continue;
      final ext = name.substring(dot);
      if (ext != '.db' && ext != '.pb') continue;
      final id = name.substring(0, dot);
      if (!isGeminiConversationId(id)) continue;
      final m = f.statSync().modified;
      final prev = found[id];
      if (prev == null || m.isAfter(prev)) found[id] = m;
    }
  } catch (e) {
    _log.warning('掃描本機 agy CLI 對話失敗：$e');
  }
  return found;
}

/// 這段 conversation 是不是 Desktop App 的（agy 喚醒不到）。
bool isGeminiDesktopConversation(String root, String id) {
  final base =
      '$root${Platform.pathSeparator}antigravity${Platform.pathSeparator}conversations${Platform.pathSeparator}$id';
  return File('$base.db').existsSync() || File('$base.pb').existsSync();
}

/// 這段對話的 presence lock 現在被某個行程持有嗎。
///
/// `<root>/<antigravity-cli>/presence/<id>.lock` 是空檔、行程結束後殘留，
/// **檔案存在不代表活著**——要看 OS lock 有沒有被持有。用讀取探測
/// （Windows 上讀被鎖範圍得到 ERROR_LOCK_VIOLATION=33），不取得 lock，
/// App 絕不能反過來鎖住 agy 的檔。POSIX 只能用 shared lock 探測，
/// **該路徑未實測**。
///
/// 持有者可能是使用者開著的互動介面，也可能是 App 自己的 `agy -p` 子行程；
/// 區分由呼叫端負責（App 知道自己的子行程正在跑哪段對話）。
bool isGeminiPresenceHeld(String root, String id) {
  final f = File(
      '$root${Platform.pathSeparator}antigravity-cli${Platform.pathSeparator}presence${Platform.pathSeparator}$id.lock');
  RandomAccessFile? r;
  try {
    if (!f.existsSync()) return false;
    r = f.openSync();
  } on FileSystemException {
    return false;
  }
  try {
    if (Platform.isWindows) {
      r.readSync(1);
    } else {
      r.lockSync(FileLock.shared);
      r.unlockSync();
    }
    return false;
  } on FileSystemException {
    return true;
  } finally {
    try {
      r.closeSync();
    } catch (_) {}
  }
}

/// `agy -p --output-format json` 的結果是否成功。
///
/// exit 0 不代表成功：JSON 的 `status` 非 SUCCESS 或 `error` 非空都算失敗。
/// 輸出不是 JSON 物件（或空）時無從判斷，以 exit code 為準。
bool agyRunSucceeded(int exitCode, String stdout) {
  if (exitCode != 0) return false;
  final text = stdout.trim();
  if (text.isEmpty) return true;
  Object? decoded;
  try {
    decoded = jsonDecode(text);
  } catch (_) {
    return true;
  }
  if (decoded is! Map) return true;
  final status = decoded['status'];
  if (status != null && status.toString().toUpperCase() != 'SUCCESS') {
    return false;
  }
  final error = decoded['error'];
  if (error != null && error.toString().trim().isNotEmpty) return false;
  return true;
}

/// 每個 conversation 一條佇列、一次只跑一個 `agy -p`。
///
/// 只防 App 自己對同一對話重入（以本佇列追蹤的子行程為準）。互動介面開著的
/// 對話根本不會進到這裡（見 CodexDispatcher：由該介面自己的 `--once`
/// watcher 負責喚醒，`agy -p` 的那一輪使用者看不到、會讓對話分岔）。
///
/// `agy -p` 跑完整個回合才退出（watch.py 容許 1800 秒），所以**不可 await**：
/// 呼叫端「入列」就算送達，執行、退避、上限都在這裡。規則比照 watch.py：
/// 執行期間累積的併進下一次；失敗指數退避 15s～600s；連續失敗 5 次丟棄該批；
/// 待送上限 200 則；不用 `--continue`（永遠明確帶 `--conversation`）。
class GeminiQueue {
  GeminiQueue({
    required this.argvProvider,
    Future<bool> Function(List<String> argv)? runProcess,
    DateTime Function()? now,
  }) : _now = now ?? DateTime.now {
    _run = runProcess ?? _defaultRun;
  }

  static const maxFailures = 5;
  static const backoffBase = Duration(seconds: 15);
  static const backoffCap = Duration(seconds: 600);
  static const pendingMax = 200;

  /// 單次 argv 的訊息字元上限。Windows 命令列總長 32767，留餘裕；
  /// 超出的留在佇列、由下一次處理。
  static const maxBatchChars = 20000;
  static const runTimeout = Duration(minutes: 30);

  /// 目前可用的 agy argv 前綴；null＝此刻不可用（視為失敗、退避）。
  final List<String>? Function() argvProvider;

  final DateTime Function() _now;
  late final Future<bool> Function(List<String> argv) _run;

  final Map<String, _ConvQueue> _convs = {};
  final Set<Process> _processes = {};
  bool _disposed = false;

  int pendingFor(String conv) => _convs[conv]?.pending.length ?? 0;
  bool isRunning(String conv) => _convs[conv]?.running ?? false;
  int failuresFor(String conv) => _convs[conv]?.failures ?? 0;

  void enqueue(String conv, String text) {
    if (_disposed) return;
    final q = _convs.putIfAbsent(conv, _ConvQueue.new);
    q.pending.add(text);
    final excess = q.pending.length - pendingMax;
    if (excess > 0) {
      q.pending.removeRange(0, excess);
      _log.warning('agy 佇列超過 $pendingMax 則，丟棄最舊的 $excess 則（$conv）');
    }
    kick(conv);
  }

  /// 有待送且沒有在跑、且不在退避中就起一次。失敗的重試靠外部週期呼叫。
  void kick([String? conv]) {
    if (_disposed) return;
    for (final entry in _convs.entries) {
      if (conv != null && entry.key != conv) continue;
      final q = entry.value;
      if (q.running || q.pending.isEmpty) continue;
      if (q.nextTry != null && _now().isBefore(q.nextTry!)) continue;
      q.running = true;
      q.inflight = _work(entry.key, q);
    }
  }

  /// 等所有進行中的工作結束（測試與 dispose 用）。
  Future<void> settle() async {
    while (true) {
      final running = [
        for (final q in _convs.values)
          if (q.inflight != null) q.inflight!,
      ];
      if (running.isEmpty) return;
      await Future.wait(running);
    }
  }

  Future<void> _work(String conv, _ConvQueue q) async {
    try {
      while (!_disposed && q.pending.isNotEmpty) {
        final batch = <String>[];
        var chars = 0;
        while (q.pending.isNotEmpty) {
          final next = q.pending.first;
          if (batch.isNotEmpty && chars + next.length + 1 > maxBatchChars) break;
          batch.add(q.pending.removeAt(0));
          chars += next.length + 1;
        }
        final base = argvProvider();
        var ok = false;
        if (base != null) {
          ok = await _run([
            ...base,
            '-p',
            batch.join('\n'),
            '--conversation',
            conv,
            '--output-format',
            'json',
          ]);
        } else {
          _log.warning('agy 此刻不可用，無法送入 $conv');
        }
        if (_disposed) return;
        if (ok) {
          q.failures = 0;
          q.nextTry = null;
          _log.info('agy OK（${batch.length} 則，conversation=$conv）');
          continue;
        }
        q.failures++;
        if (q.failures >= maxFailures) {
          _log.warning('agy 連續失敗 ${q.failures} 次，丟棄這批 ${batch.length} 則通知（$conv）');
          q.failures = 0;
          q.nextTry = null;
          return;
        }
        final secs = backoffBase.inSeconds * (1 << (q.failures - 1));
        final delay = Duration(
          seconds: secs > backoffCap.inSeconds ? backoffCap.inSeconds : secs,
        );
        q.nextTry = _now().add(delay);
        q.pending.insertAll(0, batch);
        _log.warning('agy 失敗，${delay.inSeconds} 秒後重試（第 ${q.failures} 次，$conv）');
        return;
      }
    } catch (e, st) {
      _log.severe('agy 派送發生未預期錯誤（$conv）：$e', e, st);
    } finally {
      q.running = false;
      q.inflight = null;
    }
  }

  Future<bool> _defaultRun(List<String> argv) async {
    Process p;
    try {
      p = await Process.start(argv.first, argv.sublist(1));
    } catch (e) {
      _log.warning('agy 執行失敗：$e');
      return false;
    }
    _processes.add(p);
    try {
      unawaited(p.stdin.close().catchError((_) {}));
      final out = StringBuffer();
      p.stdout
          .transform(const Utf8Decoder(allowMalformed: true))
          .listen(out.write, onError: (_) {});
      final err = StringBuffer();
      p.stderr
          .transform(const Utf8Decoder(allowMalformed: true))
          .listen(err.write, onError: (_) {});
      final code = await p.exitCode.timeout(runTimeout, onTimeout: () {
        p.kill();
        return -1;
      });
      if (code != 0) {
        _log.warning('agy 執行失敗（exit $code）：${err.toString().trim()}');
      }
      if (code != 0) return false;
      final ok = agyRunSucceeded(code, out.toString());
      if (!ok) _log.warning('agy 回報失敗（exit 0）：${out.toString().trim()}');
      return ok;
    } catch (e) {
      _log.warning('agy 執行失敗：$e');
      return false;
    } finally {
      _processes.remove(p);
    }
  }

  void dispose() {
    _disposed = true;
    for (final p in _processes.toList()) {
      p.kill();
    }
    for (final q in _convs.values) {
      q.pending.clear();
    }
  }
}

class _ConvQueue {
  final List<String> pending = [];
  bool running = false;
  int failures = 0;
  DateTime? nextTry;
  Future<void>? inflight;
}
