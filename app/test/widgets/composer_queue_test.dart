import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/agent_run.dart';
import 'package:chatroom_app/screens/ops/composer_queue.dart';
import 'package:chatroom_app/screens/ops/ops_dashboard_view.dart';
import 'package:chatroom_app/state/runs_providers.dart';
import 'package:chatroom_app/widgets/mention_field.dart';
import 'package:chatroom_app/widgets/reveal.dart';
import 'package:chatroom_app/widgets/uep_button.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

import '../helpers/l10n.dart';

/// 輸入列上的佇列入口與展開小區塊。

const _toggle = ValueKey('composer-queue-toggle');

AgentRun _run(
  String id, {
  String status = 'running',
  String reason = '',
  String ref = '',
  String? stageTitle,
}) =>
    AgentRun.fromJson({
      'id': id,
      'room_id': 'room-1',
      'kind': 'ticket',
      'ref': ref.isEmpty ? id : ref,
      'status': status,
      'reason': reason,
      'stage_title': ?stageTitle,
    });

/// 組法照 `chat_screen`：小區塊在輸入列上方，展開狀態在外層。
class _Harness extends StatefulWidget {
  const _Harness({required this.isOps});

  final bool isOps;

  @override
  State<_Harness> createState() => _HarnessState();
}

class _HarnessState extends State<_Harness> {
  bool _open = false;

  @override
  Widget build(BuildContext context) => Column(
        mainAxisAlignment: MainAxisAlignment.end,
        children: [
          UepExpand(
            expanded: _open && widget.isOps,
            child: const ComposerQueuePanel(roomId: 'room-1'),
          ),
          MessageComposer(
            members: const [],
            onSend: (_, _) async {},
            trailingAccessory: composerQueueAccessory(
              isOps: widget.isOps,
              expanded: _open,
              onTap: () => setState(() => _open = !_open),
            ),
          ),
        ],
      );
}

