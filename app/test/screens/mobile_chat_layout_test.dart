import 'dart:convert';
import 'dart:typed_data';

import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/message.dart';
import 'package:chatroom_app/models/agent_run.dart';
import 'package:chatroom_app/models/participant.dart';
import 'package:chatroom_app/models/question.dart';
import 'package:chatroom_app/screens/chat/chat_screen.dart';
import 'package:chatroom_app/screens/ops/composer_queue.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/messages_providers.dart';
import 'package:chatroom_app/state/room_questions_all_provider.dart';
import 'package:chatroom_app/state/rooms_providers.dart';
import 'package:chatroom_app/state/runs_providers.dart';
import 'package:chatroom_app/widgets/mention_field.dart';
import 'package:chatroom_app/widgets/message_bubble.dart';
import 'package:chatroom_app/widgets/question_card.dart';
import 'package:chatroom_app/widgets/uep_button.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../helpers/app_config.dart';
import '../helpers/l10n.dart';

/// 手機直式下的聊天畫面各區塊：標頭按鈕、訊息標題列、輸入列與候選框。

const _roomId = 'r1';
const _widths = [360.0, 412.0];
const _longName = '名字非常非常長的協作代理人-backend-implementer-02';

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

Participant _member(String id, String name) => Participant(
    id: id,
    kind: 'claude',
    displayName: name,
    role: 'agent',
    status: 'active',
    joinedAt: '');

