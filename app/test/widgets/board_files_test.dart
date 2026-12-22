import 'dart:async';

import 'package:chatroom_app/api/attachments_api.dart';
import 'package:chatroom_app/api/board_api.dart';
import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/core/errors/api_exception.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/l10n/app_localizations.dart';
import 'package:chatroom_app/models/board.dart';
import 'package:chatroom_app/models/board_file.dart';
import 'package:chatroom_app/models/stage_file.dart';
import 'package:chatroom_app/screens/board/board_files_screen.dart';
import 'package:chatroom_app/screens/board/board_screen.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/board_providers.dart';
import 'package:chatroom_app/state/messages_providers.dart';
import 'package:chatroom_app/widgets/board_files.dart';
import 'package:chatroom_app/widgets/stage_files.dart';
import 'package:desktop_drop/desktop_drop.dart';
import 'package:dio/dio.dart';
import 'package:file_picker/file_picker.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_riverpod/misc.dart' show Override;
import 'package:flutter_test/flutter_test.dart';

import '../helpers/l10n.dart';

/// 任務板檔案庫：清單、搜尋、隱藏、掛到階段、改名／備註、從檔案庫挑、
/// 上傳進庫，以及板有變動時不吃使用者正在操作的狀態。

const _config = AppConfig(
  serverUrl: 'http://hub.test',
  token: 'tok',
  themeMode: ThemeModePref.dark,
  preferredName: 'Bernie',
  deviceKey: 'device-key',
);

BoardFile _f(
  String id, {
  String filename = '',
  String displayName = '',
  String note = '',
  bool hidden = false,
  bool archived = false,
  bool attached = true,
  List<(String, String)> stages = const [],
  String room = 'Alpha',
}) =>
    BoardFile(
      attachmentId: id,
      filename: filename.isEmpty ? '$id.log' : filename,
      mime: 'text/plain',
      size: 900,
      displayName: displayName,
      note: note,
      hidden: hidden,
      sourceRoom: BoardFileSourceRoom(
          id: 'r1',
          name: room,
          status: archived ? 'archived' : 'active',
          archived: archived,
          attached: attached),
      stages: [
        for (final (cid, title) in stages)
          BoardFileStageRef(checklistId: cid, title: title, fileId: 'sf-$cid'),
      ],
    );

/// o1（進行中）底下兩個階段；o2（審核中＝凍結）底下一個階段。
BoardSnapshot _snap({String role = 'editor', String outcome = ''}) =>
    const BoardSnapshot().merge(BoardDelta.fromJson({
      'board_seq': 10,
      'full': true,
      'board_id': 'b1',
      'my_role': role,
      if (outcome.isNotEmpty) 'outcome': outcome,
      'objectives': [
        {'id': 'o1', 'title': '週期一', 'status': 'active'},
        {'id': 'o2', 'title': '週期二', 'status': 'review'},
      ],
      'checklists': [
        {'id': 'c1', 'objective_id': 'o1', 'title': '開著的階段', 'status': 'open'},
        {'id': 'c2', 'objective_id': 'o1', 'title': '另一個階段', 'status': 'open'},
        {'id': 'c3', 'objective_id': 'o2', 'title': '凍結階段', 'status': 'open'},
      ],
      'tasks': const [],
    }));

class _FakeBoardsApi extends BoardsApi {
  _FakeBoardsApi(this.files) : super(Dio());

  List<BoardFile> files;
  int listCalls = 0;
  final updates = <(String, String, String?, String?, bool?)>[];
  final registered = <String>[];
  final attached = <(String, String, String)>[];
  Object? attachError;

  @override
  Future<List<BoardFile>> boardFiles(
    String boardId, {
    bool includeHidden = false,
    String? participantId,
    String? sessionKey,
  }) async {
    listCalls++;
    return List.of(files);
  }

  @override
  Future<BoardFileUpdated> updateBoardFile(
    String boardId,
    String attachmentId, {
    String? displayName,
    String? note,
    bool? hidden,
    String? participantId,
    String? sessionKey,
  }) async {
    updates.add((boardId, attachmentId, displayName, note, hidden));
    files = [
      for (final f in files)
        if (f.attachmentId == attachmentId)
          BoardFile(
            attachmentId: f.attachmentId,
            filename: f.filename,
            mime: f.mime,
            size: f.size,
            displayName: displayName ?? f.displayName,
            note: note ?? f.note,
            hidden: hidden ?? f.hidden,
            sourceRoom: f.sourceRoom,
            stages: f.stages,
          )
        else
          f,
    ];
    return const BoardFileUpdated(changed: true);
  }