void main() {
  late List<AgentRun> runs;
  late int fetches;
  late bool failing;

  setUp(() {
    runs = [];
    fetches = 0;
    failing = false;
  });

  Widget wrap({bool isOps = true, double textScale = 1}) => ProviderScope(
        // 關掉自動重試：失敗案例不該留下重試定時器
        retry: (_, _) => null,
        overrides: [
          roomRunnerBoardProvider.overrideWith((ref, roomId) async {
            fetches++;
            if (failing) throw StateError('讀不到');
            return RoomRunnerBoard(roomId: roomId, activeRuns: [...runs]);
          }),
        ],
        child: MaterialApp(
          localizationsDelegates: kTestLocalizationsDelegates,
          supportedLocales: kTestSupportedLocales,
          theme: buildUepTheme(Brightness.dark),
          builder: (context, child) => MediaQuery(
            data: MediaQuery.of(context)
                .copyWith(textScaler: TextScaler.linear(textScale)),
            child: child!,
          ),
          home: Scaffold(body: _Harness(isOps: isOps)),
        ),
      );

  Future<void> open(WidgetTester tester) async {
    await tester.tap(find.byKey(_toggle));
    await tester.pumpAndSettle();
  }

  /// 收合掉，讓輪詢定時器跟著 widget 一起消失。
  Future<void> close(WidgetTester tester) => open(tester);

  testWidgets('不是工作房就沒有入口', (tester) async {
    await tester.pumpWidget(wrap(isOps: false));
    expect(find.byKey(_toggle), findsNothing);
  });

  testWidgets('工作房有入口，收合時不讀佇列', (tester) async {
    await tester.pumpWidget(wrap());
    expect(find.byKey(_toggle), findsOneWidget);
    await tester.pump(const Duration(seconds: 30));
    expect(fetches, 0);
  });

  for (final pref in FontScalePref.values) {
    testWidgets('入口鈕疊在送出鈕正上方，輸入列不變高（字級 ${pref.name}）',
        (tester) async {
      final scale = fontScaleFactor(pref);
      await tester.pumpWidget(wrap(isOps: false, textScale: scale));
      final plain = tester.getSize(find.byType(MessageComposer)).height;

      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pumpWidget(wrap(textScale: scale));
      expect(tester.getSize(find.byType(MessageComposer)).height, plain);
      final toggle = tester.getRect(find.byKey(_toggle));
      final send = tester.getRect(find.byType(UepButton));
      expect(toggle.bottom, lessThanOrEqualTo(send.top));
      expect(toggle.center.dx, closeTo(send.center.dx, .5));
    });
  }

  testWidgets('limited 的派工列在清單裡，不算排隊', (tester) async {
    runs = [_run('eeee', status: 'limited')];
    await tester.pumpWidget(wrap());
    await open(tester);
    expect(find.text('eeee'), findsOneWidget);
    expect(find.text('沒有執行中的派工'), findsNothing);
    expect(find.text('排隊 0 筆'), findsOneWidget);
    await close(tester);
  });

  testWidgets('讀取失敗時說一句', (tester) async {
    failing = true;
    await tester.pumpWidget(wrap());
    await tester.tap(find.byKey(_toggle));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 300));
    expect(find.text('佇列讀取失敗'), findsOneWidget);
    expect(tester.takeException(), isNull);
    await tester.tap(find.byKey(_toggle));
    await tester.pumpAndSettle();
  });

  testWidgets('展開後列出執行中的派工與階段，另寫排隊筆數', (tester) async {
    runs = [
      _run('aaaa', stageTitle: '登入流程'),
      _run('bbbb', status: 'claimed'),
      _run('cccc', status: 'queued', stageTitle: '排隊中的階段'),
      _run('dddd', reason: 'repo_lock_wait', stageTitle: '等鎖的階段'),
    ];
    await tester.pumpWidget(wrap());
    await open(tester);

    expect(find.text('aaaa'), findsOneWidget);
    expect(find.text('bbbb'), findsOneWidget);
    expect(find.text('cccc'), findsNothing);
    // 等 repo 鎖的那筆與儀表板一樣列在上面，徽章是「排隊」，不算進筆數
    expect(find.text('dddd'), findsOneWidget);
    expect(find.text('排隊'), findsOneWidget);
    expect(find.text('排隊 1 筆'), findsOneWidget);
    expect(find.text('執行中'), findsNWidgets(2));
    expect(find.text('階段 · 登入流程'), findsOneWidget);
    expect(find.text('階段 · 等鎖的階段'), findsOneWidget);
    // bbbb 沒有階段，不畫
    expect(find.textContaining('階段 ·'), findsNWidgets(2));
    await close(tester);
  });

  testWidgets('儀表板與小區塊對同一批 run 的分組相同', (tester) async {
    runs = [
      _run('aaaa'),
      _run('cccc', status: 'queued'),
      _run('dddd', reason: 'repo_lock_wait'),
    ];
    final groups = opsSplitRuns(runs);
    expect([for (final r in groups.running) r.id], ['aaaa', 'dddd']);
    expect([for (final r in groups.queued) r.id], ['cccc']);

    await tester.pumpWidget(wrap());
    await open(tester);
    for (final r in groups.running) {
      expect(find.text(r.ref), findsOneWidget);
    }
    expect(find.text('排隊 ${groups.queued.length} 筆'), findsOneWidget);
    await close(tester);

    await tester.pumpWidget(MaterialApp(
      localizationsDelegates: kTestLocalizationsDelegates,
      supportedLocales: kTestSupportedLocales,
      theme: buildUepTheme(Brightness.dark),
      home: Scaffold(
        body: OpsDashboardView(
          board: RoomRunnerBoard(
            roomId: 'room-1',
            runners: [
              AgentRunner.fromJson(const {'id': 'x', 'status': 'online'}),
            ],
            activeRuns: runs,
          ),
        ),
      ),
    ));
    await tester.pump();
    await tester.scrollUntilVisible(find.text('cccc'), 200,
        scrollable: find.byType(Scrollable).first);
    // 同樣的上下兩段：上面兩筆沒有排隊序號，只有 queued 那筆有
    final y = {
      for (final r in runs) r.id: tester.getTopLeft(find.text(r.ref)).dy,
    };
    expect(y['aaaa']!, lessThan(y['dddd']!));
    expect(y['dddd']!, lessThan(y['cccc']!));
  });

  testWidgets('沒有執行中的派工時說一句；筆數多時區塊有高度上限', (tester) async {
    await tester.pumpWidget(wrap());
    await open(tester);
    expect(find.text('沒有執行中的派工'), findsOneWidget);
    await close(tester);

    runs = [for (var i = 0; i < 20; i++) _run('r$i', stageTitle: '長' * 200)];
    await open(tester);
    expect(tester.getSize(find.byType(ComposerQueuePanel)).height,
        lessThan(200));
    expect(tester.takeException(), isNull);
    await close(tester);
  });

  testWidgets('展開時每 10 秒更新，進背景停、收合後停', (tester) async {
    await tester.pumpWidget(wrap());
    await open(tester);
    expect(fetches, 1);
    await tester.pump(const Duration(seconds: 10));
    await tester.pump();
    expect(fetches, 2);

    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.hidden);
    await tester.pump(const Duration(seconds: 30));
    expect(fetches, 2);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    await tester.pump();
    await tester.pump();
    expect(fetches, 3);

    await close(tester);
    final after = fetches;
    await tester.pump(const Duration(seconds: 30));
    expect(fetches, after);
  });

  testWidgets('佇列更新不會重建輸入列', (tester) async {
    runs = [_run('aaaa')];
    await tester.pumpWidget(wrap());
    await open(tester);

    var composerBuilds = 0;
    debugOnRebuildDirtyWidget = (element, _) {
      if (element.widget is MessageComposer) composerBuilds++;
    };
    try {
      runs = [_run('bbbb')];
      await tester.pump(const Duration(seconds: 10));
      await tester.pump();
      await tester.pump();
    } finally {
      debugOnRebuildDirtyWidget = null;
    }
    expect(find.text('bbbb'), findsOneWidget);
    expect(composerBuilds, 0);
    await close(tester);
  });
}
