import 'dart:convert';

import 'package:chatroom_app/app.dart';
import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/screens/boards/board_list_screen.dart';
import 'package:chatroom_app/screens/rooms/room_list_screen.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/highlighted_members_provider.dart';
import 'package:chatroom_app/state/host_kit_providers.dart';
import 'package:chatroom_app/state/kit_installer.dart';
import 'package:chatroom_app/state/mcp_kit_providers.dart';
import 'package:chatroom_app/state/runner_kit_providers.dart';
import 'package:chatroom_app/widgets/connection_pill.dart';
import 'package:chatroom_app/ws/realtime_service.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:go_router/go_router.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'helpers/l10n.dart';

/// 手機直式下的殼層與導覽：安全區、頂欄、看板入口、系統返回。
/// 聊天畫面在 initState 寫這個 provider，整路由掛載時會撞到 debug 斷言；
/// 與本檔要驗的事無關，換成不寫的版本。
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

/// 頂欄的說明鈕（版本橫幅也用同一個圖示，以大小區分）。
final _helpButton = find.byWidgetPredicate(
    (w) => w is Icon && w.icon == Icons.help_outline && w.size == 14);

const _phones = [Size(360, 740), Size(412, 915)];

/// 掛整個路由（不經啟動 Loading，它會擋住點擊）。
Future<GoRouter> _boot(
  WidgetTester tester,
  Size size, {
  RealtimeStatus status = const Disconnected(),
  double textScale = 1,
  FakeViewPadding? padding,
}) async {
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1;
  if (padding != null) {
    tester.view.padding = padding;
    tester.view.viewPadding = padding;
  }
  addTearDown(tester.view.reset);
  // 要有存過的 server 位址，否則會彈「設定不完整」對話框，吃掉第一次返回
  SharedPreferences.setMockInitialValues(
      {'chatroom.server_url': 'http://test'});
  final settings = SettingsRepository(await SharedPreferences.getInstance());
  final router = buildRouter(() => true);
  addTearDown(router.dispose);
  await tester.pumpWidget(ProviderScope(
    overrides: [
      settingsRepoProvider.overrideWithValue(settings),
      initialConfigProvider.overrideWithValue(const AppConfig(
        serverUrl: 'http://very-long-hub-host-name.example.internal:8787',
        token: 't',
        themeMode: ThemeModePref.dark,
        preferredName: '',
        deviceKey: 'human-test',
      )),
      dioProvider.overrideWithValue(
          Dio(BaseOptions(baseUrl: 'http://test'))..httpClientAdapter = _Stub()),
      highlightedMembersProvider.overrideWith(_NoHighlightLoad.new),
      connectionStatusProvider.overrideWith((ref) => Stream.value(status)),
      // 主機控制台按鈕出現＝頂欄最擠的情況
      kitInstallSupportedProvider.overrideWithValue(true),
      hostKitProvider.overrideWith((ref) async => null),
      mcpKitProvider.overrideWith((ref) async => null),
      runnerKitProvider.overrideWith((ref) async => null),
    ],
    child: MaterialApp.router(
      routerConfig: router,
      locale: kTestLocale,
      localizationsDelegates: kTestLocalizationsDelegates,
      supportedLocales: kTestSupportedLocales,
      theme: buildUepTheme(Brightness.dark),
      builder: (context, child) => MediaQuery(
        data: MediaQuery.of(context)
            .copyWith(textScaler: TextScaler.linear(textScale)),
        child: child!,
      ),
    ),
  ));
  await _settle(tester);
  return router;
}

/// 畫面上可能有轉圈與週期計時器，不用 pumpAndSettle。
Future<void> _settle(WidgetTester tester) async {
  for (var i = 0; i < 8; i++) {
    await tester.pump(const Duration(milliseconds: 100));
  }
}

/// 收掉整棵樹，讓掛在 provider 上的 timer 結束。
Future<void> _close(WidgetTester tester) async {
  await tester.pumpWidget(const SizedBox.shrink());
  await tester.pump(const Duration(seconds: 40));
}

