import 'dart:convert';

import 'package:chatroom_app/api/rooms_api.dart';
import 'package:chatroom_app/app.dart';
import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/core/platform/app_platform.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/agent_run.dart';
import 'package:chatroom_app/models/board.dart';
import 'package:chatroom_app/models/room.dart';
import 'package:chatroom_app/screens/board/board_screen.dart';
import 'package:chatroom_app/screens/board/board_task_drawer.dart';
import 'package:chatroom_app/screens/boards/board_list_screen.dart';
import 'package:chatroom_app/screens/chat/chat_screen.dart';
import 'package:chatroom_app/screens/ops/composer_queue.dart';
import 'package:chatroom_app/screens/rooms/room_list_screen.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/board_providers.dart';
import 'package:chatroom_app/state/highlighted_members_provider.dart';
import 'package:chatroom_app/state/host_kit_providers.dart';
import 'package:chatroom_app/state/kit_installer.dart';
import 'package:chatroom_app/state/mcp_kit_providers.dart';
import 'package:chatroom_app/state/messages_providers.dart';
import 'package:chatroom_app/state/rooms_providers.dart';
import 'package:chatroom_app/state/runner_kit_providers.dart';
import 'package:chatroom_app/state/runs_providers.dart';
import 'package:chatroom_app/widgets/empty_error_states.dart';
import 'package:chatroom_app/widgets/mention_field.dart';
import 'package:chatroom_app/ws/realtime_service.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:go_router/go_router.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'helpers/l10n.dart';
import 'helpers/layout_errors.dart';

/// 手機直式的整條動線：掛整個路由，一路點過去再用系統返回走回來。

const _roomName = '冒煙測試房';
const _boardName = '冒煙測試板';

/// 聊天畫面在 initState 寫這個 provider，整路由掛載時會撞到 debug 斷言
/// （見 mobile_shell_test）。
class _NoHighlightLoad extends HighlightedMembers {
  @override
  void ensureLoaded(String roomId) {}
}

class _Stub implements HttpClientAdapter {
  @override
  Future<ResponseBody> fetch(
      RequestOptions options, Stream<Uint8List>? _, Future<void>? _) async {
    return ResponseBody.fromString(jsonEncode(<String, Object>{}), 200,
        headers: {
          Headers.contentTypeHeader: [Headers.jsonContentType],
        });
  }

  @override
  void close({bool force = false}) {}
}

final _room = Room.fromJson(const {'id': 'r1', 'name': _roomName});

BoardSnapshot _snap() => const BoardSnapshot().merge(BoardDelta.fromJson(const {
      'board_seq': 1,
      'full': true,
      'board_id': 'b1',
      'name': _boardName,
      'my_role': 'owner',
      'objectives': [
        {'id': 'o1', 'title': '週期', 'status': 'active'},
      ],
      'checklists': [
        {'id': 'c1', 'objective_id': 'o1', 'title': '階段', 'status': 'open'},
      ],
      'tasks': [
        {'id': 't1', 'checklist_id': 'c1', 'title': '冒煙卡片', 'status': 'todo'},
      ],
    }));

/// 畫面上可能有轉圈與週期計時器，不用 pumpAndSettle。
Future<void> _settle(WidgetTester tester) async {
  for (var i = 0; i < 8; i++) {
    await tester.pump(const Duration(milliseconds: 100));
  }
}

String _path(GoRouter router) =>
    router.routerDelegate.currentConfiguration.last.matchedLocation;

