import 'package:chatroom_app/core/errors/api_exception.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/participant.dart';
import 'package:chatroom_app/models/question.dart';
import 'package:chatroom_app/state/room_questions_all_provider.dart';
import 'package:chatroom_app/widgets/room_questions_pane.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

import '../helpers/l10n.dart';

Question _q(String id, String status, {Map<String, dynamic>? extra}) =>
    Question.fromJson({
      'id': id,
      'room_id': 'r1',
      'prompt': '題目 $id',
      'status': status,
      'asker_name': 'Claude-A',
      'target_id': 'h1',
      ...?extra,
    });

Participant _h(String id, String name) => Participant(
    id: id,
    kind: 'human',
    displayName: name,
    role: 'human',
    status: 'active',
    joinedAt: '');

Widget _wrap(List<Question> qs, {bool collapsed = false, double width = 260}) {
  return ProviderScope(
    overrides: [
      roomAllQuestionsProvider('r1').overrideWith((ref) async => qs),
    ],
    child: MaterialApp(
      localizationsDelegates: kTestLocalizationsDelegates,
      supportedLocales: kTestSupportedLocales,
      theme: buildUepTheme(Brightness.dark),
      home: Scaffold(
        body: SizedBox(
          width: width,
          height: 500,
          child: Column(children: [
            Expanded(
              child: RoomQuestionsPane(
                roomId: 'r1',
                members: [_h('h1', 'Xavier'), _h('h2', 'Bob')],
                myId: 'h2',
                collapsed: collapsed,
                onToggle: () {},
              ),
            ),
          ]),
        ),
      ),
    ),
  );
}

void main() {
  testWidgets('列出發問者→對象、狀態與代答，窄寬度不溢出', (tester) async {
    await tester.pumpWidget(_wrap([
      _q('a', 'pending'),
      _q('b', 'answered', extra: {
        'answered_by': 'h2',
        'answered_by_name': 'Bob',
        'is_proxy': true,
      }),
    ], width: 180));
    await tester.pumpAndSettle();
    expect(find.text('Claude-A → Xavier'), findsNWidgets(2));
    expect(find.textContaining('代答：Bob'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('收合時只剩標頭', (tester) async {
    await tester.pumpWidget(_wrap([_q('a', 'pending')], collapsed: true));
    await tester.pumpAndSettle();
    expect(find.text('題目 a'), findsNothing);
  });

  testWidgets('標頭置中並帶進行中問題數，0 也顯示', (tester) async {
    await tester.pumpWidget(_wrap([
      _q('a', 'pending'),
      _q('b', 'answered'),
    ], width: 180));
    await tester.pumpAndSettle();
    final title = find.text('問題 1');
    expect(title, findsOneWidget);
    expect(tester.getCenter(title).dx,
        closeTo(tester.getCenter(find.byType(RoomQuestionsPane)).dx, 0.5));
    expect(tester.takeException(), isNull);
  });

  testWidgets('沒有進行中的問題時標頭顯示 問題 0', (tester) async {
    await tester.pumpWidget(_wrap([_q('b', 'answered')], width: 180));
    await tester.pumpAndSettle();
    expect(find.text('問題 0'), findsOneWidget);
  });

  testWidgets('讀取失敗時顯示錯誤短句，不能講成「沒有問題」', (tester) async {
    await tester.pumpWidget(ProviderScope(
      overrides: [
        roomAllQuestionsProvider('r1')
            .overrideWith((ref) async => throw const ParticipantHeaderMissingException()),
      ],
      child: MaterialApp(
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: kTestSupportedLocales,
        theme: buildUepTheme(Brightness.dark),
        home: Scaffold(
          body: SizedBox(
            width: 260,
            height: 500,
            child: Column(children: [
              Expanded(
                child: RoomQuestionsPane(
                  roomId: 'r1',
                  members: [_h('h1', 'Xavier')],
                  myId: 'h1',
                  collapsed: false,
                  onToggle: () {},
                ),
              ),
            ]),
          ),
        ),
      ),
    ));
    await tester.pumpAndSettle();
    expect(find.text('沒有問題'), findsNothing);
    expect(find.textContaining('問題載入失敗'), findsOneWidget);
  });
}
