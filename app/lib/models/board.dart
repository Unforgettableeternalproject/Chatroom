import 'package:flutter/foundation.dart';

import '../l10n/l10n.dart';
import 'agent_run.dart' show kRunActiveStatuses;
import 'stage_file.dart';

/// Board（共同任務板）的三層資料模型與本機增量快取。
///
/// 契約見 Board 設計稿：Objective（一個週期）1—N Checklist
/// （階段分組）1—N Task（一個人做得完的一件事）。
///
/// ⚠️ **軟刪除的列會照樣從 Hub 回傳**（帶 `deleted: true`），那是 tombstone。
/// 增量讀取的 client 若把它們當成一般資料塞進快取，board 上會留著一批已經
/// 不存在的卡；若直接忽略，那些卡同樣不會消失。正確作法是**收到就從快取
/// 移除**，見 [BoardSnapshot.merge]。

/// 週期最近一次上板（kind=release）run 的摘要。沒上板過＝[BoardObjective.release]
/// 為 null；舊 Hub 不回這一欄時也是 null。
@immutable
class ObjectiveRelease {
  const ObjectiveRelease({
    this.runId = '',
    this.status = '',
    this.reason = '',
    this.fixRunId = '',
    this.fixStatus = '',
  });

  final String runId;

  /// run 的狀態：queued／claimed／running／limited／handoff／done／failed／cancelled
  final String status;
  final String reason;

  /// 修復 agent 的 run／狀態；沒有修復為空字串。修復成功時 Hub 會把
  /// [status] 一併改成 done（reason `release_fixed`）。
  final String fixRunId;
  final String fixStatus;

  /// 還在跑（Hub 對這些狀態回 409 `release_in_progress`）。
  bool get inProgress => kRunActiveStatuses.contains(status);
  bool get succeeded => status == 'done';

  /// 結束了但沒成功（failed／cancelled 等）。
  bool get failed => !inProgress && !succeeded && !legacy;

  /// 新上板規則之前的舊紀錄（Hub 標成 legacy）：不算失敗、不擋結束、
  /// 不給上板入口。
  bool get legacy => status == 'legacy';

  /// 上板 agent 遇到嚴重阻擋，已把週期打回 active 並補了階段。
  bool get blockedReopened => reason == 'release_blocked_reopened';

  factory ObjectiveRelease.fromJson(Map<String, dynamic> json) =>
      ObjectiveRelease(
        runId: (json['run_id'] as String?) ?? '',
        status: (json['status'] as String?) ?? '',
        reason: (json['reason'] as String?) ?? '',
        fixRunId: (json['fix_run_id'] as String?) ?? '',
        fixStatus: (json['fix_status'] as String?) ?? '',
      );
}

/// Objective：一個週期。可以有多條並行。
@immutable
class BoardObjective {
  const BoardObjective({
    required this.id,
    required this.roomId,
    required this.title,
    required this.boardSeq,
    this.description = '',
    this.status = 'active',
    this.orderIndex = 0,
    this.createdBy,
    this.reviewedBy,
    this.reviewedAt,
    this.verifiedBy,
    this.verifiedAt,
    this.completedBy,
    this.completedAt,
    this.deleted = false,
    this.createdAt = '',
    this.release,
    this.kind,
    this.pageNo = 0,
    this.releaseMode,
    this.releaseLocked = false,
    this.releaseRemaining = 0,
  });

  final String id;
  final String roomId;
  final String title;
  final String description;

  /// 上板模式：`pick`（按階段挑）或 `merge`（整條合併）。
  /// **null＝Hub 沒回這個欄位**（舊 Hub），行為同 `merge`。
  final String? releaseMode;

  /// 已經有東西上過板：不能打回，也不能再加內容。
  final bool releaseLocked;

  /// 挑選模式下還有幾個階段待上板（pending／partial）。
  final int releaseRemaining;

  bool get isPickRelease => releaseMode == 'pick';

  /// Hub 的週期種類：`''` 一般週期、`'inbox'` 未分類的一頁。
  ///
  /// **null＝Hub 沒回這個欄位**（舊 Hub），與 `''` 是兩件事：前者退回標題
  /// 判斷（[isInbox]），後者是 Hub 明說「這不是未分類」。
  final String? kind;

  /// 未分類頁的流水號。拆頁之後會有缺號，畫面上的順序號不用它，
  /// 依完成時間重新編（見 [BoardSnapshot.inboxHistory]）。
  final int pageNo;

  /// 這是不是「未分類」的一頁。
  ///
  /// 新 Hub 以 `kind` 為準；舊 Hub 沒有 `kind`，退回標題 [kUncategorisedTitle]。
  bool get isInbox =>
      kind == null ? title == kUncategorisedTitle : kind == 'inbox';

  /// 最近一次上板 run 的摘要；沒上板過為 null。
  final ObjectiveRelease? release;

  /// active / review / verified / done / cancelled
  ///
  /// `review` 與 `verified` 是兩件事：前者是「該做的都做完了」（機器判得
  /// 出來），後者是「確認過沒問題」（只有人判得出來）。
  final String status;
  final int orderIndex;
  final String? createdBy;

  /// 送審者。確認者不得與他是同一個人——**但只在他是 agent 時**
  /// （見設計文件 §1.5 的閘 4 與 Q8）。
  final String? reviewedBy;
  final String? reviewedAt;
  final String? verifiedBy;
  final String? verifiedAt;
  final String? completedBy;
  final String? completedAt;
  final bool deleted;
  final int boardSeq;
  final String createdAt;

  bool get isOpen => status == 'active' || status == 'review';

  /// 這個週期還收不收新的階段。
  ///
  /// 🔴 **不是「非 done 就收」**——`review` 與 `verified` 也不收。送審之後才
  /// 加進來的階段是 `open` 的，而閘只在送審那一刻驗過一次：週期會一路走到
  /// `done`，底下卻掛著一段從沒做完的東西。那正是這一輪在修的形狀，只是換
  /// 成上面一層。
  ///
  /// 要加就先把週期打回 `active`（「打回」那顆按鈕就在旁邊）。
  bool get acceptsNewChecklists => !frozen;

  /// 這個週期連同底下的一切現在是不是唯讀。
  ///
  /// 🔴 **判準只有這一個**：Hub 自 2026-09-21 起對非 `active` 週期底下的
  /// 任何寫入回 409 `objective_closed`（週期自己的狀態轉移除外）。畫面上
  /// 每顆會寫入的按鈕都要看這個 getter——各自寫一次 `status == 'done'`
  /// 之類的比對，漏掉的那顆就是一顆按下去必然 409 的按鈕，而它跟能用的
  /// 按鈕長得一模一樣。
  ///
  /// 解凍只有一條路：把週期「打回」（reopen，只有人類按得動；`cancelled`
  /// 打不回）。
  bool get frozen => status != 'active';
  bool get isVerified => status == 'verified' || status == 'done';

  /// 要不要顯示「上板」入口：只有已確認（verified）且從沒上板過（補上板）。
  /// 沒有「重新上板」：失敗後打回、重新送審→確認時由 Hub 再次上板。
  ///
  /// 挑選模式不同：階段可以分幾次上，所以只要還有階段待上板（
  /// [releaseRemaining]）就給入口，已上過板也一樣；只有上板還在跑時收起來。
  bool get canOfferRelease => isPickRelease
      ? status == 'verified' &&
          releaseRemaining > 0 &&
          !(release?.inProgress ?? false)
      : status == 'verified' && release == null;

  /// 週期已上過板、而且沒有進行中的上板：階段才能標成不上板或移走
  /// （Hub `release_not_locked`／`release_in_progress`）。
  bool get canOfferReleaseExits =>
      status == 'verified' &&
      releaseLocked &&
      !(release?.inProgress ?? false);

  /// 已上過板、卻還有階段沒處理：Hub 對 complete 回 409
  /// `release_stages_pending`。
  bool get completeBlockedByStages =>
      status == 'verified' && releaseLocked && releaseRemaining > 0;

  /// 上次上板失敗、週期停在 verified（提示用：打回後重新送審即可再次上板）。
  bool get lastReleaseFailed =>
      status == 'verified' && (release?.failed ?? false);

  /// 有上板記錄、而最近一筆不是成功：Hub 對 complete 回 409
  /// `release_not_done`，完成按鈕要停用。從沒上板過的週期不受影響。
  ///
  /// 挑選模式、已上過板、每個階段都處理完（上板或不上板）時，Hub 放行：
  /// 每顆 commit 都已確認推上穩定分支，再要求「最近一次上板成功」只會讓週期
  /// 永遠完成不了。
  bool get completeBlockedByRelease =>
      release != null &&
      release!.status != 'done' &&
      !release!.legacy &&
      !(isPickRelease &&
          releaseLocked &&
          releaseRemaining == 0 &&
          !release!.inProgress);

  factory BoardObjective.fromJson(Map<String, dynamic> json) => BoardObjective(
    id: json['id'] as String,
    roomId: (json['room_id'] as String?) ?? '',
    title: (json['title'] as String?) ?? '',
    description: (json['description'] as String?) ?? '',
    status: (json['status'] as String?) ?? 'active',
    orderIndex: (json['order_index'] as int?) ?? 0,
    createdBy: json['created_by'] as String?,
    reviewedBy: json['reviewed_by'] as String?,
    reviewedAt: json['reviewed_at'] as String?,
    verifiedBy: json['verified_by'] as String?,
    verifiedAt: json['verified_at'] as String?,
    completedBy: json['completed_by'] as String?,
    completedAt: json['completed_at'] as String?,
    deleted: (json['deleted'] as bool?) ?? false,
    boardSeq: (json['board_seq'] as int?) ?? 0,
    createdAt: (json['created_at'] as String?) ?? '',
    kind: json['kind'] as String?,
    pageNo: (json['page_no'] as int?) ?? 0,
    release: json['release'] is Map
        ? ObjectiveRelease.fromJson(
            Map<String, dynamic>.from(json['release'] as Map))
        : null,
    releaseMode: json['release_mode'] as String?,
    releaseLocked: json['release_locked'] == true,
    releaseRemaining: (json['release_remaining'] as num?)?.toInt() ?? 0,
  );
}

/// Hub 給 loose task 用的收納層名稱。兩邊寫死同一個字串是刻意的：
/// 它是 Hub 找回同一格的鍵，不是可翻譯的文案。
const kUncategorisedTitle = '未分類';

/// Checklist：Objective 底下的階段分組（「Hub 端」「App 端」「測試與除錯」）。
///
/// **不是驗收條件清單**——這點在需求原文裡有歧義，已由艾斯維爾拍板
/// （設計文件 Q3）。
@immutable
class BoardChecklist {
  const BoardChecklist({
    required this.id,
    required this.roomId,
    required this.objectiveId,
    required this.title,
    required this.boardSeq,
    this.description = '',
    this.status = 'open',
    this.orderIndex = 0,
    this.createdBy,
    this.createdByName = '',
    this.createdByKind = '',
    this.completedBy,
    this.completedAt,
    this.deleted = false,
    this.createdAt = '',
    this.files = const [],
    this.releaseState,
    this.releaseSkipReason = '',
    this.releaseReleasedCount,
    this.releaseRequiredCount,
  });

  final String id;
  final String roomId;
  final String objectiveId;
  final String title;
  final String description;

  /// open / done / cancelled
  final String status;
  final int orderIndex;
  final String? createdBy;

  /// 階段創建者（名字快照與種類 human／claude／codex／other）。派工的 agent
  /// 要問人時先問他。**空字串＝存量階段沒有紀錄**，畫面寫「建立者不明」，
  /// 不拿別的名字補。
  final String createdByName;
  final String createdByKind;
  final String? completedBy;
  final String? completedAt;
  final bool deleted;
  final int boardSeq;
  final String createdAt;

  /// 掛在這個階段上的素材（共享附件）。
  ///
  /// 🔴 **缺鍵時是空列表，不是錯誤**：`files` 是 2026-09-17 才進契約的，
  /// 舊 Hub 的 checklist 沒有這個鍵。那時畫面就是「這個階段還沒有素材」
  /// ——與真的沒有掛任何東西長得一樣，而那正是對的：讀不到與沒有，在
  /// 使用者要做的下一件事上沒有差別，但讓整塊板讀不出來有。
  final List<StageFile> files;

  /// 挑選上板的狀態：released／partial／pending／skipped／none。
  /// **null＝不是挑選模式**（或舊 Hub）。
  final String? releaseState;

  /// 標成不上板的理由；沒標記為空字串。
  final String releaseSkipReason;

  /// 必要集合內已上板／總顆數；null＝不是挑選模式。
  final int? releaseReleasedCount;
  final int? releaseRequiredCount;

  bool get isDone => status == 'done';

  /// Hub 為「隨手記一件事」備妥的收納層（`POST .../board/tasks`）。
  ///
  /// 名字是固定的——**固定才找得回同一個**，每次新建的話板上會長出一排
  /// 空殼。畫面把這一層藏起來（艾斯維爾裁決）：它不是使用者安排出來的
  /// 階段，是系統為了滿足三層結構而墊的一格。
  bool get isUncategorised => title == kUncategorisedTitle;

  /// 還收不收新的卡。
  ///
  /// 🔴 收尾之後就不收了。送審閘驗的是 Checklist 的狀態，不是底下 Task 的
  /// 狀態 ⇒ 一份 `done` 的清單底下躺著一張 `todo` 的卡時，週期照樣送得出
  /// 去、確認得了、完成得掉：**板上寫著全部做完，實際上有一件沒做，而且
  /// 沒有任何地方會報錯。**
  ///
  /// 要往裡面加東西就先重新開啟它——讓人明確做一次那個動作，比幫他默默把
  /// 週期拖回未完成好。
  bool get acceptsNewTasks => status == 'open';

