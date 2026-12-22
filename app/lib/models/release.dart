import 'package:flutter/foundation.dart';

/// 上板（release）：確認一個週期時，把這個週期改過的 repo 併進穩定分支。
///
/// 三個形狀都照 Hub 的回傳／收受原樣對映：
/// - [ReleaseCandidates] ← `GET /api/board/objectives/{id}/release/candidates`
/// - [ReleaseRequest] → `verify` 的 `release` 欄位、`POST .../release` 的 body
/// - [ReleaseSettings] 是工作區的設定，**唯讀**：要改它得去執行器分頁，
///   在這裡開一個第二處入口就是第二份會漂移的真相。

/// 候選清單裡的一個 repo。
@immutable
class ReleaseRepoCandidate {
  const ReleaseRepoCandidate({
    required this.name,
    this.stableBranch = '',
    this.stableBranchExists = false,
    this.branches = const [],
    this.lastBranch = '',
    this.commits = 0,
    this.currentBranch = '',
  });

  final String name;

  /// 空＝這個 repo 沒設穩定分支，**不能上板**（畫面上不可勾）。
  final String stableBranch;

  /// 本機或 origin 有沒有這條分支。沒有不代表不能上板（執行器會建），
  /// 但值得在畫面上講一句。
  final bool stableBranchExists;

  /// 來源分支的候選。使用者可以自己填別的。
  final List<String> branches;

  /// 預設選的來源分支（本週期最後動到的那條）。
  final String lastBranch;

  /// 本週期在這個 repo 上的 commit 數。
  final int commits;

  final String currentBranch;

  /// 沒設穩定分支就不給勾——Hub 那側也會擋（`release_repo_not_eligible`），
  /// 這裡擋是為了讓人當場看得出原因，不是按下去才知道。
  bool get eligible => stableBranch.isNotEmpty && stableBranchExists;

  /// 預設來源分支：`last_branch` 優先，沒有就退回目前分支，再沒有就候選第一條。
  String get defaultSource {
    if (lastBranch.isNotEmpty) return lastBranch;
    if (currentBranch.isNotEmpty) return currentBranch;
    return branches.isEmpty ? '' : branches.first;
  }

  factory ReleaseRepoCandidate.fromJson(Map<String, dynamic> json) =>
      ReleaseRepoCandidate(
        name: json['name']?.toString() ?? '',
        stableBranch: json['stable_branch']?.toString() ?? '',
        stableBranchExists: json['stable_branch_exists'] == true,
        branches: _stringList(json['branches']),
        lastBranch: json['last_branch']?.toString() ?? '',
        commits: _int(json['commits']),
        currentBranch: json['current_branch']?.toString() ?? '',
      );
}

/// 工作區的上板設定。對話框**只顯示**合併方式，改它的地方在執行器分頁。
@immutable
class ReleaseSettings {
  const ReleaseSettings({
    this.mergeMethod = 'merge',
    this.mergeMessage = '',
    this.tagMessage = '',
  });

  final String mergeMethod;
  final String mergeMessage;
  final String tagMessage;

  factory ReleaseSettings.fromJson(Object? json) {
    if (json is! Map) return const ReleaseSettings();
    final method = json['merge_method']?.toString() ?? '';
    return ReleaseSettings(
      mergeMethod: method.isEmpty ? 'merge' : method,
      mergeMessage: json['merge_message']?.toString() ?? '',
      tagMessage: json['tag_message']?.toString() ?? '',
    );
  }
}

/// `release/candidates` 的整包回應。
@immutable
class ReleaseCandidates {
  const ReleaseCandidates({
    this.workspaceKey = '',
    this.possible = false,
    this.reason = '',
    this.repos = const [],
    this.settings = const ReleaseSettings(),
    this.mode,
    this.stages = const [],
    this.mergeCommits = const [],
    this.stageDeps = const [],
    this.remaining = 0,
    this.untracked = const ReleaseUntracked(),
    this.pickSupported = false,
  });

  final String workspaceKey;

  /// 至少一個 repo 設了穩定分支，而且這次的呼叫路徑允許上板。**false 就不
  /// 顯示上板區塊**——把一個一定會被 Hub 擋下來的開關畫出來，只是讓人多按
  /// 一次。
  final bool possible;

  /// [possible] 為 false 的原因，只在那時有意義；舊 Hub 不回就是空字串。
  ///
  /// - `board_axis`：從板分頁進來的，不是從工作房
  /// - `not_ops_room_member`：呼叫者所在的房不是掛著此板、綁了工作區的 ops 房
  /// - `workspace_not_bound`：那間房沒綁工作區
  ///
  /// 前兩種是**換個地方按就成立**，值得在對話框講一句；`workspace_not_bound`
  /// 講了也沒有下一步可做（要去綁工作區），維持原本的完全不畫。
  final String reason;

