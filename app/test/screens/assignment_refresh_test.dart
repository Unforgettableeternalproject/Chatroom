import 'dart:async';

import 'package:chatroom_app/api/rooms_api.dart';
import 'package:chatroom_app/models/agent_session.dart';
import 'package:chatroom_app/models/assignment.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/screens/assignments/assignment_screen.dart';
import 'package:chatroom_app/state/assignments_providers.dart';
import 'package:chatroom_app/state/rooms_providers.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

import '../helpers/l10n.dart';

/// 指派頁「掃描到的 session」旁的重新整理圖示：
/// 按下要重抓、載入中要有指示，且載入中不能重複觸發。
void main() {
  late List<Completer<List<AgentSession>>> fetches;

  Widget harness() => ProviderScope(
        overrides: [
          agentSessionsProvider.overrideWith((ref, roomId) {
            final c = Completer<List<AgentSession>>();
            fetches.add(c);
            return c.future;
          }),
          roomAssignmentsProvider
              .overrideWith((ref, roomId) async => <Assignment>[]),
          // 房間詳情與本測無關，不回應即可（畫面只用 .value，載入中是 null）
          roomDetailProvider
              .overrideWith((ref, roomId) => Completer<RoomDetail>().future),
        ],
        child: MaterialApp(
          localizationsDelegates: kTestLocalizationsDelegates,
          supportedLocales: kTestSupportedLocales,
          theme: buildUepTheme(Brightness.dark),
          home: const AssignmentScreen(roomId: 'r1'),
        ),
      );

  final refresh = find.byKey(const ValueKey('assign-refresh'));
  final spinner = find.byKey(const ValueKey('assign-refresh-spinner'));

  setUp(() => fetches = []);

  testWidgets('按重新整理會重抓，載入中顯示轉圈且重複點擊不會再抓', (tester) async {
    tester.view.physicalSize = const Size(1000, 1400);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);

    await tester.pumpWidget(harness());
    // 首次載入：轉圈
    expect(fetches, hasLength(1));
    expect(spinner, findsOneWidget);
    fetches.last.complete(const []);
    await tester.pump();
    await tester.pump();
    expect(spinner, findsNothing);
    expect(find.byIcon(Icons.refresh), findsOneWidget);

    // 按下 → 重抓一次，轉圈
    await tester.tap(refresh);
    await tester.pump();
    expect(fetches, hasLength(2));
    expect(spinner, findsOneWidget);
    expect(find.byIcon(Icons.refresh), findsNothing);

    // 載入中連點：不再發請求
    await tester.tap(refresh, warnIfMissed: false);
    await tester.pump();
    expect(fetches, hasLength(2));

    // 完成 → 回到圖示、可再按
    fetches.last.complete(const []);
    await tester.pump();
    await tester.pump();
    expect(spinner, findsNothing);
    await tester.tap(refresh);
    await tester.pump();
    expect(fetches, hasLength(3));

    // 收掉畫面（取消 10 秒輪詢 Timer）
    fetches.last.complete(const []);
    await tester.pumpWidget(const SizedBox());
  });
}
