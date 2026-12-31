import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:chatroom_app/api/rooms_api.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/agent_run.dart';
import 'package:chatroom_app/screens/ops/ops_dashboard_screen.dart';
import 'package:chatroom_app/screens/ops/ops_dashboard_view.dart';
import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/rooms_providers.dart';
import 'package:chatroom_app/state/runs_providers.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../helpers/app_config.dart';
import '../helpers/l10n.dart';

/// 手機直式下的執行儀表板：長分支名、長 key、長階段標題不溢位。

class _Stub implements HttpClientAdapter {
  @override
  Future<ResponseBody> fetch(
      RequestOptions options, Stream<Uint8List>? _, Future<void>? _) async {
    return ResponseBody.fromString(jsonEncode(<Object>[]), 200, headers: {
      Headers.contentTypeHeader: [Headers.jsonContentType],
    });
  }

  @override
  void close({bool force = false}) {}
}

const _longKey = 'very-long-organisation-name/extremely-long-repository-name';
const _longBranch = 'feature/v1.3.2-android-mobile-layout-with-a-very-long-name';

AgentRunner _runner() => AgentRunner.fromJson({
      'id': 'runner-1',
      'host': 'DESKTOP-WITH-A-VERY-LONG-HOSTNAME',
      'label': 'main-runner-label',
      'status': 'online',
      'max_parallel': 3,
      'running_count': 1,
      'projects': [_longKey],
      'dashboard': {
        'generated_at': '2026-09-16T01:05:00+00:00',
        'repos': {
          _longKey: {
            'path': 'C:/x/y',
            'branch': _longBranch,
            'dirty': true,
            'unpushed_count': 2,
            'unpushed': [
              for (var i = 0; i < 2; i++)
                {
                  'sha': 'abcdef012345$i',
                  'title': '很長的提交標題' * 8,
                  'at': '2026-09-16T00:00:00+00:00',
                },
            ],
            'pushable': true,
          },
        },
      },
      'last_seen_at': '2026-09-16T01:05:00+00:00',
    });

AgentRun _run(String id, String status) => AgentRun.fromJson({
      'id': id,
      'room_id': 'room-1',
      'kind': 'ticket',
      'ref': 'a-very-long-reference-$id',
      'status': status,
      'stage_title': '非常長的階段標題' * 10,
      'requester_kind': 'agent',
      'requester_name': '名字很長的 Supervisor' * 3,
      'requested_by_name': '名字很長的人類' * 3,
      'runner_id': 'runner-1',
      'priority': 3,
      'created_at': '2026-09-16T01:00:00+00:00',
      'started_at': status == 'running' ? '2026-09-16T01:00:09+00:00' : null,
    });

void main() {
  Future<void> pump(WidgetTester tester, double width, Widget child) async {
    // 高度給足：ListView 只建看得到的項目，要量的卡片得建得出來
    tester.view.physicalSize = Size(width, 2400);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(MaterialApp(
      localizationsDelegates: kTestLocalizationsDelegates,
      supportedLocales: kTestSupportedLocales,
      theme: buildUepTheme(Brightness.dark),
      home: Scaffold(body: child),
    ));
    await tester.pumpAndSettle();
  }

  for (final width in [360.0, 412.0]) {
    testWidgets('寬 $width：長內容不溢位，請收尾與取消點得到', (tester) async {
      final stopped = <String>[];
      final cancelled = <String>[];
      await pump(
        tester,
        width,
        OpsDashboardView(
          board: RoomRunnerBoard(
            roomId: 'room-1',
            runners: [_runner()],
            activeRuns: [_run('r1', 'running'), _run('q1', 'queued')],
          ),
          workspaceKey: _longKey,
          onCommand: (_, _) {},
          onPush: (_, _) {},
          onCancel: (r) => cancelled.add(r.id),
          onSoftStop: (r) => stopped.add(r.id),
        ),
      );
      expect(tester.takeException(), isNull);
      await tester.tap(find.text('請收尾'));
      await tester.tap(find.text('取消').first);
      expect(stopped, ['r1']);
      expect(cancelled, ['r1']);
    });

    testWidgets('寬 $width：工作區下拉的長 key 不溢位，綁定鈕點得到', (tester) async {
      await pump(
        tester,
        width,
        OpsDashboardView(
          board: RoomRunnerBoard(
            roomId: 'room-1',
            workspaceCandidates: const [_longKey],
          ),
          youAreAdmin: true,
          onBindWorkspace: (_) {},
        ),
      );
      expect(tester.takeException(), isNull);
      await tester.tap(find.text('綁定'));
      await tester.pumpAndSettle();
      expect(find.byType(AlertDialog), findsOneWidget);
    });
  }

  for (final width in [360.0, 1200.0]) {
    testWidgets('寬 $width：面板頂列的「每 10 秒更新」只在寬版出現', (tester) async {
      tester.view.physicalSize = Size(width, 740);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);
      SharedPreferences.setMockInitialValues({});
      final settings =
          SettingsRepository(await SharedPreferences.getInstance());
      await tester.pumpWidget(ProviderScope(
        retry: (_, _) => null,
        overrides: [
          settingsRepoProvider.overrideWithValue(settings),
          dioProvider.overrideWithValue(Dio()..httpClientAdapter = _Stub()),
          initialConfigProvider.overrideWithValue(kTestInitialConfig),
          roomDetailProvider('room-1')
              .overrideWith((ref) => Completer<RoomDetail>().future),
          roomRunnerBoardProvider.overrideWith(
              (ref, roomId) async => RoomRunnerBoard(roomId: roomId)),
          finishedRunsProvider.overrideWith((ref, roomId) async => const []),
        ],
        child: MaterialApp(
          localizationsDelegates: kTestLocalizationsDelegates,
          supportedLocales: kTestSupportedLocales,
          theme: buildUepTheme(Brightness.dark),
          home: const OpsDashboardScreen(roomId: 'room-1'),
        ),
      ));
      await tester.pump();
      await tester.pump();
      expect(tester.takeException(), isNull);
      expect(find.text('每 10 秒更新'),
          width < 520 ? findsNothing : findsOneWidget);
      expect(tester.getRect(find.byIcon(Icons.refresh)).right,
          lessThanOrEqualTo(width));
      // 收掉整棵樹，讓掛在 provider 上的 timer 結束
      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pump(const Duration(seconds: 40));
    });
  }
}