void main() {
  testWidgets('360x740：首頁、進房、開鍵盤、返回、看板分頁、任務抽屜、兩段返回',
      (tester) async {
    const bars = FakeViewPadding(top: 32, bottom: 48);
    tester.view.physicalSize = const Size(360, 740);
    tester.view.devicePixelRatio = 1;
    tester.view.padding = bars;
    tester.view.viewPadding = bars;
    addTearDown(tester.view.reset);
    SharedPreferences.setMockInitialValues(
        {'chatroom.server_url': 'http://test'});
    final settings = SettingsRepository(await SharedPreferences.getInstance());
    final router = buildRouter(() => true);
    addTearDown(router.dispose);

    await tester.pumpWidget(ProviderScope(
      retry: (_, _) => null,
      overrides: [
        settingsRepoProvider.overrideWithValue(settings),
        initialConfigProvider.overrideWithValue(const AppConfig(
          serverUrl: 'http://test',
          token: 't',
          themeMode: ThemeModePref.dark,
          preferredName: '',
          deviceKey: 'human-test',
        )),
        dioProvider.overrideWithValue(Dio(BaseOptions(baseUrl: 'http://test'))
          ..httpClientAdapter = _Stub()),
        highlightedMembersProvider.overrideWith(_NoHighlightLoad.new),
        connectionStatusProvider
            .overrideWith((ref) => Stream.value(const Disconnected())),
        appPlatformProvider.overrideWithValue(null),
        kitInstallSupportedProvider.overrideWithValue(true),
        hostKitProvider.overrideWith((ref) async => null),
        mcpKitProvider.overrideWith((ref) async => null),
        runnerKitProvider.overrideWith((ref) async => null),
        roomListProvider.overrideWith(
            (ref, status) async => RoomListResult(rooms: [_room])),
        roomDetailProvider('r1').overrideWith(
            (ref) async => RoomDetail(room: _room, participants: const [])),
        identityProvider('r1').overrideWith(
            (ref) async => (participantId: 'h1', displayName: '人類')),
        boardLibraryProvider.overrideWith((ref, view) async =>
            const BoardListResult(
                boards: [BoardSummary(id: 'b1', name: _boardName)])),
        boardByIdProvider('b1').overrideWith((ref) async => _snap()),
      ],
      child: MaterialApp.router(
        routerConfig: router,
        locale: kTestLocale,
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: kTestSupportedLocales,
        theme: buildUepTheme(Brightness.dark),
      ),
    ));
    await _settle(tester);

    void check(String step, String path) {
      expect(tester.takeException(), isNull, reason: step);
      expect(_path(router), path, reason: step);
    }

    Future<void> back() async {
      await tester.binding.handlePopRoute();
      await _settle(tester);
    }

    check('首頁', '/rooms');
    expect(find.byType(RoomListPane), findsOneWidget);

    await tester.tap(find.text(_roomName));
    await _settle(tester);
    check('進房', '/rooms/r1');
    expect(find.byType(ChatScreen), findsOneWidget);

    final input = find.descendant(
        of: find.byType(MessageComposer), matching: find.byType(TextField));
    await tester.tap(input);
    // 鍵盤蓋住手勢列：padding 的下緣歸零，viewPadding 不變
    tester.view.viewInsets = const FakeViewPadding(bottom: 300);
    tester.view.padding = const FakeViewPadding(top: 32);
    await _settle(tester);
    check('開鍵盤', '/rooms/r1');
    expect(tester.getRect(input).bottom, lessThanOrEqualTo(740 - 300));

    tester.view.viewInsets = FakeViewPadding.zero;
    tester.view.padding = bars;
    await _settle(tester);
    check('收鍵盤', '/rooms/r1');

    await back();
    check('返回首頁', '/rooms');

    await tester.tap(find.text('任務板'));
    await _settle(tester);
    check('看板分頁', '/rooms');
    expect(find.byType(BoardListPane), findsOneWidget);

    await tester.tap(find.text(_boardName));
    await _settle(tester);
    check('進看板', '/boards/b1');
    expect(find.byType(BoardScreen), findsOneWidget);

    await tester.tap(find.text('冒煙卡片'));
    await _settle(tester);
    check('開任務抽屜', '/boards/b1');
    expect(find.byType(BoardTaskDrawer), findsOneWidget);

    await back();
    check('返回關抽屜', '/boards/b1');
    expect(find.byType(BoardTaskDrawer), findsNothing);

    await back();
    check('返回首頁（看板分頁）', '/rooms');
    expect(find.byType(BoardListPane), findsOneWidget);

    // 收掉整棵樹，讓掛在 provider 上的 timer 結束
    await tester.pumpWidget(const SizedBox.shrink());
    await tester.pump(const Duration(seconds: 40));
  });

  for (final width in [360.0, 320.0]) {
    for (final scale in [1.0, 1.3]) {
      for (final locale in const [Locale('zh', 'TW'), Locale('en')]) {
        testWidgets('ops 空房：佇列展開加鍵盤不溢位（$width／$scale／$locale）',
            (tester) async {
          await _queueWithKeyboard(tester, width, scale, locale);
        });
      }
    }
  }
}

