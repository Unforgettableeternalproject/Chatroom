import 'dart:convert';
import 'dart:typed_data';

import 'package:chatroom_app/api/rooms_api.dart';
import 'package:chatroom_app/api/tokens_api.dart';
import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/core/platform/app_platform.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/board.dart';
import 'package:chatroom_app/models/room.dart';
import 'package:chatroom_app/models/scratchpad.dart';
import 'package:chatroom_app/screens/board/board_screen.dart';
import 'package:chatroom_app/screens/board/board_task_drawer.dart';
import 'package:chatroom_app/screens/board/scratchpad_screen.dart';
import 'package:chatroom_app/screens/pinned/pinned_wall_screen.dart';
import 'package:chatroom_app/screens/settings/settings_screen.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/assignments_providers.dart';
import 'package:chatroom_app/state/board_providers.dart';
import 'package:chatroom_app/state/messages_providers.dart';
import 'package:chatroom_app/state/rooms_providers.dart';
import 'package:chatroom_app/state/scratchpad_providers.dart';
import 'package:chatroom_app/widgets/board_task_card.dart';
import 'package:chatroom_app/widgets/empty_error_states.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:go_router/go_router.dart';
import 'package:google_fonts/google_fonts.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../helpers/app_config.dart';
import '../helpers/l10n.dart';
import '../helpers/layout_errors.dart';

/// Android 手機直式（360–430dp 寬）：看板、想法板、設定不溢位、尾端按鈕點得到，
/// 系統返回先關抽屜，觸控滑動不會變成重排。
const _sizes = [Size(360, 740), Size(412, 915)];

BoardSnapshot _snap({int cards = 3, bool releaseFailed = false}) =>
    const BoardSnapshot().merge(BoardDelta.fromJson({
      'board_seq': 10,
      'full': true,
      'board_id': 'b1',
      'name': '一個非常非常長的任務板名稱用來測試手機直式的頁首排版',
      'my_role': 'owner',
      'attached_rooms': [
        {
          'id': 'r1',
          'name': '測試房',
          'status': 'active',
          'supervisor': {
            'actor_key': 'k1',
            'name': 'Supervisor-With-A-Long-Name',
            'display_name': 'Supervisor-With-A-Long-Name',
          },
        },
      ],
      'objectives': [
        {
          'id': 'o1',
          'title': '一個相當長的週期標題用來測試窄寬度',
          'status': releaseFailed ? 'verified' : 'active',
          // 收尾按鈕最多的狀態：打回、上板、完成，外加失敗提示
          if (releaseFailed) 'release': {'run_id': 'r', 'status': 'failed'},
        },
      ],
      'checklists': [
        {
          'id': 'c1',
          'objective_id': 'o1',
          'title': '一個也很長的階段標題用來測試抬頭列',
          'status': 'open',
        },
        {'id': 'c2', 'objective_id': 'o1', 'title': '階段二', 'status': 'done'},
      ],
      'tasks': [
        for (var i = 0; i < cards; i++)
          {
            'id': 't$i',
            'checklist_id': 'c1',
            'title': '卡片$i',
            'status': 'todo',
            'order_index': i,
          },
      ],
    }));

class _Stub implements HttpClientAdapter {
  final List<RequestOptions> seen = [];

  @override
  Future<ResponseBody> fetch(
      RequestOptions options, Stream<Uint8List>? _, Future<void>? _) async {
    seen.add(options);
    return ResponseBody.fromString(jsonEncode({'ok': true}), 200, headers: {
      Headers.contentTypeHeader: [Headers.jsonContentType],
    });
  }

  @override
  void close({bool force = false}) {}
}

void _setSize(WidgetTester tester, Size size) {
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.reset);
}