  factory BoardChecklist.fromJson(Map<String, dynamic> json) => BoardChecklist(
    id: json['id'] as String,
    roomId: (json['room_id'] as String?) ?? '',
    objectiveId: (json['objective_id'] as String?) ?? '',
    title: (json['title'] as String?) ?? '',
    description: (json['description'] as String?) ?? '',
    status: (json['status'] as String?) ?? 'open',
    orderIndex: (json['order_index'] as int?) ?? 0,
    createdBy: json['created_by'] as String?,
    createdByName: (json['created_by_name'] as String?) ?? '',
    createdByKind: (json['created_by_kind'] as String?) ?? '',
    completedBy: json['completed_by'] as String?,
    completedAt: json['completed_at'] as String?,
    deleted: (json['deleted'] as bool?) ?? false,
    boardSeq: (json['board_seq'] as int?) ?? 0,
    createdAt: (json['created_at'] as String?) ?? '',
    files: StageFile.listFrom(json['files']),
    releaseState: json['release_state'] as String?,
    releaseSkipReason: (json['release_skip_reason'] as String?) ?? '',
    releaseReleasedCount: (json['release_released_count'] as num?)?.toInt(),
    releaseRequiredCount: (json['release_required_count'] as num?)?.toInt(),
  );
}

/// Task 狀態機，**Hub `TASK_TRANSITIONS`（`app.py`）的鏡像**。
///
/// 這份副本存在的理由只有一個：畫面必須在使用者按下去**之前**就知道要出
/// 哪幾顆按鈕，而 `allowed` 要等 409 回來才拿得到。副本的代價是它會與 Hub
/// 各自演化，所以它被一條契約測試釘著——那條測試直接讀 `app.py` 的表來比
/// 對，兩邊不一致就紅。**沒有那條測試的話這份表不該存在。**
///
/// 曾經缺的那一格是 `todo → in_progress`：App 心裡是三態（待辦／完成／
/// 卡住），Hub 是五態，而 `in_progress` 是通往 `done` 的唯一樞紐。中間那格
/// 沒被畫出來的結果是使用者完全無法把一張卡做完。
/// `moved` ＝這件事搬到別的地方做了（09/07 卡 73fe4d94）。它**不是 done**
/// （在這裡沒有做完）也**不是 cancelled**（不是「不做了」）——沒有這個狀態
/// 的話，一張早就搬走的卡會永遠擋著它那份清單送審。
const kTaskTransitions = <String, Set<String>>{
  'todo': {'in_progress', 'blocked', 'done', 'cancelled', 'moved'},
  'in_progress': {'blocked', 'done', 'cancelled', 'moved'},
  'blocked': {'in_progress', 'cancelled', 'moved'},
  'done': {'in_progress'},
  'cancelled': {'todo'},
  // 搬錯了要收得回來，與 cancelled 對稱
  'moved': {'todo'},
};

/// [TaskAction] 的標籤識別字。
///
/// 同一個目標狀態在不同來源狀態下是不同的一句話，所以這裡分得比 `target`
/// 細：推去 `in_progress` 有 [start]、[unblock]、[reopen] 三種說法。
enum TaskActionKind {
  start,
  finishDirectly,
  markBlocked,
  moveElsewhere,
  cancelTask,
  markDone,
  unblock,
  reopen,
  restore,
  takeBack,
}

/// 把 [TaskActionKind] 翻成按鈕上的字。
String taskActionLabel(AppLocalizations l10n, TaskActionKind kind) =>
    switch (kind) {
      TaskActionKind.start => l10n.boardTaskActionStart,
      TaskActionKind.finishDirectly => l10n.boardTaskActionFinishDirectly,
      TaskActionKind.markBlocked => l10n.boardTaskActionMarkBlocked,
      TaskActionKind.moveElsewhere => l10n.boardTaskActionMoveElsewhere,
      TaskActionKind.cancelTask => l10n.boardTaskActionCancel,
      TaskActionKind.markDone => l10n.boardTaskActionMarkDone,
      TaskActionKind.unblock => l10n.boardTaskActionUnblock,
      TaskActionKind.reopen => l10n.boardTaskActionReopen,
      TaskActionKind.restore => l10n.boardTaskActionRestore,
      TaskActionKind.takeBack => l10n.boardTaskActionTakeBack,
    };

/// 抽屜底部的一顆動作按鈕。
///
/// 標籤依**來源狀態**而定，不是依目標狀態：同樣是推去 `in_progress`，
/// 從 `todo` 是「開始」、從 `blocked` 是「解除卡住」、從 `done` 是
/// 「重新開啟」。三句話講的是三件不同的事。
class TaskAction {
  const TaskAction(this.kind, this.target,
      {this.danger = false, this.trailing = false});

  /// 標籤的識別字。文字本身由 [taskActionLabel] 在畫面上查——模型裡不放
  /// 已經翻好的字串。
  final TaskActionKind kind;

  /// 要把 Task 推去的狀態。必在 [kTaskTransitions] 允許的集合裡。
  final String target;

  /// 破壞性動作（紅色）。
  final bool danger;

  /// 靠右擺——「取消」與其他動作之間要有距離，不然會被誤按。
  final bool trailing;
}

/// 某個狀態下該出哪幾顆按鈕。
///
/// ⚠️ **不可以憑「還沒收尾就全部出」來決定**——那正是舊版的寫法，它讓
/// `todo` 長出「標記完成」、`blocked` 長出「標記完成」、`done` 長出打回
/// `todo`，四顆按下去只會拿 409。
///
/// [allowed] 給的是 Hub 在 409 裡回的實際可去狀態；有它就以它為準，讓畫面
/// 在副本漂移時自己修正回來。
List<TaskAction> taskActionsFor(String status, {Set<String>? allowed}) {
  final actions = _kTaskActions[status] ?? const <TaskAction>[];
  if (allowed == null) return actions;
  return actions.where((a) => allowed.contains(a.target)).toList();
}

const _kTaskActions = <String, List<TaskAction>>{
  // 🔴 `todo` 直接到 `done`／`blocked` 是刻意放行的（Hub `3369c8c`）：
  // 「認領時已經查完了」與「前提一開始就不成立」都是真實的走法，而先前
  // 只能繞路推去 `in_progress` 再推，**板上因此留下一段它從沒發生過的
  // 「曾經在動工」**。假的歷史比少一顆按鈕貴。
  'todo': [
    TaskAction(TaskActionKind.start, 'in_progress'),
    TaskAction(TaskActionKind.finishDirectly, 'done'),
    TaskAction(TaskActionKind.markBlocked, 'blocked', danger: true),
    // 「搬走了」不是破壞性動作，但它與取消一樣是離開這份清單，所以擺在
    // 同一區。標籤講的是**這件事去了別的地方**，不是「刪掉」
    TaskAction(TaskActionKind.moveElsewhere, 'moved', trailing: true),
    TaskAction(TaskActionKind.cancelTask, 'cancelled', danger: true, trailing: true),
  ],
  'in_progress': [
    TaskAction(TaskActionKind.markDone, 'done'),
    TaskAction(TaskActionKind.markBlocked, 'blocked', danger: true),
    TaskAction(TaskActionKind.moveElsewhere, 'moved', trailing: true),
    TaskAction(TaskActionKind.cancelTask, 'cancelled', danger: true, trailing: true),
  ],
  'blocked': [
    TaskAction(TaskActionKind.unblock, 'in_progress'),
    TaskAction(TaskActionKind.moveElsewhere, 'moved', trailing: true),
    TaskAction(TaskActionKind.cancelTask, 'cancelled', danger: true, trailing: true),
  ],
  // 打回與復原限人類。這個畫面本身跑在人類的 App 上，所以按鈕在
  'done': [TaskAction(TaskActionKind.reopen, 'in_progress')],
  'cancelled': [TaskAction(TaskActionKind.restore, 'todo')],
  // 搬錯了收得回來。講「收回」不講「復原」——後者聽起來像撤銷一次取消，
  // 而這張卡沒有被取消過，它只是去了別的地方
  'moved': [TaskAction(TaskActionKind.takeBack, 'todo')],
};

/// Task 卡片左側色軸的五種樣子（設計稿 artboard 02）。
///
/// ⚠️ 它**只描述認領那一維**。狀態（待辦／進行中／卡住／完成）走徽章，
/// 兩者不可以互相污染——孤兒卡的狀態徽章必須維持原樣，因為「變的是人不是
/// 進度」，那件事確實做到一半。
enum ClaimAxis {
  /// 中性線色：沒有人。
  none,

  /// 半透明：有人被指名（assignee），但還沒有人站上去。
  suggested,

  /// 實色（持有者的 kind 色）：現任持有者還在房裡。
  held,

  /// 斷開 + 名字劃掉：持有者已經不在房內。
  orphaned,

  /// 無軸、收合成單行：事情結束，誰做的退成註記。
  completed,
}

/// 一張卡依賴的另一張卡（`depends_on[]` 的一項）。
///
/// ⚠️ [status] 是 Hub 讀取當下的**快照**；顯示時以 App 手上那張卡的最新資料為準
/// （[BoardSnapshot.tasks]），查不到才用這份。
@immutable
class TaskDependency {
  const TaskDependency({
    required this.id,
    this.title = '',
    this.status = 'todo',
    this.movedTo = '',
    this.met = false,
    this.cancelled = false,
    this.via = '',
  });

  final String id;
  final String title;
  final String status;

  /// 這張依賴卡搬去哪（空字串＝沒搬走或沒寫去向）。
  final String movedTo;

  /// 這條依賴滿足了嗎。判準在 Hub（完成、取消、搬走後看去向）。
  final bool met;

  /// 依賴卡已取消：視為解除，但要標示。
  final bool cancelled;

  /// 搬走後跟隨到的最終卡 id；沒跟隨為空字串。
  final String via;

  factory TaskDependency.fromJson(Map<String, dynamic> json) => TaskDependency(
        id: json['id'] as String,
        title: (json['title'] as String?) ?? '',
        status: (json['status'] as String?) ?? 'todo',
        movedTo: (json['moved_to'] as String?) ?? '',
        met: (json['met'] as bool?) ?? false,
        cancelled: (json['cancelled'] as bool?) ?? false,
        via: (json['via'] as String?) ?? '',
      );
}

/// 一張卡影響的另一張卡（`affects[]` 的一項：依賴這張卡的卡）。
@immutable
class TaskAffect {
  const TaskAffect({required this.id, this.title = '', this.status = 'todo'});

  final String id;
  final String title;
  final String status;

  factory TaskAffect.fromJson(Map<String, dynamic> json) => TaskAffect(
        id: json['id'] as String,
        title: (json['title'] as String?) ?? '',
        status: (json['status'] as String?) ?? 'todo',
      );
}

/// 一次寫入造成的依賴連動（回應的 `dependency_changes[]` 的一項）。
@immutable
class DependencyChange {
  const DependencyChange({
    required this.id,
    this.title = '',
    this.from = '',
    this.to = '',
    this.reason = '',
  });

  final String id;
  final String title;
  final String from;
  final String to;

  /// `dependency_unmet`（自動卡住）或 `dependency_met`（自動恢復）。
  final String reason;

  bool get isAutoBlocked => reason == 'dependency_unmet';
  bool get isAutoResumed => reason == 'dependency_met';

  factory DependencyChange.fromJson(Map<String, dynamic> json) =>
      DependencyChange(
        id: (json['id'] as String?) ?? '',
        title: (json['title'] as String?) ?? '',
        from: (json['from'] as String?) ?? '',
        to: (json['to'] as String?) ?? '',
        reason: (json['reason'] as String?) ?? '',
      );

  /// 解析回應裡的 `dependency_changes`。缺欄位（舊 Hub）視為空。
  static List<DependencyChange> listFrom(Object? raw) => raw is List
      ? [
          for (final e in raw)
            if (e is Map<String, dynamic>) DependencyChange.fromJson(e),
        ]
      : const [];
}

/// 一條依賴現在該怎麼顯示。
enum DependencyState {
  /// 依賴卡已完成。
  done,

  /// 依賴卡已取消：視為解除，但要標示。
  cancelled,

  /// 依賴卡搬走了，跟隨到它的去向。是否滿足看 [DependencyView.met]。
  movedFollowing,

  /// 搬走了但沒寫去向：視為未滿足。
  movedBlank,

  /// 還沒完成。
  unmet,
}

@immutable
class DependencyView {
  const DependencyView(this.state, {required this.met, this.targetTitle = ''});

  final DependencyState state;
  final bool met;

  /// [DependencyState.movedFollowing] 時跟隨到的那張卡的標題；查不到為空。
  final String targetTitle;
}

/// 依賴項的顯示狀態。**以 App 手上該卡的最新資料為準**（[lookup]），查不到才用
/// Hub 回應裡那份讀取當下的快照——快照在別人改了狀態後就過期了。
DependencyView dependencyView(
    TaskDependency dep, BoardTask? Function(String id) lookup) {
  final live = lookup(dep.id);
  final status = live?.status ?? dep.status;
  switch (status) {
    case 'done':
      return const DependencyView(DependencyState.done, met: true);
    case 'cancelled':
      return const DependencyView(DependencyState.cancelled, met: true);
    case 'moved':
      var targetId = dep.via.isNotEmpty ? dep.via : (live?.movedTo ?? dep.movedTo);
      if (targetId.isEmpty) {
        return const DependencyView(DependencyState.movedBlank, met: false);
      }
      // 跟著去向走到底（有上限，避免壞資料繞圈）
      BoardTask? target = lookup(targetId);
      for (var hop = 0;
          hop < 8 && target != null && target.status == 'moved';
          hop++) {
        if (target.movedTo.isEmpty) break;
        targetId = target.movedTo;
        target = lookup(targetId);
      }
      final met = target == null
          ? dep.met
          : (target.status == 'done' || target.status == 'cancelled');
      return DependencyView(DependencyState.movedFollowing,
          met: met, targetTitle: target?.title ?? '');
    default:
      return const DependencyView(DependencyState.unmet, met: false);
  }
}