  @override
  Future<BoardFileRegistered> registerBoardFile(
    String boardId, {
    required String attachmentId,
    String? participantId,
    String? sessionKey,
  }) async {
    registered.add(attachmentId);
    return const BoardFileRegistered(created: true);
  }

  @override
  Future<StageFile> addStageFile(
    String boardId,
    String checklistId, {
    required String attachmentId,
    String note = '',
    String? participantId,
    String? sessionKey,
  }) async {
    if (attachError != null) throw attachError!;
    attached.add((boardId, checklistId, attachmentId));
    return StageFile(
        id: 'sf',
        checklistId: checklistId,
        attachmentId: attachmentId,
        filename: '');
  }
}

class _FakeAttachmentsApi extends AttachmentsApi {
  _FakeAttachmentsApi() : super(Dio());

  final uploaded = <String>[];
  String? failOn;

  @override
  Future<UploadedAttachment> uploadPath(
    String roomId, {
    required String participantId,
    required String path,
    required String filename,
    String? mime,
    ProgressCallback? onProgress,
    CancelToken? cancelToken,
  }) async {
    uploaded.add(filename);
    if (filename == failOn) throw const AttachmentTooLargeException('太大');
    return UploadedAttachment(
        id: 'up-$filename', filename: filename, mime: mime ?? '', size: 0);
  }
}

final class _PickedFile extends PlatformFile {
  _PickedFile(this.name, this._path);

  @override
  final String name;
  final String _path;

  @override
  String? get path => _path;

  @override
  Uri get uri => Uri.file(_path, windows: true);

  @override
  get xFile => throw UnimplementedError();

  @override
  Future<int> length() async => 0;

  @override
  Future<Uint8List> readAsBytes() async => Uint8List(0);

  @override
  Stream<Uint8List> readAsByteStream() => const Stream.empty();
}

List<Override> _overrides(
  _FakeBoardsApi api,
  BoardSnapshot snap, {
  String? roomId,
  _FakeAttachmentsApi? attachments,
}) =>
    [
      initialConfigProvider.overrideWithValue(_config),
      boardsApiProvider.overrideWithValue(api),
      if (attachments != null)
        attachmentsApiProvider.overrideWithValue(attachments),
      identityProvider.overrideWith((ref, roomId) async =>
          (participantId: 'p-$roomId', displayName: '艾斯維爾')),
      if (roomId != null) ...[
        boardProvider(roomId).overrideWith((ref) async => snap),
        boardParticipantIdProvider(roomId).overrideWith((ref) async => 'p1'),
      ] else
        boardByIdProvider('b1').overrideWith((ref) async => snap),
    ];

Widget _wrap(List<Override> overrides, Widget home) => ProviderScope(
      overrides: overrides,
      child: MaterialApp(
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: kTestSupportedLocales,
        theme: buildUepTheme(Brightness.dark),
        home: home,
      ),
    );

Widget _screen(_FakeBoardsApi api, BoardSnapshot snap,
        {String? roomId, _FakeAttachmentsApi? attachments}) =>
    _wrap(
      _overrides(api, snap, roomId: roomId, attachments: attachments),
      BoardFilesScreen(boardId: 'b1', roomId: roomId),
    );

Finder _inRow(String id, String key) => find.descendant(
    of: find.byKey(ValueKey('board-file-$id')),
    matching: find.byKey(ValueKey(key)));

ProviderContainer _container(WidgetTester tester) =>
    ProviderScope.containerOf(tester.element(find.byType(Scaffold).first));

/// 把板的水位推進一格——板在別處有變動時 WS 會做的事。
void _bumpBoard(WidgetTester tester, int seq) {
  _container(tester).read(boardCacheProvider.notifier).apply(
      'b1', BoardDelta.fromJson({'board_seq': seq, 'board_id': 'b1'}));
}

/// 桌面平台版的 testWidgets：拖放落點只在桌面掛。**一定要在測試本體裡還原**
/// （框架在 addTearDown 之前就檢查這個變數）。
void _desktopTestWidgets(
    String name, Future<void> Function(WidgetTester tester) body) {
  testWidgets(name, (tester) async {
    debugDefaultTargetPlatformOverride = TargetPlatform.windows;
    try {
      await body(tester);
    } finally {
      debugDefaultTargetPlatformOverride = null;
    }
  });
}

