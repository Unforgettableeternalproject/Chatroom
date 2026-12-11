import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:chatroom_app/api/questions_api.dart';
import 'package:chatroom_app/api/rooms_api.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/participant.dart';
import 'package:chatroom_app/models/question.dart';
import 'package:chatroom_app/screens/chat/chat_screen.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/messages_providers.dart';
import 'package:chatroom_app/state/room_questions_all_provider.dart';
import 'package:chatroom_app/state/rooms_providers.dart';
import 'package:chatroom_app/widgets/question_card.dart';
import 'package:chatroom_app/widgets/room_questions_pane.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

import '../helpers/l10n.dart';

/// 記下送出的請求，回 200。
class _RecordingAdapter implements HttpClientAdapter {
  final requests = <RequestOptions>[];

  @override
  Future<ResponseBody> fetch(RequestOptions options,
      Stream<Uint8List>? requestStream, Future<void>? cancelFuture) async {
    requests.add(options);
    return ResponseBody.fromString(jsonEncode(<String, dynamic>{}), 200,
        headers: {
          Headers.contentTypeHeader: ['application/json'],
        });
  }

  @override
  void close({bool force = false}) {}
}

Question _q(String id, String target, {String status = 'pending'}) =>
    Question.fromJson({
      'id': id,
      'room_id': 'r1',
      'prompt': '題目 $id',
      'status': status,
      'asker_name': 'Claude-A',
      'target_id': target,
      'allow_free_text': true,
    });

Participant _h(String id, String name) => Participant(
    id: id,
    kind: 'human',
    displayName: name,
    role: 'human',
    status: 'active',
    joinedAt: '');

Finder inPane(String text) =>
    find.descendant(of: find.byType(RoomQuestionsPane), matching: find.text(text));

void main() {
  late _RecordingAdapter adapter;
  late List<Question> all;
  late List<Question> mine;

  Future<ProviderContainer> pump(WidgetTester tester) async {
    adapter = _RecordingAdapter();
    final dio = Dio(BaseOptions(baseUrl: 'http://hub.test'))
      ..httpClientAdapter = adapter;
    final container = ProviderContainer(overrides: [
      questionsApiProvider.overrideWithValue(QuestionsApi(dio)),
      roomAllQuestionsProvider('r1').overrideWith((ref) async => all),
      roomQuestionsProvider('r1').overrideWith((ref) => Stream.value(mine)),
      roomDetailProvider('r1')
          .overrideWith((ref) => Completer<RoomDetail>().future),
    ]);
    addTearDown(container.dispose);
    await tester.binding.setSurfaceSize(const Size(900, 900));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    await tester.pumpWidget(UncontrolledProviderScope(
      container: container,
      child: MaterialApp(
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: kTestSupportedLocales,
        theme: buildUepTheme(Brightness.dark),
        home: Scaffold(
          body: Row(children: [
            SizedBox(
              width: 260,
              child: Column(children: [
                Expanded(
                  child: RoomQuestionsPane(
                    roomId: 'r1',
                    members: [_h('h1', 'Xavier'), _h('h2', 'Bob')],
                    myId: 'h2',
                    collapsed: false,
                    onToggle: () {},
                  ),
                ),
              ]),
            ),
            const Expanded(
              child: Column(children: [
                Spacer(),
                PendingQuestions(roomId: 'r1', participantId: 'h2'),
              ]),
            ),
          ]),
        ),
      ),
    ));
    await tester.pumpAndSettle();
    return container;
  }

  setUp(() {
    all = [_q('a', 'h1'), _q('own', 'h2')];
    mine = [_q('own', 'h2')];
  });

  testWidgets('非本人的題目：先出確認框；取消不出卡片', (tester) async {
    await pump(tester);
    await tester.tap(inPane('題目 a'));
    await tester.pumpAndSettle();
    expect(find.text('這不是問你的問題，確定要代為回答嗎？'), findsOneWidget);
    await tester.tap(find.text('取消'));
    await tester.pumpAndSettle();
    // 只剩本人那一張
    expect(find.byType(QuestionCard), findsOneWidget);
    expect(find.textContaining('代答：問'), findsNothing);
  });

  testWidgets('確認後卡片出現在輸入框上方，送出帶 X-Participant-Id', (tester) async {
    await pump(tester);
    await tester.tap(inPane('題目 a'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('代答'));
    await tester.pumpAndSettle();
    expect(find.byType(QuestionCard), findsNWidgets(2));
    expect(find.text('代答：問 Xavier 的題目'), findsOneWidget);
    // 代答卡不能寫成「某某在問你」
    expect(find.textContaining('在問你'), findsOneWidget); // 只有本人那張

    // 在代答卡（第二張）打字送出
    final proxyCard = find.ancestor(
        of: find.text('代答：問 Xavier 的題目'), matching: find.byType(QuestionCard));
    await tester.enterText(
        find.descendant(of: proxyCard, matching: find.byType(TextField)),
        '好');
    await tester.pump();
    await tester.tap(find.descendant(
        of: proxyCard, matching: find.text('送出')));
    await tester.pumpAndSettle();
    final req = adapter.requests.single;
    expect(req.path, '/api/questions/a/answer');
    expect(req.headers['X-Participant-Id'], 'h2');
    expect(req.data['kind'], 'free_text');
    expect(req.data['answer'], '好');
    // 答完卡片消失
    expect(find.text('代答：問 Xavier 的題目'), findsNothing);
  });

  testWidgets('本人的題目：不出確認框，也不重複出卡', (tester) async {
    await pump(tester);
    await tester.tap(inPane('題目 own'));
    await tester.pumpAndSettle();
    expect(find.text('這不是問你的問題，確定要代為回答嗎？'), findsNothing);
    expect(find.byType(QuestionCard), findsOneWidget);
    expect(find.textContaining('代答：問'), findsNothing);
  });

  testWidgets('可以收起代答卡片而不作答', (tester) async {
    await pump(tester);
    await tester.tap(inPane('題目 a'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('代答'));
    await tester.pumpAndSettle();
    await tester.tap(find.byTooltip('收起'));
    await tester.pumpAndSettle();
    expect(find.text('代答：問 Xavier 的題目'), findsNothing);
    expect(adapter.requests, isEmpty);
  });

  testWidgets('題目被別人答掉後（列表重抓），代答卡自動消失', (tester) async {
    final container = await pump(tester);
    await tester.tap(inPane('題目 a'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('代答'));
    await tester.pumpAndSettle();
    expect(find.text('代答：問 Xavier 的題目'), findsOneWidget);

    all = [_q('a', 'h1', status: 'answered'), _q('own', 'h2')];
    container.invalidate(roomAllQuestionsProvider('r1'));
    await tester.pumpAndSettle();
    expect(find.text('代答：問 Xavier 的題目'), findsNothing);
    expect(find.byType(QuestionCard), findsOneWidget);
  });
}