/// Task：葉節點，一個人做得完的一件事。
///
/// **認領與狀態是兩個獨立維度**：[status] 描述「這件事進行到哪」，
/// `claim*` 描述「誰在這張卡上」。把認領塞進 status 的話，持有者被 sweeper
/// 掃出房間、卡片打回 todo 之後，一張做到一半的卡會跟沒人碰過的長得一模一樣。
@immutable
class BoardTask {
  const BoardTask({
    required this.id,
    required this.roomId,
    required this.checklistId,
    required this.title,
    required this.boardSeq,
    this.description = '',
    this.status = 'todo',
    this.movedTo = '',
    this.orderIndex = 0,
    this.priority = 'normal',
    this.claimParticipantId,
    this.claimSessionKey = '',
    this.claimName = '',
    this.claimActorKey = '',
    this.watcherCount = 0,
    this.watching = false,
    this.claimKind = '',
    this.claimState = '',
    this.claimedAt,
    this.orphanedAt,
    this.orphanedReason = '',
    this.sourceSeq,
    this.assigneeParticipantId,
    this.assignedBy,
    this.assignedByName = '',
    this.createdBy,
    this.createdByName = '',
    this.completedBy,
    this.completedAt,
    this.deleted = false,
    this.createdAt = '',
    this.dependsOn = const [],
    this.affects = const [],
    this.unmet = const [],
    this.dependencyBlocked = false,
    this.blockedByDependency = false,
  });

  final String id;
  final String roomId;
  final String checklistId;
  final String title;
  final String description;

  /// todo / in_progress / blocked / done / cancelled
  final String status;
  final int orderIndex;

  /// low / normal / high
  final String priority;

  final String? claimParticipantId;

  /// 持有者的 session_key。participant_id 跨世代會變，這個才是 agent 的持久
  /// 身分——「這是你上一世領的」認得出來靠的是它。
  final String claimSessionKey;

  /// 認領當下的 display_name。持有者離場之後 participant 查不回名字，
  /// 而「上一個是誰在做」正是接手的人最需要知道的一件事。
  ///
  /// ⚠️ 這是**快照**。v2 之後名字的權威在 [BoardSnapshot.members]（依
  /// [claimActorKey] 查），因為同一個人在不同房可能叫不同名字，板上要
  /// 統一成最早進入的那個。查不到時才退回這份快照——它永遠都在。
  final String claimName;

  /// 持有者的持久身分（v2）。名字與別名一律拿它去 [BoardSnapshot.members]
  /// 查；**比對「是不是同一個人」只能用它**，用名字比會在改名或跨房時
  /// 靜默判錯。
  final String claimActorKey;

  /// 有幾個人在等這張卡。**認領者該知道自己卡住了誰**——這個數字不放在
  /// 卡上的話，那件事就只有追蹤者自己知道。
  final int watcherCount;

  /// 我自己在不在追蹤。按鈕的狀態靠它，不靠本機記憶——本機記的那份在
  /// 換裝置、重開 App 之後就不對了，而按鈕會顯示成錯的那一邊。
  final bool watching;

  /// 認領當下的 kind（claude / codex / human / other）。與 [claimName] 同一個
  /// 理由存快照：持有者離場後 participant 查不回種類，而卡片要畫他的色軸。
  final String claimKind;

  /// ''（未認領）/ held（持有中）/ orphaned（持有者已不在房內）
  final String claimState;
  final String? claimedAt;
  final String? orphanedAt;

  /// 為什麼不在了：idle / left / kicked / subagent。
  /// **只有離場的當下知道**，事後查不回來。
  final String orphanedReason;

  /// 來源訊息的房內 seq。存 seq 不存 message id——訊息可以被軟刪除，seq 不會。
  final int? sourceSeq;

  /// 人類指定的執行者。**是建議不是鎖**：認領仍要對方自己來，
  /// 否則指派一個沒醒著的 agent 就會讓那張卡永遠不動。
  final String? assigneeParticipantId;

  /// 誰指定的（設計稿：「Swift-Falcon　奈留指定 · 建議」）。
  final String? assignedBy;
  final String assignedByName;

  final String? createdBy;

  /// 建立者的名字快照。**建立者常常是 subagent**——回收之後那一列可能整個
  /// 不在了，這是所有 participant 參照裡最先斷的一種。
  final String createdByName;

  final String? completedBy;
  final String? completedAt;
  final bool deleted;
  final int boardSeq;
  final String createdAt;

  /// 這張卡依賴的卡（需要它們先完成才能開始）。缺欄位（舊 Hub）為空。
  final List<TaskDependency> dependsOn;

  /// 依賴這張卡的卡（自動推導）。
  final List<TaskAffect> affects;

  /// [dependsOn] 裡尚未滿足的子集。
  final List<TaskDependency> unmet;

  /// 「阻擋」：待辦且還有未滿足的依賴。**不是卡住（blocked）**——卡住是人手動標的，
  /// 阻擋是 Hub 依依賴算出來的，不改寫狀態。
  final bool dependencyBlocked;

  /// 這張卡的「卡住」是依賴造成的（Hub 自動標的）。這種卡住不能手動推回進行中。
  final bool blockedByDependency;

  /// 卡片左側色軸該畫成哪一種。
  ///
  /// 設計的核心是**「色軸講誰，徽章講到哪」**——認領與狀態是兩個正交的維度，
  /// 各走各的視覺通道。把它放進 model 而不是 widget，是因為這個對應本身就是
  /// 規格（設計稿 artboard 02 的五種組合），而不是畫面的實作細節。
  ClaimAxis get axis {
    // 🔴 已收尾的卡**不該同時是孤兒**——一張完成的卡「沒有人在上面」不是
    // 問題，它不需要有人。Hub 的孤兒化若沒排除 done/cancelled 就會產出這個
    // 組合，而它的 claim CAS **有**排除 ⇒ Hub 自己造出一個它自己拒絕的狀態
    // （2026-09-01 F6，`reclaimable_tasks` 因此會建議認回一張領不回來的卡）。
    //
    // ⚠️ 底下的判斷順序讓這個矛盾在畫面上**看不出來**（completed 先中），
    // 那是防禦性優先序的副作用：**下游處理得越漂亮，上游的錯誤越安靜**。
    // 用 assert 把它叫出來——debug build 會炸、release build 整段被移除，
    // 所以開發時抓得到、使用者不會看到任何東西。代價是零。
    assert(
      !(isSettled && isOrphaned),
      '這張卡同時是「已收尾」與「孤兒」：id=$id status=$status '
      'claim_state=$claimState。Hub 的孤兒化沒有排除已收尾的卡（F6）。'
      'UI 這側會顯示成 completed，但那是遮蔽不是修正——根本解在 Hub。',
    );
    if (isSettled) return ClaimAxis.completed;
    if (isOrphaned) return ClaimAxis.orphaned;
    if (isHeld) return ClaimAxis.held;
    if (assigneeParticipantId != null) return ClaimAxis.suggested;
    return ClaimAxis.none;
  }

  /// 孤兒的成因，給人讀的一句話。空字串表示 Hub 沒給（舊資料）——
  /// 那時只說「已不在房內」，不要猜。
  String get orphanedReasonLabel => switch (orphanedReason) {
    'idle' => L10n.current.boardOrphanReasonIdle,
    'left' => L10n.current.boardOrphanReasonLeft,
    'kicked' => L10n.current.boardOrphanReasonKicked,
    'subagent' => L10n.current.boardOrphanReasonSubagent,
    _ => '',
  };

  bool get isHeld => claimState == 'held';

  /// 持有者已經不在房裡了。這是 board 上**最需要被人看到**的一種卡：
  /// 它看起來有人在做，實際上沒有。
  bool get isOrphaned => claimState == 'orphaned';

  /// 還能不能被認領。`orphaned` 也算——持有者已經不在房內，就不算「同時」。
  bool get isClaimable =>
      (claimState.isEmpty || isOrphaned) && !isSettled;

  /// 被依賴擋住時不能認領、不能開始或完成（Hub 也會擋；這裡讓人按之前就看得出來）。
  bool get isDependencyLocked => dependencyBlocked || blockedByDependency;

  /// 這張卡被依賴擋住時，推去 [target] 會被 Hub 拒絕嗎（開始、完成、
  /// 從依賴造成的卡住推回進行中）。卡住 / 取消 / 搬走不受影響。
  bool blocksTransitionTo(String target) =>
      isDependencyLocked && (target == 'in_progress' || target == 'done');

  bool get isDone => status == 'done';

  /// 已經有結論了（完成、取消，或**搬到別處**）。收尾的閘看的是這個，
  /// 不是只看 done——取消不是失敗，它同樣是一個結論；而 `moved` 是
  /// 「這件事不在這份清單上了」，同樣不該擋著清單收尾（73fe4d94）。
  ///
  /// ⚠️ **每一個「已收尾」的判斷都要走這裡**。漏掉任一處的症狀都不同、
  /// 而且都不報錯：清單送審會被一張搬走的卡永遠擋著、認領會領到一張
  /// 已經不在這裡的卡、進行中計數會多算一筆。
  bool get isSettled =>
      status == 'done' || status == 'cancelled' || status == 'moved';

  /// 搬去哪張卡了（`moved_to`）。空字串＝沒搬走，或搬走了但去向沒說
  /// （Hub 那邊 `moved_to` 是選填）。
  final String movedTo;

  /// **已經不算在這份清單的帳上**：取消了，或搬到別處做了。
  ///
  /// 與 [isSettled] 差一格：`done` 是收尾**而且**算進進度（它是分子），
  /// 這兩種則是連分母都不該進——一個週期取消掉一半的卡之後進度條永遠
  /// 填不滿，就是分母沒扣的結果（艾斯維爾 2026-09-02）。
  bool get leftThisList => status == 'cancelled' || status == 'moved';

  /// 這張卡現在能不能被搬走：看 [kTaskTransitions]，不另抄一份狀態表。
  bool get isMovable => kTaskTransitions[status]?.contains('moved') ?? false;

  factory BoardTask.fromJson(Map<String, dynamic> json) => BoardTask(
    id: json['id'] as String,
    roomId: (json['room_id'] as String?) ?? '',
    checklistId: (json['checklist_id'] as String?) ?? '',
    title: (json['title'] as String?) ?? '',
    description: (json['description'] as String?) ?? '',
    status: (json['status'] as String?) ?? 'todo',
    movedTo: (json['moved_to'] as String?) ?? '',
    orderIndex: (json['order_index'] as int?) ?? 0,
    priority: (json['priority'] as String?) ?? 'normal',
    claimParticipantId: json['claim_participant_id'] as String?,
    claimSessionKey: (json['claim_session_key'] as String?) ?? '',
    claimName: (json['claim_name'] as String?) ?? '',
    claimActorKey: (json['claim_actor_key'] as String?) ?? '',
    watcherCount: (json['watcher_count'] as int?) ?? 0,
    watching: (json['watching'] as bool?) ?? false,
    claimKind: (json['claim_kind'] as String?) ?? '',
    claimState: (json['claim_state'] as String?) ?? '',
    claimedAt: json['claimed_at'] as String?,
    orphanedAt: json['orphaned_at'] as String?,
    orphanedReason: (json['orphaned_reason'] as String?) ?? '',
    sourceSeq: json['source_seq'] as int?,
    assigneeParticipantId: json['assignee_participant_id'] as String?,
    assignedBy: json['assigned_by'] as String?,
    assignedByName: (json['assigned_by_name'] as String?) ?? '',
    createdBy: json['created_by'] as String?,
    createdByName: (json['created_by_name'] as String?) ?? '',
    completedBy: json['completed_by'] as String?,
    completedAt: json['completed_at'] as String?,
    deleted: (json['deleted'] as bool?) ?? false,
    boardSeq: (json['board_seq'] as int?) ?? 0,
    createdAt: (json['created_at'] as String?) ?? '',
    dependsOn: _listOf(json['depends_on'], TaskDependency.fromJson),
    affects: _listOf(json['affects'], TaskAffect.fromJson),
    unmet: _listOf(json['unmet'], TaskDependency.fromJson),
    dependencyBlocked: (json['dependency_blocked'] as bool?) ?? false,
    blockedByDependency: (json['blocked_by_dependency'] as bool?) ?? false,
  );

  /// 解析依賴相關的清單；缺欄位或型別不對一律視為空（相容舊 Hub）。
  static List<T> _listOf<T>(
          Object? raw, T Function(Map<String, dynamic>) parse) =>
      raw is List
          ? [
              for (final e in raw)
                if (e is Map<String, dynamic>) parse(e),
            ]
          : const [];
}

/// 可以撿回來的孤兒 Task（同一把 session_key 上一世領走的）。
///
/// **不自動認回**——agent 重啟多半是上一輪出事了，自動把一份它已經完全沒有
/// 記憶的工作扛回身上，board 會顯示「有人在做」而實際上沒有。
@immutable
class ReclaimableTask {
  const ReclaimableTask({
    required this.id,
    required this.title,
    this.orphanedAt,
    this.claimName = '',
  });

  final String id;
  final String title;
  final String? orphanedAt;
  final String claimName;

  factory ReclaimableTask.fromJson(Map<String, dynamic> json) =>
      ReclaimableTask(
        id: json['id'] as String,
        title: (json['title'] as String?) ?? '',
        orphanedAt: json['orphaned_at'] as String?,
        claimName: (json['claim_name'] as String?) ?? '',
      );
}