  final List<ReleaseRepoCandidate> repos;

  final ReleaseSettings settings;

  /// `pick`＝挑選上板（按階段挑）。**null＝舊模式**（整條合併）：Hub 在舊模式
  /// 下回應沒有這個鍵，也沒有下面幾個欄位，畫面與行為維持原樣。
  final String? mode;

  /// 挑選模式的階段清單（依階段順序）。舊模式為空。
  final List<ReleaseStage> stages;

  /// merge commit 的警示清單：不可選、不會被帶上去。
  final List<ReleaseMergeCommit> mergeCommits;

  /// 階段之間的依賴提示。
  final List<ReleaseStageDep> stageDeps;

  /// 還有幾個階段待上板（pending／partial）。
  final int remaining;

  /// 沒有 commit 紀錄、不會被帶上去的派工。
  final ReleaseUntracked untracked;

  bool get isPick => mode == 'pick';

  /// 執行器看得懂挑選上板。false ＝執行器太舊，送出必被 409
  /// `release_runner_unsupported`。**缺鍵視為 false**：挑選模式下缺這個鍵
  /// 代表兩邊對不上，寧可擋。只有挑選模式才看它，舊模式不受影響。
  final bool pickSupported;

  factory ReleaseCandidates.fromJson(Map<String, dynamic> json) {
    final raw = json['repos'];
    return ReleaseCandidates(
      mode: json['mode'] as String?,
      pickSupported: json['pick_supported'] == true,
      stages: _mapList(json['stages'], ReleaseStage.fromJson),
      mergeCommits: _mapList(json['merge_commits'], ReleaseMergeCommit.fromJson),
      stageDeps: _mapList(json['stage_deps'], ReleaseStageDep.fromJson),
      remaining: _int(json['remaining']),
      untracked: ReleaseUntracked.fromJson(json['untracked_runs']),
      workspaceKey: json['workspace_key']?.toString() ?? '',
      possible: json['possible'] == true,
      reason: json['reason']?.toString() ?? '',
      repos: [
        if (raw is List)
          for (final e in raw)
            if (e is Map) ReleaseRepoCandidate.fromJson(e.cast<String, dynamic>()),
      ],
      settings: ReleaseSettings.fromJson(json['release_settings']),
    );
  }
}

/// 送出去的那一份：要上板哪些 repo、各自從哪條分支併、要不要打 tag。
@immutable
class ReleaseRequest {
  const ReleaseRequest(
      {required this.repos,
      this.tag = '',
      this.stages,
      this.moveTag = false});

  final List<ReleaseRepoSelection> repos;

  /// 挑選上板要上的階段 id。**null＝舊模式，不送這個鍵**（舊模式帶了會被
  /// Hub 以 422 `release_stages_not_applicable` 退回）；挑選模式必須非空。
  final List<String>? stages;

  /// 確認過要把既有的同名 tag 移到這次的結果（強推）。**false 時不送這個鍵**。
  final bool moveTag;

  ReleaseRequest withMoveTag() => ReleaseRequest(
      repos: repos, tag: tag, stages: stages, moveTag: true);

  /// 選填。空字串＝不打 tag。
  final String tag;

  bool get isEmpty => repos.isEmpty;

  Map<String, dynamic> toJson() => {
        'repos': [for (final r in repos) r.toJson()],
        'tag': tag,
        if (stages != null) 'stages': stages,
        if (moveTag) 'move_tag': true,
      };
}

@immutable
class ReleaseRepoSelection {
  const ReleaseRepoSelection({required this.name, required this.sourceBranch});

  final String name;
  final String sourceBranch;

  Map<String, dynamic> toJson() => {
        'name': name,
        'source_branch': sourceBranch,
      };
}

/// 挑選模式裡一顆 commit。
@immutable
class ReleaseCommit {
  const ReleaseCommit({
    required this.sha,
    this.subject = '',
    this.isMerge = false,
    this.taskId = '',
    this.released = false,
  });

  final String sha;
  final String subject;
  final bool isMerge;
  final String taskId;

  /// 已經上過板。
  final bool released;

  String get shortSha => sha.length > 7 ? sha.substring(0, 7) : sha;

  /// 這次上板會帶上去的：不是 merge、還沒上過。
  bool get pending => !isMerge && !released;