void main() {
  Future<void> pump(WidgetTester tester, double width, Widget home) async {
    tester.view.physicalSize = Size(width, 740);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(ProviderScope(
      overrides: [
        initialConfigProvider.overrideWithValue(kTestInitialConfig),
        identityProvider(_roomId).overrideWith(
            (ref) async => (participantId: 'p1', displayName: '測試')),
      ],
      child: MaterialApp(
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: kTestSupportedLocales,
        theme: buildUepTheme(Brightness.dark),
        home: home,
      ),
    ));
    await tester.pump();
  }

  for (final width in _widths) {
    testWidgets('寬 $width：一般使用者的標頭不溢位，成員鈕捲得到、開得了抽屜',
        (tester) async {
      await pump(
        tester,
        width,
        const Scaffold(
          endDrawer: Drawer(child: Text('成員抽屜')),
          body: Column(children: [
            RoomHeader(
              roomId: _roomId,
              roomName: '測試房間名稱',
              topic: '',
              archived: false,
              pinnedCount: 12,
              memberCount: 8,
              showMembersButton: true,
              isOps: true,
            ),
          ]),
        ),
      );
      expect(tester.takeException(), isNull);
      final members = find.textContaining('成員');
      await tester.ensureVisible(members);
      await tester.pumpAndSettle();
      await tester.tap(members);
      await tester.pumpAndSettle();
      expect(find.text('成員抽屜'), findsOneWidget);
    });

    testWidgets('寬 $width：長名字加子代理、釘選、已編輯不溢位', (tester) async {
      await pump(
        tester,
        width,
        Scaffold(
          body: ListView(
            padding: const EdgeInsets.symmetric(horizontal: 24),
            children: [
              MessageBubble(
                message: Message.fromJson(const {
                  'id': 'm1',
                  'room_id': _roomId,
                  'seq': 123456,
                  'sender_id': 'a1',
                  'sender_name': _longName,
                  'content': '內容',
                  'kind': 'chat',
                  'created_at': '2026-09-16T01:00:00+00:00',
                  'edited_at': '2026-09-16T01:01:00+00:00',
                  'pinned': true,
                }),
                isSelf: false,
                senderKind: 'claude',
                subagentOf: _longName,
                memberHighlighted: true,
                devMode: true,
              ),
            ],
          ),
        ),
      );
      expect(tester.takeException(), isNull);
      for (final t in ['已編輯', '已釘選']) {
        expect(tester.getRect(find.textContaining(t)).right,
            lessThanOrEqualTo(width - 24));
      }
    });

    testWidgets('寬 $width：輸入框夠寬，候選框不超出螢幕', (tester) async {
      await pump(
        tester,
        width,
        Scaffold(
          body: Column(children: [
            const Spacer(),
            MessageComposer(
              members: [_member('a1', _longName), _member('a2', 'Bob')],
              onSend: (_, _) async {},
              onPickFiles: () {},
              trailingAccessory: const SizedBox(width: 36, height: 17),
            ),
          ]),
        ),
      );
      debugPrint('TextField 寬（$width）：'
          '${tester.getSize(find.byType(TextField)).width}');
      expect(tester.getSize(find.byType(TextField)).width,
          greaterThan(width * .45));
      await tester.enterText(find.byType(TextField), '@');
      await tester.pumpAndSettle();
      final option = find.text('Bob');
      expect(option, findsOneWidget);
      final menu =
          find.ancestor(of: option, matching: find.byType(Material)).first;
      expect(tester.getRect(menu).right, lessThanOrEqualTo(width));
      expect(tester.takeException(), isNull);
    });
  }

  group('聊天欄中段的高度', () {
    // 夠長，清單一定頂到上限
    final question = Question.fromJson({
      'id': 'q1',
      'room_id': _roomId,
      'prompt': '很長的題目內容。' * 200,
      'status': 'pending',
      'asker_name': 'Claude-A',
      'target_id': 'h1',
      'allow_free_text': true,
    });

    /// 組法照 `chat_screen`：標頭、釘選條（這裡用同高的空格）、中段、輸入列。
    /// 上方 56 模擬殼層頂欄。
    Future<void> pumpColumn(WidgetTester tester, Size size) async {
      tester.view.physicalSize = size;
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
          identityProvider(_roomId).overrideWith(
              (ref) async => (participantId: 'h1', displayName: '測試')),
          roomQuestionsProvider(_roomId)
              .overrideWith((ref) => Stream.value([question])),
          roomAllQuestionsProvider(_roomId)
              .overrideWith((ref) async => [question]),
          // 讀不到詳情即可；永遠不完成的 future 會讓任務板的 selectAsync 在
          // 收掉樹時拋例外
          roomDetailProvider(_roomId)
              .overrideWith((ref) async => throw StateError('無詳情')),
          roomRunnerBoardProvider.overrideWith((ref, roomId) async =>
              RoomRunnerBoard(roomId: roomId, activeRuns: [
                for (var i = 0; i < 6; i++)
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
        child: MaterialApp(
          localizationsDelegates: kTestLocalizationsDelegates,
          supportedLocales: kTestSupportedLocales,
          theme: buildUepTheme(Brightness.dark),
          home: Scaffold(
            body: Column(children: [
              const SizedBox(height: 56),
              const RoomHeader(
                roomId: _roomId,
                roomName: '測試房間名稱',
                topic: '主題',
                archived: false,
                pinnedCount: 1,
                memberCount: 8,
                showMembersButton: true,
                isOps: true,
              ),
              const SizedBox(height: 36),
              const Expanded(
                child: ChatMiddle(
                  roomId: _roomId,
                  participantId: 'h1',
                  queueOpen: true,
                  messages: SizedBox.expand(key: Key('messages')),
                ),
              ),
              MessageComposer(
                members: const [],
                onSend: (_, _) async {},
                trailingAccessory: composerQueueAccessory(
                    isOps: true, expanded: true, onTap: () {}),
              ),
            ]),
          ),
        ),
      ));
      await tester.pumpAndSettle();
    }

    double pendingListCap(WidgetTester tester) => tester
        .getSize(find
            .ancestor(
                of: find.byType(QuestionCard),
                matching: find.byType(SingleChildScrollView))
            .first)
        .height;

    for (final width in _widths) {
      testWidgets('寬 $width：鍵盤彈出、有待答題且佇列展開，不溢位、輸入框在鍵盤上方',
          (tester) async {
        await pumpColumn(tester, Size(width, 740));
        expect(tester.takeException(), isNull);

        // 待答卡的作答欄在中段裡面：高度變動時焦點與文字要留著
        final answer = find.descendant(
            of: find.byType(QuestionCard), matching: find.byType(TextField));
        await tester.ensureVisible(answer);
        await tester.pumpAndSettle();
        await tester.tap(answer);
        await tester.enterText(answer, '打到一半');
        await tester.pump();

        var composerBuilds = 0;
        debugOnRebuildDirtyWidget = (element, _) {
          if (element.widget is MessageComposer) composerBuilds++;
        };
        try {
          tester.view.viewInsets = const FakeViewPadding(bottom: 300);
          await tester.pumpAndSettle();
        } finally {
          debugOnRebuildDirtyWidget = null;
        }
        expect(tester.takeException(), isNull);
        expect(composerBuilds, 0);
        final editable = tester.widget<EditableText>(
            find.descendant(of: answer, matching: find.byType(EditableText)));
        expect(editable.focusNode.hasFocus, isTrue);
        expect(editable.controller.text, '打到一半');
        expect(tester.getRect(answer).bottom, lessThanOrEqualTo(440));
        expect(tester.getRect(answer).top, greaterThanOrEqualTo(0));
        final field = find.byType(TextField).last;
        expect(tester.getRect(field).bottom, lessThanOrEqualTo(440));
        expect(tester.getRect(find.byType(UepButton).last).bottom,
            lessThanOrEqualTo(440));
        await tester.tap(field);
        await tester.pump();
        expect(tester.widget<TextField>(field).focusNode!.hasFocus, isTrue);
        await tester.pumpWidget(const SizedBox.shrink());
        await tester.pump(const Duration(seconds: 40));
      });
    }

    testWidgets('桌面大視窗：待答清單上限仍是螢幕高的四成', (tester) async {
      await pumpColumn(tester, const Size(1200, 900));
      expect(tester.takeException(), isNull);
      expect(pendingListCap(tester), 360);
      expect(tester.getSize(find.byType(ComposerQueuePanel)).height,
          greaterThan(140));
      await tester.pumpWidget(const SizedBox.shrink());
        await tester.pump(const Duration(seconds: 40));
    });
  });
}