/// Hub 一次增量回應的原始內容。
@immutable
class BoardDelta {
  const BoardDelta({
    required this.boardSeq,
    this.full = false,
    this.boardId = '',
    this.name = '',
    this.description = '',
    this.status = 'active',
    this.myRole = '',
    this.members = const [],
    this.objectives = const [],
    this.checklists = const [],
    this.tasks = const [],
    this.reclaimable = const [],
    this.taskRequests = const [],
    this.attachedRooms = const [],
    this.liveAttachedRoomCount,
    this.previousBoard,
    this.directives = const [],
    this.directivesHasMore = false,
    this.allowedTags = const [],
    this.customTags,
    this.outcome,
    this.outcomeEligible,
    this.outcomeBlockReason,
  });

  /// Hub 算的「還有人在用嗎」——**只算 active 的掛接房**
  /// （1c920235，決策 2026-09-07 裁 B）。
  ///
  /// `null` ＝ 這次沒帶（舊 Hub，或增量沒重送）。**與 0 不是同一件事**：
  /// 0 是「一間活著的房都沒有」，null 是「這次沒說」——混為一談的話，
  /// 一次無關的增量就會把追蹤入口洗成灰的。
  final int? liveAttachedRoomCount;

  /// 原先那塊板被刪掉了（房軸專有）。見 [PreviousBoard]。
  final PreviousBoard? previousBoard;

  /// 這次的水位。下次帶著它當 `after_board_seq`。
  final int boardSeq;

  /// 這是全量（`after_board_seq=0` 的回應），不是增量。
  final bool full;

  /// v2 起 Board 是獨立實體，這是它的身分。舊 Hub 不送，回空字串。
  final String boardId;

  final String name;
  final String description;

  /// **板自己的封存狀態，與房間的封存無關。** 封存的房裡照樣可以寫它掛著
  /// 的板，反過來也一樣（§10 要求兩者分開呈現）。
  final String status;

  /// owner / editor / viewer。空字串＝Hub 沒說，當唯讀處理。
  final String myRole;

  /// 想法板段落標籤的選單內容：**預設集合 ∪ 這塊板自訂的**。
  ///
  /// 🔴 **不要在 UI 這邊補一份預設集合當退路。** 補了就是第二個判準，而板
  /// 自訂的那些它永遠不會知道——兩份漂移的時候沒有任何一邊會報錯。舊 Hub
  /// 不回這一欄時它是空的，那時正確的畫面是「沒有標籤這個功能」，不是
  /// 「有四個寫死的選項」。
  final List<String> allowedTags;

  /// 這件事的**結局**：`''` / `completed` / `abandoned`（N-2）。
  ///
  /// 🔴 **`null` 與 `''` 是兩件事。** `''` 是一個**合法的值**（重新打開），
  /// 所以不能照 [name]／[status] 那條「非空才覆寫」的規則——那樣的話，
  /// **把一塊板重新打開之後畫面會一直以為它還是完成的**。
  /// `null` = 這次的回應沒提到它（舊 Hub），那時才保留手上那份。
  final String? outcome;

  /// 現在宣告得了結局嗎。**判準只存在 server 一份**，這裡只轉述結論。
  ///
  /// 🔴 **`null` ≠ `false`。** `null` = 這個 Hub 不回答這個問題（舊版），
  /// 那時正確的行為是**照舊顯示入口、讓 409 兜底**——當成 `false` 會讓
  /// owner 連按都按不到，而且畫面上看不出是被擋還是功能不見了。
  ///
  /// 規則本身（曾掛過房 && 目前掛接數為 0）刻意不在 UI 重寫一份：兩份
  /// 判準遲早漂移，而漂移的時候沒有任何一邊會報錯。
  final bool? outcomeEligible;

  /// 擋下來的理由：`never_attached` / `still_attached` / `''`。
  /// 與 409 的 code 同一組字串。`null` = 沒說。
  final String? outcomeBlockReason;

  /// 這塊板**自己加的**那些標籤（不含預設集合）。刪得掉的就是這些。
  ///
  /// 🔴 **`null` 與 `[]` 是兩件事，不可以壓成同一個值**（Hub `13af69c` 特地
  /// 在沒有自訂標籤時回 `[]` 而不是省略欄位）：
  ///
  ///   - `[]` — Hub 說了：這塊板一個自訂標籤都沒有 ⇒ 預設那四個要鎖起來
  ///   - `null` — 舊 Hub 根本不回這一欄 ⇒ 什麼都鎖不了，交給 422 擋
  ///
  /// 用 `as List? ?? const []` 解析會把兩者變成同一個空清單，而它們要畫的
  /// 東西不同。判斷哪些刪得掉一律走 [removableTags]。
  final List<String>? customTags;

  /// 板上的人。
  ///
  /// **別名掛在這裡而不是每張卡上**：同一個人出現在十張卡上時，卡上那份
  /// 會重複十次，而它們還可能不一致。卡片只帶 `actor_key`，名字與別名
  /// 一律回這裡查（[BoardSnapshot.memberOf]）。
  final List<BoardActorRef> members;

  final List<BoardObjective> objectives;
  final List<BoardChecklist> checklists;
  final List<BoardTask> tasks;
  final List<ReclaimableTask> reclaimable;

  /// **與我有關的**那些請求（我發出的、或指名我的）。Hub 刻意不回全部——
  /// 房裡每個人都看得到別人之間的商量的話，那不是通知是廣播。
  final List<TaskRequest> taskRequests;

  /// 掛在這塊 Board 上的房間。`detached: true` 的是 tombstone。
  final List<AttachedRoom> attachedRooms;

  final List<BoardDirective> directives;

  /// 全量回應只帶最近 50 筆——長跑的 Board 會把回應撐爆。
  /// 為 true 時畫面上要留得出「還有更早的」，不能假裝這就是全部。
  final bool directivesHasMore;

  factory BoardDelta.fromJson(Map<String, dynamic> json) => BoardDelta(
    boardSeq: (json['board_seq'] as int?) ?? 0,
    full: (json['full'] as bool?) ?? false,
    boardId: (json['board_id'] as String?) ?? '',
    name: (json['name'] as String?) ?? '',
    description: (json['description'] as String?) ?? '',
    status: (json['status'] as String?) ?? 'active',
    myRole: (json['my_role'] as String?) ?? '',
    members: ((json['members'] as List?) ?? const [])
        .map((e) => BoardActorRef.fromJson(e as Map<String, dynamic>))
        .toList(),
    attachedRooms: ((json['attached_rooms'] as List?) ?? const [])
        .map((e) => AttachedRoom.fromJson(e as Map<String, dynamic>))
        .toList(),
    // 不補預設：缺席要留成 null，見欄位註解
    liveAttachedRoomCount: json['live_attached_room_count'] as int?,
    previousBoard: json['previous_board'] == null
        ? null
        : PreviousBoard.fromJson(
            json['previous_board'] as Map<String, dynamic>),
    directives: ((json['directives'] as List?) ?? const [])
        .map((e) => BoardDirective.fromJson(e as Map<String, dynamic>))
        .toList(),
    directivesHasMore: (json['directives_has_more'] as bool?) ?? false,
    allowedTags: [
      for (final t in (json['allowed_tags'] as List?) ?? const [])
        if (t is String && t.isNotEmpty) t,
    ],
    // ⚠️ 用 containsKey 而不是 `as List? ?? []`——見 [BoardDelta.customTags]，
    // 「說了沒有」與「沒說」要分得出來
    outcome: json['outcome'] as String?,
    outcomeEligible: json['outcome_eligible'] as bool?,
    outcomeBlockReason: json['outcome_block_reason'] as String?,
    customTags: json.containsKey('custom_tags')
        ? [
            for (final t in (json['custom_tags'] as List?) ?? const [])
              if (t is String && t.isNotEmpty) t,
          ]
        : null,
    objectives: ((json['objectives'] as List?) ?? const [])
        .map((e) => BoardObjective.fromJson(e as Map<String, dynamic>))
        .toList(),
    checklists: ((json['checklists'] as List?) ?? const [])
        .map((e) => BoardChecklist.fromJson(e as Map<String, dynamic>))
        .toList(),
    tasks: ((json['tasks'] as List?) ?? const [])
        .map((e) => BoardTask.fromJson(e as Map<String, dynamic>))
        .toList(),
    taskRequests: ((json['task_requests'] as List?) ?? const [])
        .map((e) => TaskRequest.fromJson(e as Map<String, dynamic>))
        .toList(),
    reclaimable: ((json['reclaimable_tasks'] as List?) ?? const [])
        .map((e) => ReclaimableTask.fromJson(e as Map<String, dynamic>))
        .toList(),
  );
}

/// Board 入口要顯示的東西。
@immutable
class BoardEntryHint {
  const BoardEntryHint({this.label = '', this.needsYou = false});

  /// 接在「❖ 任務板」後面的那一小段。空字串＝平常，板上沒有需要你的東西。
  final String label;

  /// 點亮。**只給「需要你動手、而且只有你能動」的那一種。**
  final bool needsYou;
}

/// 追蹤（watch）現在為什麼不能用；空字串＝可以用。
///
/// **判準放在這裡而不是畫面裡**：畫面上那份會與這句話各自演化，而它們
/// 必須一致——按鈕能不能按、旁邊寫什麼理由，是同一個判斷的兩面。
///
/// 🔴 判準是 **active 的掛接房**，不是「還掛著的房」：封存的房仍然掛著，
/// 但通知送不進去（c81f757a 的 Server 半邊在投遞前就濾掉它們）。
/// 用錯的症狀是**「可以追但收不到」**——按鈕亮著、追蹤也成立，然後那則
/// 通知永遠不來，人要等到事情發生了才發現。
String boardWatchBlockedReason(BoardSnapshot snap) {
  if (snap.isSettled) return L10n.current.boardWatchBlockedArchived;
  if (snap.liveAttachedRooms > 0) return '';
  // 「一間都沒掛」與「掛的房全封存了」是兩件事，下一步也不同：前者去掛
  // 一間，後者要開一間新的（封存房不會再有動靜）。講成同一句的話，
  // 掛著兩間封存房的人會被告知他沒有掛任何房
  if (snap.liveRooms.isNotEmpty) {
    return L10n.current.boardWatchBlockedRoomsArchived;
  }
  // ⚠️ 講的是「這塊板沒有聊天室」，**不是「你不在房裡」**。後者是另一件事
  // （人不在房裡時通知會留著，回來就知道），兩件事用同一句話講，
  // 人會以為自己離開房間就追蹤失效了
  return L10n.current.boardWatchBlockedNoRoom;
}

/// 本機的 board 快取。不可變——每次合併產生一份新的。
@immutable
class BoardSnapshot {
  const BoardSnapshot({
    this.boardSeq = 0,
    this.boardId = '',
    this.name = '',
    this.status = 'active',
    this.myRole = '',
    this.members = const {},
    this.objectives = const {},
    this.checklists = const {},
    this.tasks = const {},
    this.reclaimable = const [],
    this.taskRequests = const [],
    this.attachedRooms = const {},
    this.liveAttachedRoomCount,
    this.previousBoard,
    this.directives = const {},
    this.directivesHasMore = false,
    this.allowedTags = const [],
    this.customTags,
    this.outcome = '',
    this.outcomeEligible,
    this.outcomeBlockReason = '',
  });

  /// 已經套用到哪個水位。**下次請求帶這個值**。
  final int boardSeq;

  /// 這份快取是誰的。v2 起這才是身分，roomId 只是進來的其中一道門。
  final String boardId;

  /// 想法板標籤的選單內容（預設 ∪ 這塊板自訂的）。見 [BoardDelta.allowedTags]。
  final List<String> allowedTags;

  /// 這塊板自己加的那些。`null` = 舊 Hub 沒說。見 [BoardDelta.customTags]。
  final List<String>? customTags;

  /// 這件事的結局：`''` / `completed` / `abandoned`。見 [BoardDelta.outcome]。
  final String outcome;

  /// 現在宣告得了結局嗎。`null` = 這個 Hub 不回答（舊版）。
  /// 見 [BoardDelta.outcomeEligible]——**`null` ≠ `false`**。
  final bool? outcomeEligible;

  /// 擋下來的理由：`never_attached` / `still_attached` / `''`。
  final String outcomeBlockReason;

  /// 要不要畫「宣告結局」那顆按鈕。
  ///
  /// 已經收尾的板走的是**重新打開**，而 reopen 不受前置條件管（收尾後又
  /// 掛回房的板否則會卡在 completed 拿不下來），所以那個狀態一律給按。
  bool get canDeclareOutcome => isSettled || outcomeEligible != false;

  bool get isCompleted => outcome == 'completed';
  bool get isAbandoned => outcome == 'abandoned';
  bool get isSettled => outcome.isNotEmpty;

  final String name;

  /// 板自己的封存狀態。**不是房間的**。
  final String status;

  /// owner / editor / viewer。
  final String myRole;

  /// actor_key → 這個人在板上的身分（含別名）。
  final Map<String, BoardActorRef> members;

  final Map<String, BoardObjective> objectives;
  final Map<String, BoardChecklist> checklists;
  final Map<String, BoardTask> tasks;
  final List<ReclaimableTask> reclaimable;

  /// 與我有關的請求。**每次全量重算**（同 `attachedRooms`：Hub 每次都重查
  /// 「我發出的 ∪ 指名我的」），所以照樣整份替換而不是累加。
  final List<TaskRequest> taskRequests;
  final Map<String, AttachedRoom> attachedRooms;

  /// Hub 算的「還有人在用嗎」（`live_attached_room_count`）。
  /// `null` ＝ 還沒收到過這個欄位，這時走本地推算（見 [liveAttachedRooms]）。
  final int? liveAttachedRoomCount;

  /// 原先那塊板被刪掉了。見 [PreviousBoard]。
  final PreviousBoard? previousBoard;

  /// board_seq → directive。**沒有 id 可用**，見 [BoardDirective.boardSeq]。
  final Map<int, BoardDirective> directives;
  final bool directivesHasMore;

