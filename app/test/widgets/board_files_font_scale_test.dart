import 'package:chatroom_app/api/board_api.dart';
import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/board.dart';
import 'package:chatroom_app/models/board_file.dart';
import 'package:chatroom_app/screens/board/board_files_screen.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/board_providers.dart';
import 'package:chatroom_app/widgets/board_files.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

import '../helpers/l10n.dart';

/// 檔案庫畫面、掛到階段對話框、改名對話框、從檔案庫挑對話框在 App 字級設定
/// 每一檔都不溢出（比照 settings_pages_font_scale_test）。
///
/// 測資刻意難看：很長的顯示名與檔名、封存＋已解除＋已隱藏三種標籤同時出現、
/// 掛在很多個階段、備註很長。

const _config = AppConfig(
  serverUrl: 'http://hub.test',
  token: 'tok',
  themeMode: ThemeModePref.dark,
  preferredName: 'Bernie',
  deviceKey: 'device-key',
);

const _longName = '去澳洲留學的超級長名字的那一份報告-很長很長很長很長很長很長.final.v2.pdf';

final _longFile = BoardFile(
    attachmentId: 'a1',
    filename: _longName,
    mime: 'application/pdf',
    size: 5 * 1024 * 1024,
    displayName: '$_longName 的顯示名也一樣很長很長很長',
    note: '這是一段不算短的備註，字級放大的時候一定要能換行而不是溢出畫面',
    sourceRoom: const BoardFileSourceRoom(
        id: 'r1',
        name: '一間名字也很長很長很長很長的工作房',
        status: 'archived',
        archived: true,
        attached: false),
    stages: [
      for (var i = 0; i < 5; i++)
        BoardFileStageRef(
            checklistId: 'c$i', title: '第 $i 個名字很長的階段', fileId: 'f$i'),
    ],
  );

final _files = [
  _longFile,
  // 隱藏的那份：同樣難看，三種標籤才會同時出現
  BoardFile(
    attachmentId: 'a3',
    filename: _longFile.filename,
    mime: _longFile.mime,
    size: _longFile.size,
    displayName: _longFile.displayName,
    note: _longFile.note,
    hidden: true,
    sourceRoom: _longFile.sourceRoom,
    stages: _longFile.stages,
  ),
  const BoardFile(
    attachmentId: 'a2',
    filename: 'run.log',
    mime: 'text/plain',
    size: 900,
    sourceRoom: BoardFileSourceRoom(id: 'r1', name: 'Alpha'),
  ),
];

final _snap = const BoardSnapshot().merge(BoardDelta.fromJson({
  'board_seq': 10,
  'full': true,
  'board_id': 'b1',
  'my_role': 'editor',
  'objectives': [
    {'id': 'o1', 'title': '一個名字很長很長很長的週期', 'status': 'active'},
    {'id': 'o2', 'title': '週期二', 'status': 'review'},
  ],
  'checklists': [
    {'id': 'c1', 'objective_id': 'o1', 'title': '開著的階段', 'status': 'open'},
    {'id': 'c3', 'objective_id': 'o2', 'title': '凍結階段', 'status': 'open'},
  ],
  'tasks': const [],
}));

class _FakeBoardsApi extends BoardsApi {
  _FakeBoardsApi() : super(Dio());

  @override
  Future<List<BoardFile>> boardFiles(
    String boardId, {
    bool includeHidden = false,
    String? participantId,
    String? sessionKey,
  }) async =>
      _files;
}

Widget _scaled(FontScalePref pref, Widget home) => ProviderScope(
      overrides: [
        initialConfigProvider.overrideWithValue(_config),
        boardsApiProvider.overrideWithValue(_FakeBoardsApi()),
        boardByIdProvider('b1').overrideWith((ref) async => _snap),
      ],
      child: MaterialApp(
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: kTestSupportedLocales,
        locale: kTestLocale,
        theme: buildUepTheme(Brightness.dark),
        // 與 app.dart 同一種套法：整個換掉 textScaler
        builder: (context, child) => MediaQuery(
          data: MediaQuery.of(context)
              .copyWith(textScaler: TextScaler.linear(fontScaleFactor(pref))),
          child: child!,
        ),
        home: home,
      ),
    );

void _setView(WidgetTester tester, double width) {
  tester.view.physicalSize = Size(width, 1400);
  tester.view.devicePixelRatio = 1.0;
  addTearDown(tester.view.reset);
}

void main() {
  for (final width in [900.0, 560.0]) {
    testWidgets('檔案庫頁：每一檔字級（寬 $width）不溢出，兩個對話框也是', (tester) async {
      _setView(tester, width);
      for (final pref in FontScalePref.values) {
        // 換一棵全新的樹：上一檔留下的「顯示已隱藏」不能帶進來
        await tester.pumpWidget(const SizedBox());
        await tester.pumpWidget(
            _scaled(pref, const BoardFilesScreen(boardId: 'b1')));
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull, reason: '$pref 清單');

        // 隱藏的那份也要排進去，三種標籤才會同時出現
        await tester
            .tap(find.byKey(const ValueKey('board-files-show-hidden')));
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull, reason: '$pref 顯示已隱藏');
        expect(find.text('來源房已封存'), findsNWidgets(2));
        expect(find.text('來源房已解除'), findsNWidgets(2));
        expect(find.text('已隱藏'), findsOneWidget);

        // 掛到階段
        await tester.tap(find.byKey(const ValueKey('board-file-attach')).first);
        await tester.pumpAndSettle();
        expect(find.text('加到階段'), findsOneWidget);
        expect(tester.takeException(), isNull, reason: '$pref 階段挑選');
        await tester.tap(find.text('取消'));
        await tester.pumpAndSettle();

        // 改名與備註
        await tester.tap(find.byKey(const ValueKey('board-file-edit')).first);
        await tester.pumpAndSettle();
        expect(find.text('改名與備註'), findsWidgets);
        expect(tester.takeException(), isNull, reason: '$pref 改名');
        await tester.tap(find.text('取消'));
        await tester.pumpAndSettle();
      }
    });

    testWidgets('從檔案庫挑對話框：每一檔字級（寬 $width）不溢出', (tester) async {
      _setView(tester, width);
      for (final pref in FontScalePref.values) {
        await tester.pumpWidget(_scaled(
          pref,
          Scaffold(
            body: Builder(
              builder: (ctx) => TextButton(
                onPressed: () => showDialog<void>(
                  context: ctx,
                  builder: (_) => const BoardFilePickerDialog(
                    filesKey: (boardId: 'b1', roomId: null),
                    checklistId: 'c9',
                  ),
                ),
                child: const Text('開'),
              ),
            ),
          ),
        ));
        await tester.tap(find.text('開'));
        await tester.pumpAndSettle();
        // a3 是隱藏的所以不列；長名字的 a1 與 a2 都在
        expect(find.text('run.log'), findsOneWidget);
        expect(find.text('來源房已封存'), findsOneWidget);
        expect(tester.takeException(), isNull, reason: '$pref');
        await tester.tap(find.text('取消'));
        await tester.pumpAndSettle();
      }
    });
  }
}
