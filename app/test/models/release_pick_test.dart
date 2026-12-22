import 'package:chatroom_app/api/board_api.dart';
import 'package:chatroom_app/core/errors/api_exception.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/models/board.dart';
import 'package:chatroom_app/models/release.dart';
import 'package:chatroom_app/screens/board/board_action_feedback.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

import '../helpers/l10n.dart';

/// 挑選上板（1.3.1 第 6 項）的模型、請求形狀與錯誤訊息。
///
/// 守住兩件事：
/// 1. 舊模式（候選沒有 `mode`）解析出來的新欄位都是空的，請求不帶 `stages`——
///    舊模式帶了會被 Hub 422 退回。
/// 2. 週期與階段的新欄位缺鍵時退回舊行為（舊 Hub）。
void main() {
  group('ReleaseCandidates', () {
    test('舊模式：沒有 mode，新欄位全空', () {
      final c = ReleaseCandidates.fromJson(const {
        'workspace_key': 'chatroom',
        'possible': true,
        'repos': [],
      });
      expect(c.mode, isNull);
      expect(c.isPick, isFalse);
      expect(c.stages, isEmpty);
      expect(c.mergeCommits, isEmpty);
      expect(c.stageDeps, isEmpty);
      expect(c.remaining, 0);
      expect(c.untracked.count, 0);
    });

    test('挑選模式：階段、commit、依賴、警示都解析', () {
      final c = ReleaseCandidates.fromJson(const {
        'workspace_key': 'chatroom',
        'possible': true,
        'repos': [],
        'mode': 'pick',
        'pick_supported': true,
        'remaining': 2,
        'stages': [
          {
            'checklist_id': 's1',
            'title': 'Hub 端',
            'state': 'partial',
            'skip_reason': '',
            'selectable': true,
            'released_count': 1,
            'required_count': 2,
            'repos': [
              {
                'name': 'Chatroom',
                'commits': [
                  {
                    'sha': 'abcdef0123456789',
                    'subject': '加欄位',
                    'is_merge': false,
                    'task_id': 't1',
                    'released': true,
                  },
                  {
                    'sha': '1234567890abcdef',
                    'subject': 'Merge x',
                    'is_merge': true,
                    'task_id': '',
                    'released': false,
                  },
                  {
                    'sha': 'fffffff0000',
                    'subject': '修',
                    'is_merge': false,
                    'released': false,
                  },
                ],
              },
            ],
          },
          {
            'checklist_id': 's2',
            'title': 'App 端',
            'state': 'skipped',
            'skip_reason': '不需要',
            'selectable': false,
            'repos': [],
          },
        ],
        'merge_commits': [
          {'checklist_id': 's1', 'repo': 'Chatroom', 'sha': '1234567', 'subject': 'Merge x'}
        ],
        'stage_deps': [
          {'stage': 's1', 'needs': 's3', 'repo': 'Chatroom', 'files': ['a.py']}
        ],
        'untracked_runs': {
          'count': 3,
          'stages': [
            {'checklist_id': 's1', 'title': 'Hub 端', 'count': 3}
          ],
        },
      });
      expect(c.isPick, isTrue);
      expect(c.pickSupported, isTrue);
      expect(c.stages[0].releasedCount, 1);
      expect(c.stages[0].requiredCount, 2);
      expect(c.remaining, 2);
      expect(c.stages.map((s) => s.state), ['partial', 'skipped']);
      expect(c.stages[0].selectable, isTrue);
      expect(c.stages[1].skipReason, '不需要');
      final repo = c.stages[0].repos.single;
      expect(repo.commits[0].shortSha, 'abcdef0');
      expect(repo.commits[0].released, isTrue);
      expect(repo.commits[1].isMerge, isTrue);
      // 待上板＝不是 merge、還沒上過
      expect(repo.pendingCount, 1);
      expect(c.mergeCommits.single.repo, 'Chatroom');
      expect(c.stageDeps.single.needs, 's3');
      expect(c.stageDeps.single.files, ['a.py']);
      expect(c.untracked.count, 3);
    });
  });

  group('ReleaseRequest 形狀', () {
    const repos = [
      ReleaseRepoSelection(name: 'Chatroom', sourceBranch: 'develop')
    ];

    test('挑選模式帶 stages', () {
      final j = const ReleaseRequest(repos: repos, tag: 'v1', stages: ['s1', 's2'])
          .toJson();
      expect(j['stages'], ['s1', 's2']);
      expect(j['tag'], 'v1');
    });

    test('move_tag 只在確認強推時才送', () {
      expect(const ReleaseRequest(repos: repos).toJson().containsKey('move_tag'),
          isFalse);
      final j = const ReleaseRequest(repos: repos, stages: ['s1'], tag: 'v1')
          .withMoveTag()
          .toJson();
      expect(j['move_tag'], isTrue);
      expect(j['stages'], ['s1']);
      expect(j['tag'], 'v1');
    });

    test('🔴 舊模式不送 stages 這個鍵', () {
      final j = const ReleaseRequest(repos: repos).toJson();
      expect(j.containsKey('stages'), isFalse);
    });
  });

  group('BoardObjective／BoardChecklist 新欄位', () {
    BoardObjective obj(Map<String, dynamic> extra) =>
        BoardObjective.fromJson({'id': 'o1', 'status': 'verified', ...extra});

    test('挑選模式缺 pick_supported：視為不支援（寧可擋）', () {
      final c = ReleaseCandidates.fromJson(const {'mode': 'pick', 'stages': []});
      expect(c.pickSupported, isFalse);
    });

    test('階段：release_released_count／release_required_count，缺鍵為 null', () {
      final c = BoardChecklist.fromJson({
        'id': 'c1',
        'release_state': 'partial',
        'release_released_count': 2,
        'release_required_count': 5,
      });
      expect(c.releaseReleasedCount, 2);
      expect(c.releaseRequiredCount, 5);
      expect(BoardChecklist.fromJson({'id': 'c2'}).releaseReleasedCount, isNull);
    });

    test('缺鍵＝舊行為', () {
      final o = obj({});
      expect(o.releaseMode, isNull);
      expect(o.isPickRelease, isFalse);
      expect(o.releaseLocked, isFalse);
      expect(o.releaseRemaining, 0);
      // 舊規則：verified 且沒上板過才給入口
      expect(o.canOfferRelease, isTrue);
      expect(o.completeBlockedByStages, isFalse);
    });

    test('整條合併：已有上板紀錄就不給入口（行為不變）', () {
      final o = obj({
        'release_mode': 'merge',
        'release_remaining': 0,
        'release': {'run_id': 'r', 'status': 'done'},
      });
      expect(o.canOfferRelease, isFalse);
    });

    test('挑選模式：還有階段就給入口，已上過版也一樣；全上完收起來', () {
      final run = {'run_id': 'r', 'status': 'done'};
      expect(
          obj({
            'release_mode': 'pick',
            'release_locked': true,
            'release_remaining': 2,
            'release': run
          }).canOfferRelease,
          isTrue);
      expect(
          obj({
            'release_mode': 'pick',
            'release_locked': true,
            'release_remaining': 0,
            'release': run
          }).canOfferRelease,
          isFalse);
    });

    test('挑選模式：上板還在跑不給入口；不是 verified 不給', () {
      expect(
          obj({
            'release_mode': 'pick',
            'release_remaining': 1,
            'release': {'run_id': 'r', 'status': 'running'},
          }).canOfferRelease,
          isFalse);
      expect(
          BoardObjective.fromJson({
            'id': 'o1',
            'status': 'review',
            'release_mode': 'pick',
            'release_remaining': 1
          }).canOfferRelease,
          isFalse);
    });

    test('出口與完成閘：鎖定才有出口；鎖定且有剩才擋完成', () {
      final locked = obj({
        'release_mode': 'pick',
        'release_locked': true,
        'release_remaining': 2,
        'release': {'run_id': 'r', 'status': 'done'},
      });
      expect(locked.canOfferReleaseExits, isTrue);
      expect(locked.completeBlockedByStages, isTrue);
      final fresh = obj({'release_mode': 'pick', 'release_remaining': 2});
      expect(fresh.canOfferReleaseExits, isFalse);
      expect(fresh.completeBlockedByStages, isFalse);
      final running = obj({
        'release_mode': 'pick',
        'release_locked': true,
        'release_remaining': 1,
        'release': {'run_id': 'r', 'status': 'queued'},
      });
      expect(running.canOfferReleaseExits, isFalse);
    });

    test('已鎖定且每個階段都處理完：最近一筆失敗也不擋完成（Hub 放行）', () {
      final o = obj({
        'release_mode': 'pick',
        'release_locked': true,
        'release_remaining': 0,
        'release': {'run_id': 'r', 'status': 'failed'},
      });
      expect(o.completeBlockedByRelease, isFalse);
      // 整條合併沒有這條豁免
      final merge = obj({
        'release_mode': 'merge',
        'release_locked': true,
        'release': {'run_id': 'r', 'status': 'failed'},
      });
      expect(merge.completeBlockedByRelease, isTrue);
    });

    test('階段：release_state／release_skip_reason', () {
      final c = BoardChecklist.fromJson({
        'id': 'c1',
        'release_state': 'skipped',
        'release_skip_reason': '不需要',
      });
      expect(c.releaseState, 'skipped');
      expect(c.releaseSkipReason, '不需要');
      final old = BoardChecklist.fromJson({'id': 'c2'});
      expect(old.releaseState, isNull);
      expect(old.releaseSkipReason, '');
    });
  });

  group('出口 API 的請求形狀', () {
    late List<RequestOptions> seen;
    late BoardApi api;
    setUp(() {
      seen = [];
      final dio = Dio();
      dio.interceptors.add(InterceptorsWrapper(onRequest: (o, h) {
        seen.add(o);
        h.resolve(Response(requestOptions: o, data: <String, dynamic>{}));
      }));
      api = BoardApi(dio);
    });

    test('標成不上板：POST release-skip，body 帶 reason', () async {
      await api.skipReleaseStage('c1', reason: '不需要');
      expect(seen.single.method, 'POST');
      expect(seen.single.path, '/api/board/checklists/c1/release-skip');
      expect(seen.single.data, {'reason': '不需要'});
    });

    test('取消不上板：DELETE 同一條路徑', () async {
      await api.unskipReleaseStage('c1');
      expect(seen.single.method, 'DELETE');
      expect(seen.single.path, '/api/board/checklists/c1/release-skip');
    });

    test('移到其他週期：POST release-defer，body 帶 objective_id', () async {
      await api.deferReleaseStage('c1', objectiveId: 'o2');
      expect(seen.single.method, 'POST');
      expect(seen.single.path, '/api/board/checklists/c1/release-defer');
      expect(seen.single.data, {'objective_id': 'o2'});
    });
  });

  group('錯誤訊息', () {
    Future<String> say(WidgetTester tester, ApiException e) async {
      late String out;
      await tester.pumpWidget(MaterialApp(
        locale: kTestLocale,
        localizationsDelegates: kTestLocalizationsDelegates,
        supportedLocales: kTestSupportedLocales,
        theme: buildUepTheme(Brightness.dark),
        home: Builder(builder: (c) {
          out = boardActionMessage(c, e);
          return const SizedBox();
        }),
      ));
      return out;
    }

    testWidgets('每個新 code 都有短字，不是 Hub 原話', (tester) async {
      const cases = {
        'objective_release_locked': '週期已上板，不能再改動',
        'release_not_locked': '週期還沒上過板',
        'release_tag_exists': '這個 tag 已用過，請換一個名稱',
        'release_runner_unsupported': '執行器需要更新才能上板',
        'release_not_pick_mode': '這個階段沒有 commit 紀錄',
        'release_stage_not_pending': '階段已經不是待上板',
        'release_stage_not_skipped': '階段沒有不上板的標記',
        'release_defer_target_not_active': '只能移到進行中的週期',
        'release_requires_human': '上板只有人類按得動',
        'release_requires_ops_room': '上板要從掛著這塊板的工作房進行',
        'objective_not_verified': '這個週期還沒確認',
      };
      for (final entry in cases.entries) {
        expect(await say(tester, ConflictException(entry.key, 'HUB 原話')),
            entry.value,
            reason: entry.key);
      }
    });

    testWidgets('release_stages_pending：帶 remaining 說還有幾個', (tester) async {
      const e = ConflictException('release_stages_pending', 'HUB 原話',
          detail: {'remaining': 3});
      expect(await say(tester, e), '還有 3 個階段待處理');
    });

    testWidgets('release_stages_pending 沒帶 remaining：退回 Hub 原話', (tester) async {
      expect(
          await say(tester,
              const ConflictException('release_stages_pending', 'HUB 原話')),
          'HUB 原話');
    });
  });
}