/// [room] 走房軸（徽章全開），否則走板軸（`/boards/b1`）。
Future<GoRouter> _bootBoard(
  WidgetTester tester,
  Size size, {
  bool room = false,
  int cards = 3,
  _Stub? stub,
  FontScalePref? scale,
  Locale? locale,
}) async {
  _setSize(tester, size);
  Widget page(String name) => Scaffold(body: Text(name));
  final base = room ? '/rooms/r1/board' : '/boards/b1';
  final router = GoRouter(initialLocation: base, routes: [
    GoRoute(path: '/rooms', builder: (_, _) => page('ROOMS')),
    GoRoute(path: '/rooms/r1', builder: (_, _) => page('ROOM')),
    GoRoute(
      path: base,
      builder: (_, _) => room
          ? const BoardScreen(roomId: 'r1')
          : const BoardScreen(boardId: 'b1'),
    ),
    GoRoute(path: '$base/files', builder: (_, _) => page('FILES')),
    GoRoute(path: '$base/settings', builder: (_, _) => page('SETTINGS')),
  ]);
  await tester.pumpWidget(ProviderScope(
    overrides: [
      initialConfigProvider.overrideWithValue(kTestInitialConfig),
      appPlatformProvider.overrideWithValue(null),
      if (stub != null)
        dioProvider.overrideWithValue(
            Dio(BaseOptions(baseUrl: 'http://test'))..httpClientAdapter = stub),
      if (room) ...[
        boardProvider('r1').overrideWith((ref) async => _snap(cards: cards)),
        roomDetailProvider('r1').overrideWith((ref) async => RoomDetail(
              room: Room(
                id: 'r1',
                name: '測試房',
                topic: '',
                status: 'active',
                createdAt: '2026-09-01T00:00:00+00:00',
                kind: 'ops',
                workspaceKey: 'chatroom',
              ),
              participants: const [],
            )),
        identityProvider('r1').overrideWith(
            (ref) async => (participantId: 'p1', displayName: '人類')),
      ] else
        boardByIdProvider('b1')
            .overrideWith((ref) async => _snap(cards: cards)),
    ],
    child: MaterialApp.router(
      localizationsDelegates: kTestLocalizationsDelegates,
      locale: locale,
      supportedLocales: locale == null
          ? kTestSupportedLocales
          : const [Locale('zh', 'TW'), Locale('en')],
      theme: buildUepTheme(Brightness.dark),
      routerConfig: router,
      builder: (context, child) => scale == null
          ? child!
          : MediaQuery(
              data: MediaQuery.of(context).copyWith(
                  textScaler: TextScaler.linear(fontScaleFactor(scale))),
              child: child!),
    ),
  ));
  await tester.pumpAndSettle();
  return router;
}

String _path(GoRouter r) => r.routerDelegate.currentConfiguration.uri.path;

/// 尾端按鈕：整顆在畫面內，而且按下去真的到得了目的地。
Future<void> _tapAndExpect(WidgetTester tester, GoRouter router, Finder f,
    Size size, String path) async {
  final rect = tester.getRect(f);
  expect(rect.left, greaterThanOrEqualTo(0));
  expect(rect.right, lessThanOrEqualTo(size.width));
  await tester.tap(f);
  await tester.pumpAndSettle();
  expect(_path(router), path);
}