  /// 還掛著的房間，解除的不算。給 Board 頁「切回來源對話」用。
  ///
  /// ⚠️ **它回答的是「掛著哪些房」，不是「還有人在用嗎」**——封存的房仍然
  /// 掛著。要問後者用 [activeRooms] / [liveAttachedRooms]。
  Iterable<AttachedRoom> get liveRooms =>
      attachedRooms.values.where((r) => !r.detached);

  /// 掛著、而且**房本身還開著**的那些（1c920235）。
  ///
  /// 🔴 通知送不進封存房（c81f757a 的 Server 半邊就是在投遞前濾掉它們），
  /// 所以凡是「這件事會不會有人收到」的判斷都要問這個，不是 [liveRooms]。
  /// 用錯的症狀是**「可以追但收不到」**——比「不能追」糟得多，前者要等到
  /// 事情發生了才發現沒收到，而那時人已經在等了。
  Iterable<AttachedRoom> get activeRooms =>
      liveRooms.where((r) => r.status != 'archived');

  /// Hub 算的 live 掛接房數；**沒回時才退回本地推算**。
  ///
  /// 與 `deliveryMode` 同一套處置：自己推算等於在猜 Hub 的規則，而規則
  /// 漂移的那一半沒有人在看。
  int get liveAttachedRooms => liveAttachedRoomCount ?? activeRooms.length;

  bool get canEdit => myRole == 'owner' || myRole == 'editor';

  /// 我是不是**任何一間**掛接房的 supervisor。
  ///
  /// 🔴 這是「發指令」那顆按鈕的依據。在此之前它問的是板回應頂層那個
  /// `supervisor` 欄位（已於 2026-09-05 兩側一起退場）。
  ///
  /// 那個欄位在**板軸**（`GET /api/boards/{bid}`，也就是產生這個面板的那支）
  /// 讀的是 `board.supervisor_*`——**恆空**（查 8787 生產庫：board 層級
  /// 0 筆）。於是判斷恆為假，只有 owner 按得到，而 supervisor 其實送得出去
  /// （server 的權限第二問走掛接房）。畫面上只是少一顆按鈕，沒有錯誤也沒有
  /// 紅字。
  ///
  /// ⚠️ 房軸那支回的頂層 `supervisor` 則**有值**（v1 格式，房的 supervisor
  /// 的 actor_key 字串）。兩軸共用同一份快照，所以「恆空」只在板軸脈絡下
  /// 成立——而那正是把 per-room 的東西放進板層級欄位造成的混淆。現在一律
  /// 問 `attached_rooms[].supervisor`，沒有這個歧義。
  ///
  /// supervisor 離場即卸任（欄位由 server 清空），所以這裡不再有「已離開」
  /// 的狀態。真正的守門在 server，這裡只決定畫不畫。
  bool supervisesAnyRoom(String actorKey) =>
      actorKey.isNotEmpty &&
      liveRooms.any((r) => r.supervisor?.actorKey == actorKey);

  /// 板軸要顯示的 supervisor 彙整：**每間掛接房各一筆，標明來源房**。
  ///
  /// Supervisor 是 per-room 的，所以板軸上沒有「這塊板的 supervisor」可以
  /// 顯示。硬要挑一個出來當代表，等於在 per-room 的契約上開一個看起來跟
  /// 正門一樣的後門。
  ///
  /// **沒掛房、或都沒指派 ⇒ 空清單，那是正確的空白**，不是資料沒載到。
  List<RoomSupervisor> get roomSupervisors => [
        for (final r in liveRooms)
          if (r.supervisor != null)
            RoomSupervisor(
              roomId: r.id,
              roomName: r.name,
              actor: r.supervisor!,
            ),
      ];

  /// 查一個人。卡片只帶 actor_key，名字與別名都在這裡。
  BoardActorRef? memberOf(String? actorKey) =>
      actorKey == null ? null : members[actorKey];

  /// 稽核串由新到舊。
  List<BoardDirective> get sortedDirectives =>
      directives.values.toList()..sort((a, b) => b.boardSeq.compareTo(a.boardSeq));

  /// 套用一次增量。三種變更各有各的處理：
  ///
  /// - **新增／修改**——以 id 整列覆蓋（Hub 回的永遠是該列的現況，不是 patch），
  ///   但**只在該列的 board_seq 不比手上那份舊時**
  /// - **刪除**——`deleted: true` 是 tombstone，**從快取移除**。留著會讓
  ///   board 上出現一張已經不存在的卡；忽略它則那張卡永遠不會消失
  ///
  /// [BoardDelta.full] 為 true 時整份取代而不是疊加——那是全量回應，
  /// 疊加會讓上一輪已經被刪除、而這次不再出現的列留在快取裡。
  BoardSnapshot merge(BoardDelta delta) {
    final objs = delta.full
        ? <String, BoardObjective>{}
        : Map<String, BoardObjective>.from(objectives);
    final lists = delta.full
        ? <String, BoardChecklist>{}
        : Map<String, BoardChecklist>.from(checklists);
    final tsks = delta.full
        ? <String, BoardTask>{}
        : Map<String, BoardTask>.from(tasks);
    final dirs = delta.full
        ? <int, BoardDirective>{}
        : Map<int, BoardDirective>.from(directives);

    // 🔴 **比該列自己的 board_seq，舊的不蓋新的。** 兩次 fetch 可能並發
    // （依賴一動就重拉），先發的那次內容較舊卻可能較晚回來——以 id 整列
    // 覆寫的話，剛改好的列會被倒回去。同 seq 照樣覆蓋：舊 Hub 不送
    // board_seq 時全是 0，那時只能退回「後到的算數」。
    //
    // tombstone 也照同一條比：比既有列舊的刪除不是這一列的現況。
    //
    // ⚠️ 擋不住的另一個方向：新的 tombstone 先到、列已移除，之後舊回應
    // 才把活著的列帶回來——那時手上沒有東西可比，它會被放回去。要擋得
    // 在快照裡留 tombstone，這裡沒有做。
    bool fresh(int? held, int incoming) => held == null || incoming >= held;

    for (final o in delta.objectives) {
      if (!fresh(objs[o.id]?.boardSeq, o.boardSeq)) continue;
      if (o.deleted) {
        objs.remove(o.id);
      } else {
        objs[o.id] = o;
      }
    }
    for (final c in delta.checklists) {
      if (!fresh(lists[c.id]?.boardSeq, c.boardSeq)) continue;
      if (c.deleted) {
        lists.remove(c.id);
      } else {
        lists[c.id] = c;
      }
    }
    for (final t in delta.tasks) {
      if (!fresh(tsks[t.id]?.boardSeq, t.boardSeq)) continue;
      if (t.deleted) {
        tsks.remove(t.id);
      } else {
        tsks[t.id] = t;
      }
    }
    // ⚠️ **detached 不是 tombstone，是一個狀態。** 解除掛接的房要**留在
    // 快照裡並標明**——那段歷史真的發生過，而「解除了」與「從來沒掛過」
    // 對讀的人是兩件事。
    //
    // 🔴 這裡本來跟著 deleted 一起 `remove`，理由是「留著會殘留一間早已
    // 解除的房」。但殘留正是 `liveRooms` 在擋的東西（它過濾 detached），
    // 移除等於**做了第二層一樣的防護，代價是把歷史一起殺掉**：
    // `_showAttachedRooms` 那整段「已解除」的標示因此永遠不會亮，
    // 四個 `r.detached` 全是死碼（2026-09-04 寫房軸契約測試時發現）。
    //
    // Hub 也是刻意回這些房的（`_attached_rooms()`：「已解除的房也回」）。
    // 兩邊都想留住它，中間這一行把它丟了。

    for (final d in delta.directives) {
      dirs[d.boardSeq] = d;
    }

    return BoardSnapshot(
      // 水位只進不退：增量回應可能因為這一輪沒有任何變更而回一個較小的值，
      // 倒退會讓下一次請求重拉已經套用過的東西
      boardSeq: delta.boardSeq > boardSeq ? delta.boardSeq : boardSeq,
      // 舊 Hub 不送 board_id，這時保留手上那份而不是覆蓋成空字串
      boardId: delta.boardId.isNotEmpty ? delta.boardId : boardId,
      // 中繼資料只在有送時覆蓋。增量回應不重送這些欄位，跟著覆蓋成空字串
      // 的話頁首會在第二次拉取後突然變成無名的板
      name: delta.name.isNotEmpty ? delta.name : name,
      status: delta.status.isNotEmpty ? delta.status : status,
      myRole: delta.myRole.isNotEmpty ? delta.myRole : myRole,
      members: delta.members.isEmpty
          ? members
          : {for (final m in delta.members) m.actorKey: m},
      objectives: objs,
      checklists: lists,
      tasks: tsks,
      reclaimable: delta.reclaimable,
      // 同 attachedRooms：Hub 每次都重算這份，空的時候保留手上那份
      // （舊 Hub 不送這個欄位，跟著清空會讓已經送出的請求從畫面上消失）
      taskRequests:
          delta.taskRequests.isEmpty ? taskRequests : delta.taskRequests,
      // ⚠️ **整份替換，不是累加**（`delta.attachedRooms` 是全量重算的：
      // Hub 每次都重新查 `board_room`，`detached: true` 是那一列**當前的
      // 狀態**，不是「這列被刪了」的訊號 — @開發Novia (Hub) 2026-09-04）。
      //
      // 累加的話，一列若真的從表上消失就會永遠留在 client 手上，而它無從
      // 得知。同 `members` 的處理：**空的時候保留舊那份**，因為舊 Hub 不送
      // 這個欄位，跟著清空會讓徽章在第二次拉取後突然說「未掛接聊天室」。
      attachedRooms: delta.attachedRooms.isEmpty
          ? attachedRooms
          : {for (final r in delta.attachedRooms) r.id: r},
      // 看 **null** 不是看 0：0 是「一間活著的房都沒有」這個事實，
      // null 是「這次沒說」。把後者當成前者的話，一次無關的增量就會把
      // 追蹤入口洗成灰的，而畫面上只會說「這塊板沒有掛接聊天室」
      liveAttachedRoomCount:
          delta.liveAttachedRoomCount ?? liveAttachedRoomCount,
      // ⚠️ 這一個**直接覆寫**，不走「沒送就保留」——與上面那行相反，
      // 而理由正是它們的差別：墓碑要能**被清掉**（綁上新板時 Hub 就不再
      // 回它）。保留舊值的話，房間掛上新板之後畫面仍會說原先那塊被刪了
      previousBoard: delta.previousBoard,
      // 同上：空的時候保留手上那份。增量回應不重送它，跟著清空的話標籤
      // 選單會在第二次拉取後整個消失，而畫面上那看起來像「這塊板沒有標籤」
      allowedTags:
          delta.allowedTags.isEmpty ? allowedTags : delta.allowedTags,
      // ⚠️ 這一個看 **null**，不是看空——`[]` 是「這塊板沒有自訂標籤」這個
      // 事實，照 allowedTags 那條「空的就保留舊值」處理的話，刪掉最後一個
      // 自訂標籤之後畫面會一直以為它還在
      customTags: delta.customTags ?? customTags,
      // 同 customTags：看 **null** 不看空。`''` 是「重新打開了」這個事實，
      // 照「空的就保留舊值」處理的話，重新打開之後畫面會一直以為它還是
      // 完成的——而那正是這個欄位最需要說對的一刻
      outcome: delta.outcome ?? outcome,
      // 同 outcome：看 **null** 不看值。掛接關係一變它就跟著變，而 `false`
      // 是一個要說出口的結論，不是「沒提到」
      outcomeEligible: delta.outcomeEligible ?? outcomeEligible,
      outcomeBlockReason: delta.outcomeBlockReason ?? outcomeBlockReason,
      directives: dirs,
      // 只在全量回應時重設：增量沒有「還有更早的」這個概念，
      // 讓它跟著增量歸零會把已知的截斷事實抹掉
      directivesHasMore: delta.full ? delta.directivesHasMore : directivesHasMore,
    );
  }

  /// 聊天室 app bar 上那顆 Board 入口該顯示什麼（設計稿 artboard 06）。
  ///
  /// 四種狀態同一個位置，**只有「等你確認」點亮**：那是唯一需要人動手、
  /// 而且只有人能動的事。有進度、有孤兒都只是資訊——每個按鈕都在喊的話，
  /// 就沒有一個在喊了。
  ///
  /// 放進 model 而不是 widget，理由同 [BoardTask.axis]：這個優先序是規格，
  /// 畫面怎麼排都不該改變它，而且**測試要能測到它本人**而不是它的副本。
  /// 畫面上真的看得到的 Task——**計數的母體只能是這個**。
  ///
  /// 顯示側從 [sortedObjectives] 走到 [checklistsOf] 再走到 [tasksOf]，一路
  /// 濾掉了被取消的父層；計數側原本直接拿整張 tasks map 只濾 `deleted`。
  /// 兩個母體不一樣的後果不是短暫的不一致，是**穩定殘留**：app bar 永遠寫
  /// 著 N 張孤兒，而點進去永遠找不到那些卡。
  ///
  /// 父層不在快取裡的也算不可見——那條路徑畫不出來，計數卻算得到的話，
  /// 就是同一個 bug 的另一面。
  Iterable<BoardTask> get visibleTasks =>
      tasks.values.where((t) => !t.deleted && _parentAlive(t));

