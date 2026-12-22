import 'package:chatroom_app/api/board_api.dart';
import 'package:chatroom_app/api/rooms_api.dart';
import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/board.dart';
import 'package:chatroom_app/models/room.dart';
import 'package:chatroom_app/screens/board/board_screen.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/board_providers.dart';
import 'package:chatroom_app/state/messages_providers.dart';
import 'package:chatroom_app/state/rooms_providers.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

import '../helpers/l10n.dart';

/// 挑選上板在板畫面上的樣子：上板鈕、階段狀態、兩個出口、完成鈕、打回鈕。
///
/// 🔴 釘的是**入口的存在**——留著一顆按下去必然 409 的按鈕，與能用的按鈕
/// 長得一模一樣。
class _FakeApi extends BoardApi {
  _FakeApi() : super(Dio());

  final calls = <String>[];

  @override
  Future<void> skipReleaseStage(String checklistId,
      {String? participantId, String? sessionKey, required String reason}) async {
    calls.add('skip:$checklistId:$reason');
  }

  @override
  Future<void> unskipReleaseStage(String checklistId,
      {String? participantId, String? sessionKey}) async {
    calls.add('unskip:$checklistId');
  }

  @override
  Future<void> deferReleaseStage(String checklistId,
      {String? participantId,
      String? sessionKey,
      required String objectiveId}) async {
    calls.add('defer:$checklistId:$objectiveId');
  }
}

Map<String, dynamic> _o(String id, String title,
        {String status = 'verified',
        String mode = 'pick',
        bool locked = true,
        int remaining = 2,
        Map<String, dynamic>? release}) =>
    {
      'id': id,
      'title': title,
      'status': status,
      'release_mode': mode,
      'release_locked': locked,
      'release_remaining': remaining,
      'release': ?release,
    };

Map<String, dynamic> _c(String id, String? state,
        {String reason = '', String objective = 'o1'}) =>
    {
      'id': id,
      'objective_id': objective,
      'title': '階段 $id',
      'status': 'done',
      'release_state': state,
      'release_skip_reason': reason,
    };

BoardSnapshot _snap(
        {List<Map<String, dynamic>>? objectives,
        List<Map<String, dynamic>>? checklists,
        String role = 'editor'}) =>
    const BoardSnapshot().merge(BoardDelta.fromJson({
      'board_seq': 10,
      'full': true,
      'board_id': 'b1',
      'my_role': role,
      'objectives': objectives ??
          [
            _o('o1', '已上板的週期', release: {'run_id': 'r', 'status': 'done'}),
            _o('o2', '下一個週期', status: 'active', mode: 'merge', locked: false, remaining: 0),
          ],
      'checklists': checklists ??
          [
            _c('c1', 'pending'),
            _c('c2', 'partial'),
            _c('c3', 'released'),
            _c('c4', 'skipped', reason: '只是實驗'),
            _c('c5', 'none'),
          ],
      'tasks': const [],
    }));

Room _room({String kind = 'ops', String? ws = 'chatroom'}) => Room(
      id: 'r1',
      name: '測試房',
      topic: '',
      status: 'active',
      createdAt: '2026-09-01T00:00:00+00:00',
      kind: kind,
      workspaceKey: ws,
    );

const _config = AppConfig(
  serverUrl: 'http://test',
  token: 't',
  themeMode: ThemeModePref.dark,
  preferredName: 'B',
  deviceKey: 'k',
);

Widget _app(BoardSnapshot snap,
    {bool room = true,
    Room? roomObj,
    _FakeApi? api,
    FontScalePref? scale}) {
  final r = roomObj ?? _room();
  return ProviderScope(
    overrides: [
      initialConfigProvider.overrideWithValue(_config),
      boardApiProvider.overrideWithValue(api ?? _FakeApi()),
      if (room) ...[
        boardProvider('r1').overrideWith((ref) async => snap),
        roomDetailProvider('r1').overrideWith(
            (ref) async => RoomDetail(room: r, participants: const [])),
        identityProvider('r1').overrideWith(
            (ref) async => (participantId: 'p1', displayName: '人類')),
      ] else
        boardByIdProvider('b1').overrideWith((ref) async => snap),
    ],
    child: MaterialApp(
      locale: kTestLocale,
      localizationsDelegates: kTestLocalizationsDelegates,
      supportedLocales: kTestSupportedLocales,
      theme: buildUepTheme(Brightness.dark),
      builder: (context, child) => scale == null
          ? child!
          : MediaQuery(
              data: MediaQuery.of(context).copyWith(
                  textScaler: TextScaler.linear(fontScaleFactor(scale))),
              child: child!),
      home: room
          ? const BoardScreen(roomId: 'r1')
          : const BoardScreen(boardId: 'b1'),
    ),
  );
}

