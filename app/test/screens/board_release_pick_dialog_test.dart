import 'package:chatroom_app/api/board_api.dart';
import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/core/errors/api_exception.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/release.dart';
import 'package:chatroom_app/screens/board/board_release_dialog.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/board_providers.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

import '../helpers/l10n.dart';

/// 挑選上板（1.3.1 第 6 項）的對話框：階段清單、依賴提示、repo 自動納入。
///
/// 🔴 釘住的是**送出去的東西**：少帶一個 repo 是 409 `release_repo_missing`，
/// 多帶一個階段是上了使用者沒勾的東西。
class _FakeBoardApi extends BoardApi {
  _FakeBoardApi(this.candidates) : super(Dio());

  final ReleaseCandidates candidates;
  ReleaseRequest? sent;
  int verifyCalls = 0;
  int createCalls = 0;
  ApiException? createError;

  /// 依序丟出的錯誤（用完就成功）。
  List<ApiException> createErrors = [];
  List<ApiException> verifyErrors = [];
  final sentAll = <ReleaseRequest>[];

  @override
  Future<ReleaseCandidates> releaseCandidates(String objectiveId,
          {String? participantId, String? sessionKey}) async =>
      candidates;

  @override
  Future<void> verifyObjective(String objectiveId,
      {String? participantId,
      String? sessionKey,
      ReleaseRequest? release}) async {
    verifyCalls++;
    sent = release;
    if (release != null) sentAll.add(release);
    if (verifyErrors.isNotEmpty) throw verifyErrors.removeAt(0);
  }

  @override
  Future<void> createRelease(String objectiveId,
      {String? participantId,
      String? sessionKey,
      required ReleaseRequest release}) async {
    createCalls++;
    sent = release;
    sentAll.add(release);
    if (createErrors.isNotEmpty) throw createErrors.removeAt(0);
    final e = createError;
    if (e != null) throw e;
  }
}

Map<String, dynamic> _commit(String sha, String subject,
        {bool merge = false, bool released = false}) =>
    {
      'sha': sha,
      'subject': subject,
      'is_merge': merge,
      'task_id': '',
      'released': released,
    };

Map<String, dynamic> _stage(String id, String title, String state,
        {String reason = '', List<Map<String, dynamic>> repos = const []}) =>
    {
      'checklist_id': id,
      'title': title,
      'state': state,
      'skip_reason': reason,
      'selectable': state == 'pending' || state == 'partial',
      'repos': repos,
    };

Map<String, dynamic> _repo(String name, [String? branch]) => {
      'name': name,
      'stable_branch': 'master',
      'stable_branch_exists': true,
      'branches': ['develop'],
      'last_branch': branch ?? 'develop',
      'commits': 9,
    };

ReleaseCandidates _pickCandidates({
  List<Map<String, dynamic>>? stages,
  List<Map<String, dynamic>>? deps,
  int untracked = 2,
  bool merges = true,
}) =>
    ReleaseCandidates.fromJson({
      'workspace_key': 'chatroom',
      'possible': true,
      'mode': 'pick',
      'pick_supported': true,
      'remaining': 3,
      'repos': [_repo('Chatroom'), _repo('UEP', 'feature/uep')],
      'release_settings': {'merge_method': 'squash'},
      'stages': stages ??
          [
            _stage('s1', 'Hub 端', 'pending', repos: [
              {
                'name': 'Chatroom',
                'commits': [
                  _commit('aaaaaaa1111', '加欄位'),
                  _commit('bbbbbbb2222', 'Merge branch x', merge: true),
                ],
              },
            ]),
            _stage('s2', 'App 端', 'partial', repos: [
              {
                'name': 'UEP',
                'commits': [
                  _commit('ccccccc3333', '改畫面'),
                  _commit('ddddddd4444', '舊的', released: true),
                ],
              },
            ]),
            _stage('s3', '早就上完的階段', 'released', repos: [
              {
                'name': 'Chatroom',
                'commits': [_commit('eeeeeee5555', '上過了', released: true)],
              },
            ]),
            _stage('s4', '不上的階段', 'skipped', reason: '只是實驗', repos: [
              {
                'name': 'Chatroom',
                'commits': [_commit('fffffff6666', '實驗')],
              },
            ]),
            _stage('s5', '沒有變更的階段', 'none'),
          ],
      'merge_commits': merges
          ? [
              {
                'checklist_id': 's1',
                'repo': 'Chatroom',
                'sha': 'bbbbbbb2222',
                'subject': 'Merge branch x'
              }
            ]
          : [],
      'stage_deps': deps ??
          [
            {'stage': 's2', 'needs': 's1', 'repo': 'Chatroom', 'files': ['a.py']}
          ],
      'untracked_runs': {'count': untracked, 'stages': []},
    });

