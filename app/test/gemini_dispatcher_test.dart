import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:chatroom_app/models/agent_session.dart';
import 'package:chatroom_app/models/assignment.dart';
import 'package:chatroom_app/models/message.dart';
import 'package:chatroom_app/notifications/codex_dispatcher.dart';
import 'package:chatroom_app/notifications/gemini_dispatch.dart';
import 'package:chatroom_app/notifications/notification_center.dart';
import 'package:flutter_test/flutter_test.dart';

const convA = '35b3994a-8643-47d6-80ce-d7ed2bd061b9';
const convB = '6b84631b-36be-40b1-83f4-bfafebb7fd73';

AgentSession geminiSession(String id, String name, {String? key}) =>
    AgentSession(
      sessionKey: key ?? 'gemini-$id',
      kind: 'gemini',
      label: 'Gemini-x',
      status: 'active',
      lastSeenAt: '',
      rooms: [SessionRoom(roomId: 'r1', roomName: '設計討論', displayName: name)],
    );

Message chat(int seq, {List<String> mentions = const ['Gabe'], String sender = 'Novia'}) =>
    Message(
      id: 'm$seq',
      seq: seq,
      updateSeq: 0,
      kind: 'chat',
      content: 'hi $seq',
      createdAt: '',
      senderId: 'p-human',
      senderName: sender,
      mentions: mentions,
    );

RoomFreshBatch batch(List<Message> m) =>
    RoomFreshBatch(roomId: 'r1', roomName: '設計討論', messages: m);