Future<void> _pump(WidgetTester tester, Widget w, {double width = 1400}) async {
  tester.view.physicalSize = Size(width, 1800);
  tester.view.devicePixelRatio = 1.0;
  addTearDown(tester.view.reset);
  // 同一個測試裡換一棵新的樹：ProviderScope 的 overrides 數量不能中途改
  await tester.pumpWidget(const SizedBox());
  await tester.pumpWidget(w);
  await tester.pumpAndSettle();
  expect(tester.takeException(), isNull);
}

/// 按鈕有沒有 onTap（_BarButton 包在 UepTap／InkWell 裡）。
bool _enabled(WidgetTester tester, String label) {
  final ink = find.ancestor(of: find.text(label), matching: find.byType(InkWell));
  return tester.widget<InkWell>(ink.first).onTap != null;
}

void main() {
  group('上板鈕', () {
    testWidgets('挑選模式：還有階段待上板就在，已上過版也一樣', (tester) async {
      await _pump(tester, _app(_snap()));
      expect(find.text('上板'), findsOneWidget);
    });

    testWidgets('挑選模式：全部上完（remaining 0）就收起來', (tester) async {
      await _pump(
          tester,
          _app(_snap(objectives: [
            _o('o1', '週期',
                remaining: 0, release: {'run_id': 'r', 'status': 'done'}),
          ])));
      expect(find.text('上板'), findsNothing);
    });

    testWidgets('舊模式不變：沒上過板才有，上過就沒有', (tester) async {
      await _pump(
          tester,
          _app(_snap(objectives: [
            _o('o1', '週期', mode: 'merge', locked: false, remaining: 0),
          ])));
      expect(find.text('上板'), findsOneWidget);

      await _pump(
          tester,
          _app(_snap(objectives: [
            _o('o1', '週期',
                mode: 'merge',
                locked: true,
                remaining: 0,
                release: {'run_id': 'r', 'status': 'done'}),
          ])));
      expect(find.text('上板'), findsNothing);
    });

    testWidgets('上過板而最近一筆失敗：不再叫人「打回」，但上板鈕還在', (tester) async {
      await _pump(
          tester,
          _app(_snap(objectives: [
            _o('o1', '週期', release: {'run_id': 'r', 'status': 'failed'}),
          ])));
      expect(find.text('上板'), findsOneWidget);
      expect(find.text('上板失敗，打回後重新送審即可再次上板'), findsNothing);
    });
  });

  group('階段的上板狀態', () {
    testWidgets('四種狀態都有標籤，不上板的理由看得到；none 不標', (tester) async {
      await _pump(tester, _app(_snap()));
      String tag(String id) => tester
          .widget<Text>(find.byKey(ValueKey('stage-release-state-$id')))
          .data!;
      expect(tag('c1'), '待上板');
      expect(tag('c2'), '部分上板');
      expect(tag('c3'), '已上板');
      expect(tag('c4'), '不上板');
      expect(find.text('不上板：只是實驗'), findsOneWidget);
      expect(find.byKey(const ValueKey('stage-release-state-c5')), findsNothing);
    });

    testWidgets('partial 帶已上／必要；skipped 有已上板顆數時帶出', (tester) async {
      await _pump(
          tester,
          _app(_snap(checklists: [
            {
              ..._c('c2', 'partial'),
              'release_released_count': 2,
              'release_required_count': 5,
            },
            {
              ..._c('c4', 'skipped', reason: 'x'),
              'release_released_count': 3,
              'release_required_count': 5,
            },
            {
              ..._c('c6', 'skipped', reason: 'y'),
              'release_released_count': 0,
              'release_required_count': 5,
            },
          ])));
      String tag(String id) => tester
          .widget<Text>(find.byKey(ValueKey('stage-release-state-$id')))
          .data!;
      expect(tag('c2'), '部分上板（2/5）');
      expect(tag('c4'), '不上板（已上 3 顆）');
      expect(tag('c6'), '不上板');
    });

    testWidgets('沒有 commit 的階段：標「沒有 commit」，仍能不上板與移走；刪除的階段（null）不標',
        (tester) async {
      await _pump(
          tester,
          _app(_snap(objectives: [
            _o('o1', '已上板的週期', release: {'run_id': 'r', 'status': 'done'}),
            _o('o2', '下一個週期',
                status: 'active', mode: 'merge', locked: false, remaining: 0),
          ], checklists: [
            {
              ..._c('c1', 'pending'),
              'release_released_count': 0,
              'release_required_count': 0,
            },
            _c('c2', null),
          ])));
      expect(
          tester
              .widget<Text>(find.byKey(const ValueKey('stage-release-state-c1')))
              .data,
          '沒有 commit');
      expect(find.byKey(const ValueKey('stage-release-state-c2')), findsNothing);
      expect(find.text('移到其他週期'), findsOneWidget);
      expect(find.text('標成不上板'), findsOneWidget);
    });

    testWidgets('舊模式（release_state 為 null）：沒有任何標籤', (tester) async {
      await _pump(
          tester,
          _app(_snap(objectives: [
            _o('o1', '週期', mode: 'merge', locked: false, remaining: 0),
          ], checklists: [
            _c('c1', null),
          ])));
      expect(find.byKey(const ValueKey('stage-release-state-c1')), findsNothing);
    });
  });

  group('兩個出口', () {
    testWidgets('工作房：pending 有「移到其他週期」「標成不上板」；skipped 有「取消不上板」；其餘沒有',
        (tester) async {
      await _pump(
          tester,
          _app(_snap(checklists: [
            _c('c1', 'pending'),
            _c('c2', 'partial'),
            _c('c3', 'released'),
            _c('c4', 'skipped', reason: 'x'),
          ])));
      // 移動只有 c1；標成不上板 c1 與 partial 的 c2；取消不上板 c4；released 什麼都沒有
      expect(find.text('移到其他週期'), findsOneWidget);
      expect(find.text('標成不上板'), findsNWidgets(2));
      expect(find.text('取消不上板'), findsOneWidget);
    });

    testWidgets('partial：只能標成不上板，不能移動', (tester) async {
      await _pump(
          tester, _app(_snap(checklists: [_c('c2', 'partial')])));
      expect(find.text('標成不上板'), findsOneWidget);
      expect(find.text('移到其他週期'), findsNothing);
    });

    testWidgets('🔴 條件一致：板軸、一般聊天房、沒綁工作區、viewer、沒鎖定，都不畫',
        (tester) async {
      Future<void> none(Widget w) async {
        await _pump(tester, w);
        expect(find.text('移到其他週期'), findsNothing);
        expect(find.text('標成不上板'), findsNothing);
        expect(find.text('取消不上板'), findsNothing);
      }

      await none(_app(_snap(), room: false));
      await none(_app(_snap(), roomObj: _room(kind: 'chat')));
      await none(_app(_snap(), roomObj: _room(ws: null)));
      await none(_app(_snap(role: 'viewer')));
      await none(_app(_snap(objectives: [
        _o('o1', '週期', locked: false, release: {'run_id': 'r', 'status': 'done'}),
        _o('o2', '下一個週期', status: 'active', mode: 'merge', locked: false, remaining: 0),
      ])));
      // 上板還在跑
      await none(_app(_snap(objectives: [
        _o('o1', '週期', release: {'run_id': 'r', 'status': 'running'}),
        _o('o2', '下一個週期', status: 'active', mode: 'merge', locked: false, remaining: 0),
      ])));
    });

    testWidgets('沒有其他進行中的週期：移動停用並講為什麼', (tester) async {
      await _pump(
          tester,
          _app(_snap(objectives: [
            _o('o1', '已上板的週期',
                release: {'run_id': 'r', 'status': 'done'}),
          ], checklists: [
            _c('c1', 'pending'),
          ])));
      expect(find.text('移到其他週期'), findsOneWidget);
      expect(_enabled(tester, '移到其他週期'), isFalse);
      expect(_enabled(tester, '標成不上板'), isTrue);
      final tip = tester.widget<Tooltip>(find.ancestor(
          of: find.text('移到其他週期'), matching: find.byType(Tooltip)));
      expect(tip.message, '沒有其他進行中的週期');
    });

    testWidgets('標成不上板：填理由後呼叫 release-skip', (tester) async {
      final api = _FakeApi();
      await _pump(
          tester,
          _app(
              _snap(checklists: [_c('c1', 'pending')]),
              api: api));
      await tester.tap(find.text('標成不上板'));
      await tester.pumpAndSettle();
      await tester.enterText(
          find.byKey(const ValueKey('release-skip-reason')), '不需要');
      await tester.pumpAndSettle();
      await tester.tap(find.widgetWithText(FilledButton, '標成不上板'));
      await tester.pumpAndSettle();
      expect(api.calls, ['skip:c1:不需要']);
    });

    testWidgets('取消不上板：直接呼叫 DELETE', (tester) async {
      final api = _FakeApi();
      await _pump(
          tester,
          _app(
              _snap(checklists: [_c('c4', 'skipped', reason: 'x')]),
              api: api));
      await tester.tap(find.text('取消不上板'));
      await tester.pumpAndSettle();
      expect(api.calls, ['unskip:c4']);
    });

    testWidgets('移到其他週期：只列同板進行中的週期，選了才呼叫', (tester) async {
      final api = _FakeApi();
      await _pump(
          tester,
          _app(
              _snap(objectives: [
                _o('o1', '已上板的週期',
                    release: {'run_id': 'r', 'status': 'done'}),
                _o('o2', '下一個週期',
                    status: 'active', mode: 'merge', locked: false, remaining: 0),
                _o('o3', '已完成的週期',
                    status: 'done', mode: 'merge', locked: false, remaining: 0),
              ], checklists: [
                _c('c1', 'pending'),
              ]),
              api: api));
      await tester.tap(find.text('移到其他週期'));
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('release-defer-o2')), findsOneWidget);
      expect(find.byKey(const ValueKey('release-defer-o3')), findsNothing);
      expect(find.byKey(const ValueKey('release-defer-o1')), findsNothing);
      await tester.tap(find.byKey(const ValueKey('release-defer-o2')));
      await tester.pumpAndSettle();
      await tester.tap(find.widgetWithText(FilledButton, '移到其他週期'));
      await tester.pumpAndSettle();
      expect(api.calls, ['defer:c1:o2']);
    });
  });

  group('完成與打回', () {
    testWidgets('已上過版、還有階段：結束週期停用並說還剩幾個', (tester) async {
      await _pump(tester, _app(_snap()));
      expect(_enabled(tester, '結束週期'), isFalse);
      expect(find.text('還有 2 個階段待處理'), findsOneWidget);
    });

    testWidgets('已上過版、階段都處理完：結束週期可按（最近一筆失敗也放行）', (tester) async {
      await _pump(
          tester,
          _app(_snap(objectives: [
            _o('o1', '週期',
                remaining: 0, release: {'run_id': 'r', 'status': 'failed'}),
          ])));
      expect(_enabled(tester, '結束週期'), isTrue);
      expect(find.text('還有 0 個階段待處理'), findsNothing);
    });

    testWidgets('🔴 已鎖定：沒有「打回」，提示改講不能打回', (tester) async {
      await _pump(tester, _app(_snap()));
      expect(find.text('打回'), findsNothing);
      expect(find.text('週期已上板，無法打回'), findsOneWidget);
    });

    testWidgets('沒鎖定：「打回」照舊在', (tester) async {
      await _pump(
          tester,
          _app(_snap(objectives: [
            _o('o1', '週期', mode: 'merge', locked: false, remaining: 0),
          ])));
      expect(find.text('打回'), findsOneWidget);
    });
  });

  group('字級', () {
    // 更窄時週期抬頭那排按鈕（既有的 Row，沒有換行）在最大字級本來就會溢出，
    // 與這次新增的標籤、出口無關，所以只測到 900
    for (final width in [1400.0, 900.0]) {
      testWidgets('每一檔字級（寬 $width）：標籤與出口不溢出', (tester) async {
        for (final pref in FontScalePref.values) {
          await _pump(
              tester,
              _app(
                  _snap(checklists: [
                    _c('c1', 'pending'),
                    _c('c4', 'skipped',
                        reason: '這是一段不算短的理由，字級放大的時候一定要能換行而不是溢出畫面外面去'),
                  ]),
                  scale: pref),
              width: width);
          expect(tester.takeException(), isNull, reason: '$pref');
        }
      });
    }
  });
}
