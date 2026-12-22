import 'package:flutter/material.dart';

import '../../core/errors/api_exception.dart';
import '../../core/host_reason.dart';
import '../../l10n/l10n.dart';
import '../../models/board.dart';
import '../../widgets/host_reason.dart';

/// Board 畫面所有「按下去會打 API」的動作共用的執行殼。
///
/// 存在的理由是一個具體的失效形狀：board 的按鈕原本一律寫成
/// `onTap: () => actions.xxx()`——**丟出一個沒有人接的 Future**。Hub 回 409
/// 時例外被拋進 framework，畫面上什麼都不會發生，使用者看到的是「這顆按鈕
/// 壞了」。而 `_create()` 一直都有正確的寫法，它的註解也寫明了理由，只是
/// 沒有被複製到其餘按鈕上。
///
/// 所以這裡把「await + catch + 回饋」收成一個地方：**新增按鈕時沒有比它更
/// 短的寫法**，抄捷徑才是比較累的那條路。
///
/// 回傳 `null` 代表這次動作失敗（已經對使用者說過了），呼叫端不必再處理。
Future<T?> runBoardAction<T>(
  BuildContext context,
  Future<T> Function() body, {
  /// 409 的專用出口。狀態轉移衝突多半**不是錯誤**——它帶著 `allowed`
  /// 告訴你從現在這個狀態還能去哪，呼叫端可以拿去校正畫面而不只是報錯。
  /// 不給的話走一般錯誤呈現。
  void Function(ConflictException e)? onConflict,

  /// 主持人模式下，這個動作要先問一次「理由」（對話框標題）。
  /// 取消就不執行、回 null；一般模式不彈框，行為不變。
  String? hostReasonTitle,
}) async {
  try {
    if (hostReasonTitle != null) {
      final reason = await askHostReason(context, title: hostReasonTitle);
      if (reason == null || !context.mounted) return null;
      return await runWithHostReason(reason, body);
    }
    return await body();
  } on ConflictException catch (e) {
    // ⚠️ `objective_closed` 不走 [onConflict]：呼叫端拿它沒有第二條路可走
    // （解凍只有「打回」，而那是人要自己決定的一次動作），而 onConflict
    // 的既有呼叫端都是在處理 `container_settled` 那種「重開並重試」。
    if (onConflict != null && e.code != 'objective_closed') {
      onConflict(e);
      return null;
    }
    _say(context, boardActionMessage(context, e));
    return null;
  } on ApiException catch (e) {
    _say(context, boardActionMessage(context, e));
    return null;
  }
}

/// 一次被拒絕要對使用者說的那句話。
///
/// **原則仍是用 Hub 的原話**：它知道為什麼被拒絕，我們只知道被拒絕了。
/// 這裡列的是 App 講得比它具體的少數幾個 code——判準一律是 `code`，
/// 絕不對 message 做字串比對（見 [ApiException]）。
String boardActionMessage(BuildContext context, ApiException e) =>
    switch (e.code) {
      // 409 — 週期不是 active，它自己與底下的階段、任務都不可寫。
      // Hub 的原話講的是「這個 objective 關著」，而使用者手上要的是
      // 下一步：打回那顆按鈕就在週期抬頭右邊
      'objective_closed' => AppLocalizations.of(context)
          .boardErrorObjectiveClosed,
      // 409 — 最近一筆上板還沒成功，週期不能結束
      'release_not_done' =>
        AppLocalizations.of(context).boardCompleteNeedsRelease,
      // 409 — 週期已經 done，上板／再上板都沒有意義
      'objective_already_done' =>
        AppLocalizations.of(context).boardErrorObjectiveAlreadyDone,
      // 409 — 上板（含修復 agent）還在跑
      'release_in_progress' =>
        AppLocalizations.of(context).boardErrorReleaseInProgress,
      // 409 — 本版前的舊上板紀錄已結案，不再上板
      'release_legacy_closed' =>
        AppLocalizations.of(context).boardErrorReleaseLegacyClosed,
      // 409 — 階段搬到其他週期
      'checklist_has_active_run' =>
        AppLocalizations.of(context).boardErrorChecklistHasActiveRun,
      'checklist_uncategorised_immovable' =>
        AppLocalizations.of(context).boardErrorChecklistUncategorisedImmovable,
      'move_same_objective' =>
        AppLocalizations.of(context).boardErrorMoveSameObjective,
      'move_cross_board' =>
        AppLocalizations.of(context).boardErrorMoveCrossBoard,
      // 未分類頁的拆頁、改名、取消
      'not_inbox_page' => AppLocalizations.of(context).boardErrorNotInboxPage,
      'inbox_title_reserved' =>
        AppLocalizations.of(context).boardErrorInboxTitleReserved,
      'title_required' =>
        AppLocalizations.of(context).boardErrorTitleRequired,
      'inbox_page_not_cancellable' =>
        AppLocalizations.of(context).boardErrorInboxPageNotCancellable,
      'inbox_rename_forbidden' =>
        AppLocalizations.of(context).boardErrorInboxRenameForbidden,
      // 任務依賴與影響。判準一律是 code
      'dependency_cycle' =>
        AppLocalizations.of(context).boardErrorDependencyCycle,
      'dependency_self' => AppLocalizations.of(context).boardErrorDependencySelf,
      'dependency_other_board' =>
        AppLocalizations.of(context).boardErrorDependencyOtherBoard,
      'dependency_not_found' =>
        AppLocalizations.of(context).boardErrorDependencyNotFound,
      'dependency_no_board' =>
        AppLocalizations.of(context).boardErrorDependencyNoBoard,
      'dependencies_unmet' =>
        AppLocalizations.of(context).boardDependencyUnmetReason,
      // 挑選上板的出口、鎖定、完成閘
      'objective_release_locked' ||
      'release_stages_pending' ||
      'release_tag_exists' ||
      'release_runner_unsupported' ||
      'release_not_locked' ||
      'release_not_pick_mode' ||
      'release_stage_not_pending' ||
      'release_stage_not_skipped' ||
      'release_defer_target_not_active' ||
      'release_requires_human' ||
      'release_requires_ops_room' ||
      'objective_not_verified' =>
        releaseCodeMessage(AppLocalizations.of(context), e) ?? e.message,
      // `not_board_editor` 也用在週期／階段的編輯；只有帶 item_id（指的是
      // 改影響時對方的那張卡）才講「這張卡」，否則維持 Hub 的原話
      'not_board_editor' when e.detail['item_id'] != null =>
        AppLocalizations.of(context).boardErrorNotCardEditor,
      _ => e.message,
    };