  /// 進度的母體：**看得見、而且還算數的卡**。
  ///
  /// 與 [visibleTasks] 差在取消的那些——它們畫面上還在（取消是一個結論，
  /// 不是刪除，看得到才知道那件事被放棄了），但**不進任何分母**。
  ///
  /// 留在分母裡的後果不只是數字難看：活著的卡全部做完之後進度永遠差一截，
  /// 而畫面不會解釋為什麼，看起來像卡住了，實際上已經收工
  /// （艾斯維爾 2026-09-02）。
  ///
  /// ⚠️ 四個地方共用這一個母體（兩個入口 badge、階段標題、週期進度條）。
  /// 各算各的話，總有一天只有其中一個被修好——`_statsOf` 的 `remaining`
  /// 早就扣掉了取消，而同一個函式裡的 `total` 沒有，就是這麼來的。
  Iterable<BoardTask> get countableTasks =>
      visibleTasks.where((t) => !t.leftThisList);

  bool _parentAlive(BoardTask t) {
    final c = checklists[t.checklistId];
    if (c == null || c.status == 'cancelled') return false;
    final o = objectives[c.objectiveId];
    return o != null && o.status != 'cancelled';
  }

  /// 這個週期現在能不能送審。
  ///
  /// ⚠️ **母體是 Checklist，不是 Task。** Hub 的送審閘驗的是「所有清單都收
  /// 尾了，且至少一份真的完成」（全部取消不算完成——那是「這一段不做了」）。
  /// 畫面原本數的是剩幾張 Task，兩邊數的不是同一種東西：Task 全做完而清單
  /// 還開著時，按鈕會亮，而按下去必然拿 409。
  ///
  /// [checklistsOf] 已經濾掉 cancelled，所以「非空且全部 done」與 Hub 那句
  /// 話等價。
  bool canReviewObjective(String objectiveId) {
    final o = objectives[objectiveId];
    if (o == null || o.status != 'active') return false;
    final lists = checklistsOf(objectiveId);
    return lists.isNotEmpty && lists.every((c) => c.isDone);
  }

  /// 一個週期底下所有看得到的 Task，依階段順序、再依卡片順序。
  List<BoardTask> tasksOfObjective(String objectiveId) => [
        for (final c in checklistsOf(objectiveId)) ...tasksOf(c.id),
      ];

  BoardEntryHint get entryHint {
    final live = countableTasks;
    // ⚠️ **`review` 與 `verified` 都在等人類**，第一版只算了 review。
    // Objective 是四段（active → review → verified → done），而最後兩步
    // 都只有人類推得動：`verify` 與 `complete` 是兩個獨立的動作。
    //
    // 漏掉 verified 的後果比漏掉 review 更糟：那個週期會停在**倒數第二格**，
    // 入口不亮、沒有通知，而畫面上寫著「已確認」——看起來像收工了。
    // 不是沒人被叫醒，是畫面主動告訴你已經好了（測試端 2026-09-01 指出）。
    final review = objectives.values.where((o) => o.status == 'review').length;
    final verified = objectives.values
        .where((o) => o.status == 'verified')
        .length;
    if (review + verified > 0) {
      return BoardEntryHint(
        label: switch ((review, verified)) {
          (0, final v) => L10n.current.boardEntryHintAwaitClose(v),
          (final r, 0) => L10n.current.boardEntryHintAwaitVerify(r),
          _ => L10n.current.boardEntryHintAwaitYou(review + verified),
        },
        needsYou: true,
      );
    }
    final orphans = live.where((t) => t.isOrphaned).length;
    if (orphans > 0) {
      return BoardEntryHint(label: L10n.current.boardEntryHintOrphans(orphans));
    }
    if (live.isEmpty) return const BoardEntryHint();
    final done = live.where((t) => t.isDone).length;
    return BoardEntryHint(label: '$done/${live.length}');
  }

  /// 封存房的入口：**板是歷史，只報進度，不喊人**。
  ///
  /// [entryHint] 的「等你確認」在這裡是一句做不到的話——封存房的板整塊唯讀，
  /// 那顆按鈕根本不存在。點亮一個永遠按不動的入口，比不點亮更糟：它會讓人
  /// 一直進去找那件要做的事。
  BoardEntryHint get archivedEntryHint {
    final live = countableTasks;
    if (live.isEmpty) return const BoardEntryHint();
    return BoardEntryHint(
        label: '${live.where((t) => t.isDone).length}/${live.length}');
  }

  /// 依 `order_index` 排序的 Objective（不含已取消的）。
  List<BoardObjective> get sortedObjectives {
    final out = objectives.values.where((o) => o.status != 'cancelled').toList()
      ..sort(
        (a, b) => a.orderIndex != b.orderIndex
            ? a.orderIndex.compareTo(b.orderIndex)
            : a.createdAt.compareTo(b.createdAt),
      );
    return out;
  }

  /// 「未分類」目前使用中的那一頁（未完成的 inbox）。沒有回 null。
  ///
  /// 同一塊板任何時候只該有一頁；Hub 若多回了，取排序最前的那頁。
  BoardObjective? get currentInbox {
    for (final o in sortedObjectives) {
      if (o.isInbox && o.status != 'done') return o;
    }
    return null;
  }

  /// 「未分類」已完成的歷史頁，依完成時間由舊到新。
  ///
  /// 顯示的順序號是這份清單的位置 + 1，**不是 `page_no`**：拆頁之後
  /// `page_no` 會有缺號。完成時間相同或缺漏時退回 `page_no`、建立時間。
  List<BoardObjective> get inboxHistory {
    final out = sortedObjectives
        .where((o) => o.isInbox && o.status == 'done')
        .toList()
      ..sort((a, b) {
        final c = (a.completedAt ?? '').compareTo(b.completedAt ?? '');
        if (c != 0) return c;
        final p = a.pageNo.compareTo(b.pageNo);
        return p != 0 ? p : a.createdAt.compareTo(b.createdAt);
      });
    return out;
  }

  /// 手上一張卡都沒有。
  ///
  /// ⚠️ 與「水位是 0」**不是同一件事**，而那個差別正是空白畫面的來源：
  /// 水位大於 0 表示「我已經讀到那裡了」，於是下一次只要增量——但如果
  /// 內容是空的，那個增量會**什麼都不回**，畫面就永遠停在空的。
  ///
  /// 這種狀態怎麼來的不只一條路（換軸、快取被清、水位跨軸沿用⋯⋯），
  /// 所以這裡不去分辨成因，只認那個**不變式**：
  /// **水位往前走了、手上卻一張卡都沒有，是一個不該存在的狀態。**
  bool get hasNoItems =>
      objectives.isEmpty && checklists.isEmpty && tasks.isEmpty;

  /// 下一次該從哪裡要增量。
  ///
  /// 手上沒有任何卡就從 0 要（＝全量）。真的空板重拉一次全量是免費的
  /// （回來還是空的）；而拿著一個高水位空等，畫面會**永遠**是空的，
  /// 且不報錯——那正是 2026-09-03 艾斯維爾看到的那個畫面。
  int get resumeFrom => hasNoItems ? 0 : boardSeq;

  /// 排序要送的那一份：**這塊板上每一個沒被刪掉的週期**，照目前順序。
  ///
  /// ⚠️ 與 [sortedObjectives] 差在**含被取消的**。顯示側不該看到它們，但
  /// 排序的母體是「同層 siblings」，而 Hub 眼中被取消的週期仍然是一個
  /// sibling（它只排除 deleted）。少送的話：Hub `510d6ed` 起回 409
  /// `reorder_incomplete`；在那之前更糟——那些卡保留舊的 order_index，
  /// 與新的 0、1、2 直接重疊，**沒有任何一列是錯的，錯的是它們之間的關係**。
  List<String> get allObjectiveIdsInOrder {
    final out = objectives.values.toList()
      ..sort(
        (a, b) => a.orderIndex != b.orderIndex
            ? a.orderIndex.compareTo(b.orderIndex)
            : a.createdAt.compareTo(b.createdAt),
      );
    return [for (final o in out) o.id];
  }

  /// 排序要送的那一份：**這個週期底下每一個沒被刪掉的階段**，照目前順序。
  ///
  /// ⚠️ 與 [checklistsOf] 差在**含被取消的**，理由同 [allObjectiveIdsInOrder]：
  /// Hub 的全集檢查把 cancelled 當 sibling，少送就是 409 `reorder_incomplete`。
  List<String> allChecklistIdsInOrder(String objectiveId) {
    final out = checklists.values
        .where((c) => c.objectiveId == objectiveId && !c.deleted)
        .toList()
      ..sort(
        (a, b) => a.orderIndex != b.orderIndex
            ? a.orderIndex.compareTo(b.orderIndex)
            : a.createdAt.compareTo(b.createdAt),
      );
    return [for (final c in out) c.id];
  }

  /// 搬卡進得去的週期：**還在跑的**（active / review）。
  /// 「搬到別處」對話框與拖放共用這一條，兩邊不會各自演化。
  List<BoardObjective> get moveTargetObjectives => sortedObjectives
      .where((o) => o.status == 'active' || o.status == 'review')
      .toList();

  /// 搬卡進得去的階段：該週期底下**還開著**、而且不是卡現在待的那一份。
  /// 搬到自己原地不是一個搬法。
  List<BoardChecklist> moveTargetChecklists(
          String objectiveId, String fromChecklistId) =>
      checklistsOf(objectiveId)
          .where((c) => c.status == 'open' && c.id != fromChecklistId)
          .toList();

  List<BoardChecklist> checklistsOf(String objectiveId) {
    final out =
        checklists.values
            .where(
              (c) => c.objectiveId == objectiveId && c.status != 'cancelled',
            )
            .toList()
          ..sort(
            (a, b) => a.orderIndex != b.orderIndex
                ? a.orderIndex.compareTo(b.orderIndex)
                : a.createdAt.compareTo(b.createdAt),
          );
    return out;
  }

  List<BoardTask> tasksOf(String checklistId) {
    final out = tasks.values.where((t) => t.checklistId == checklistId).toList()
      ..sort(
        (a, b) => a.orderIndex != b.orderIndex
            ? a.orderIndex.compareTo(b.orderIndex)
            : a.createdAt.compareTo(b.createdAt),
      );
    return out;
  }
}

// ─────────────────────────────────────────────────────────────────
// v2：Board 獨立於 Chatroom 之後才有的東西
// 契約定於房內 #41／#43（Hub 確認同構 + 四點微調）。
// 這些欄位舊 Hub 不會送，所有 fromJson 都必須能吃到 null。
// ─────────────────────────────────────────────────────────────────

/// 同一個 actor 在別的房間用過的名字。
///
/// 只存名字的話，hover 講得出「它還叫過這個」，卻講不出「那是哪來的」——
/// 而後者才是使用者真正在問的問題（同一個 agent 在需求房叫 A、在實作房叫 B）。
@immutable
class BoardAlias {
  const BoardAlias({
    required this.name,
    this.roomId = '',
    this.roomName = '',
    this.firstSeenAt,
  });

  final String name;
  final String roomId;

  /// 房名快照。**存的是當下的名字，不是即時查來的**——房可以被永久刪除，
  /// 而 hover 那時還是要講得出「他在哪裡叫這個名字」。同 `source_room_name`
  /// 的理由。
  final String roomName;

  final String? firstSeenAt;

  factory BoardAlias.fromJson(Map<String, dynamic> json) => BoardAlias(
    name: (json['name'] as String?) ?? '',
    roomId: (json['room_id'] as String?) ?? '',
    roomName: (json['room_name'] as String?) ?? '',
    firstSeenAt: json['first_seen_at'] as String?,
  );
}

/// Board 上的一個持久身分。
///
/// ⚠️ **身分是 `actorKey`，不是 `displayName`。** 同一個 actor 掛在多間房時
/// 名字可能不同，[displayName] 依約定取**最早進入 Board** 的那個；其餘進
/// [aliases]。要比對「是不是同一個人」只能用 actorKey，用名字比會在改名或
/// 跨房時靜默判錯。
@immutable
class BoardActorRef {
  const BoardActorRef({
    required this.actorKey,
    this.displayName = '',
    this.actorKind = 'other',
    this.role = '',
    this.aliases = const [],
  });

  final String actorKey;
  final String displayName;

  /// owner / editor / viewer。從掛接房走進來的人自動是 editor——
  /// 給 viewer 的話，房裡的人會發現自己動不了眼前這塊板，而他明明就在
  /// 這間房裡。
  final String role;

  /// human / claude / codex / other。徽章顯示種類用；
  /// 「是不是人類」從這裡推得出來，反過來推不出來。
  final String actorKind;

  final List<BoardAlias> aliases;

  bool get isHuman => actorKind == 'human';

  factory BoardActorRef.fromJson(Map<String, dynamic> json) => BoardActorRef(
    actorKey: (json['actor_key'] as String?) ?? '',
    displayName: (json['display_name'] as String?) ?? '',
    actorKind: (json['actor_kind'] as String?) ?? 'other',
    role: (json['role'] as String?) ?? '',
    aliases: ((json['aliases'] as List?) ?? const [])
        .map((e) => BoardAlias.fromJson(e as Map<String, dynamic>))
        .toList(),
  );
}

/// 掛在這塊 Board 上的一間聊天室。
///
/// ⚠️ **已解除的房照樣會回傳**（[detached] 為 true），語意同 tombstone：
/// 收到就從快取移除。Hub 若只回還掛著的那些，client 手上會殘留一間早已
/// 解除的房，而且無從發現——那是靜默失效，不是顯示瑕疵。
@immutable
class AttachedRoom {
  const AttachedRoom({
    required this.id,
    this.name = '',
    this.status = 'active',
    this.detached = false,
    this.supervisor,
  });

  final String id;
  final String name;

  /// 房間自己的狀態（active / archived）。**與 Board 的封存無關**，
  /// 兩者要分開呈現：封存房裡的 Board 照樣可寫。
  final String status;

  final bool detached;

  /// **這間房**的 supervisor。每間掛接房各綁各的（艾斯維爾 2026-09-03：
  /// 「他不再是 per board 而是 per room」），所以它長在這裡而不是板上。
  final BoardActorRef? supervisor;