void main() {
  const config = AppConfig(
    serverUrl: 'http://test',
    token: 'root-token',
    themeMode: ThemeModePref.dark,
    preferredName: 'Bernie',
    deviceKey: 'device-key',
  );

  Widget wrap(_FakeBoardApi api,
          {bool releaseOnly = false, FontScalePref? scale}) =>
      ProviderScope(
        overrides: [
          initialConfigProvider.overrideWithValue(config),
          boardApiProvider.overrideWithValue(api),
        ],
        child: MaterialApp(
          locale: kTestLocale,
          localizationsDelegates: kTestLocalizationsDelegates,
          supportedLocales: kTestSupportedLocales,
          theme: buildUepTheme(Brightness.dark),
          builder: (context, child) => scale == null
              ? child!
              : MediaQuery(
                  data: MediaQuery.of(context).copyWith(
                      textScaler: TextScaler.linear(fontScaleFactor(scale))),
                  child: child!),
          home: Consumer(
            builder: (context, ref, _) => Scaffold(
              body: Center(
                child: TextButton(
                  onPressed: () => releaseOnly
                      ? showObjectiveReleaseDialog(context,
                          actions: ref.read(boardActionsByIdProvider('b1')),
                          objectiveId: 'o1')
                      : showObjectiveVerifyDialog(context,
                          actions: ref.read(boardActionsByIdProvider('b1')),
                          objectiveId: 'o1'),
                  child: const Text('開'),
                ),
              ),
            ),
          ),
        ),
      );

  Future<void> open(WidgetTester tester, _FakeBoardApi api,
      {bool releaseOnly = false, FontScalePref? scale, double width = 900}) async {
    tester.view.physicalSize = Size(width, 2400);
    tester.view.devicePixelRatio = 1.0;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(wrap(api, releaseOnly: releaseOnly, scale: scale));
    await tester.tap(find.text('開'));
    await tester.pumpAndSettle();
  }

  Finder stageBox(String id) => find.byKey(ValueKey('release-stage-$id'));
  bool? checked(WidgetTester t, String id) =>
      t.widget<Checkbox>(stageBox(id)).value;
  bool enabled(WidgetTester t, String id) =>
      t.widget<Checkbox>(stageBox(id)).onChanged != null;

  Future<void> toggle(WidgetTester t, String id) async {
    await t.tap(stageBox(id));
    await t.pumpAndSettle();
  }

  Future<void> switchOn(WidgetTester t) async {
    await t.tap(find.byType(Switch));
    await t.pumpAndSettle();
  }

  bool submitEnabled(WidgetTester t, String label) => t
          .widget<FilledButton>(find.widgetWithText(FilledButton, label).first)
          .onPressed !=
      null;

  group('階段清單', () {
    testWidgets('可上的預設全勾；已上板與不上板列出來但不可勾；none 不列',
        (tester) async {
      await open(tester, _FakeBoardApi(_pickCandidates()), releaseOnly: true);

      expect(checked(tester, 's1'), isTrue);
      expect(checked(tester, 's2'), isTrue);
      expect(enabled(tester, 's1'), isTrue);

      expect(enabled(tester, 's3'), isFalse);
      expect(checked(tester, 's3'), isFalse);
      expect(enabled(tester, 's4'), isFalse);
      expect(find.text('已上板 · ', findRichText: false), findsNothing);
      // 狀態標籤
      expect(find.textContaining('部分上板'), findsOneWidget);
      expect(find.text('已上板'), findsOneWidget);
      // 不上板：狀態與理由都看得到
      expect(find.text('不上板'), findsOneWidget);
      expect(find.text('不上板：只是實驗'), findsOneWidget);
      // 沒有變更的不列
      expect(find.text('沒有變更的階段'), findsNothing);
    });

    testWidgets('展開看各 repo 的 commit：短 sha、標題、已上板、merge 不帶上',
        (tester) async {
      await open(tester, _FakeBoardApi(_pickCandidates()), releaseOnly: true);

      expect(find.textContaining('aaaaaaa'), findsNothing);
      await tester.tap(find.byKey(const ValueKey('release-stage-open-s1')));
      await tester.pumpAndSettle();
      expect(find.textContaining('aaaaaaa 加欄位', findRichText: true), findsOneWidget);
      expect(find.textContaining('merge，不會帶上', findRichText: true),
          findsOneWidget);

      await tester.tap(find.byKey(const ValueKey('release-stage-open-s2')));
      await tester.pumpAndSettle();
      expect(find.textContaining('ddddddd 舊的 · 已上板', findRichText: true),
          findsOneWidget);
    });

    testWidgets('兩行警示：沒有 commit 紀錄的派工、merge commit', (tester) async {
      await open(tester, _FakeBoardApi(_pickCandidates()), releaseOnly: true);
      expect(find.text('2 筆派工沒有 commit 紀錄，不會帶上'), findsOneWidget);
      expect(find.text('1 個 merge commit 不會帶上'), findsOneWidget);
    });

    testWidgets('沒有就不警示', (tester) async {
      await open(
          tester,
          _FakeBoardApi(_pickCandidates(untracked: 0, merges: false)),
          releaseOnly: true);
      expect(find.textContaining('沒有 commit 紀錄'), findsNothing);
      expect(find.textContaining('merge commit 不會帶上'), findsNothing);
    });
  });

  group('依賴提示', () {
    testWidgets('被勾的階段依賴沒勾的：提示＋一鍵補勾', (tester) async {
      await open(tester, _FakeBoardApi(_pickCandidates()), releaseOnly: true);

      // 兩個都勾：不提示
      expect(find.textContaining('可能依賴'), findsNothing);

      await toggle(tester, 's1');
      expect(checked(tester, 's1'), isFalse);
      expect(find.text('可能依賴「Hub 端」'), findsOneWidget);

      await tester
          .tap(find.byKey(const ValueKey('release-stage-dep-s2-s1')));
      await tester.pumpAndSettle();
      expect(checked(tester, 's1'), isTrue);
      expect(find.textContaining('可能依賴'), findsNothing);
    });

    testWidgets('依賴它的階段自己沒勾：不提示', (tester) async {
      await open(tester, _FakeBoardApi(_pickCandidates()), releaseOnly: true);
      await toggle(tester, 's1');
      await toggle(tester, 's2');
      expect(find.textContaining('可能依賴'), findsNothing);
    });

    testWidgets('needs 的階段不可勾（已上板）：沒有一鍵可補，不提示', (tester) async {
      await open(
          tester,
          _FakeBoardApi(_pickCandidates(deps: [
            {'stage': 's2', 'needs': 's3', 'repo': 'Chatroom', 'files': []}
          ])),
          releaseOnly: true);
      expect(find.textContaining('可能依賴'), findsNothing);
    });
  });

  group('repo 自動納入', () {
    testWidgets('只列勾選階段有待上板 commit 的 repo，且不可取消', (tester) async {
      await open(tester, _FakeBoardApi(_pickCandidates()), releaseOnly: true);

      // s1→Chatroom、s2→UEP
      expect(find.text('Chatroom'), findsOneWidget);
      expect(find.text('UEP'), findsOneWidget);
      // 勾著、不可動（repo 的 checkbox 是階段 checkbox 之外的那兩個）
      final repoBoxes = tester
          .widgetList<Checkbox>(find.byType(Checkbox))
          .where((c) => c.key == null)
          .toList();
      expect(repoBoxes.length, 2);
      expect(repoBoxes.every((c) => c.value == true && c.onChanged == null),
          isTrue);

      // 取消 s2：UEP 沒人要，整列收掉
      await toggle(tester, 's2');
      expect(find.text('UEP'), findsNothing);
      expect(find.text('Chatroom'), findsOneWidget);
    });

    testWidgets('🔴 送出：stages 與涉及的 repo（含各自來源分支）一起帶', (tester) async {
      final api = _FakeBoardApi(_pickCandidates());
      await open(tester, api, releaseOnly: true);
      await tester.enterText(
          find.widgetWithText(TextField, 'tag（選填）'), 'v1.3.1');
      await tester.tap(find.widgetWithText(FilledButton, '上板').first);
      await tester.pumpAndSettle();

      expect(api.createCalls, 1);
      final sent = api.sent!;
      expect(sent.stages, ['s1', 's2']);
      expect(sent.tag, 'v1.3.1');
      expect(sent.repos.map((r) => r.name), ['Chatroom', 'UEP']);
      expect(sent.repos.map((r) => r.sourceBranch),
          ['develop', 'feature/uep']);
      expect(sent.toJson()['stages'], ['s1', 's2']);
    });

    testWidgets('只勾一個階段：只帶它的 repo', (tester) async {
      final api = _FakeBoardApi(_pickCandidates());
      await open(tester, api, releaseOnly: true);
      await toggle(tester, 's2');
      await tester.tap(find.widgetWithText(FilledButton, '上板').first);
      await tester.pumpAndSettle();

      expect(api.sent!.stages, ['s1']);
      expect(api.sent!.repos.map((r) => r.name), ['Chatroom']);
    });

    testWidgets('必要的 repo 沒填來源分支：擋下來，不送出', (tester) async {
      final api = _FakeBoardApi(_pickCandidates());
      await open(tester, api, releaseOnly: true);
      await tester.enterText(find.widgetWithText(TextField, 'develop'), '');
      await tester.pumpAndSettle();
      await tester.tap(find.widgetWithText(FilledButton, '上板').first);
      await tester.pumpAndSettle();

      expect(api.createCalls, 0);
      expect(find.text('來源分支不能空白'), findsOneWidget);
    });

    testWidgets('必要的 repo 沒設穩定分支：擋下來，不送出', (tester) async {
      final cands = ReleaseCandidates.fromJson({
        'workspace_key': 'chatroom',
        'possible': true,
        'mode': 'pick',
        'pick_supported': true,
        'remaining': 1,
        'repos': [
          {'name': 'Chatroom', 'stable_branch': '', 'last_branch': 'develop'}
        ],
        'stages': [
          _stage('s1', 'Hub 端', 'pending', repos: [
            {
              'name': 'Chatroom',
              'commits': [_commit('aaaaaaa1111', '加欄位')]
            }
          ]),
        ],
      });
      final api = _FakeBoardApi(cands);
      await open(tester, api, releaseOnly: true);
      expect(find.text('未設穩定分支'), findsOneWidget);
      await tester.tap(find.widgetWithText(FilledButton, '上板').first);
      await tester.pumpAndSettle();
      expect(api.createCalls, 0);
      expect(find.text('有 repo 不能上板了，重開一次對話框'), findsOneWidget);
    });
  });

  group('送出鈕', () {
    testWidgets('補上板：一個階段都沒勾 → 停用；再勾回來 → 可按', (tester) async {
      final api = _FakeBoardApi(_pickCandidates());
      await open(tester, api, releaseOnly: true);
      await toggle(tester, 's1');
      await toggle(tester, 's2');
      expect(submitEnabled(tester, '上板'), isFalse);
      await toggle(tester, 's1');
      expect(submitEnabled(tester, '上板'), isTrue);
    });

    testWidgets('確認＋上板：開了開關才看階段；沒勾任何階段停用，關掉開關仍可確認',
        (tester) async {
      final api = _FakeBoardApi(_pickCandidates());
      await open(tester, api);

      // 開關關著：階段清單不佔畫面，確認可按、不帶 release
      expect(stageBox('s1'), findsNothing);
      expect(submitEnabled(tester, '確認'), isTrue);

      await switchOn(tester);
      expect(checked(tester, 's1'), isTrue);
      await toggle(tester, 's1');
      await toggle(tester, 's2');
      expect(submitEnabled(tester, '確認'), isFalse);

      // 關掉開關＝只確認週期
      await switchOn(tester);
      expect(submitEnabled(tester, '確認'), isTrue);
      await tester.tap(find.text('確認'));
      await tester.pumpAndSettle();
      expect(api.verifyCalls, 1);
      expect(api.sent, isNull);
    });

    testWidgets('🔴 verify 夾帶上版：release.stages 照勾選', (tester) async {
      final api = _FakeBoardApi(_pickCandidates());
      await open(tester, api);
      await switchOn(tester);
      await toggle(tester, 's2');
      await tester.tap(find.text('確認'));
      await tester.pumpAndSettle();

      expect(api.verifyCalls, 1);
      expect(api.sent!.stages, ['s1']);
      expect(api.sent!.repos.single.name, 'Chatroom');
    });

    testWidgets('409 release_stage_not_selectable：留在對話框並講短字', (tester) async {
      final api = _FakeBoardApi(_pickCandidates())
        ..createError =
            const ConflictException('release_stage_not_selectable', 'HUB');
      await open(tester, api, releaseOnly: true);
      await tester.tap(find.widgetWithText(FilledButton, '上板').first);
      await tester.pumpAndSettle();
      expect(find.text('有階段已經沒有東西可上'), findsOneWidget);
      expect(find.byType(AlertDialog), findsOneWidget);
    });

    testWidgets('409 release_repo_missing：講短字', (tester) async {
      final api = _FakeBoardApi(_pickCandidates())
        ..createError = const ConflictException('release_repo_missing', 'HUB');
      await open(tester, api, releaseOnly: true);
      await tester.tap(find.widgetWithText(FilledButton, '上板').first);
      await tester.pumpAndSettle();
      expect(find.text('勾選的階段還有 repo 沒帶到，重開對話框'), findsOneWidget);
    });
  });

  group('沒有 commit 的階段', () {
    testWidgets('列出、不可勾（看 selectable）、標「沒有 commit」，不影響送出', (tester) async {
      final c = _pickCandidates(stages: [
        _stage('s1', 'Hub 端', 'pending', repos: [
          {
            'name': 'Chatroom',
            'commits': [_commit('aaaaaaa1111', 'a')]
          }
        ]),
        {
          ..._stage('s9', '空階段', 'pending'),
          'required_count': 0,
          'released_count': 0,
          'selectable': false,
        },
      ]);
      final api = _FakeBoardApi(c);
      await open(tester, api, releaseOnly: true);
      expect(find.text('空階段'), findsOneWidget);
      expect(find.text('沒有 commit'), findsOneWidget);
      expect(enabled(tester, 's9'), isFalse);
      expect(checked(tester, 's9'), isFalse);
      await tester.tap(find.widgetWithText(FilledButton, '上板').first);
      await tester.pumpAndSettle();
      expect(api.sent!.stages, ['s1']);
    });
  });

  group('同名 tag', () {
    const exists = ConflictException('release_tag_exists', 'HUB',
        detail: {'tag': 'v1', 'repos': ['Chatroom']});

    testWidgets('🔴 確認強推：同一份請求加 move_tag 重送，成功後關閉', (tester) async {
      final api = _FakeBoardApi(_pickCandidates())..createErrors = [exists];
      await open(tester, api, releaseOnly: true);
      await tester.enterText(find.byKey(const ValueKey('release-tag')), 'v1');
      await tester.tap(find.widgetWithText(FilledButton, '上板').first);
      await tester.pumpAndSettle();

      expect(find.text('這個 tag 已用過'), findsOneWidget);
      expect(find.textContaining('tag「v1」之前上板用過'), findsOneWidget);
      await tester.tap(find.text('移動 TAG'));
      await tester.pumpAndSettle();

      expect(api.createCalls, 2);
      expect(api.sentAll[0].moveTag, isFalse);
      expect(api.sentAll[0].toJson().containsKey('move_tag'), isFalse);
      expect(api.sentAll[1].moveTag, isTrue);
      expect(api.sentAll[1].tag, 'v1');
      expect(api.sentAll[1].stages, api.sentAll[0].stages);
      expect(api.sentAll[1].repos.length, api.sentAll[0].repos.length);
      expect(find.byType(AlertDialog), findsNothing);
    });

    testWidgets('取消：回到對話框，tag 欄旁有錯誤，改 tag 後清掉；不重送', (tester) async {
      final api = _FakeBoardApi(_pickCandidates())..createErrors = [exists];
      await open(tester, api, releaseOnly: true);
      await tester.enterText(find.byKey(const ValueKey('release-tag')), 'v1');
      await tester.tap(find.widgetWithText(FilledButton, '上板').first);
      await tester.pumpAndSettle();
      await tester.tap(find.text('取消').last);
      await tester.pumpAndSettle();

      expect(api.createCalls, 1);
      expect(find.text('這個 tag 已用過，請換一個名稱'), findsOneWidget);
      // 仍在上板對話框、可以再按
      expect(submitEnabled(tester, '上板'), isTrue);

      await tester.enterText(find.byKey(const ValueKey('release-tag')), 'v2');
      await tester.pumpAndSettle();
      expect(find.text('這個 tag 已用過，請換一個名稱'), findsNothing);
    });

    testWidgets('verify 夾帶上板也走同一條：確認後 verify 帶 move_tag', (tester) async {
      final api = _FakeBoardApi(_pickCandidates())..verifyErrors = [exists];
      await open(tester, api);
      await switchOn(tester);
      await tester.enterText(find.byKey(const ValueKey('release-tag')), 'v1');
      await tester.tap(find.text('確認'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('移動 TAG'));
      await tester.pumpAndSettle();

      expect(api.verifyCalls, 2);
      expect(api.sent!.moveTag, isTrue);
      expect(find.byType(AlertDialog), findsNothing);
    });

    testWidgets('強推重送又失敗：走一般錯誤處理，留在對話框', (tester) async {
      final api = _FakeBoardApi(_pickCandidates())
        ..createErrors = [
          exists,
          const ConflictException('release_in_progress', 'HUB'),
        ];
      await open(tester, api, releaseOnly: true);
      await tester.enterText(find.byKey(const ValueKey('release-tag')), 'v1');
      await tester.tap(find.widgetWithText(FilledButton, '上板').first);
      await tester.pumpAndSettle();
      await tester.tap(find.text('移動 TAG'));
      await tester.pumpAndSettle();

      expect(api.createCalls, 2);
      expect(find.text('這個週期已經有一筆上板在跑'), findsOneWidget);
      expect(find.byType(AlertDialog), findsOneWidget);
    });
  });

  group('執行器太舊（pick_supported）', () {
    ReleaseCandidates unsupported() {
      final j = {
        'workspace_key': 'chatroom',
        'possible': true,
        'mode': 'pick',
        'pick_supported': false,
        'remaining': 1,
        'repos': [_repo('Chatroom')],
        'stages': [
          _stage('s1', 'Hub 端', 'pending', repos: [
            {
              'name': 'Chatroom',
              'commits': [_commit('aaaaaaa1111', '加欄位')]
            }
          ]),
        ],
      };
      return ReleaseCandidates.fromJson(j);
    }

    testWidgets('false：講一句、送出鈕停用、不送', (tester) async {
      final api = _FakeBoardApi(unsupported());
      await open(tester, api, releaseOnly: true);
      expect(find.text('執行器需要更新才能上板'), findsOneWidget);
      expect(submitEnabled(tester, '上板'), isFalse);
    });

    testWidgets('確認＋上板：開關開著才停用，關掉仍可確認', (tester) async {
      final api = _FakeBoardApi(unsupported());
      await open(tester, api);
      expect(submitEnabled(tester, '確認'), isTrue);
      await switchOn(tester);
      expect(find.text('執行器需要更新才能上板'), findsOneWidget);
      expect(submitEnabled(tester, '確認'), isFalse);
    });

    testWidgets('挑選模式缺 pick_supported：視為不支援，擋下', (tester) async {
      final j = {
        'workspace_key': 'chatroom',
        'possible': true,
        'mode': 'pick',
        'remaining': 1,
        'repos': [_repo('Chatroom')],
        'stages': [
          _stage('s1', 'Hub 端', 'pending', repos: [
            {
              'name': 'Chatroom',
              'commits': [_commit('aaaaaaa1111', 'a')]
            }
          ]),
        ],
      };
      await open(tester, _FakeBoardApi(ReleaseCandidates.fromJson(j)),
          releaseOnly: true);
      expect(find.text('執行器需要更新才能上板'), findsOneWidget);
      expect(submitEnabled(tester, '上板'), isFalse);
    });

    testWidgets('支援時沒有那句；409 release_runner_unsupported 講同一句', (tester) async {
      final api = _FakeBoardApi(_pickCandidates())
        ..createError =
            const ConflictException('release_runner_unsupported', 'HUB');
      await open(tester, api, releaseOnly: true);
      expect(find.text('執行器需要更新才能上板'), findsNothing);
      await tester.tap(find.widgetWithText(FilledButton, '上板').first);
      await tester.pumpAndSettle();
      expect(find.text('執行器需要更新才能上板'), findsOneWidget);
    });

    testWidgets('不上板但已有 commit 上過：標籤帶顆數', (tester) async {
      final c = _pickCandidates(stages: [
        {
          ..._stage('s1', 'Hub 端', 'skipped', reason: '剩下不上', repos: [
            {
              'name': 'Chatroom',
              'commits': [
                _commit('aaaaaaa1111', 'a', released: true),
                _commit('bbbbbbb2222', 'b', released: true),
                _commit('ccccccc3333', 'c'),
              ]
            }
          ]),
          // 顆數取 Hub 給的 released_count，不從 commit 旗標自己算
          'released_count': 2,
          'required_count': 3,
        },
      ]);
      await open(tester, _FakeBoardApi(c), releaseOnly: true);
      expect(find.textContaining('不上板（已上 2 顆）'), findsOneWidget);
    });
  });

  group('勾選不被重建吃掉', () {
    testWidgets('上層整個重建一次，勾選與展開都還在', (tester) async {
      final api = _FakeBoardApi(_pickCandidates());
      await open(tester, api, releaseOnly: true);
      await toggle(tester, 's1');
      await tester.tap(find.byKey(const ValueKey('release-stage-open-s2')));
      await tester.pumpAndSettle();

      // 等同板重拉：上層重建
      await tester.pumpWidget(wrap(api, releaseOnly: true));
      await tester.pumpAndSettle();

      expect(checked(tester, 's1'), isFalse);
      expect(checked(tester, 's2'), isTrue);
      expect(find.textContaining('ccccccc 改畫面', findRichText: true),
          findsOneWidget);
    });

    testWidgets('不上板的理由打到一半，上層重建後還在', (tester) async {
      String? got;
      Widget app() => MaterialApp(
            locale: kTestLocale,
            localizationsDelegates: kTestLocalizationsDelegates,
            supportedLocales: kTestSupportedLocales,
            theme: buildUepTheme(Brightness.dark),
            home: Builder(
              builder: (c) => TextButton(
                onPressed: () async =>
                    got = await showReleaseSkipDialog(c, stageTitle: 'Hub 端'),
                child: const Text('開'),
              ),
            ),
          );
      await tester.pumpWidget(app());
      await tester.tap(find.text('開'));
      await tester.pumpAndSettle();
      expect(submitEnabled(tester, '標成不上板'), isFalse);
      await tester.enterText(
          find.byKey(const ValueKey('release-skip-reason')), '先不要');
      await tester.pumpAndSettle();

      await tester.pumpWidget(app());
      await tester.pumpAndSettle();
      expect(find.text('先不要'), findsOneWidget);
      expect(submitEnabled(tester, '標成不上板'), isTrue);

      await tester.tap(find.widgetWithText(FilledButton, '標成不上板').first);
      await tester.pumpAndSettle();
      expect(got, '先不要');
    });

    testWidgets('只有空白的理由不能送', (tester) async {
      await tester.pumpWidget(MaterialApp(
        locale: kTestLocale,
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: kTestSupportedLocales,
        theme: buildUepTheme(Brightness.dark),
        home: Builder(
          builder: (c) => TextButton(
            onPressed: () => showReleaseSkipDialog(c, stageTitle: 'x'),
            child: const Text('開'),
          ),
        ),
      ));
      await tester.tap(find.text('開'));
      await tester.pumpAndSettle();
      await tester.enterText(
          find.byKey(const ValueKey('release-skip-reason')), '   ');
      await tester.pumpAndSettle();
      expect(submitEnabled(tester, '標成不上板'), isFalse);
    });
  });

  group('移到其他週期對話框', () {
    testWidgets('挑一個週期才能按；回傳週期 id', (tester) async {
      String? got;
      await tester.pumpWidget(MaterialApp(
        locale: kTestLocale,
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: kTestSupportedLocales,
        theme: buildUepTheme(Brightness.dark),
        home: Builder(
          builder: (c) => TextButton(
            onPressed: () async => got = await showReleaseDeferDialog(c,
                stageTitle: 'Hub 端',
                targets: const [
                  (id: 'o2', title: '下一個週期'),
                  (id: 'o3', title: '再下一個')
                ]),
            child: const Text('開'),
          ),
        ),
      ));
      await tester.tap(find.text('開'));
      await tester.pumpAndSettle();
      expect(submitEnabled(tester, '移到其他週期'), isFalse);
      await tester.tap(find.byKey(const ValueKey('release-defer-o3')));
      await tester.pumpAndSettle();
      expect(submitEnabled(tester, '移到其他週期'), isTrue);
      await tester.tap(find.widgetWithText(FilledButton, '移到其他週期').first);
      await tester.pumpAndSettle();
      expect(got, 'o3');
    });
  });

  group('字級', () {
    final longStages = [
      _stage('s1', '一個名字很長很長很長很長很長很長很長很長的階段標題', 'partial', repos: [
        {
          'name': 'Chatroom-with-a-very-long-repository-name',
          'commits': [
            _commit('aaaaaaa1111',
                '一個非常非常非常非常非常非常非常非常長的 commit 標題，字級放大的時候一定要能換行'),
            _commit('bbbbbbb2222', 'Merge branch x', merge: true),
            _commit('ccccccc3333', '舊的', released: true),
          ],
        },
      ]),
      _stage('s2', '另一個同樣名字很長很長很長很長的階段', 'pending', repos: [
        {
          'name': 'UEP',
          'commits': [_commit('ddddddd4444', '改')]
        },
      ]),
      _stage('s4', '不上的階段', 'skipped',
          reason: '這是一段不算短的理由，字級放大的時候要換行而不是溢出畫面外面去', repos: const []),
    ];

    for (final width in [900.0, 560.0]) {
      testWidgets('每一檔字級（寬 $width）：對話框與兩個小對話框都不溢出', (tester) async {
        for (final pref in FontScalePref.values) {
          await tester.pumpWidget(const SizedBox());
          final api = _FakeBoardApi(_pickCandidates(
              stages: longStages,
              deps: [
                {
                  'stage': 's2',
                  'needs': 's1',
                  'repo': 'Chatroom',
                  'files': const []
                }
              ]));
          await open(tester, api, releaseOnly: true, scale: pref, width: width);
          // 逼出依賴提示、展開 commit
          await toggle(tester, 's1');
          await tester.tap(find.byKey(const ValueKey('release-stage-open-s1')));
          await tester.pumpAndSettle();
          expect(find.textContaining('可能依賴'), findsOneWidget, reason: '$pref');
          expect(tester.takeException(), isNull, reason: '$pref 對話框');
          await tester.tap(find.text('取消'));
          await tester.pumpAndSettle();

          // 兩個小對話框
          await tester.pumpWidget(MaterialApp(
            locale: kTestLocale,
            localizationsDelegates: kTestLocalizationsDelegates,
            supportedLocales: kTestSupportedLocales,
            theme: buildUepTheme(Brightness.dark),
            builder: (context, child) => MediaQuery(
                data: MediaQuery.of(context).copyWith(
                    textScaler: TextScaler.linear(fontScaleFactor(pref))),
                child: child!),
            home: Builder(
              builder: (c) => Row(children: [
                TextButton(
                    onPressed: () => showReleaseSkipDialog(c,
                        stageTitle: '一個名字很長很長很長很長很長很長很長很長的階段標題'),
                    child: const Text('甲')),
                TextButton(
                    onPressed: () => showReleaseDeferDialog(c,
                            stageTitle: '一個名字很長很長很長很長很長很長很長很長的階段標題',
                            targets: const [
                              (id: 'o2', title: '一個名字很長很長很長很長很長很長很長很長的週期'),
                            ]),
                    child: const Text('乙')),
              ]),
            ),
          ));
          await tester.tap(find.text('甲'));
          await tester.pumpAndSettle();
          expect(tester.takeException(), isNull, reason: '$pref 理由對話框');
          await tester.tap(find.text('取消'));
          await tester.pumpAndSettle();
          await tester.tap(find.text('乙'));
          await tester.pumpAndSettle();
          expect(tester.takeException(), isNull, reason: '$pref 移動對話框');
          await tester.tap(find.text('取消'));
          await tester.pumpAndSettle();
        }
      });
    }
  });
}
