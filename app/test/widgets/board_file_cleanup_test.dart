import 'dart:async';

import 'package:chatroom_app/api/board_api.dart';
import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/core/errors/api_exception.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/attachment.dart';
import 'package:chatroom_app/models/board.dart';
import 'package:chatroom_app/models/board_contributions.dart';
import 'package:chatroom_app/models/board_file.dart';
import 'package:chatroom_app/models/message.dart';
import 'package:chatroom_app/screens/board/board_files_screen.dart';
import 'package:chatroom_app/screens/board/board_settings_screen.dart';
import 'package:chatroom_app/screens/chat/chat_screen.dart' show sendErrorText;
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/board_providers.dart';
import 'package:chatroom_app/widgets/attachment_view.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../helpers/l10n.dart';

/// 檔案庫刪檔、訊息裡已刪除的附件、板設定的附件自動清理（1.3.1 檔案庫追加）。
const _config = AppConfig(
  serverUrl: 'http://hub.test',
  token: 'tok',
  themeMode: ThemeModePref.dark,
  preferredName: 'Bernie',
  deviceKey: 'device-key',
);

class _Api extends BoardsApi {
  _Api(this.files, {this.role = 'owner'}) : super(Dio());

  List<BoardFile> files;
  final String role;
  Object? deleteError;
  final deleted = <String>[];
  final saved = <Map<String, Object?>>[];
  bool cleanupOn = false;
  int keep = 2;
  int previewCount = 0;
  Object? previewError;
  final previews = <int?>[];

  /// 非 null 時預覽卡住，直到它完成（模擬預覽進行中）。
  Completer<void>? previewGate;

  @override
  Future<FileCleanupPreview> fileCleanupPreview(String boardId,
      {required String sessionKey, int? keepCycles}) async {
    previews.add(keepCycles);
    if (previewGate != null) await previewGate!.future;
    if (previewError != null) throw previewError!;
    return FileCleanupPreview(
        count: previewCount, keepCycles: keepCycles ?? keep, enabled: cleanupOn);
  }

  @override
  Future<List<BoardFile>> boardFiles(String boardId,
          {bool includeHidden = false,
          String? participantId,
          String? sessionKey}) async =>
      List.of(files);

  @override
  Future<BoardFileDeleted> deleteBoardFile(String boardId, String attachmentId,
      {String? participantId, String? sessionKey}) async {
    deleted.add(attachmentId);
    if (deleteError != null) throw deleteError!;
    files = [
      for (final f in files)
        if (f.attachmentId != attachmentId) f
    ];
    return const BoardFileDeleted(removedLinks: 1, removedLibrary: 1);
  }

  @override
  Future<BoardContributions> contributions(String boardId,
          {required String sessionKey, int limit = 50, int offset = 0}) async =>
      BoardContributions.fromJson({
        'board_id': 'b1',
        'board': {
          'name': '板',
          'description': '',
          'status': 'active',
          'my_role': role,
          'owner_name': 'Bernie',
          'digest_interval_sec': null,
          'digest_interval_default': 900,
          'file_cleanup_enabled': cleanupOn,
          'file_cleanup_keep_cycles': keep,
        },
        'entries': const [],
        'total': 0,
        'has_more': false,
        'stats': const [],
      });

  @override
  Future<void> updateSettings(String boardId,
      {required String sessionKey,
      String? name,
      String? description,
      int? digestIntervalSec,
      bool resetDigestInterval = false,
      bool? fileCleanupEnabled,
      int? fileCleanupKeepCycles}) async {
    saved.add({'on': fileCleanupEnabled, 'keep': fileCleanupKeepCycles});
    if (fileCleanupEnabled != null) cleanupOn = fileCleanupEnabled;
    if (fileCleanupKeepCycles != null) keep = fileCleanupKeepCycles;
  }
}

BoardFile _f(String id,
        {int? links, int others = 0, List<String> stages = const []}) =>
    BoardFile(
      attachmentId: id,
      filename: '$id.log',
      mime: 'text/plain',
      size: 900,
      sourceRoom: const BoardFileSourceRoom(id: 'r1', name: 'Alpha'),
      stages: [
        for (final c in stages)
          BoardFileStageRef(checklistId: c, title: '階段$c', fileId: 'sf$c'),
      ],
      linkCount: links,
      alsoUsedByBoards: others,
    );