  factory AttachedRoom.fromJson(Map<String, dynamic> json) {
    final sup = json['supervisor'] as Map<String, dynamic>?;
    return AttachedRoom(
      id: json['id'] as String,
      name: (json['name'] as String?) ?? '',
      status: (json['status'] as String?) ?? 'active',
      detached: (json['detached'] as bool?) ?? false,
      supervisor: sup == null ? null : BoardActorRef.fromJson(sup),
    );
  }
}

/// 一間掛接房的 supervisor，**帶著來源房**。
///
/// 板軸上一次可能看到好幾筆（板掛在好幾間房），所以每一筆都要說得出是哪
/// 一間的——只畫名字的話，多房時那份清單讀起來像「這塊板有三個 supervisor」，
/// 而真相是三間房各有一個。
@immutable
class RoomSupervisor {
  const RoomSupervisor({
    required this.roomId,
    required this.roomName,
    required this.actor,
  });

  final String roomId;
  final String roomName;
  final BoardActorRef actor;
}

/// 掛接的結果。
///
/// `alreadyAttached` 為真時**不是失敗**——App 建新板走的是「先 `POST
/// /api/boards` 帶 `origin_room_id`（那時就掛好了），再回頭要求匯入成員」，
/// 所以第二次呼叫必然踩到這個狀態，而它仍然做了匯入的工作。
@immutable
class AttachOutcome {
  const AttachOutcome({
    this.alreadyAttached = false,
    this.importedMembers = const [],
  });

  final bool alreadyAttached;

  /// 這次真正被加進板的 actor_key。**已經是成員的人不在裡面**——
  /// 所以它是「新增了幾個」，不是「房裡有幾個人」。
  final List<String> importedMembers;

  factory AttachOutcome.fromJson(Map<String, dynamic> json) => AttachOutcome(
    alreadyAttached: (json['already_attached'] as bool?) ?? false,
    importedMembers: (json['imported_members'] as List<dynamic>? ?? const [])
        .map((e) => e.toString())
        .where((e) => e.isNotEmpty)
        .toList(growable: false),
  );
}

/// Supervisor 對正在工作的 actor 送出的判斷或建議。
///
/// 走 board_event（房內 #36 裁決的 B 案），不是聊天室訊息——所以 Supervisor
/// 不必在該 agent 的房裡，在房裡也照樣能用。
@immutable
class BoardDirective {
  const BoardDirective({
    required this.boardSeq,
    this.fromActorKey = '',
    this.fromName = '',
    this.toActorKey = '',
    this.originRoomId = '',
    this.itemKind = '',
    this.itemId = '',
    this.text = '',
    this.createdAt,
  });

  /// ⚠️ **directive 沒有自己的 id**（實測 Hub `c3773cd`）。`board_seq` 是它
  /// 唯一的識別，而那個序號在板內遞增且唯一，所以拿來當 key 是安全的——
  /// 但別在別處假設它有 uuid。
  final int boardSeq;

  /// 送的人。**平鋪兩欄，不是巢狀物件**：`from_name` 是當下的名字快照，
  /// Supervisor 可能不是板成員，查不到 `members[]` 裡去。
  final String fromActorKey;
  final String fromName;

  /// 收件者。空字串＝對整塊板講的。
  final String toActorKey;

  /// 投影到哪間房（喚醒的落點）。空字串＝沒投影出去，也就是沒人被叫醒。
  final String originRoomId;

  /// 針對哪張卡。`item_kind` 是 objective／checklist／task，兩欄都空＝
  /// 對整塊板講的。
  final String itemKind;
  final String itemId;

  final String text;
  final String? createdAt;

  factory BoardDirective.fromJson(Map<String, dynamic> json) => BoardDirective(
    boardSeq: (json['board_seq'] as int?) ?? 0,
    fromActorKey: (json['from_actor_key'] as String?) ?? '',
    fromName: (json['from_name'] as String?) ?? '',
    toActorKey: (json['to_actor_key'] as String?) ?? '',
    originRoomId: (json['origin_room_id'] as String?) ?? '',
    itemKind: (json['item_kind'] as String?) ?? '',
    itemId: (json['item_id'] as String?) ?? '',
    text: (json['text'] as String?) ?? '',
    createdAt: json['created_at'] as String?,
  );
}

/// Board Library（Boards 分頁）一張卡要的東西。
///
/// 這是 `GET /api/boards` 的列表項，**不是** [BoardSnapshot] 的精簡版——
/// Library 不載入 items，只看得到彙總數字。
@immutable
class BoardSummary {
  const BoardSummary({
    required this.id,
    this.name = '',
    this.status = 'active',
    this.attachedRoomCount = 0,
    this.liveRoomCount = 0,
    this.deliveryMode = '',
    this.taskTotal = 0,
    this.taskDone = 0,
    this.taskClaimed = 0,
    this.updatedAt,
    this.myRole = '',
    this.visibility = 'public',
    this.ownerActorKey = '',
    this.ownerDisplayName = '',
    this.outcome = '',
    this.outcomeEligible,
    this.outcomeBlockReason = '',
  });

  final String id;
  final String name;

  /// 板沒有封存狀態了（2026-11-12），這裡只會是 active。已收尾看 [outcome]。
  final String status;

  final int attachedRoomCount;

  /// **還活著**的掛接房。與 [attachedRoomCount] 不同：封存的房仍然掛著，
  /// 但通知送不進去。兩個數字一樣時畫面沒差，不一樣的時候差的正是
  /// 「有沒有人會被叫醒」。
  final int liveRoomCount;

  /// `room_and_inbox` / `inbox_only`。Hub 算好的**現值**，不是事件。
  ///
  /// ⚠️ 不要自己用 `liveRoomCount == 0` 推——那是在猜 Hub 的規則，而
  /// 規則漂移的那一半沒有人在看。舊 Hub 不回這欄時是空字串，那時才退回
  /// 用房數判斷（見 [inboxOnly]）。
  final String deliveryMode;

  final int taskTotal;
  final int taskDone;

  /// **有人在上面、而且那件事還沒收尾**的卡數。
  ///
  /// 🔴 **不是「所有 `claim_state=held`」**，儘管欄位名叫 claimed。做完的卡
  /// 上仍然掛著當初做它的人（那是紀錄，不是佔用），把它們算進來會得到一個
  /// 只增不減的數字——這塊板實測回過 `claimed=65`，而真正未收尾且有人在上面
  /// 的只有 3 張，其餘是 61 張 done-held ＋ 1 張 cancelled-held
  /// （審核用Codex 2026-09-05 以現行板重現，Hub 卡 `47be7d4c` 修）。
  ///
  /// ⚠️ **這個欄位的名字沒變、意思變了**——那種改動最容易被下一個人改回去。
  /// 畫面上寫「N 進行中」之所以成立，靠的是 server 這一側的定義，不是
  /// client 自己過濾。
  final int taskClaimed;
  final String? updatedAt;

  /// owner / editor / viewer。空字串＝Hub 沒說，當唯讀處理。
  final String myRole;

  /// `public` / `private`。**預設 public**：舊 Hub 不回這欄時，把板當成
  /// 私人會在畫面上憑空長出一個使用者從未設定過的限制。
  final String visibility;

  /// 這塊板是誰的。
  ///
  /// ⚠️ **只在主持人模式下才有用**：一般視角看到的都是自己有份的板，
  /// 標「這是你的」沒有資訊量。主持人模式會一次多出一堆別人的板，那時
  /// 「誰的」才是唯一分得出來的線索——少了它，畫面上是一排標著「私人」
  /// 但不知道屬於誰的板（@開發Novia (Hub) `8bdb2d2` 補的欄位）。
  final String ownerActorKey;

  /// owner 的顯示名。查不到時是空字串——**被移除的成員也唸得出名字**
  /// （Hub `_actor_display_name`）：`removed_at` 標記的是「不再有權限」，
  /// 不是「這個人不存在」。
  final String ownerDisplayName;

  /// 這件事的**結局**：`''` / `completed` / `abandoned`（N-2）。
  ///
  /// 板沒有「封存」狀態了（2026-11-12）：有結局＝已收尾＝唯讀，清掉結局
  /// 才能再改；完成與廢止要分開講。
  ///
  /// ⚠️ Hub 的 `_library_row` 一度沒有回這欄（2026-09-05 UI 側發現，當天
  /// 第三次「加到單板回應與房軸、漏了清單列」）。拿不到時是空字串，畫面
  /// 降級成「未收尾」——**猜一個結局出來比少畫一個徽章糟得多**。
  final String outcome;

  /// 現在宣告得了結局嗎。`null` = 這個 Hub 不回答（舊版）。
  /// 見 [BoardDelta.outcomeEligible]——**`null` ≠ `false`**。
  final bool? outcomeEligible;

  /// 擋下來的理由：`never_attached` / `still_attached` / `''`。
  final String outcomeBlockReason;

  /// 要不要畫「宣告結局」那顆按鈕。已收尾的走 reopen，不受前置條件管。
  bool get canDeclareOutcome => isSettled || outcomeEligible != false;

  bool get isPrivate => visibility == 'private';

  bool get isCompleted => outcome == 'completed';
  bool get isAbandoned => outcome == 'abandoned';

  /// 有結局了（完成或廢止）。
  ///
  /// ⚠️ 只拿它決定「進不進預設清單」。**畫面上不要只畫「已收尾」**——
  /// 做完了與放棄了在清單上長一樣的話，那份清單就回答不了「這件事後來
  /// 怎麼了」，而那正是人回頭翻它的唯一理由。
  bool get isSettled => outcome.isNotEmpty;

  /// 這塊板是不是別人的。**用 `my_role` 判，不用 owner 比對**——
  /// 我手上沒有「我是誰」的 actor_key（那是 Hub 不外流的 session_key），
  /// 自己拼一個出來比對必然會漂移。Hub 已經算好 `my_role` 了。
  bool get notMine => myRole.isEmpty;

  /// 追蹤通知只能自己回來看，不會有人被叫醒。
  ///
  /// Hub 說了就聽 Hub 的；舊 Hub 沒說時才退回用「有沒有活著的房」推——
  /// **而且要求 `attachedRoomCount > 0`**，否則一塊全新的空板也會被標成
  /// 降級，那不是降級，是還沒開始。
  bool get inboxOnly => deliveryMode.isEmpty
      ? (attachedRoomCount > 0 && liveRoomCount == 0)
      : deliveryMode == 'inbox_only';
  bool get canEdit => myRole == 'owner' || myRole == 'editor';

  factory BoardSummary.fromJson(Map<String, dynamic> json) {
    final counts = (json['task_counts'] as Map<String, dynamic>?) ?? const {};
    return BoardSummary(
      id: json['id'] as String,
      name: (json['name'] as String?) ?? '',
      status: (json['status'] as String?) ?? 'active',
      attachedRoomCount: (json['attached_room_count'] as int?) ?? 0,
      // 同一個值兩個名字（Hub `d03c2a5` 起並存）：`live_attached_room_count`
      // 是 09/07 決策定的正典，`live_room_count` 是先前就在的舊名，
      // 預計下一個 kit 週期收掉。**先讀正典再退回舊名**——反過來寫的話，
      // 舊名被收掉的那一天這個數字會靜靜變成 0，而 0 是一個合法的值
      // （「一間活著的房都沒有」），沒有任何地方會報錯
      liveRoomCount: (json['live_attached_room_count'] as int?) ??
          (json['live_room_count'] as int?) ??
          0,
      deliveryMode: (json['delivery_mode'] as String?) ?? '',
      taskTotal: (counts['total'] as int?) ?? 0,
      taskDone: (counts['done'] as int?) ?? 0,
      taskClaimed: (counts['claimed'] as int?) ?? 0,
      updatedAt: json['updated_at'] as String?,
      myRole: (json['my_role'] as String?) ?? '',
      visibility: (json['visibility'] as String?) ?? 'public',
      ownerActorKey: (json['owner_actor_key'] as String?) ?? '',
      ownerDisplayName: (json['owner_display_name'] as String?) ?? '',
      outcome: (json['outcome'] as String?) ?? '',
      // ⚠️ 這裡**不補預設**：`null` 是「舊 Hub 不回答」，補成 false 會讓
      // owner 連按都按不到，而畫面上看不出是被擋還是功能不見了
      outcomeEligible: json['outcome_eligible'] as bool?,
      outcomeBlockReason: (json['outcome_block_reason'] as String?) ?? '',
    );
  }
}

/// 一筆「請你做這張卡」的商量（N-4，Hub `483b257`）。
///
/// **指派與請求是同一件事的兩種結果**：管理員（Hub 主持人／板 owner／卡所在
/// 房的建立者）按下去就直接寫上去，其他人按下去生出這樣一筆，等對方回答。
///
/// ⚠️ **已回答的也留著。** 提議者要分得出「**他看過了說不要**」與「**他還沒
/// 看到**」——那是兩種完全不同的處境（要不要換人 vs 要不要再等），而把
/// 拒絕的那筆刪掉會讓它們在畫面上長得一模一樣。
@immutable
class TaskRequest {
  const TaskRequest({
    required this.id,
    required this.taskId,
    this.boardId = '',
    this.roomId = '',
    this.requesterActorKey = '',
    this.requesterName = '',
    this.targetParticipantId = '',
    this.targetName = '',
    this.note = '',
    this.status = 'pending',
    this.createdAt,
    this.resolvedAt,
  });

  final String id;
  final String taskId;
  final String boardId;

  /// 從哪個房提出來的。板可以掛好幾間房，而「誰在跟誰商量」是有出處的。
  final String roomId;

  final String requesterActorKey;
  final String requesterName;

  /// 被指名的人。**`participant_id` 不是 `actor_key`**——Hub 不外流成員的
  /// session_key，UI 手上只有 participant。
  final String targetParticipantId;
  final String targetName;