String _path(GoRouter router) =>
    router.routerDelegate.currentConfiguration.last.matchedLocation;

Future<void> _back(WidgetTester tester) async {
  await tester.binding.handlePopRoute();
  await _settle(tester);
}

void main() {
  group('系統返回', () {
    for (final from in ['/boards/b1', '/notices']) {
      testWidgets('窄版 $from 返回回到 /rooms，不退出 App', (tester) async {
        final router = await _boot(tester, _phones.first);
        router.go(from);
        await _settle(tester);
        expect(_path(router), from);

        await _back(tester);
        expect(_path(router), '/rooms');
        await _close(tester);
      });
    }

    testWidgets('帶 query 的看板網址（通知點進來）也回到 /rooms', (tester) async {
      final router = await _boot(tester, _phones.first);
      router.go('/boards/b1?task=t1');
      await _settle(tester);

      await _back(tester);
      expect(_path(router), '/rooms');
      await _close(tester);
    });

    testWidgets('預測式返回：看板與通知頁宣告由 App 接手，回首頁後交還系統',
        (tester) async {
      final handles = <Object?>[];
      tester.binding.defaultBinaryMessenger
          .setMockMethodCallHandler(SystemChannels.platform, (call) async {
        if (call.method == 'SystemNavigator.setFrameworkHandlesBack') {
          handles.add(call.arguments);
        }
        return null;
      });
      addTearDown(() => tester.binding.defaultBinaryMessenger
          .setMockMethodCallHandler(SystemChannels.platform, null));
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      final router = await _boot(tester, _phones.first);
      for (final from in ['/boards/b1', '/notices']) {
        router.go(from);
        await _settle(tester);
        expect(handles.last, isTrue, reason: from);
        router.go('/rooms');
        await _settle(tester);
        expect(handles.last, isFalse, reason: '$from 回首頁');
      }
      await _close(tester);
    });

    testWidgets('看板子頁照常退回看板，再返回才到 /rooms', (tester) async {
      final router = await _boot(tester, _phones.first);
      router.go('/boards/b1/settings');
      await _settle(tester);

      await _back(tester);
      expect(_path(router), '/boards/b1');
      await _back(tester);
      expect(_path(router), '/rooms');
      await _close(tester);
    });

    testWidgets('寬版不攔返回', (tester) async {
      final router = await _boot(tester, const Size(1280, 800));
      router.go('/notices');
      await _settle(tester);

      await _back(tester);
      expect(_path(router), '/notices');
      await _close(tester);
    });

    testWidgets('通知頁窄版有畫面內返回鈕，寬版沒有', (tester) async {
      final router = await _boot(tester, _phones.first);
      router.go('/notices');
      await _settle(tester);
      await tester.tap(find.byKey(const Key('notificationsBack')));
      await _settle(tester);
      expect(_path(router), '/rooms');

      tester.view.physicalSize = const Size(1280, 800);
      router.go('/notices');
      await _settle(tester);
      expect(find.byKey(const Key('notificationsBack')), findsNothing);
      await _close(tester);
    });
  });

  group('看板列表入口', () {
    testWidgets('手機首頁可切到看板分頁，從看板返回仍停在看板分頁', (tester) async {
      final router = await _boot(tester, _phones.first);
      expect(find.byType(BoardListPane), findsNothing);
      await tester.tap(find.text('任務板'));
      await _settle(tester);
      expect(find.byType(BoardListPane), findsOneWidget);

      router.go('/boards/b1');
      await _settle(tester);
      await _back(tester);
      expect(find.byType(BoardListPane), findsOneWidget);
      await _close(tester);
    });

    testWidgets('直接導到看板（例如從通知）返回時停在看板分頁', (tester) async {
      final router = await _boot(tester, _phones.first);
      router.go('/boards/b1');
      await _settle(tester);
      await _back(tester);
      expect(find.byType(BoardListPane), findsOneWidget);

      // 進聊天室再退出，回到聊天室分頁
      router.go('/rooms/r1');
      await _settle(tester);
      expect(tester.takeException(), isNull);
      router.go('/rooms');
      await _settle(tester);
      expect(find.byType(RoomListPane), findsOneWidget);
      await _close(tester);
    });
  });

  testWidgets('寬版左欄分頁跟著導覽走，房軸看板停在聊天室分頁', (tester) async {
    final router = await _boot(tester, const Size(1280, 800));
    router.go('/boards/b1');
    await _settle(tester);
    expect(find.byType(BoardListPane), findsOneWidget);

    router.go('/rooms/r1/board');
    await _settle(tester);
    expect(tester.takeException(), isNull);
    expect(find.byType(RoomListPane), findsOneWidget);
    await _close(tester);
  });

  group('頂欄', () {
    final statuses = <String, RealtimeStatus>{
      '已連線': Connected(),
      '同步中': const Syncing(),
      '連線中': const Connecting(),
      '重連中': Reconnecting(attempt: 1, delay: const Duration(seconds: 999)),
      '離線': const Disconnected(),
      '金鑰無效': const Disconnected(reason: 'token'),
    };

    for (final size in _phones) {
      for (final entry in statuses.entries) {
        testWidgets('${size.width.toInt()} 寬、${entry.key}、特大字級不溢位',
            (tester) async {
          final router = await _boot(tester, size,
              status: entry.value, textScale: fontScaleFactor(FontScalePref.values.last));
          expect(tester.takeException(), isNull);
          expect(find.text('CHATROOM'), findsNothing);
          final help = _helpButton;
          expect(tester.getRect(help).right, lessThanOrEqualTo(size.width));
          await tester.tap(help);
          await _settle(tester);
          expect(_path(router), '/help/main');
          await _close(tester);
        });
      }
    }

    testWidgets('桌面保留字樣、host，按鈕靠右', (tester) async {
      await _boot(tester, const Size(1280, 800), status: Connected());
      expect(find.text('CHATROOM'), findsOneWidget);
      expect(
          find.textContaining('VERY-LONG-HUB-HOST-NAME'), findsOneWidget);
      // 頂欄右側 padding 18 + 按鈕框 28，圖示 14 置中
      expect(tester.getRect(_helpButton).right,
          closeTo(1280 - 18 - 7, 1.5));
      // pill 緊鄰按鈕群，沒有被 flex 平分留空
      final pill = tester.getRect(find.byType(ConnectionPill));
      final theme = tester.getRect(find.byIcon(Icons.dark_mode_outlined));
      expect(theme.left - pill.right, closeTo(12 + 7, 1.5));
      await _close(tester);
    });
  });

  group('安全區', () {
    const pad = FakeViewPadding(top: 32, bottom: 48);

    testWidgets('頂欄不壓狀態列、內容不壓手勢列、殼內 AppBar 不重複留白', (tester) async {
      final router = await _boot(tester, _phones.first, padding: pad);
      expect(tester.getRect(_helpButton).top,
          greaterThanOrEqualTo(32));
      expect(tester.getRect(find.byType(RoomListPane)).bottom,
          lessThanOrEqualTo(740 - 48));
      expect(
          find.byWidgetPredicate((w) =>
              w is AnnotatedRegion<SystemUiOverlayStyle> &&
              w.value.statusBarIconBrightness == Brightness.light),
          findsOneWidget);

      router.go('/notices');
      await _settle(tester);
      expect(tester.getSize(find.byType(AppBar)).height, kToolbarHeight);
      await _close(tester);
    });

    for (final path in ['/settings', '/help/main', '/host']) {
      testWidgets('根層頁 $path 底部避開手勢列', (tester) async {
        final router = await _boot(tester, _phones.first, padding: pad);
        router.go(path);
        await _settle(tester);
        final scaffold = find.byType(Scaffold).last;
        expect(tester.getRect(scaffold).bottom, lessThanOrEqualTo(740 - 48));
        // 狀態列仍由 AppBar 自己處理
        expect(tester.getRect(scaffold).top, 0);
        await _close(tester);
      });
    }
  });
}