void main() {
  group('檔案庫清單', () {
    testWidgets('顯示名優先、沒有就用檔名；大小、來源房、掛在哪些階段', (tester) async {
      final api = _FakeBoardsApi([
        _f('a1',
            filename: 'run.log', stages: [('c1', '開著的階段')], note: '對照用'),
        _f('a2', filename: 'spec.pdf', displayName: '規格書'),
      ]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();

      expect(find.text('run.log'), findsOneWidget);
      expect(find.text('規格書'), findsOneWidget);
      // 改過名的那份，原檔名留在下面
      expect(find.text('spec.pdf'), findsOneWidget);
      expect(find.text('900 B'), findsNWidgets(2));
      expect(find.text('來源：Alpha'), findsNWidgets(2));
      expect(find.text('掛在 開著的階段'), findsOneWidget);
      expect(find.text('對照用'), findsOneWidget);
    });

    testWidgets('空檔案庫：一句空狀態', (tester) async {
      await tester.pumpWidget(_screen(_FakeBoardsApi([]), _snap()));
      await tester.pumpAndSettle();
      expect(find.text('檔案庫還沒有檔案'), findsOneWidget);
    });

    testWidgets('來源房已封存、已解除掛接都標出來；正常的不標', (tester) async {
      final api = _FakeBoardsApi([
        _f('a1', archived: true),
        _f('a2', attached: false),
        _f('a3'),
      ]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();

      expect(find.text('來源房已封存'), findsOneWidget);
      expect(find.text('來源房已解除'), findsOneWidget);
      expect(
          find.descendant(
              of: find.byKey(const ValueKey('board-file-a1')),
              matching: find.text('來源房已封存')),
          findsOneWidget);
      expect(
          find.descendant(
              of: find.byKey(const ValueKey('board-file-a3')),
              matching: find.textContaining('來源房已')),
          findsNothing);
    });

    testWidgets('搜尋：比對顯示名、檔名、備註；沒有結果講一句', (tester) async {
      final api = _FakeBoardsApi([
        _f('a1', filename: 'run.log', note: '對照用'),
        _f('a2', filename: 'spec.pdf', displayName: '規格書'),
      ]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();
      final search = find.byKey(const ValueKey('board-files-search'));

      await tester.enterText(search, '規格');
      await tester.pump();
      expect(find.text('規格書'), findsOneWidget);
      expect(find.text('run.log'), findsNothing);

      await tester.enterText(search, 'RUN');
      await tester.pump();
      expect(find.text('run.log'), findsOneWidget);
      expect(find.text('規格書'), findsNothing);

      await tester.enterText(search, '對照');
      await tester.pump();
      expect(find.text('run.log'), findsOneWidget);

      await tester.enterText(search, '查無此檔');
      await tester.pump();
      expect(find.text('沒有符合的檔案'), findsOneWidget);
    });

    testWidgets('隱藏的預設不顯示；「顯示已隱藏」切換後出現並標出來', (tester) async {
      final api = _FakeBoardsApi([_f('a1'), _f('a2', hidden: true)]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();
      expect(find.text('a1.log'), findsOneWidget);
      expect(find.text('a2.log'), findsNothing);

      await tester.tap(find.byKey(const ValueKey('board-files-show-hidden')));
      await tester.pumpAndSettle();
      expect(find.text('a2.log'), findsOneWidget);
      expect(find.text('已隱藏'), findsOneWidget);
      // 切換是前端的事，不重打 API
      expect(api.listCalls, 1);
    });

    testWidgets('隱藏：只送 hidden，之後該列從預設清單消失', (tester) async {
      final api = _FakeBoardsApi([_f('a1'), _f('a2')]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();

      await tester.tap(_inRow('a1', 'board-file-hide'));
      await tester.pumpAndSettle();

      expect(api.updates, [('b1', 'a1', null, null, true)]);
      expect(find.text('a1.log'), findsNothing);
      expect(find.text('a2.log'), findsOneWidget);
    });

    testWidgets('取消隱藏：隱藏的那列按下去送 hidden=false', (tester) async {
      final api = _FakeBoardsApi([_f('a1', hidden: true)]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const ValueKey('board-files-show-hidden')));
      await tester.pumpAndSettle();

      await tester.tap(_inRow('a1', 'board-file-hide'));
      await tester.pumpAndSettle();
      expect(api.updates, [('b1', 'a1', null, null, false)]);
    });
  });

  group('改顯示名與備註', () {
    testWidgets('現有值當預設；只送改過的欄位', (tester) async {
      final api = _FakeBoardsApi([_f('a1', note: '舊備註')]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();

      await tester.tap(_inRow('a1', 'board-file-edit'));
      await tester.pumpAndSettle();
      expect(
          tester
              .widget<TextField>(
                  find.byKey(const ValueKey('board-file-edit-note')))
              .controller!
              .text,
          '舊備註');

      await tester.enterText(
          find.byKey(const ValueKey('board-file-edit-name')), '新名字');
      await tester.tap(find.text('儲存'));
      await tester.pumpAndSettle();

      expect(api.updates, [('b1', 'a1', '新名字', null, null)]);
      expect(find.text('新名字'), findsOneWidget);
    });

    testWidgets('沒改任何東西按儲存：不送（Hub 對空的 PATCH 回 422）', (tester) async {
      final api = _FakeBoardsApi([_f('a1', note: '舊備註')]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();

      await tester.tap(_inRow('a1', 'board-file-edit'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('儲存'));
      await tester.pumpAndSettle();
      expect(api.updates, isEmpty);
    });

    testWidgets('把備註清成空字串是有意的：照送', (tester) async {
      final api = _FakeBoardsApi([_f('a1', note: '舊備註')]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();

      await tester.tap(_inRow('a1', 'board-file-edit'));
      await tester.pumpAndSettle();
      await tester.enterText(
          find.byKey(const ValueKey('board-file-edit-note')), '');
      await tester.tap(find.text('儲存'));
      await tester.pumpAndSettle();
      expect(api.updates, [('b1', 'a1', null, '', null)]);
    });
  });

  group('掛到階段', () {
    testWidgets('已掛著的與凍結週期底下的階段列出但不可選；選開著的就掛上', (tester) async {
      final api = _FakeBoardsApi([
        _f('a1', stages: [('c1', '開著的階段')]),
      ]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();

      await tester.tap(_inRow('a1', 'board-file-attach'));
      await tester.pumpAndSettle();
      expect(find.text('週期一 · 已掛上'), findsOneWidget);
      expect(find.text('週期二 · 週期已收尾'), findsOneWidget);

      await tester.tap(find.text('凍結階段'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('開著的階段'));
      await tester.pumpAndSettle();
      // 不可選的點了沒反應：對話框還在，也沒有打 API
      expect(find.text('加到階段'), findsOneWidget);
      expect(api.attached, isEmpty);

      await tester.tap(find.text('另一個階段'));
      await tester.pumpAndSettle();
      expect(api.attached, [('b1', 'c2', 'a1')]);
      expect(find.text('已掛到階段：另一個階段'), findsOneWidget);
    });

    testWidgets('畫面是舊的、選到後來才凍結的週期：Hub 回 objective_closed，講明確的一句',
        (tester) async {
      final api = _FakeBoardsApi([_f('a1')])
        ..attachError =
            const ConflictException('objective_closed', 'objective is closed');
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();

      await tester.tap(_inRow('a1', 'board-file-attach'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('開著的階段'));
      await tester.pumpAndSettle();

      expect(find.text('週期已收尾，先打回才能改動。'), findsOneWidget);
      expect(find.textContaining('已掛到階段'), findsNothing);
    });
  });

  group('唯讀與軸', () {
    _desktopTestWidgets('viewer：能看，改名／隱藏／掛階段／上傳都不出現', (tester) async {
      final api = _FakeBoardsApi([_f('a1')]);
      await tester
          .pumpWidget(_screen(api, _snap(role: 'viewer'), roomId: 'r1'));
      await tester.pumpAndSettle();

      expect(find.text('a1.log'), findsOneWidget);
      expect(find.byKey(const ValueKey('board-file-edit')), findsNothing);
      expect(find.byKey(const ValueKey('board-file-hide')), findsNothing);
      expect(find.byKey(const ValueKey('board-file-attach')), findsNothing);
      expect(find.byKey(const ValueKey('board-files-upload')), findsNothing);
      expect(find.byType(DropTarget), findsNothing);
    });

    testWidgets('已收尾的板：同樣唯讀', (tester) async {
      final api = _FakeBoardsApi([_f('a1')]);
      await tester.pumpWidget(
          _screen(api, _snap(outcome: 'completed'), roomId: 'r1'));
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('board-file-edit')), findsNothing);
      expect(find.byKey(const ValueKey('board-files-upload')), findsNothing);
    });

    _desktopTestWidgets('房軸、可寫、桌面：上傳鈕與拖放落點都在', (tester) async {
      final api = _FakeBoardsApi([_f('a1')]);
      await tester.pumpWidget(_screen(api, _snap(), roomId: 'r1'));
      await tester.pumpAndSettle();
      expect(find.text('上傳檔案'), findsOneWidget);
      expect(find.byType(DropTarget), findsOneWidget);
      expect(find.byKey(const ValueKey('board-file-edit')), findsOneWidget);
    });

    _desktopTestWidgets('板軸沒有房：可看、可改、可掛階段，但沒有上傳也沒有拖放', (tester) async {
      final api = _FakeBoardsApi([_f('a1')]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();
      expect(find.text('上傳檔案'), findsNothing);
      expect(find.byType(DropTarget), findsNothing);
      expect(find.byKey(const ValueKey('board-file-edit')), findsOneWidget);
      expect(find.byKey(const ValueKey('board-file-hide')), findsOneWidget);
      expect(find.byKey(const ValueKey('board-file-attach')), findsOneWidget);
    });
  });

  group('板有變動時', () {
    testWidgets('🔴 板水位前進：清單重抓，搜尋字與「顯示已隱藏」不被吃掉', (tester) async {
      final api = _FakeBoardsApi([
        _f('a1', filename: 'run.log'),
        _f('a2', filename: 'spec.pdf', displayName: '規格書'),
        _f('a3', filename: 'old.png', hidden: true),
      ]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const ValueKey('board-files-show-hidden')));
      await tester.pumpAndSettle();
      await tester.enterText(
          find.byKey(const ValueKey('board-files-search')), '規格');
      await tester.pump();
      expect(api.listCalls, 1);

      // 別處登記了一份新的、符合同一個搜尋字的檔
      api.files = [...api.files, _f('a4', displayName: '規格附錄')];
      _bumpBoard(tester, 11);
      await tester.pump();
      // 重抓期間舊清單還在，不是一片轉圈圈
      expect(find.text('規格書'), findsOneWidget);
      expect(find.byType(CircularProgressIndicator), findsNothing);
      await tester.pumpAndSettle();

      expect(api.listCalls, 2);
      expect(find.text('規格附錄'), findsOneWidget);
      expect(
          tester
              .widget<TextField>(
                  find.byKey(const ValueKey('board-files-search')))
              .controller!
              .text,
          '規格');
      expect(
          tester
              .widget<Switch>(
                  find.byKey(const ValueKey('board-files-show-hidden')))
              .value,
          isTrue);
    });

    testWidgets('自己寫入成功後清單跟著更新（沒掛房的板沒有 WS）', (tester) async {
      final api = _FakeBoardsApi([_f('a1')]);
      await tester.pumpWidget(_screen(api, _snap()));
      await tester.pumpAndSettle();
      await tester.tap(_inRow('a1', 'board-file-hide'));
      await tester.pumpAndSettle();
      expect(api.listCalls, 2);
    });
  });

  group('從檔案庫挑（階段素材列）', () {
    Widget host(_FakeBoardsApi api) => _wrap(
          _overrides(api, _snap()),
          Scaffold(
            body: Consumer(
              builder: (context, ref, _) => Builder(
                builder: (ctx) => TextButton(
                  onPressed: () => pickBoardFileForStage(
                    ctx,
                    boardId: 'b1',
                    roomId: null,
                    checklistId: 'c2',
                    attachedAttachmentIds: const {'a9'},
                    actions: ref.read(boardActionsByIdProvider('b1')),
                  ),
                  child: const Text('挑'),
                ),
              ),
            ),
          ),
        );

    testWidgets('只列未隱藏、且尚未掛在這個階段的檔；可搜尋；選了就掛上', (tester) async {
      final api = _FakeBoardsApi([
        _f('a1', filename: 'run.log'),
        _f('a2', filename: 'on-stage.log', stages: [('c2', '另一個階段')]),
        _f('a3', filename: 'hidden.log', hidden: true),
        _f('a9', filename: 'attached-now.log'),
        _f('a5', filename: 'spec.pdf', displayName: '規格書'),
      ]);
      await tester.pumpWidget(host(api));
      await tester.tap(find.text('挑'));
      await tester.pumpAndSettle();

      expect(find.text('run.log'), findsOneWidget);
      expect(find.text('規格書'), findsOneWidget);
      expect(find.text('on-stage.log'), findsNothing);
      expect(find.text('hidden.log'), findsNothing);
      // 板快照上已掛的（比檔案庫自己的 stages 新）也排除
      expect(find.text('attached-now.log'), findsNothing);

      await tester.enterText(
          find.byKey(const ValueKey('board-file-picker-search')), '規格');
      await tester.pump();
      expect(find.text('run.log'), findsNothing);

      await tester.tap(find.byKey(const ValueKey('pick-file-a5')));
      await tester.pumpAndSettle();
      expect(api.attached, [('b1', 'c2', 'a5')]);
    });

    testWidgets('🔴 板水位前進、清單重抓：搜尋字還在', (tester) async {
      final api = _FakeBoardsApi([
        _f('a1', filename: 'run.log'),
        _f('a5', filename: 'spec.pdf', displayName: '規格書'),
      ]);
      await tester.pumpWidget(host(api));
      await tester.tap(find.text('挑'));
      await tester.pumpAndSettle();
      await tester.enterText(
          find.byKey(const ValueKey('board-file-picker-search')), '規格');
      await tester.pump();

      api.files = [...api.files, _f('a6', displayName: '規格附錄')];
      _bumpBoard(tester, 11);
      await tester.pumpAndSettle();

      expect(api.listCalls, greaterThanOrEqualTo(2));
      expect(
          tester
              .widget<TextField>(
                  find.byKey(const ValueKey('board-file-picker-search')))
              .controller!
              .text,
          '規格');
      expect(find.text('規格附錄'), findsOneWidget);
      expect(find.text('run.log'), findsNothing);
    });

    testWidgets('沒有候選：講一句', (tester) async {
      final api = _FakeBoardsApi([_f('a3', hidden: true)]);
      await tester.pumpWidget(host(api));
      await tester.tap(find.text('挑'));
      await tester.pumpAndSettle();
      expect(find.text('檔案庫裡沒有可挑的檔'), findsOneWidget);
    });

    testWidgets('取消什麼都不打', (tester) async {
      final api = _FakeBoardsApi([_f('a1')]);
      await tester.pumpWidget(host(api));
      await tester.tap(find.text('挑'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('取消'));
      await tester.pumpAndSettle();
      expect(api.attached, isEmpty);
    });

    testWidgets('空階段、沒有新增只有挑的回呼：留一顆按鈕，不放空狀態文案', (tester) async {
      await tester.pumpWidget(_wrap(
        [initialConfigProvider.overrideWithValue(_config)],
        Scaffold(
          body: StageFilesList(
            boardId: 'b1',
            checklistId: 'c1',
            files: const [],
            actions: null,
            onPickFromLibrary: () {},
          ),
        ),
      ));
      expect(find.text('從檔案庫挑'), findsOneWidget);
      expect(find.text('新增素材'), findsNothing);
    });
  });

  group('任務板頁：入口與條件', () {
    BoardSnapshot s({String status = 'active', String role = 'editor'}) =>
        const BoardSnapshot().merge(BoardDelta.fromJson({
          'board_seq': 10,
          'full': true,
          'board_id': 'b1',
          'my_role': role,
          'objectives': [
            {'id': 'o1', 'title': '週期', 'status': status},
          ],
          'checklists': [
            {
              'id': 'c1',
              'objective_id': 'o1',
              'title': '開著的階段',
              'status': 'open'
            },
          ],
          'tasks': const [],
        }));

    Widget app(BoardSnapshot snap, {String? roomId}) => ProviderScope(
          overrides: [
            initialConfigProvider.overrideWithValue(_config),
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

    final pick = find.byKey(const ValueKey('stage-file-pick-library'));

    testWidgets('頁首有檔案庫入口', (tester) async {
      await tester.pumpWidget(app(s()));
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('board-files-entry')), findsOneWidget);
    });

    testWidgets('板軸可寫：有「從檔案庫挑」，沒有「新增素材」（沒有房不能上傳）', (tester) async {
      await tester.pumpWidget(app(s()));
      await tester.pumpAndSettle();
      expect(pick, findsOneWidget);
      expect(find.text('新增素材'), findsNothing);
    });

    testWidgets('房軸可寫：兩顆並排', (tester) async {
      await tester.pumpWidget(app(s(), roomId: 'r1'));
      await tester.pumpAndSettle();
      expect(pick, findsOneWidget);
      expect(find.text('新增素材'), findsOneWidget);
    });

    testWidgets('週期凍結：入口關閉', (tester) async {
      await tester.pumpWidget(app(s(status: 'review'), roomId: 'r1'));
      await tester.pumpAndSettle();
      expect(pick, findsNothing);
    });

    testWidgets('唯讀（viewer）：入口關閉', (tester) async {
      await tester.pumpWidget(app(s(role: 'viewer')));
      await tester.pumpAndSettle();
      expect(pick, findsNothing);
    });
  });

  group('上傳進庫（共用路徑）', () {
    Widget host(_FakeBoardsApi api, _FakeAttachmentsApi up,
            Completer<List<PlatformFile>> picking) =>
        _wrap(
          _overrides(api, _snap(), roomId: 'r1', attachments: up),
          Scaffold(
            body: Consumer(
              builder: (context, ref, _) => Builder(
                builder: (ctx) => TextButton(
                  onPressed: () => pickAndRegisterBoardFile(
                    ctx,
                    boardId: 'b1',
                    roomId: 'r1',
                    actions: ref.read(boardActionsProvider('r1')),
                    pickFiles: () => picking.future,
                  ),
                  child: const Text('傳'),
                ),
              ),
            ),
          ),
        );

    testWidgets('選檔 → 上傳到房 → 登記進庫，不掛階段', (tester) async {
      final api = _FakeBoardsApi([]);
      final up = _FakeAttachmentsApi();
      final picking = Completer<List<PlatformFile>>();
      await tester.pumpWidget(host(api, up, picking));
      await tester.tap(find.text('傳'));
      await tester.pump();

      picking.complete([
        _PickedFile('a.log', r'C:\tmp\a.log'),
        _PickedFile('b.png', r'C:\tmp\b.png'),
      ]);
      for (var i = 0; i < 6; i++) {
        await tester.pump();
      }

      expect(up.uploaded, ['a.log', 'b.png']);
      expect(api.registered, ['up-a.log', 'up-b.png']);
      expect(api.attached, isEmpty);
    });

    testWidgets('其中一個上傳失敗：說過了，其餘照常登記', (tester) async {
      final api = _FakeBoardsApi([]);
      final up = _FakeAttachmentsApi()..failOn = 'a.log';
      final picking = Completer<List<PlatformFile>>();
      await tester.pumpWidget(host(api, up, picking));
      await tester.tap(find.text('傳'));
      await tester.pump();

      picking.complete([
        _PickedFile('a.log', r'C:\tmp\a.log'),
        _PickedFile('b.png', r'C:\tmp\b.png'),
      ]);
      for (var i = 0; i < 6; i++) {
        await tester.pump();
      }

      expect(api.registered, ['up-b.png']);
      expect(find.text('太大'), findsOneWidget);
    });

    testWidgets('取消選檔：什麼都不傳', (tester) async {
      final api = _FakeBoardsApi([]);
      final up = _FakeAttachmentsApi();
      final picking = Completer<List<PlatformFile>>();
      await tester.pumpWidget(host(api, up, picking));
      await tester.tap(find.text('傳'));
      await tester.pump();
      picking.complete(const []);
      await tester.pump();
      expect(up.uploaded, isEmpty);
      expect(api.registered, isEmpty);
    });
  });

  group('錯誤訊息的轉換', () {
    Future<String> textOf(WidgetTester tester, ApiException e) async {
      late String out;
      await tester.pumpWidget(_wrap(
        [initialConfigProvider.overrideWithValue(_config)],
        Builder(builder: (context) {
          out = stageFileErrorText(AppLocalizations.of(context), e);
          return const SizedBox();
        }),
      ));
      return out;
    }

    testWidgets('檔案庫新 code 有自己的繁中訊息', (tester) async {
      expect(await textOf(tester, const NotFoundException('board_file_not_found')),
          '檔案庫裡沒有這份檔');
      expect(
          await textOf(
              tester, const ValidationException('board_file_patch_empty', 'x')),
          '沒有要改的內容');
      expect(
          await textOf(tester,
              const ConflictException('stage_file_room_mismatch', 'x')),
          '這份檔不屬於這塊板');
    });
  });
}