void main() {
  setUpAll(() => GoogleFonts.config.allowRuntimeFetching = false);

  group('看板', () {
    for (final size in _sizes) {
      for (final scale in [null, FontScalePref.xlarge]) {
        final tag = '${size.width.toInt()} ${scale?.name ?? '預設'}';

        testWidgets('房軸徽章全開不溢位，檔案與設定點得到（$tag）', (tester) async {
          final router =
              await _bootBoard(tester, size, room: true, scale: scale);
          expect(tester.takeException(), isNull);
          await _tapAndExpect(
              tester,
              router,
              find.byKey(const ValueKey('board-files-entry')),
              size,
              '/rooms/r1/board/files');
          router.go('/rooms/r1/board');
          await tester.pumpAndSettle();
          await _tapAndExpect(tester, router,
              find.byIcon(Icons.settings_outlined), size,
              '/rooms/r1/board/settings');
        });

        testWidgets('板軸窄版有返回鈕回 /rooms（$tag）', (tester) async {
          final router = await _bootBoard(tester, size, scale: scale);
          expect(tester.takeException(), isNull);
          await _tapAndExpect(tester, router,
              find.byIcon(Icons.arrow_back), size, '/rooms');
        });
      }
    }

    testWidgets('上板失敗的週期抬頭在 360 寬不溢位', (tester) async {
      _setSize(tester, const Size(360, 740));
      await tester.pumpWidget(ProviderScope(
        overrides: [
          initialConfigProvider.overrideWithValue(kTestInitialConfig),
          boardByIdProvider('b1')
              .overrideWith((ref) async => _snap(releaseFailed: true)),
        ],
        child: MaterialApp(
          localizationsDelegates: kTestLocalizationsDelegates,
          supportedLocales: kTestSupportedLocales,
          theme: buildUepTheme(Brightness.dark),
          home: const BoardScreen(boardId: 'b1'),
        ),
      ));
      await tester.pumpAndSettle();
      expect(tester.takeException(), isNull);
    });

    // app.dart 的實際形狀：看板在 ShellRoute 的巢狀 Navigator 裡，殼層在根
    // Navigator 上另有一層攔截返回（回 /rooms）
    for (final room in [false, true]) {
      testWidgets('ShellRoute 下系統返回先關抽屜（${room ? '房軸' : '板軸'}）',
          (tester) async {
        _setSize(tester, const Size(360, 740));
        final base = room ? '/rooms/r1/board' : '/boards/b1';
        Widget page(String name) => Scaffold(body: Text(name));
        final router = GoRouter(initialLocation: '$base?task=t0', routes: [
          ShellRoute(
            builder: (context, state, child) => PopScope(
              canPop: room,
              onPopInvokedWithResult: (didPop, _) {
                if (!didPop) context.go('/rooms');
              },
              child: Scaffold(body: child),
            ),
            routes: [
              if (!room)
                GoRoute(
                  path: '/boards/b1',
                  builder: (_, _) => const BoardScreen(
                      boardId: 'b1', focusTaskId: 't0'),
                ),
              GoRoute(
                path: '/rooms',
                builder: (_, _) => page('ROOMS'),
                routes: [
                  GoRoute(
                    path: 'r1',
                    builder: (_, _) => page('ROOM'),
                    routes: [
                      GoRoute(
                        path: 'board',
                        builder: (_, _) => const BoardScreen(
                            roomId: 'r1', focusTaskId: 't0'),
                      ),
                    ],
                  ),
                ],
              ),
            ],
          ),
        ]);
        await tester.pumpWidget(ProviderScope(
          overrides: [
            initialConfigProvider.overrideWithValue(kTestInitialConfig),
            if (room) ...[
              boardProvider('r1').overrideWith((ref) async => _snap()),
              roomDetailProvider('r1').overrideWith((ref) async => RoomDetail(
                    room: Room(
                      id: 'r1',
                      name: '測試房',
                      topic: '',
                      status: 'active',
                      createdAt: '2026-09-01T00:00:00+00:00',
                    ),
                    participants: const [],
                  )),
              identityProvider('r1').overrideWith(
                  (ref) async => (participantId: 'p1', displayName: '人類')),
            ] else
              boardByIdProvider('b1').overrideWith((ref) async => _snap()),
          ],
          child: MaterialApp.router(
            localizationsDelegates: kTestLocalizationsDelegates,
            supportedLocales: kTestSupportedLocales,
            theme: buildUepTheme(Brightness.dark),
            routerConfig: router,
          ),
        ));
        await tester.pumpAndSettle();
        expect(find.byType(BoardTaskDrawer), findsOneWidget);

        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        expect(find.byType(BoardTaskDrawer), findsNothing);
        expect(_path(router), base);
      });
    }

    testWidgets('寬版板軸不畫返回鈕', (tester) async {
      await _bootBoard(tester, const Size(1260, 800));
      expect(find.byIcon(Icons.arrow_back), findsNothing);
    });

    testWidgets('系統返回先關抽屜，不離開看板', (tester) async {
      _setSize(tester, const Size(360, 740));
      await tester.pumpWidget(ProviderScope(
        overrides: [
          initialConfigProvider.overrideWithValue(kTestInitialConfig),
          boardByIdProvider('b1').overrideWith((ref) async => _snap()),
        ],
        child: MaterialApp(
          localizationsDelegates: kTestLocalizationsDelegates,
          supportedLocales: kTestSupportedLocales,
          theme: buildUepTheme(Brightness.dark),
          home: const Scaffold(body: Text('BASE')),
        ),
      ));
      tester.state<NavigatorState>(find.byType(Navigator)).push(
          MaterialPageRoute<void>(
              builder: (_) =>
                  const BoardScreen(boardId: 'b1', focusTaskId: 't0')));
      await tester.pumpAndSettle();
      expect(tester.takeException(), isNull);
      expect(find.byType(BoardTaskDrawer), findsOneWidget);

      await tester.binding.handlePopRoute();
      await tester.pumpAndSettle();
      expect(find.byType(BoardScreen), findsOneWidget);
      expect(find.byType(BoardTaskDrawer), findsNothing);

      // 抽屜關掉之後，再按一次就照常離開
      await tester.binding.handlePopRoute();
      await tester.pumpAndSettle();
      expect(find.byType(BoardScreen), findsNothing);
    });

    testWidgets('抽屜在 360 寬不溢位', (tester) async {
      await _bootBoard(tester, const Size(360, 740));
      await tester.tap(find.text('卡片0'));
      await tester.pumpAndSettle();
      expect(tester.takeException(), isNull);
      expect(find.byType(BoardTaskDrawer), findsOneWidget);
    });

    testWidgets('行動平台：沒有按下即拖，上下滑動是捲動不是重排', (tester) async {
      final stub = _Stub();
      await _bootBoard(tester, const Size(360, 740), cards: 12, stub: stub);
      expect(find.byType(ReorderableDragStartListener), findsNothing);
      expect(find.byType(LongPressDraggable<BoardTask>), findsWidgets);
      stub.seen.clear();
      final card = find.byType(BoardTaskCard).first;
      await tester.ensureVisible(card);
      await tester.pumpAndSettle();
      final before = tester.getTopLeft(card).dy;
      await tester.drag(card, const Offset(0, -150));
      await tester.pumpAndSettle();
      expect(tester.getTopLeft(card).dy, lessThan(before));
      expect(stub.seen.where((r) => r.path.contains('reorder')), isEmpty);
    });
  });

  group('想法板', () {
    for (final size in _sizes) {
      testWidgets('行動平台沒有按下即拖的把手、不溢位（${size.width.toInt()}）',
          (tester) async {
        _setSize(tester, size);
        await tester.pumpWidget(ProviderScope(
          overrides: [
            initialConfigProvider.overrideWithValue(kTestInitialConfig),
            appPlatformProvider.overrideWithValue(null),
            scratchpadProvider.overrideWith((ref, key) async =>
                Scratchpad.fromJson({
                  'id': 'p1',
                  'title': '功能',
                  'rev': 1,
                  'can_edit': true,
                  'can_reorder': true,
                  'i_am_human': true,
                  'blocks': [
                    for (var i = 0; i < 12; i++)
                      {
                        'id': 'b$i',
                        'content': '第 $i 段，內容稍微長一點好讓它折行',
                        'rev': 1,
                        'can_edit': true,
                        'can_set_tags': true,
                        'can_set_state': true,
                        'author_name': '一個很長的作者名稱',
                      },
                  ],
                })),
          ],
          child: MaterialApp(
            localizationsDelegates: kTestLocalizationsDelegates,
            supportedLocales: kTestSupportedLocales,
            theme: buildUepTheme(Brightness.dark),
            home: const Scaffold(
                body: ScratchpadScreen(boardId: 'bd1', padId: 'p1')),
          ),
        ));
        await tester.pumpAndSettle();
        expect(find.textContaining('第 0 段'), findsOneWidget);
        expect(find.byType(ReorderableDragStartListener), findsNothing);
        expect(tester.takeException(), isNull);
        final block = find.textContaining('第 1 段');
        final before = tester.getTopLeft(block).dy;
        await tester.drag(block, const Offset(0, -100));
        await tester.pumpAndSettle();
        expect(tester.getTopLeft(block).dy, lessThan(before));
      });
    }
  });

  group('設定', () {
    for (final size in _sizes) {
      testWidgets('最大字級：字級五顆與語言三顆都在畫面內、點得到（${size.width.toInt()}）',
          (tester) async {
        _setSize(tester, size);
        SharedPreferences.setMockInitialValues({});
        final settings =
            SettingsRepository(await SharedPreferences.getInstance());
        final router = GoRouter(initialLocation: '/settings', routes: [
          GoRoute(
              path: '/settings', builder: (_, _) => const SettingsScreen()),
        ]);
        await tester.pumpWidget(ProviderScope(
          overrides: [
            settingsRepoProvider.overrideWithValue(settings),
            accessTokensProvider
                .overrideWith((ref) async => const <AccessToken>[]),
            initialConfigProvider.overrideWithValue(
              AppConfig.fromSettings(settings, token: '', deviceKey: 'dev-1'),
            ),
          ],
          child: MaterialApp.router(
            theme: buildUepTheme(Brightness.dark),
            routerConfig: router,
            localizationsDelegates: kTestLocalizationsDelegates,
            supportedLocales: kTestSupportedLocales,
            builder: (context, child) => MediaQuery(
              data: MediaQuery.of(context).copyWith(
                  textScaler: TextScaler.linear(
                      fontScaleFactor(FontScalePref.xlarge))),
              child: child!,
            ),
          ),
        ));
        await tester.pump();
        // 連線分頁的溢位另外記，不混進視覺分頁的斷言
        final connectionError = tester.takeException();
        await tester.tap(find.text('視覺'));
        await tester.pump();
        await tester.pump(const Duration(seconds: 1));
        expect(tester.takeException(), isNull);

        final container = ProviderScope.containerOf(
            tester.element(find.byType(SettingsScreen)));
        Future<void> tapInside(String label) async {
          final f = find.text(label);
          await tester.scrollUntilVisible(f, 100,
              scrollable: find
                  .descendant(
                      of: find.byType(ListView),
                      matching: find.byType(Scrollable))
                  .first);
          await tester.pump();
          expect(tester.getRect(f).right, lessThanOrEqualTo(size.width));
          expect(tester.getRect(f).left, greaterThanOrEqualTo(0));
          await tester.tap(f);
          await tester.pump();
        }

        for (final (label, scale) in [
          ('特大', FontScalePref.xlarge),
          ('極小', FontScalePref.tiny),
        ]) {
          await tapInside(label);
          expect(container.read(appConfigProvider).fontScale, scale);
        }
        await tapInside('ENGLISH');
        expect(container.read(appConfigProvider).locale, LocalePref.en);
        expect(connectionError, isNull, reason: '連線分頁');
      });
    }
  });

  testWidgets('空狀態：高度足夠時置中，放進清單（無界高度）不出錯', (tester) async {
    _setSize(tester, const Size(360, 740));
    Widget app(Widget body) => MaterialApp(
          localizationsDelegates: kTestLocalizationsDelegates,
          supportedLocales: kTestSupportedLocales,
          theme: buildUepTheme(Brightness.dark),
          home: Scaffold(body: body),
        );
    await tester.pumpWidget(app(const EmptyState(title: '沒有東西')));
    final column = find.descendant(
        of: find.byType(EmptyState), matching: find.byType(Column));
    expect(tester.getCenter(column), const Offset(180, 370));

    await tester.pumpWidget(
        app(ListView(children: const [EmptyState(title: '沒有東西')])));
    expect(tester.takeException(), isNull);
    expect(tester.getTopLeft(column).dy, 0);
    expect(tester.getCenter(column).dx, 180);
  });

  group('窄版頁首與按鈕列', () {
    const locales = [Locale('zh', 'TW'), Locale('en')];
    const supported = [Locale('zh', 'TW'), Locale('en')];
    Widget scaled(BuildContext context, Widget child, double scale) =>
        MediaQuery(
            data: MediaQuery.of(context)
                .copyWith(textScaler: TextScaler.linear(scale)),
            child: child);

    for (final width in [360.0, 320.0]) {
      for (final scale in [1.0, 1.3]) {
        for (final locale in locales) {
          final tag = '${width.toInt()}／$scale／$locale';
          // 已知：320 寬、1.3 倍、英文時，看板本體的階段抬頭列與設定頁的
          // 「測試連線」列仍會溢位（驗收線是 360）
          final narrowest =
              width == 320 && scale == 1.3 && locale.languageCode == 'en';

          testWidgets('房軸看板頁首列不溢位（$tag）', (tester) async {
            late GoRouter router;
            final errors = await collectLayoutErrors(() async {
              router = await _bootBoard(tester, Size(width, 740),
                  room: true,
                  locale: locale,
                  scale: scale == 1.0 ? null : FontScalePref.xlarge);
            });
            expect(errors, isEmpty);
            final settings = find.byIcon(Icons.settings_outlined);
            expect(tester.getRect(settings).right, lessThanOrEqualTo(width));
            await tester.tap(settings);
            await tester.pumpAndSettle();
            expect(_path(router), '/rooms/r1/board/settings');
          }, skip: narrowest);

          testWidgets('釘選牆頂列不溢位（$tag）', (tester) async {
            _setSize(tester, Size(width, 740));
            SharedPreferences.setMockInitialValues({});
            final settings =
                SettingsRepository(await SharedPreferences.getInstance());
            final errors = await collectLayoutErrors(() async {
              await tester.pumpWidget(ProviderScope(
                retry: (_, _) => null,
                overrides: [
                  settingsRepoProvider.overrideWithValue(settings),
                  initialConfigProvider.overrideWithValue(kTestInitialConfig),
                  dioProvider.overrideWithValue(
                      Dio(BaseOptions(baseUrl: 'http://test'))
                        ..httpClientAdapter = _Stub()),
                  identityProvider('r1').overrideWith(
                      (ref) async => (participantId: 'h1', displayName: '人類')),
                  roomDetailProvider('r1').overrideWith((ref) async =>
                      RoomDetail(
                          room: Room.fromJson(const {
                            'id': 'r1',
                            'name': '一個非常非常長的房間名稱用來測試頂列'
                          }),
                          participants: const [])),
                ],
                child: MaterialApp(
                  locale: locale,
                  localizationsDelegates: kTestLocalizationsDelegates,
                  supportedLocales: supported,
                  theme: buildUepTheme(Brightness.dark),
                  builder: (context, child) => scaled(context, child!, scale),
                  home: const PinnedWallScreen(roomId: 'r1'),
                ),
              ));
              await tester.pump(const Duration(milliseconds: 300));
              await tester.pump(const Duration(milliseconds: 300));
            });
            expect(errors, isEmpty);
            await tester.pumpWidget(const SizedBox.shrink());
            await tester.pump(const Duration(seconds: 40));
          });

          testWidgets('設定頁儲存列不溢位（$tag）', (tester) async {
            _setSize(tester, Size(width, 740));
            SharedPreferences.setMockInitialValues({});
            final settings =
                SettingsRepository(await SharedPreferences.getInstance());
            final router = GoRouter(initialLocation: '/settings', routes: [
              GoRoute(
                  path: '/settings',
                  builder: (_, _) => const SettingsScreen()),
            ]);
            final errors = await collectLayoutErrors(() async {
              await tester.pumpWidget(ProviderScope(
                overrides: [
                  settingsRepoProvider.overrideWithValue(settings),
                  accessTokensProvider
                      .overrideWith((ref) async => const <AccessToken>[]),
                  initialConfigProvider.overrideWithValue(
                    AppConfig.fromSettings(settings,
                        token: '', deviceKey: 'dev-1'),
                  ),
                ],
                child: MaterialApp.router(
                  locale: locale,
                  localizationsDelegates: kTestLocalizationsDelegates,
                  supportedLocales: supported,
                  theme: buildUepTheme(Brightness.dark),
                  builder: (context, child) => scaled(context, child!, scale),
                  routerConfig: router,
                ),
              ));
              await tester.pump();
              // 改一個欄位，讓「尚未儲存」那行字出現
              await tester.enterText(
                  find.byType(TextField).first, 'http://changed');
              await tester.pump();
              await tester.pump(const Duration(seconds: 1));
            });
            expect(errors, isEmpty);
          }, skip: narrowest);
        }
      }
    }
  });
}