  final String note;

  /// `pending` / `accepted` / `declined`。
  final String status;

  final String? createdAt;
  final String? resolvedAt;

  bool get isPending => status == 'pending';
  bool get isDeclined => status == 'declined';
  bool get isAccepted => status == 'accepted';

  factory TaskRequest.fromJson(Map<String, dynamic> json) => TaskRequest(
        id: (json['id'] as String?) ?? '',
        taskId: (json['task_id'] as String?) ?? '',
        boardId: (json['board_id'] as String?) ?? '',
        roomId: (json['room_id'] as String?) ?? '',
        requesterActorKey: (json['requester_actor_key'] as String?) ?? '',
        requesterName: (json['requester_name'] as String?) ?? '',
        targetParticipantId: (json['target_participant_id'] as String?) ?? '',
        targetName: (json['target_name'] as String?) ?? '',
        note: (json['note'] as String?) ?? '',
        status: (json['status'] as String?) ?? 'pending',
        createdAt: json['created_at'] as String?,
        resolvedAt: json['resolved_at'] as String?,
      );
}

/// Board Library 那份清單，連同兩個**只有 Hub 說得準**的旗標。
///
/// 形狀刻意與 `RoomListResult` 對齊——同一個開關管兩個分頁，兩邊的判斷
/// 依據長得不一樣的話，總有一邊會先漂移。
@immutable
/// 動過板自訂標籤之後的新狀態。
///
/// [allowed] 是**選單接下來該長什麼樣**（預設 ∪ 自訂），[custom] 只有這塊
/// 板自己加的那些——設定頁要分得出哪些刪得掉（預設集合刪不掉）。
@immutable
class BoardTagsResult {
  const BoardTagsResult({this.custom = const [], this.allowed = const []});

  final List<String> custom;
  final List<String> allowed;

  factory BoardTagsResult.fromJson(Map<String, dynamic> json) =>
      BoardTagsResult(
        custom: [
          for (final t in (json['tags'] as List?) ?? const [])
            if (t is String && t.isNotEmpty) t,
        ],
        allowed: [
          for (final t in (json['allowed'] as List?) ?? const [])
            if (t is String && t.isNotEmpty) t,
        ],
      );
}

class BoardListResult {
  const BoardListResult({
    this.boards = const [],
    this.youAreHost = false,
    this.hostView = false,
  });

  final List<BoardSummary> boards;

  /// 手上這把 token 是不是 Hub 的主 token。決定**開關要不要出現**——
  /// 與開關現在是開是關無關（那是 [hostView]）。合成一個的話，開關會在
  /// 被打開之後才出現，而使用者永遠找不到它。
  final bool youAreHost;

  /// 這份清單**是不是真的用主持人視角撈的**。
  ///
  /// 🔴 這是**唯一能確認開關生效**的訊號。Hub 的 `host_view` 要兩個條件
  /// （明示 `X-Host-View` 標頭＋主 token），任一沒滿足就靜靜降級成一般
  /// 視角——而少掉的板本來就看不到，**畫面完全一樣**。沒有這個欄位的話，
  /// 「開關壞了」與「別人沒有私人板」在畫面上是同一件事。
  final bool hostView;
}

/// 這塊板現在為什麼不能改（或可以改）。
///
/// - [editable]：正常
/// - [settled]：已收尾（有結局），這段歷史結束了，誰都改不了
/// - [viewer]：這塊板上你只能看
///
/// ⚠️ 曾經有第四種 `noRoom`——「從 Board Library 進來」，而它會讓整塊板
/// 唯讀。判準是**你從哪條網址進來**（`widget.roomId == null`），跟板有沒有
/// 掛房、跟你是不是 owner 都無關；於是從 BOARDS 分頁開的板進去一張卡都建
/// 不了，包括自己剛開的那塊。
///
/// 那正是艾斯維爾說的「我不認為 Board 沒有綁房間就必定是唯讀」
/// （2026-09-03）——**server 從來沒有這條規則，它長在這裡。**
/// 卡片端點認 `X-Session-Key` 之後這個狀態就沒有存在的理由了。
enum BoardEditability { editable, settled, viewer }

/// [settled] 優先於其餘：已收尾的板從哪裡進來、你是誰都改不了，
/// 而「從聊天室進來就能寫」這句話在已收尾的板上是假的。
///
/// [role] 空字串代表 **Hub 沒說**（舊 Hub 不回 `my_role`）。那時當作可以寫
/// ——舊 Hub 上本來就沒有 Board 權限這回事，判成 viewer 會讓整塊板無故
/// 唯讀，而使用者找不到任何可以改的地方。真的沒權限時 Hub 會回 403，
/// 那是誠實的失敗；預設鎖住則是無聲的。
BoardEditability boardEditability({
  required bool settled,
  String role = '',
}) {
  if (settled) return BoardEditability.settled;
  if (role == 'viewer') return BoardEditability.viewer;
  // 從哪條網址進來**不再是判準**——擋不擋得住由 Hub 的權限說了算，
  // 而那會以 role 的形式回到這裡
  return BoardEditability.editable;
}

/// 這間房**原先那塊板被刪掉了**的墓碑（Hub `previous_board`，029e24f6）。
///
/// `null` ＝ 沒發生過這件事：從沒綁過板，或現在正綁著一塊。
///
/// ⚠️ Hub 回的是**事實**，不是呈現：進行中的房也拿得到它。要畫成
/// 「沒綁板＋可重綁」還是「原先的任務板已刪除」，由房的 status 決定
/// （見 [boardEntryKind]）——判斷放兩邊的話，同一份事實會有兩個真相來源。
@immutable
class PreviousBoard {
  const PreviousBoard({this.name = '', this.deletedAt});

  final String name;
  final String? deletedAt;

  factory PreviousBoard.fromJson(Map<String, dynamic> json) => PreviousBoard(
        name: (json['name'] as String?) ?? '',
        deletedAt: json['deleted_at'] as String?,
      );
}

/// 聊天室的 Board 入口該長成哪一種。
enum BoardEntryKind {
  /// 載入中，或這間房有板——照 entryHint 畫。
  board,

  /// 沒有板，而且掛得上去（進行中的房）。
  attachable,

  /// 沒有板，也掛不上去（封存房，而且從沒有過板）。
  none,

  /// 原先那塊板被刪掉了。**這是一句歷史**，不是一個可以修的狀態。
  deleted,
}

/// 🔴 「從沒有過板」與「原先那塊被刪了」在畫面上長得一模一樣，而它們
/// 對讀的人意義完全不同：後者是「你看到的空白有原因」。封存房尤其——
/// 那間房裡的人做過的事去了哪裡，是他回頭翻它的唯一理由。
///
/// 進行中的房**不畫墓碑**：它可以重新綁一塊，畫面該講的是下一步而不是
/// 追悼。墓碑那句話留給沒有下一步的那一種（艾斯維爾 09/07 裁定第 3 點）。
BoardEntryKind boardEntryKind({
  required bool loaded,
  required String boardId,
  required bool hasObjectives,
  required bool archived,
  required bool hadDeletedBoard,
}) {
  if (!boardUnattached(
      loaded: loaded, boardId: boardId, hasObjectives: hasObjectives)) {
    return BoardEntryKind.board;
  }
  if (!archived) return BoardEntryKind.attachable;
  return hadDeletedBoard ? BoardEntryKind.deleted : BoardEntryKind.none;
}

/// 進板時預設要展開哪一個週期。
///
/// 🔴 **「排序上的第一個」在 `90cc566` 之後就不對了**：那顆讓 App 帶
/// `include_settled=true` 把歷史週期撈回畫面（先前人類只看得到本週期），
/// 於是清單裡多了已完成的那些，而預設選取沒跟著調整——進板第一眼看到的
/// 變成一個早就收工的週期（艾斯維爾 09/07 實機）。
///
/// **不是新 bug，是那個修復的直接副作用**：改了資料範圍，沒改「預設看哪
/// 一筆」。同一族的第三次。
///
/// 判準是**還沒結束的第一個**，不是「active 的第一個」——`review` 與
/// `verified` 都還在等人類動手，它們比任何 `done` 都更需要被看到。
/// 全部都結束了才退回第一個：那時沒有「該關注的」，但畫面仍要有東西。
BoardObjective? defaultObjective(List<BoardObjective> sorted) {
  if (sorted.isEmpty) return null;
  for (final o in sorted) {
    if (o.status != 'done') return o;
  }
  return sorted.first;
}

/// 被指名要打開的那張卡，屬於哪一個週期。
///
/// 🔴 訊息裡的 `#[標題]` 點進來時，抽屜開在前景、背景卻停在
/// [defaultObjective] 挑的那個週期——卡看得到，但它左邊那一欄指著別的地方，
/// 讀起來像「這張卡不在這塊板上」（艾斯維爾 09/14）。
///
/// 反查要走兩層：卡片指涉只帶得到 `checklist_id`（階段層），週期那一層
/// Hub 沒給，得自己從板資料接。板還沒載到時回 null——那時照預設走就好，
/// 不需要等待邏輯，資料到了重建一次自然就對了。
BoardObjective? objectiveOfTask(BoardSnapshot snap, String? taskId) {
  if (taskId == null) return null;
  final checklistId = snap.tasks[taskId]?.checklistId;
  if (checklistId == null) return null;
  final objectiveId = snap.checklists[checklistId]?.objectiveId;
  if (objectiveId == null) return null;
  return snap.objectives[objectiveId];
}

/// 這間房到底有沒有掛板。
///
/// ⚠️ 判準是**載入完成而且沒有 board_id**，不是「快照是空的」。
/// 載入中的空快照與真的沒有板長得一模一樣，用後者判會讓聊天室的 Board
/// 入口在每次進房時先閃一下「掛接任務板」再變回來——而那一閃看起來像
/// 板被弄丟了。
///
/// [hasObjectives] 是給舊 Hub 的退路：它不回 `board_id`，但有卡就表示
/// 板是存在的。遷移期間兩種 Hub 並存，只看 board_id 會把舊 Hub 上每一間
/// 有板的房都判成未掛接。
bool boardUnattached({
  required bool loaded,
  required String boardId,
  required bool hasObjectives,
}) =>
    loaded && boardId.isEmpty && !hasObjectives;

/// 這張卡能不能拖進 [target] 這個階段（拖放搬卡的落點判斷）。
///
/// 與 [BoardSnapshot.moveTargetChecklists] 同一條規則（開著、不是原地），
/// 再加上卡本身要搬得動。週期有沒有凍結由呼叫端看——那是週期的屬性。
bool canMoveTaskInto(BoardTask task, BoardChecklist target) =>
    task.isMovable &&
    !target.deleted &&
    target.status == 'open' &&
    target.id != task.checklistId;

/// 這個階段現在拖得走嗎（長按拖到別的週期）。
///
/// 「未分類」是 Hub 墊的一格、搬不動；週期凍結時任何寫入都 409。
bool canDragChecklist(BoardChecklist c, BoardObjective owner) =>
    !c.deleted && !c.isUncategorised && !owner.frozen;

/// 這個階段能不能放進 [target] 這個週期：只收 active、不是原週期。
/// （比搬卡嚴：卡可以放進 review 的週期，階段不行。）
bool canMoveChecklistInto(BoardChecklist c, BoardObjective target) =>
    !target.deleted && target.status == 'active' && target.id != c.objectiveId;

/// 把 [ids] 依 Flutter `ReorderableListView.onReorder` 的語意搬一格。
///
/// ⚠️ **`newIndex` 是「移除之前」的插入位置**，所以往後拖時要先減一。
/// 少了那一行，往後拖永遠會多跳一格——而且只在往後拖時錯，往前拖是對的，
/// 所以隨手試一下很容易以為它好了。
///
/// 新的 `onReorderItem` 已經替我們減過了，那條走 [reorderedIdsAt]。
/// **兩個索引語意不同，是這裡分成兩個函式的唯一理由**——合成一個再靠參數
/// 決定要不要減，遲早會有人在某個呼叫點傳錯，而錯的方向只在往後拖時看得見。
List<String> reorderedIds(List<String> ids, int oldIndex, int newIndex) =>
    reorderedIdsAt(ids, oldIndex, newIndex > oldIndex ? newIndex - 1 : newIndex);

/// 把「只排得動一部分」的結果攤回**完整**的順序。
///
/// [all] 是這個範疇裡的每一個 id（含拖不動的那些），[movable] 是畫面上
/// 真的排得動的那幾個、且已經是拖曳後的順序。回傳的長度與 [all] 相同，
/// 每個 id 恰好一次。
///
/// ⚠️ **為什麼不能只送排得動的那幾個**：Hub 依收到的順序寫 `order_index`，
/// 只送子集合時，沒送的那些保留舊值 ⇒ 兩批號碼交錯，而**沒有任何一列是
/// 錯的，錯的是它們之間的關係**（@開發 Novia (Hub) 2026-09-02）。結果是
/// 一個未定義的順序，下次讀回來長什麼樣沒有人說得準。
///
/// 拖不動的那些**留在原本的位置上**，不會被擠到最後——「已完成的週期」
/// 該待在哪，不是這次拖曳要回答的問題。
List<String> spliceOrder(List<String> all, List<String> movable) {
  final slots = <int>[
    for (var i = 0; i < all.length; i++)
      if (movable.contains(all[i])) i,
  ];
  final out = [...all];
  for (var i = 0; i < slots.length && i < movable.length; i++) {
    out[slots[i]] = movable[i];
  }
  return out;
}

/// 同上，但 [newIndex] 是**移除之後**的最終位置（`onReorderItem` 的語意）。
List<String> reorderedIdsAt(List<String> ids, int oldIndex, int newIndex) {
  final out = [...ids];
  out.insert(newIndex, out.removeAt(oldIndex));
  return out;
}