  factory ReleaseCommit.fromJson(Map<String, dynamic> json) => ReleaseCommit(
        sha: json['sha']?.toString() ?? '',
        subject: json['subject']?.toString() ?? '',
        isMerge: json['is_merge'] == true,
        taskId: json['task_id']?.toString() ?? '',
        released: json['released'] == true,
      );
}

/// 一個階段在某個 repo 裡的 commit。
@immutable
class ReleaseStageRepo {
  const ReleaseStageRepo({required this.name, this.commits = const []});

  final String name;
  final List<ReleaseCommit> commits;

  /// 這次上板會帶上去的顆數。
  int get pendingCount => commits.where((c) => c.pending).length;

  factory ReleaseStageRepo.fromJson(Map<String, dynamic> json) =>
      ReleaseStageRepo(
        name: json['name']?.toString() ?? '',
        commits: _mapList(json['commits'], ReleaseCommit.fromJson),
      );
}

/// 挑選模式的一個階段。`state`：released／partial／pending／skipped／none。
@immutable
class ReleaseStage {
  const ReleaseStage({
    required this.checklistId,
    this.title = '',
    this.state = 'none',
    this.skipReason = '',
    this.selectable = false,
    this.repos = const [],
    this.releasedCount = 0,
    this.requiredCount = 0,
  });

  final String checklistId;
  final String title;
  final String state;
  final String skipReason;

  /// pending 或 partial：可以勾。
  final bool selectable;
  final List<ReleaseStageRepo> repos;

  /// 必要集合內已上板的顆數／總顆數。`skipped` 且 [releasedCount] > 0 ＝
  /// 不上板、但其中有已上板的 commit。
  final int releasedCount;
  final int requiredCount;

  /// 待上板、但沒有任何 commit 紀錄的階段：不能勾，只能不上板或移走。
  bool get hasNoCommits => state == 'pending' && requiredCount == 0;

  factory ReleaseStage.fromJson(Map<String, dynamic> json) => ReleaseStage(
        checklistId: json['checklist_id']?.toString() ?? '',
        title: json['title']?.toString() ?? '',
        state: json['state']?.toString() ?? 'none',
        skipReason: json['skip_reason']?.toString() ?? '',
        selectable: json['selectable'] == true,
        repos: _mapList(json['repos'], ReleaseStageRepo.fromJson),
        releasedCount: _int(json['released_count']),
        requiredCount: _int(json['required_count']),
      );
}

@immutable
class ReleaseMergeCommit {
  const ReleaseMergeCommit({
    required this.checklistId,
    this.repo = '',
    this.sha = '',
    this.subject = '',
  });

  final String checklistId;
  final String repo;
  final String sha;
  final String subject;

  factory ReleaseMergeCommit.fromJson(Map<String, dynamic> json) =>
      ReleaseMergeCommit(
        checklistId: json['checklist_id']?.toString() ?? '',
        repo: json['repo']?.toString() ?? '',
        sha: json['sha']?.toString() ?? '',
        subject: json['subject']?.toString() ?? '',
      );
}

/// `stage` 可能依賴 `needs`：另一個階段還沒上板的 commit 動過同一批檔。
@immutable
class ReleaseStageDep {
  const ReleaseStageDep({
    required this.stage,
    required this.needs,
    this.repo = '',
    this.files = const [],
  });

  final String stage;
  final String needs;
  final String repo;
  final List<String> files;

  factory ReleaseStageDep.fromJson(Map<String, dynamic> json) =>
      ReleaseStageDep(
        stage: json['stage']?.toString() ?? '',
        needs: json['needs']?.toString() ?? '',
        repo: json['repo']?.toString() ?? '',
        files: _stringList(json['files']),
      );
}

/// 有變更卻沒有 commit 紀錄的派工（不會被挑選上板帶上去）。
@immutable
class ReleaseUntracked {
  const ReleaseUntracked({this.count = 0});

  final int count;

  factory ReleaseUntracked.fromJson(Object? json) => json is Map
      ? ReleaseUntracked(count: _int(json['count']))
      : const ReleaseUntracked();
}

List<T> _mapList<T>(
    Object? value, T Function(Map<String, dynamic>) parse) {
  if (value is! List) return const [];
  return [
    for (final e in value)
      if (e is Map) parse(e.cast<String, dynamic>()),
  ];
}

List<String> _stringList(Object? value) {
  if (value is! List) return const [];
  return value.map((e) => e.toString()).toList();
}

int _int(Object? value) {
  if (value is int) return value;
  if (value is num) return value.toInt();
  return int.tryParse(value?.toString() ?? '') ?? 0;
}