void main() {
  final win = Platform.isWindows;

  group('resolveAgyArgv', () {
    late Directory dir;
    setUp(() => dir = Directory.systemTemp.createTempSync('agy-path-'));
    tearDown(() => dir.deleteSync(recursive: true));

    test('PATH 上的 agy.exe 直接用', () {
      File('${dir.path}\\agy.exe').writeAsStringSync('');
      final r = resolveAgyArgv(pathVar: dir.path, isWindows: true);
      expect(r.argv, ['${dir.path}\\agy.exe']);
    }, skip: !win);

    test('.cmd shim 解出背後的 exe，不經 cmd', () {
      File('${dir.path}\\agy.cmd')
          .writeAsStringSync(r'@"%~dp0\bin\agy-real.exe" %*');
      Directory('${dir.path}\\bin').createSync();
      File('${dir.path}\\bin\\agy-real.exe').writeAsStringSync('');
      final r = resolveAgyArgv(pathVar: dir.path, isWindows: true);
      expect(r.argv, ['${dir.path}\\bin\\agy-real.exe']);
    }, skip: !win);

    test('.cmd shim 指到 .js 時用 node 執行', () {
      File('${dir.path}\\agy.cmd')
          .writeAsStringSync(r'"%dp0%\lib\agy.js" %*');
      Directory('${dir.path}\\lib').createSync();
      File('${dir.path}\\lib\\agy.js').writeAsStringSync('');
      File('${dir.path}\\node.exe').writeAsStringSync('');
      final r = resolveAgyArgv(pathVar: dir.path, isWindows: true);
      expect(r.argv, ['${dir.path}\\node.exe', '${dir.path}\\lib\\agy.js']);
    }, skip: !win);

    test('解不出的 shim 拒絕，不退回經 shell', () {
      File('${dir.path}\\agy.cmd').writeAsStringSync('@echo hi');
      final r = resolveAgyArgv(pathVar: dir.path, isWindows: true);
      expect(r.argv, isNull);
      expect(r.reason, contains('shim'));
    }, skip: !win);

    test('PATH 沒有時找 %LOCALAPPDATA%\\agy\\bin\\agy.exe', () {
      Directory('${dir.path}\\agy\\bin').createSync(recursive: true);
      File('${dir.path}\\agy\\bin\\agy.exe').writeAsStringSync('');
      final r = resolveAgyArgv(
          pathVar: '', isWindows: true, localAppData: dir.path);
      expect(r.argv, ['${dir.path}\\agy\\bin\\agy.exe']);
    }, skip: !win);

    test('都找不到就停用', () {
      final r = resolveAgyArgv(
          pathVar: dir.path, isWindows: true, localAppData: dir.path);
      expect(r.argv, isNull);
    }, skip: !win);
  });

  group('本機 agy CLI 對話掃描', () {
    late Directory root;
    setUp(() => root = Directory.systemTemp.createTempSync('gemini-root-'));
    tearDown(() => root.deleteSync(recursive: true));

    test('只認 antigravity-cli 的對話；Desktop App 的不算', () {
      final sep = Platform.pathSeparator;
      Directory('${root.path}${sep}antigravity-cli${sep}conversations')
          .createSync(recursive: true);
      Directory('${root.path}${sep}antigravity${sep}conversations')
          .createSync(recursive: true);
      File('${root.path}${sep}antigravity-cli${sep}conversations$sep$convA.db')
          .writeAsStringSync('');
      File('${root.path}${sep}antigravity-cli${sep}conversations${sep}junk.db')
          .writeAsStringSync('');
      File('${root.path}${sep}antigravity${sep}conversations$sep$convB.db')
          .writeAsStringSync('');
      expect(scanGeminiCliConversations(root.path).keys, [convA]);
      expect(isGeminiDesktopConversation(root.path, convB), isTrue);
      expect(isGeminiDesktopConversation(root.path, convA), isFalse);
    });
  });

  group('agyRunSucceeded（exit 0 還要看 JSON）', () {
    test('status=SUCCESS 且 error 空＝成功', () {
      expect(agyRunSucceeded(0, '{"status":"SUCCESS","error":""}'), isTrue);
      expect(agyRunSucceeded(0, '{"status":"SUCCESS"}'), isTrue);
    });
    test('status 非 SUCCESS 視為失敗', () {
      expect(agyRunSucceeded(0, '{"status":"ERROR"}'), isFalse);
      expect(agyRunSucceeded(0, '{"status":"FAILED","error":"x"}'), isFalse);
    });
    test('error 非空視為失敗', () {
      expect(agyRunSucceeded(0, '{"status":"SUCCESS","error":"boom"}'), isFalse);
    });
    test('exit 非 0 一律失敗；輸出不是 JSON 時以 exit code 為準', () {
      expect(agyRunSucceeded(1, '{"status":"SUCCESS"}'), isFalse);
      expect(agyRunSucceeded(0, ''), isTrue);
      expect(agyRunSucceeded(0, 'not json'), isTrue);
    });
  });

  group('GeminiQueue', () {
    test('argv 形狀、併批、一次只跑一個', () async {
      final runs = <List<String>>[];
      late GeminiQueue q;
      q = GeminiQueue(
        argvProvider: () => ['agy'],
        runProcess: (argv) async {
          runs.add(argv);
          if (runs.length == 1) {
            // 第一次跑的期間再入列兩則：必須併成下一批，不可同時再起行程
            q.enqueue(convA, 'b');
            q.enqueue(convA, 'c');
            expect(q.isRunning(convA), isTrue);
          }
          return true;
        },
      );
      q.enqueue(convA, 'a');
      await q.settle();
      expect(runs, hasLength(2));
      expect(runs[0], [
        'agy', '-p', 'a', '--conversation', convA, '--output-format', 'json',
      ]);
      expect(runs[1][2], 'b\nc');
      expect(runs[0], isNot(contains('--continue')));
    });

    test('失敗指數退避（15s 起），期間不重跑；到時間再 kick 重送', () async {
      var t = DateTime(2026, 12, 11, 10);
      var ok = false;
      var calls = 0;
      final q = GeminiQueue(
        argvProvider: () => ['agy'],
        now: () => t,
        runProcess: (argv) async {
          calls++;
          return ok;
        },
      );
      q.enqueue(convA, 'x');
      await q.settle();
      expect(calls, 1);
      expect(q.pendingFor(convA), 1);
      t = t.add(const Duration(seconds: 14));
      q.kick();
      await q.settle();
      expect(calls, 1);
      t = t.add(const Duration(seconds: 2));
      q.kick();
      await q.settle();
      expect(calls, 2); // 第二次失敗，退避 30s
      t = t.add(const Duration(seconds: 29));
      q.kick();
      await q.settle();
      expect(calls, 2);
      ok = true;
      t = t.add(const Duration(seconds: 2));
      q.kick();
      await q.settle();
      expect(calls, 3);
      expect(q.pendingFor(convA), 0);
      expect(q.failuresFor(convA), 0);
    });

    test('連續失敗 5 次丟棄該批', () async {
      var t = DateTime(2026, 12, 11, 10);
      final q = GeminiQueue(
        argvProvider: () => ['agy'],
        now: () => t,
        runProcess: (argv) async => false,
      );
      q.enqueue(convA, 'x');
      for (var i = 0; i < 5; i++) {
        await q.settle();
        t = t.add(const Duration(minutes: 20));
        q.kick();
      }
      await q.settle();
      expect(q.pendingFor(convA), 0);
    });

    test('待送上限 200，丟最舊的', () async {
      final gate = Completer<bool>();
      final q = GeminiQueue(
        argvProvider: () => ['agy'],
        runProcess: (argv) => gate.future, // 卡住第一次執行，純看佇列
      );
      for (var i = 0; i < 206; i++) {
        q.enqueue(convA, 'm$i');
      }
      // m0 已被取走執行，其餘 205 則待送，超過上限丟最舊
      expect(q.pendingFor(convA), 200);
      gate.complete(true);
      await q.settle();
    });

    test('同對話前一個 App 子行程未結束：第二批排隊，結束後才送；不同對話平行', () async {
      final gateA = Completer<bool>();
      final runs = <String>[];
      final q = GeminiQueue(
        argvProvider: () => ['agy'],
        runProcess: (argv) {
          final conv = argv[argv.indexOf('--conversation') + 1];
          runs.add('$conv:${argv[argv.indexOf('-p') + 1]}');
          return conv == convA && runs.length == 1
              ? gateA.future
              : Future.value(true);
        },
      );
      q.enqueue(convA, 'a1');
      q.enqueue(convA, 'a2'); // 前一個還在跑：排隊
      q.enqueue(convB, 'b1'); // 不同對話：立刻平行
      await Future<void>.delayed(Duration.zero);
      expect(runs, ['$convA:a1', '$convB:b1']);
      expect(q.pendingFor(convA), 1);
      gateA.complete(true);
      await q.settle();
      expect(runs, ['$convA:a1', '$convB:b1', '$convA:a2']);
      expect(q.pendingFor(convA), 0);
    });
  });

  group('CodexDispatcher 轉送 Gemini', () {
    late List<List<String>> agyRuns;
    late List<String> checkedIn;
    late Map<String, DateTime> convs;
    late AgyResolution agy;
    late DateTime now;
    late Directory root;

    CodexDispatcher make({
      List<AgentSession>? sessions,
      Map<String, List<Assignment>> assignments = const {},
      List<(String, String)>? hb,
      Timer Function(Duration, void Function())? schedule,
      bool Function(String)? presenceHeld,
      Future<bool> Function(List<String>)? runAgy,
    }) {
      final d = CodexDispatcher(
        (_) async => const RoomMembers(
          kinds: {'p-human': 'human', 'p-g': 'gemini'},
          allNames: {'Novia', 'Gabe'},
          activeIds: {'Gabe': 'p-g'},
        ),
        fetchSessions: () async => sessions ?? [geminiSession(convA, 'Gabe')],
        fetchGeminiAssignments: (key) async {
          checkedIn.add(key);
          return assignments[key] ?? const [];
        },
        // 零個 Codex lock：Gemini 不能被「沒有 Codex」的提早返回吃掉
        activeThreadResolver: () => const {},
        geminiConversationsResolver: () => convs,
        agyResolver: () => agy,
        geminiRoot: root.path,
        scheduleTimer: schedule,
        heartbeat: hb == null ? null : (r, p) async => hb.add((r, p)),
        now: () => now,
        geminiPresenceHeld: presenceHeld,
        runAgy: runAgy ??
            (argv) async {
              agyRuns.add(argv);
              return true;
            },
      );
      d.enabled = true;
      return d;
    }

    Map payload(List<String> argv) {
      final text = argv[argv.indexOf('-p') + 1];
      return jsonDecode(text.substring('[chatroom 通知] '.length)) as Map;
    }

    setUp(() {
      agyRuns = [];
      checkedIn = [];
      now = DateTime(2026, 12, 11, 12);
      convs = {convA: now.subtract(const Duration(minutes: 5))};
      agy = const AgyResolution.ok(['agy']);
      root = Directory.systemTemp.createTempSync('gemini-d-');
    });
    tearDown(() => root.deleteSync(recursive: true));

    test('@ 本機 Gemini：以 agy -p --conversation 喚醒（沒有任何 Codex）', () async {
      final d = make();
      await d.handle(batch([chat(1)]));
      await d.settleGemini();
      expect(agyRuns, hasLength(1));
      final argv = agyRuns.single;
      expect(argv.sublist(0, 1), ['agy']);
      expect(argv[argv.indexOf('--conversation') + 1], convA);
      expect(argv, containsAllInOrder(['--output-format', 'json']));
      final p = payload(argv);
      expect(p['event'], 'message');
      expect(p['target_session_id'], convA);
      expect(p['latest']['content'], 'hi 1');
    });

    test('presence lock 被非 App 行程持有（互動介面開著）：不注入 agy -p、不代送 heartbeat', () async {
      final hb = <(String, String)>[];
      final d = make(hb: hb, presenceHeld: (id) => id == convA);
      await d.handle(batch([chat(1)]));
      await d.pollAssignments();
      await d.settleGemini();
      expect(agyRuns, isEmpty);
      expect(hb, isEmpty);
    });

    test('presence lock 未被持有：照常以 agy -p 注入並代送 heartbeat', () async {
      final hb = <(String, String)>[];
      final d = make(hb: hb, presenceHeld: (_) => false);
      await d.handle(batch([chat(1)]));
      await d.pollAssignments();
      await d.settleGemini();
      expect(agyRuns, hasLength(1));
      expect(hb, [('r1', 'p-g')]);
    });

    test('lock 由 App 自己的 agy -p 子行程持有：不誤判成互動介面，後續訊息照常排隊', () async {
      final gates = <Completer<bool>>[];
      var held = false;
      final d = make(
        presenceHeld: (_) => held,
        runAgy: (argv) {
          agyRuns.add(argv);
          final c = Completer<bool>();
          gates.add(c);
          return c.future;
        },
      );
      await d.handle(batch([chat(1)]));
      expect(agyRuns, hasLength(1)); // 子行程已起，之後 lock 被它自己持有
      held = true;
      await d.handle(batch([chat(2)]));
      gates.first.complete(true);
      await Future<void>.delayed(Duration.zero);
      await Future<void>.delayed(Duration.zero);
      expect(agyRuns, hasLength(2)); // 第二則沒被丟棄，併進下一次
      gates.last.complete(true);
      await d.settleGemini();
    });

    test('真實 presence lock（Windows）被另一個 handle 持有：不注入', () async {
      final dir = Directory(
          '${root.path}${Platform.pathSeparator}antigravity-cli${Platform.pathSeparator}presence')
        ..createSync(recursive: true);
      final lockFile = File('${dir.path}${Platform.pathSeparator}$convA.lock')
        ..writeAsBytesSync([0]);
      final held = lockFile.openSync(mode: FileMode.append)
        ..lockSync(FileLock.exclusive);
      try {
        expect(isGeminiPresenceHeld(root.path, convA), isTrue);
        final d = make();
        await d.handle(batch([chat(1)]));
        await d.settleGemini();
        expect(agyRuns, isEmpty);
      } finally {
        held.unlockSync();
        held.closeSync();
      }
      expect(isGeminiPresenceHeld(root.path, convA), isFalse);
    }, skip: win ? false : '只在 Windows 驗證 presence lock');

    test('Gemini 自己 @ 自己不會喚醒自己', () async {
      final d = make();
      await d.handle(batch([chat(1, sender: 'Gabe')]));
      await d.settleGemini();
      expect(agyRuns, isEmpty);
    });

    test('加入事件廣播給本機 Gemini', () async {
      final d = make();
      await d.handle(batch([
        Message(
          id: 'j1', seq: 1, updateSeq: 0, kind: 'system',
          content: 'X 加入了聊天室', createdAt: '',
          senderId: 'p-new', senderName: 'X', mentions: const [],
          systemEvent: 'join',
        ),
      ]));
      await d.settleGemini();
      expect(agyRuns, hasLength(1));
      expect(payload(agyRuns.single)['event'], 'member_joined');
    });

    test('board 變動送給本機 Gemini', () async {
      final timers = <void Function()>[];
      final d = make(
        schedule: (dur, cb) {
          timers.add(cb);
          return _NoopTimer();
        },
      );
      d.rememberRoomNames({'r1': '設計討論'});
      await d.handleBoardChange('r1', 3);
      timers.first();
      await Future<void>.delayed(Duration.zero);
      await d.settleGemini();
      expect(agyRuns, hasLength(1));
      final p = payload(agyRuns.single);
      expect(p['event'], 'board_changed');
      expect(p['board_seq'], 3);
    });

    test('報到：帶 gemini-<id> 向 Hub 登記；指派事件被轉送', () async {
      final a = Assignment(
        id: 'a1',
        roomId: 'r1',
        targetSessionKey: 'gemini-$convA',
        note: '請看一下',
        assignedName: 'Gabe',
        status: 'pending',
        createdAt: '',
        roomName: '設計討論',
        roomTopic: 'x',
      );
      final d = make(assignments: {'gemini-$convA': [a]});
      await d.pollAssignments();
      await d.settleGemini();
      expect(checkedIn, ['gemini-$convA']);
      expect(agyRuns, hasLength(1));
      final p = payload(agyRuns.single);
      expect(p['event'], 'assignment');
      expect(p['assignment_id'], 'a1');
      expect(p['target_session_id'], convA);
      // 同一個指派不重複轉送
      await d.pollAssignments();
      await d.settleGemini();
      expect(agyRuns, hasLength(1));
    });

    test('停用時（enabled=false）仍報到、但不轉送指派', () async {
      final d = make();
      d.enabled = false;
      await d.pollAssignments();
      expect(checkedIn, ['gemini-$convA']);
      expect(agyRuns, isEmpty);
    });

    test('超過 24h 沒動靜的對話不報到、不代送 heartbeat', () async {
      convs = {convA: now.subtract(const Duration(hours: 25))};
      final hb = <(String, String)>[];
      final d = make(hb: hb);
      await d.pollAssignments();
      expect(checkedIn, isEmpty);
      expect(hb, isEmpty);
    });

    test('代送 heartbeat 擴及 gemini（本機 CLI 對話、24h 內）', () async {
      final hb = <(String, String)>[];
      final d = make(hb: hb);
      await d.pollAssignments();
      expect(hb, [('r1', 'p-g')]);
    });

    test('不在本機 CLI 的 Gemini session（別台或 Desktop App）不轉送、不代送', () async {
      final hb = <(String, String)>[];
      final d = make(
        sessions: [geminiSession(convB, 'Gabe')],
        hb: hb,
      );
      await d.handle(batch([chat(1)]));
      await d.pollAssignments();
      await d.settleGemini();
      expect(agyRuns, isEmpty);
      expect(hb, isEmpty);
    });

    test('Hub 給的 session key 不是合法 UUID 就忽略（不進路徑與 argv）', () async {
      final d = make(sessions: [
        geminiSession(convA, 'Gabe', key: 'gemini-../../etc'),
      ]);
      await d.handle(batch([chat(1)]));
      await d.settleGemini();
      expect(agyRuns, isEmpty);
    });

    test('找不到 agy：不轉送、不報到，狀態說明原因，不影響其他', () async {
      agy = const AgyResolution.failed('找不到 agy');
      final d = make();
      await d.handle(batch([chat(1)]));
      await d.pollAssignments();
      await d.settleGemini();
      expect(agyRuns, isEmpty);
      expect(checkedIn, isEmpty);
      expect(d.status.value.geminiNote, contains('找不到 agy'));
    });

    test('狀態列出本機可喚醒的 Gemini 對話數', () async {
      final d = make();
      await d.pollAssignments();
      expect(d.status.value.geminiLocal, 1);
      expect(d.status.value.geminiNote, isEmpty);
    });
  });
}

class _NoopTimer implements Timer {
  @override
  bool get isActive => false;
  @override
  int get tick => 0;
  @override
  void cancel() {}
}