/// 挑選上板新增的那批 code 要對使用者講的話；不是這批 code 回 null。
///
/// 對話框與板畫面共用同一份：兩邊各講一次，同一個 409 就會有兩種說法。
/// 判準一律是 `code`，絕不比對 message。
String? releaseCodeMessage(AppLocalizations l10n, ApiException e) =>
    switch (e.code) {
      'objective_release_locked' => l10n.boardErrorObjectiveReleaseLocked,
      'release_stages_pending' => switch (e.detail['remaining']) {
          final num n => l10n.boardCompleteStagesPending(n.toInt()),
          _ => null,
        },
      'release_not_locked' => l10n.boardErrorReleaseNotLocked,
      'release_not_pick_mode' => l10n.boardErrorReleaseNotPickMode,
      'release_stage_not_pending' => l10n.boardErrorReleaseStageNotPending,
      'release_stage_not_skipped' => l10n.boardErrorReleaseStageNotSkipped,
      'release_defer_target_not_active' => l10n.boardErrorReleaseDeferTarget,
      'release_stage_not_in_objective' =>
        l10n.boardErrorReleaseStageNotInObjective,
      'release_stage_not_selectable' =>
        l10n.boardErrorReleaseStageNotSelectable,
      'release_repo_missing' => l10n.boardErrorReleaseRepoMissing,
      'release_tag_exists' => l10n.boardReleaseTagTaken,
      'release_runner_unsupported' => l10n.boardReleaseRunnerUnsupported,
      'release_nothing_to_pick' => l10n.boardErrorReleaseNothingToPick,
      'release_stages_required' => l10n.boardReleaseNoStage,
      'release_stages_not_applicable' =>
        l10n.boardErrorReleaseStagesNotApplicable,
      'release_requires_human' => l10n.errorReleaseRequiresHuman,
      'release_requires_ops_room' => l10n.boardReleaseOpsRoomOnly,
      'objective_not_verified' => l10n.boardReleaseNotVerified,
      _ => null,
    };

/// 一次寫入造成依賴連動時，簡短告知（例如「2 張卡因依賴自動卡住」）。
/// 沒有連動就什麼都不顯示。
void showDependencyChangesToast(
    BuildContext context, List<DependencyChange> changes) {
  if (changes.isEmpty || !context.mounted) return;
  final l10n = AppLocalizations.of(context);
  final blocked = changes.where((c) => c.isAutoBlocked).length;
  final resumed = changes.where((c) => c.isAutoResumed).length;
  final lines = [
    if (blocked > 0) l10n.boardDependencyAutoBlockedToast(blocked),
    if (resumed > 0) l10n.boardDependencyAutoResumedToast(resumed),
  ];
  if (lines.isEmpty) return;
  _say(context, lines.join('\n'));
}

void _say(BuildContext context, String message) {
  if (!context.mounted) return;
  ScaffoldMessenger.of(context)
      .showSnackBar(SnackBar(content: Text(message)));
}