Future<void> _queueWithKeyboard(
    WidgetTester tester, double width, double scale, Locale locale) async {
  tester.view.physicalSize = Size(width, 740);
  tester.view.devicePixelRatio = 1;
  // 狀態列與手勢列照真機給，少了它可用高度會寬鬆三十幾 px
  const bars = FakeViewPadding(top: 32, bottom: 48);
  tester.view.padding = bars;
  tester.view.viewPadding = bars;
  addTearDown(tester.view.reset);
  SharedPreferences.setMockInitialValues({'chatroom.server_url': 'http://test'});
  final settings = SettingsRepository(await SharedPreferences.getInstance());
  final router = buildRouter(() => true);
  addTearDown(router.dispose);
  final opsRoom = Room.fromJson(
      const {'id': 'r1', 'name': _roomName, 'kind': 'ops'});

  final errors = await collectLayoutErrors(() async {
    await tester.pumpWidget(ProviderScope(
      retry: (_, _) => null,
      overrides: [
        settingsRepoProvider.overrideWithValue(settings),
        initialConfigProvider.overrideWithValue(const AppConfig(
          serverUrl: 'http://test',
          token: 't',
          themeMode: ThemeModePref.dark,
          preferredName: '',
          deviceKey: 'human-test',
        )),
        dioProvider.overrideWithValue(Dio(BaseOptions(baseUrl: 'http://test'))
          ..httpClientAdapter = _Stub()),
        highlightedMembersProvider.overrideWith(_NoHighlightLoad.new),
        connectionStatusProvider
            .overrideWith((ref) => Stream.value(const Disconnected())),
        appPlatformProvider.overrideWithValue(null),
        kitInstallSupportedProvider.overrideWithValue(true),
        hostKitProvider.overrideWith((ref) async => null),
        mcpKitProvider.overrideWith((ref) async => null),
        runnerKitProvider.overrideWith((ref) async => null),
        roomListProvider.overrideWith(
            (ref, status) async => RoomListResult(rooms: [opsRoom])),
        roomDetailProvider('r1').overrideWith(
            (ref) async => RoomDetail(room: opsRoom, participants: const [])),
        identityProvider('r1').overrideWith(
            (ref) async => (participantId: 'h1', displayName: '人類')),
        roomRunnerBoardProvider.overrideWith((ref, roomId) async =>
            RoomRunnerBoard(roomId: roomId, activeRuns: [
              for (var i = 0; i < 4; i++)
                AgentRun.fromJson({
                  'id': 'r$i',
                  'room_id': roomId,
                  'kind': 'ticket',
                  'ref': 'r$i',
                  'status': 'running',
                  'stage_title': '階段標題' * 10,
                }),
            ])),
      ],
      child: MaterialApp.router(
        routerConfig: router,
        locale: locale,
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: const [Locale('zh', 'TW'), Locale('en')],
        theme: buildUepTheme(Brightness.dark),
        builder: (context, child) => MediaQuery(
            data: MediaQuery.of(context)
                .copyWith(textScaler: TextScaler.linear(scale)),
            child: child!),
      ),
    ));
    router.go('/rooms/r1');
    await _settle(tester);
    await tester.tap(find.byKey(const ValueKey('composer-queue-toggle')));
    await _settle(tester);
    tester.view.viewInsets = const FakeViewPadding(bottom: 300);
    tester.view.padding = const FakeViewPadding(top: 32);
    await _settle(tester);
  });

  expect(find.byType(EmptyState), findsOneWidget);
  expect(find.byType(ComposerQueuePanel), findsOneWidget);
  expect(errors, isEmpty);
  final input = find.descendant(
      of: find.byType(MessageComposer), matching: find.byType(TextField));
  expect(tester.getRect(input).bottom, lessThanOrEqualTo(440));

  await tester.pumpWidget(const SizedBox.shrink());
  await tester.pump(const Duration(seconds: 40));
}