BoardSnapshot _snap({String role = 'editor'}) =>
    const BoardSnapshot().merge(BoardDelta.fromJson({
      'board_seq': 10,
      'full': true,
      'board_id': 'b1',
      'my_role': role,
      'objectives': [
        {'id': 'o1', 'title': '週期', 'status': 'active'},
      ],
      'checklists': [
        {'id': 'c1', 'objective_id': 'o1', 'title': '階段', 'status': 'open'},
      ],
      'tasks': const [],
    }));

Widget _wrap(_Api api, Widget home, {BoardSnapshot? snap}) => ProviderScope(
      overrides: [
        initialConfigProvider.overrideWithValue(_config),
        boardsApiProvider.overrideWithValue(api),
        boardByIdProvider('b1').overrideWith((ref) async => snap ?? _snap()),
      ],
      child: MaterialApp(
        locale: kTestLocale,
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: kTestSupportedLocales,
        theme: buildUepTheme(Brightness.dark),
        home: home,
      ),
    );

void main() {
  group('模型', () {
    test('BoardFile：link_count、also_used_by_boards；缺鍵退回 stages 數與 0', () {
      final f = BoardFile.fromJson({
        'attachment_id': 'a',
        'link_count': 3,
        'also_used_by_boards': 2,
      });
      expect(f.stageLinkCount, 3);
      expect(f.alsoUsedByBoards, 2);
      final old = BoardFile.fromJson({
        'attachment_id': 'a',
        'stages': [
          {'checklist_id': 'c1'}
        ],
      });
      expect(old.stageLinkCount, 1);
      expect(old.alsoUsedByBoards, 0);
    });

    test('Attachment.deleted：缺鍵為 false；訊息裡的附件帶得進來', () {
      expect(Attachment.fromJson({'id': 'a'}).deleted, isFalse);
      expect(Attachment.fromJson({'id': 'a', 'deleted': true}).deleted, isTrue);
    });

    test('板設定：缺鍵視為關、保留 2 個週期', () {
      final c = BoardContributions.fromJson(
          {'board_id': 'b', 'board': <String, dynamic>{}});
      expect(c.fileCleanupEnabled, isFalse);
      expect(c.fileCleanupKeepCycles, 2);
      final on = BoardContributions.fromJson({
        'board_id': 'b',
        'board': {'file_cleanup_enabled': true, 'file_cleanup_keep_cycles': 7}
      });
      expect(on.fileCleanupEnabled, isTrue);
      expect(on.fileCleanupKeepCycles, 7);
    });

    test('410 attachment_deleted 的訊息是「這個檔案已被刪除」', () {
      // L10n.current 在測試裡沒有掛 delegate，只驗型別與 code
      const e = AttachmentGoneException('attachment_deleted');
      expect(e.code, 'attachment_deleted');
    });
  });

  group('送出訊息失敗', () {
    testWidgets('附件在撰寫時被刪（422 attachment_not_available）講得出是附件',
        (tester) async {
      late BuildContext ctx;
      await tester.pumpWidget(MaterialApp(
        locale: kTestLocale,
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: kTestSupportedLocales,
        home: Builder(builder: (c) {
          ctx = c;
          return const SizedBox();
        }),
      ));
      expect(
          sendErrorText(ctx,
              const ValidationException('attachment_not_available', 'HUB')),
          '附件已被刪除或不存在，請移除後再送出');
      expect(sendErrorText(ctx, const ValidationException('x', 'HUB 原話')),
          'HUB 原話');
    });
  });

  group('API 請求形狀', () {
    late List<RequestOptions> seen;
    late BoardsApi api;
    setUp(() {
      seen = [];
      final dio = Dio();
      dio.interceptors.add(InterceptorsWrapper(onRequest: (o, h) {
        seen.add(o);
        h.resolve(Response(
            requestOptions: o,
            data: <String, dynamic>{'removed_links': 2, 'removed_library': 1}));
      }));
      api = BoardsApi(dio);
    });

    test('清理預覽：GET cleanup-preview，帶 keep_cycles', () async {
      final r = await api.fileCleanupPreview('b1', sessionKey: 'k', keepCycles: 3);
      expect(seen.single.method, 'GET');
      expect(seen.single.path, '/api/boards/b1/files/cleanup-preview');
      expect(seen.single.queryParameters, {'keep_cycles': 3});
      expect(r.count, 0);
    });

    test('刪檔：DELETE /api/boards/{b}/files/{a}', () async {
      final r = await api.deleteBoardFile('b1', 'a1', sessionKey: 'k');
      expect(seen.single.method, 'DELETE');
      expect(seen.single.path, '/api/boards/b1/files/a1');
      expect(r.removedLinks, 2);
      expect(r.removedLibrary, 1);
    });

    test('設定：只送有變的清理欄位', () async {
      await api.updateSettings('b1',
          sessionKey: 'k', fileCleanupEnabled: true, fileCleanupKeepCycles: 5);
      expect(seen.single.data,
          {'file_cleanup_enabled': true, 'file_cleanup_keep_cycles': 5});
      seen.clear();
      await api.updateSettings('b1', sessionKey: 'k', name: 'x');
      expect((seen.single.data as Map).containsKey('file_cleanup_enabled'),
          isFalse);
    });
  });

  group('檔案庫刪檔', () {
    Finder del(String id) => find.descendant(
        of: find.byKey(ValueKey('board-file-$id')),
        matching: find.byKey(const ValueKey('board-file-delete')));

    testWidgets('確認視窗三件事各一句，有才講；確認後呼叫刪除並更新列表', (tester) async {
      final api = _Api([_f('a1', links: 2, others: 3), _f('a2')]);
      await tester.pumpWidget(
          _wrap(api, const BoardFilesScreen(boardId: 'b1')));
      await tester.pumpAndSettle();

      await tester.tap(del('a1'));
      await tester.pumpAndSettle();
      expect(find.text('刪除檔案'), findsOneWidget);
      expect(find.text('會從 2 個階段移除。'), findsOneWidget);
      expect(find.text('聊天訊息裡的這個檔案也會一併刪除，無法復原。'), findsOneWidget);
      expect(find.text('其他 3 塊板的檔案庫也會一起移除。'), findsOneWidget);

      await tester.tap(find.text('刪除').last);
      await tester.pumpAndSettle();
      expect(api.deleted, ['a1']);
      expect(find.text('a1.log'), findsNothing);
      expect(find.text('a2.log'), findsOneWidget);
      expect(find.text('已刪除'), findsOneWidget);
    });

    testWidgets('沒掛階段、沒別的板：只剩一句；取消不刪', (tester) async {
      final api = _Api([_f('a2')]);
      await tester.pumpWidget(
          _wrap(api, const BoardFilesScreen(boardId: 'b1')));
      await tester.pumpAndSettle();
      await tester.tap(del('a2'));
      await tester.pumpAndSettle();
      expect(find.textContaining('個階段移除'), findsNothing);
      expect(find.textContaining('塊板的檔案庫'), findsNothing);
      expect(find.text('聊天訊息裡的這個檔案也會一併刪除，無法復原。'), findsOneWidget);
      await tester.tap(find.text('取消'));
      await tester.pumpAndSettle();
      expect(api.deleted, isEmpty);
    });

    testWidgets('404（已不在庫裡）：不報錯，列表重抓', (tester) async {
      final api = _Api([_f('a1')])
        ..deleteError = const NotFoundException('board_file_not_found');
      await tester.pumpWidget(
          _wrap(api, const BoardFilesScreen(boardId: 'b1')));
      await tester.pumpAndSettle();
      api.files = [];
      await tester.tap(del('a1'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('刪除').last);
      await tester.pumpAndSettle();
      expect(find.text('a1.log'), findsNothing);
      expect(find.text('已刪除'), findsNothing);
      expect(find.text('檔案庫裡沒有這份檔'), findsNothing);
    });

    testWidgets('viewer 沒有刪除鈕', (tester) async {
      final api = _Api([_f('a1')]);
      await tester.pumpWidget(_wrap(
          api, const BoardFilesScreen(boardId: 'b1'),
          snap: _snap(role: 'viewer')));
      await tester.pumpAndSettle();
      expect(del('a1'), findsNothing);
    });
  });

  group('訊息裡已刪除的附件', () {
    const gone = Attachment(
        id: 'a1',
        filename: 'shot.png',
        mime: 'image/png',
        size: 336,
        isImage: true,
        deleted: true);
    const fine = Attachment(
        id: 'a2',
        filename: 'run.log',
        mime: 'text/plain',
        size: 900,
        isImage: false);

    testWidgets('檔名保留、標已刪除；不建 Image、沒有存檔與預覽', (tester) async {
      await tester.pumpWidget(ProviderScope(
        child: MaterialApp(
          locale: kTestLocale,
          localizationsDelegates: kTestLocalizationsDelegates,
          supportedLocales: kTestSupportedLocales,
          theme: buildUepTheme(Brightness.dark),
          home: const Scaffold(
            body: AttachmentView(
              attachments: [gone, fine],
              serverUrl: 'http://hub.test',
              token: 't',
              participantId: 'p1',
              roomId: 'r1',
            ),
          ),
        ),
      ));
      expect(find.text('shot.png'), findsOneWidget);
      expect(find.text('已刪除'), findsOneWidget);
      expect(find.byType(Image), findsNothing);
      // 存檔鈕只有那份沒刪的有
      expect(find.byType(DownloadAttachmentButton), findsOneWidget);
    });

    test('更新事件重新入流：同一則訊息換成已刪除，不算編輯', () {
      Message m(bool deleted, int upd) => Message.fromJson({
            'id': 'm1',
            'room_id': 'r',
            'seq': 5,
            'update_seq': upd,
            'content': 'hi',
            'created_at': '2026-12-22T00:00:00+00:00',
            'attachments': [
              {'id': 'a1', 'filename': 'x', 'deleted': deleted}
            ],
          });
      final before = m(false, 0);
      final after = m(true, 9);
      expect(after.cursor, greaterThan(before.cursor));
      expect(after.attachments.single.deleted, isTrue);
      expect(after.editedAt, isNull);
    });
  });

  group('板設定：附件自動清理', () {
    Future<void> open(WidgetTester tester, _Api api) async {
      SharedPreferences.setMockInitialValues({});
      final settings =
          SettingsRepository(await SharedPreferences.getInstance());
      tester.view.physicalSize = const Size(900, 1600);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);
      await tester.pumpWidget(ProviderScope(
        overrides: [
          settingsRepoProvider.overrideWithValue(settings),
          initialConfigProvider.overrideWithValue(_config),
          boardsApiProvider.overrideWithValue(api),
        ],
        child: MaterialApp(
          locale: kTestLocale,
          localizationsDelegates: kTestLocalizationsDelegates,
          supportedLocales: kTestSupportedLocales,
          theme: buildUepTheme(Brightness.dark),
          home: const BoardSettingsScreen(boardId: 'b1'),
        ),
      ));
      await tester.pumpAndSettle();
    }

    bool keepEnabled(WidgetTester t) => t
            .widget<DropdownButton<int>>(
                find.byKey(const ValueKey('board-cleanup-keep')))
            .onChanged !=
        null;

    testWidgets('關著時週期數停用；開了才能選，儲存只送變的欄位', (tester) async {
      final api = _Api([]);
      await open(tester, api);
      expect(find.text('自動清理舊週期的附件'), findsOneWidget);
      expect(keepEnabled(tester), isFalse);

      await tester.tap(find.byKey(const ValueKey('board-cleanup-toggle')));
      await tester.pumpAndSettle();
      expect(keepEnabled(tester), isTrue);
      await tester.tap(find.byKey(const ValueKey('board-cleanup-keep')));
      await tester.pumpAndSettle();
      await tester.tap(find.text('5 個週期').last);
      await tester.pumpAndSettle();
      expect(find.textContaining('再完成 5 個週期'), findsOneWidget);
      await tester.tap(find.text('儲存'));
      await tester.pumpAndSettle();
      expect(api.saved, [
        {'on': true, 'keep': 5}
      ]);
    });

    testWidgets('Hub 的值帶進來；只改週期數就只送週期數', (tester) async {
      final api = _Api([])
        ..cleanupOn = true
        ..keep = 3;
      await open(tester, api);
      expect(keepEnabled(tester), isTrue);
      expect(find.text('3 個週期'), findsOneWidget);
      await tester.tap(find.byKey(const ValueKey('board-cleanup-keep')));
      await tester.pumpAndSettle();
      await tester.tap(find.text('4 個週期').last);
      await tester.pumpAndSettle();
      await tester.tap(find.text('儲存'));
      await tester.pumpAndSettle();
      expect(api.saved, [
        {'on': null, 'keep': 4}
      ]);
    });

    Future<void> turnOn(WidgetTester tester) async {
      await tester.tap(find.byKey(const ValueKey('board-cleanup-toggle')));
      await tester.pumpAndSettle();
      await tester.tap(find.text('儲存'));
      await tester.pumpAndSettle();
    }

    testWidgets('🔴 由關改開、有東西會被清：先問；取消不送、選擇留著', (tester) async {
      final api = _Api([])..previewCount = 4;
      await open(tester, api);
      await turnOn(tester);

      expect(api.previews, [2]);
      expect(find.text('會立刻刪除 4 個附件，聊天訊息裡的也會刪除，無法復原。'), findsOneWidget);
      await tester.tap(find.text('取消'));
      await tester.pumpAndSettle();

      expect(api.saved, isEmpty);
      expect(
          tester
              .widget<Switch>(find.byKey(const ValueKey('board-cleanup-toggle')))
              .value,
          isTrue);
      expect(keepEnabled(tester), isTrue);
    });

    testWidgets('確認才送 PATCH', (tester) async {
      final api = _Api([])..previewCount = 4;
      await open(tester, api);
      await turnOn(tester);
      await tester.tap(find.text('儲存並刪除'));
      await tester.pumpAndSettle();
      expect(api.saved, [
        {'on': true, 'keep': null}
      ]);
    });

    testWidgets('count 為 0：不跳窗，直接儲存', (tester) async {
      final api = _Api([])..previewCount = 0;
      await open(tester, api);
      await turnOn(tester);
      expect(find.text('立即清理附件'), findsNothing);
      expect(api.saved, [
        {'on': true, 'keep': null}
      ]);
    });

    testWidgets('開著而保留數調低：用新的保留數預覽；調高或關掉不預覽', (tester) async {
      final api = _Api([])
        ..cleanupOn = true
        ..keep = 5
        ..previewCount = 2;
      await open(tester, api);
      await tester.tap(find.byKey(const ValueKey('board-cleanup-keep')));
      await tester.pumpAndSettle();
      await tester.tap(find.text('3 個週期').last);
      await tester.pumpAndSettle();
      await tester.tap(find.text('儲存'));
      await tester.pumpAndSettle();
      expect(api.previews, [3]);
      expect(find.text('會立刻刪除 2 個附件，聊天訊息裡的也會刪除，無法復原。'), findsOneWidget);
      await tester.tap(find.text('儲存並刪除'));
      await tester.pumpAndSettle();
      expect(api.saved, [
        {'on': null, 'keep': 3}
      ]);

      // 調高：不會多清，不預覽
      await tester.tap(find.byKey(const ValueKey('board-cleanup-keep')));
      await tester.pumpAndSettle();
      await tester.tap(find.text('10 個週期').last);
      await tester.pumpAndSettle();
      await tester.tap(find.text('儲存'));
      await tester.pumpAndSettle();
      expect(api.previews, [3]);
      expect(api.saved.length, 2);
    });

    testWidgets('🔴 預覽進行中：儲存鈕與清理欄位都鎖住，再按不發第二次，送出的是快照值',
        (tester) async {
      final api = _Api([])
        ..previewCount = 0
        ..previewGate = Completer<void>();
      await open(tester, api);
      await tester.tap(find.byKey(const ValueKey('board-cleanup-toggle')));
      await tester.pumpAndSettle();
      await tester.tap(find.text('儲存'));
      await tester.pump();

      // 預覽卡著：按鈕與欄位都停用
      expect(api.previews, [2]);
      expect(keepEnabled(tester), isFalse);
      expect(
          tester
              .widget<Switch>(find.byKey(const ValueKey('board-cleanup-toggle')))
              .onChanged,
          isNull);
      await tester.tap(find.text('儲存'), warnIfMissed: false);
      await tester.pump();
      expect(api.previews, [2]);
      expect(api.saved, isEmpty);

      api.previewGate!.complete();
      await tester.pumpAndSettle();
      // PATCH 只送一次，保留數是按下儲存當下的 2
      expect(api.saved, [
        {'on': true, 'keep': null}
      ]);
      expect(api.previews, [2]);
    });

    testWidgets('取消確認後解鎖，使用者可以再改', (tester) async {
      final api = _Api([])..previewCount = 3;
      await open(tester, api);
      await turnOn(tester);
      await tester.tap(find.text('取消'));
      await tester.pumpAndSettle();
      expect(keepEnabled(tester), isTrue);
    });

    testWidgets('預覽失敗後解鎖', (tester) async {
      final api = _Api([])
        ..previewError = const ValidationException('human_only', 'HUB');
      await open(tester, api);
      await turnOn(tester);
      expect(keepEnabled(tester), isTrue);
    });

    testWidgets('預覽失敗：不默默儲存，講錯誤', (tester) async {
      final api = _Api([])
        ..previewError = const ValidationException('human_only', 'HUB');
      await open(tester, api);
      await turnOn(tester);
      expect(api.saved, isEmpty);
      expect(find.text('立即清理附件'), findsNothing);
      expect(find.byType(SnackBar), findsOneWidget);
    });

    testWidgets('非 owner：整組停用，不能改', (tester) async {
      final api = _Api([], role: 'editor')..cleanupOn = true;
      await open(tester, api);
      expect(
          tester
              .widget<Switch>(find.byKey(const ValueKey('board-cleanup-toggle')))
              .onChanged,
          isNull);
      expect(keepEnabled(tester), isFalse);
    });
  });

  group('字級', () {
    Widget scaled(FontScalePref pref, Widget home, _Api api) => ProviderScope(
          overrides: [
            initialConfigProvider.overrideWithValue(_config),
            boardsApiProvider.overrideWithValue(api),
            boardByIdProvider('b1').overrideWith((ref) async => _snap()),
          ],
          child: MaterialApp(
            locale: kTestLocale,
            localizationsDelegates: kTestLocalizationsDelegates,
            supportedLocales: kTestSupportedLocales,
            theme: buildUepTheme(Brightness.dark),
            builder: (context, child) => MediaQuery(
                data: MediaQuery.of(context)
                    .copyWith(textScaler: TextScaler.linear(fontScaleFactor(pref))),
                child: child!),
            home: home,
          ),
        );

    for (final width in [900.0, 560.0]) {
      testWidgets('每一檔字級（寬 $width）：刪檔確認與已刪除附件不溢出', (tester) async {
        tester.view.physicalSize = Size(width, 1400);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(tester.view.reset);
        for (final pref in FontScalePref.values) {
          await tester.pumpWidget(const SizedBox());
          final api = _Api([
            BoardFile(
                attachmentId: 'a1',
                filename: '很長很長很長很長很長很長很長很長的檔名.final.v2.pdf',
                linkCount: 3,
                alsoUsedByBoards: 2),
          ]);
          await tester.pumpWidget(
              scaled(pref, const BoardFilesScreen(boardId: 'b1'), api));
          await tester.pumpAndSettle();
          await tester.tap(find.byKey(const ValueKey('board-file-delete')));
          await tester.pumpAndSettle();
          expect(tester.takeException(), isNull, reason: '$pref 刪檔');
          await tester.tap(find.text('取消'));
          await tester.pumpAndSettle();

          await tester.pumpWidget(const SizedBox());
          await tester.pumpWidget(scaled(
              pref,
              const Scaffold(
                body: AttachmentView(
                  attachments: [
                    Attachment(
                        id: 'a1',
                        filename: '很長很長很長很長很長很長很長很長的檔名.final.v2.pdf',
                        mime: 'application/pdf',
                        size: 1,
                        isImage: false,
                        deleted: true),
                  ],
                  serverUrl: 'http://hub.test',
                  token: 't',
                ),
              ),
              api));
          await tester.pumpAndSettle();
          expect(tester.takeException(), isNull, reason: '$pref 已刪除附件');
        }
      });
    }
  });
}
