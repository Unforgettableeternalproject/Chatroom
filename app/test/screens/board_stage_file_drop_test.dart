import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/board.dart';
import 'package:chatroom_app/screens/board/board_screen.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/board_providers.dart';
import 'package:desktop_drop/desktop_drop.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

import '../helpers/app_config.dart';
import '../helpers/l10n.dart';

/// 階段拖放素材的落點，條件要和「新增素材」按鈕一致：
/// 能按的時候才掛，凍結／唯讀／沒有房時兩者一起收。
BoardSnapshot _snap(String status, {String role = 'editor'}) =>
    const BoardSnapshot().merge(BoardDelta.fromJson({
      'board_seq': 10,
      'full': true,
      'board_id': 'b1',
      'my_role': role,
      'objectives': [
        {'id': 'o1', 'title': '週期', 'status': status},
      ],
      'checklists': [
        {'id': 'c1', 'objective_id': 'o1', 'title': '開著的階段',
          'status': 'open'},
      ],
      'tasks': const [],
    }));

Widget _app(BoardSnapshot snap, {String? roomId}) => ProviderScope(
      overrides: [
        initialConfigProvider.overrideWithValue(kTestInitialConfig),
        if (roomId != null)
          boardProvider(roomId).overrideWith((ref) async => snap)
        else
          boardByIdProvider('b1').overrideWith((ref) async => snap),
      ],
      child: MaterialApp(
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: kTestSupportedLocales,
        theme: buildUepTheme(Brightness.dark),
        home: roomId != null
            ? BoardScreen(roomId: roomId)
            : const BoardScreen(boardId: 'b1'),
      ),
    );

Future<void> _pump(WidgetTester tester, Widget w) async {
  await tester.pumpWidget(w);
  await tester.pumpAndSettle();
  expect(tester.takeException(), isNull);
}

void main() {
  testWidgets('房軸、可寫、桌面：新增按鈕與 DropTarget 都在', (tester) async {
    debugDefaultTargetPlatformOverride = TargetPlatform.windows;
    await _pump(tester, _app(_snap('active'), roomId: 'r1'));
    expect(find.text('新增素材'), findsOneWidget);
    expect(find.byType(DropTarget), findsOneWidget);
    debugDefaultTargetPlatformOverride = null;
  });

  testWidgets('週期凍結：新增按鈕與 DropTarget 一起收', (tester) async {
    debugDefaultTargetPlatformOverride = TargetPlatform.windows;
    await _pump(tester, _app(_snap('review'), roomId: 'r1'));
    expect(find.text('新增素材'), findsNothing);
    expect(find.byType(DropTarget), findsNothing);
    debugDefaultTargetPlatformOverride = null;
  });

  testWidgets('唯讀（viewer）：新增按鈕與 DropTarget 一起收', (tester) async {
    debugDefaultTargetPlatformOverride = TargetPlatform.windows;
    await _pump(tester, _app(_snap('active', role: 'viewer'), roomId: 'r1'));
    expect(find.text('新增素材'), findsNothing);
    expect(find.byType(DropTarget), findsNothing);
    debugDefaultTargetPlatformOverride = null;
  });

  testWidgets('板軸沒有房：不能新增，也不掛 DropTarget', (tester) async {
    debugDefaultTargetPlatformOverride = TargetPlatform.windows;
    await _pump(tester, _app(_snap('active')));
    expect(find.text('新增素材'), findsNothing);
    expect(find.byType(DropTarget), findsNothing);
    debugDefaultTargetPlatformOverride = null;
  });

  testWidgets('非桌面平台：按鈕在、DropTarget 不掛', (tester) async {
    debugDefaultTargetPlatformOverride = TargetPlatform.android;
    await _pump(tester, _app(_snap('active'), roomId: 'r1'));
    expect(find.text('新增素材'), findsOneWidget);
    expect(find.byType(DropTarget), findsNothing);
    debugDefaultTargetPlatformOverride = null;
  });
}
