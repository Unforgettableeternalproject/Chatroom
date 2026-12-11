import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../../api/rooms_api.dart';
import '../../core/errors/api_exception.dart';
import '../../core/theme/uep_theme.dart';
import '../../core/theme/uep_tokens.dart';
import '../../core/util/relative_time.dart';
import '../../l10n/l10n.dart';
import '../../models/board.dart';
import '../../models/participant.dart';
import '../../state/app_providers.dart';
import '../../state/board_providers.dart';
import '../../state/messages_providers.dart';
import '../../state/rooms_providers.dart';
import '../../widgets/kind_badge.dart';
import '../../widgets/markdown_body.dart';
import '../ops/ops_actions.dart';
import 'board_action_feedback.dart';
import 'board_dependency_picker.dart';
import 'board_move_dialog.dart';
import 'board_screen.dart' show cardRoute;
import 'board_task_edit_dialog.dart';
import 'task_notice_dialog.dart';
import '../../widgets/uep_tap.dart';

/// Task 詳情抽屜（設計稿 artboard 03，420px）。
///
/// 卡片上放不下的東西在這裡：完整描述、誰指定的、誰建立的，以及
/// **長出這張卡的那則訊息**。
///
/// 那則訊息是這個抽屜真正的理由：board 上的一張卡最後總會變成一句沒有上下文
/// 的話，而決定它的討論還在聊天室裡。`source_seq` 是回去的路，跳轉一次就能
/// 看到當初為什麼要做這件事。
class BoardTaskDrawer extends ConsumerWidget {
  const BoardTaskDrawer({
    super.key,
    required this.roomId,
    required this.boardId,
    required this.task,
    required this.checklistTitle,
    required this.onClose,
    this.assigneeName,
    this.readOnly = false,
    this.readOnlyReason = '',
    this.width = 420,
    this.onOpenTask,
  });

  /// 點依賴／影響裡的一張卡：由板畫面把抽屜切到那張卡。沒給就改走
  /// [cardRoute]（與 `#[標題]` 指涉同一條跳卡路徑）。
  final void Function(String taskId)? onOpenTask;

  /// 從哪一間房打開的。**板軸（Board Library）進來時是 null**——那時沒有
  /// 房內身分，也沒有訊息流可以跳回去。
  ///
  /// ⚠️ 這裡從前是 `String`，而板軸的呼叫端寫 `widget.roomId!` ⇒ 板軸點開
  /// 任何一張卡都是 build 期 null check 例外，畫面整片灰、沒有任何錯誤訊息
  /// （艾斯維爾 2026-09-03 實機）。
  final String? roomId;

  /// 這張卡屬於哪塊板。**兩條軸都有**，動作要靠它挑身分來源。
  final String boardId;

  final BoardTask task;

  /// 這張卡長在哪個階段底下。標頭列寫出來——抽屜蓋住了板，
  /// 不寫的話就看不到自己在三層樹的哪裡。
  final String checklistTitle;

  final String? assigneeName;

  /// 封存的房間：只讀不動。抽屜照樣開得起來——**看歷史是唯讀的用途，
  /// 不是被禁止的動作**，收掉的只有底下那排轉移。
  final bool readOnly;

  /// 為什麼現在動不了。空字串 ＝ 不必解釋（封存的板整片都灰了，頁首那條
  /// 橫幅已經說過）。
  ///
  /// **有話要講的是週期凍結**：底下那排動作整排消失，而板面上看不出原因
  /// ——「這張卡不能動」與「這個週期收尾了，打回就能再動」是兩件事，
  /// 後者有下一步。
  final String readOnlyReason;

  /// 抽屜寬度。窄視窗時由呼叫端縮，但**不吃滿**——留一段板子看得到，
  /// 才知道自己還在板上而不是換了一個畫面。
  final double width;

  final VoidCallback onClose;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final s = context.uep;
    // 與這張卡有關的商量。Hub **只回與我有關的**（我提的、或指名我的）——
    // 全部都回的話，房裡每個人都看得到別人之間的商量，那不是通知是廣播。
    final snap = roomId != null
        ? ref.watch(boardProvider(roomId!)).value
        : ref.watch(boardByIdProvider(boardId)).value;
    final requests = [
      for (final r in snap?.taskRequests ?? const <TaskRequest>[])
        if (r.taskId == task.id) r,
    ];
    return Container(
      width: width,
      decoration: BoxDecoration(
        color: s.bg,
        border: Border(left: BorderSide(color: s.hairlineStrong)),
        boxShadow: [
          BoxShadow(
            color: Colors.black.withValues(alpha: .35),
            blurRadius: 60,
            offset: const Offset(-30, 0),
          ),
        ],
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          _header(context, ref),
          Expanded(
            child: ListView(
              padding: const EdgeInsets.fromLTRB(18, 20, 18, 20),
              children: [
                _title(context),
                if (task.description.isNotEmpty) ...[
                  const SizedBox(height: 18),
                  // 卡片內文是 agent 寫的，慣例上是 markdown（`## 票`、清單、
                  // 反引號）。純文字渲染會把那些記號原樣印出來，改走與聊天
                  // 泡泡同一個 [UepMarkdownBody]，連結行為與主題也一併沿用。
                  UepMarkdownBody(
                      data: task.description, baseColor: s.inkSoft),
                ],
                _dependencySection(context, snap),
                const SizedBox(height: 18),
                _meta(context, ref, requests),
                // 來源訊息只有房軸看得到——板軸沒有房，就沒有那條路。
                // **拿不到不是錯誤**，收起來就好
                if (task.sourceSeq != null && roomId != null) ...[
                  const SizedBox(height: 18),
                  _source(context, ref),
                ],
              ],
            ),
          ),
          if (!readOnly)
            _TaskActionBar(
              requests: requests,
              roomId: roomId,
              boardId: boardId,
              task: task,
            )
          // 動作整排收掉的地方要留下那一行原因，不能只是空掉
          else if (readOnlyReason.isNotEmpty)
            Container(
              width: double.infinity,
              padding: const EdgeInsets.fromLTRB(18, 14, 18, 16),
              decoration: BoxDecoration(
                border: Border(top: BorderSide(color: s.hairline)),
              ),
              child: Text(readOnlyReason,
                  style: UepText.mono(size: 10, color: s.inkMute)),
            ),
        ],
      ),
    );
  }

  /// 改這張卡的標題與敘述。
  ///
  /// 入口放在 header 而不是底下那排動作：**編輯不是狀態轉移**，混進那一排
  /// 會讓「改個錯字」看起來跟「標記完成」一樣重（而那排正好剛被重新設計過
  /// ——主要動作外露、其餘收選單，編輯兩者都不是）。
  ///
  /// 沒資格改的人會拿到 403 `not_board_editor`（09/08 收緊到 owner／
  /// supervisor／建立者）。**入口照樣畫出來**：資格判斷在 Hub，複製一份到
  /// client 就是第二份會漂移的真相，而按下去讓 server 回答比先猜可靠。
  Future<void> _edit(BuildContext context, WidgetRef ref) async {
    final snap = roomId != null
        ? ref.read(boardProvider(roomId!)).value
        : ref.read(boardByIdProvider(boardId)).value;
    final edit = await showTaskEditDialog(context,
        title: task.title,
        description: task.description,
        // 板還沒載到就不出依賴／影響兩欄：沒有候選可選
        dependencies: snap == null
            ? null
            : DependencyEditSpec.fromSnapshot(snap, task: task));
    if (edit == null || edit.isEmpty || !context.mounted) return;
    final actions = roomId != null
        ? ref.read(boardActionsProvider(roomId!))
        : ref.read(boardActionsByIdProvider(boardId));
    final changes = await runBoardAction(
        context,
        () => actions.updateTask(task.id,
            title: edit.title,
            description: edit.description,
            dependsOn: edit.dependsOn,
            affects: edit.affects));
    if (changes != null && context.mounted) {
      showDependencyChangesToast(context, changes);
    }
  }

  void _openTask(BuildContext context, String id) {
    if (onOpenTask != null) {
      onOpenTask!(id);
      return;
    }
    context.go(cardRoute(boardId: boardId, taskId: id, roomId: roomId));
  }

  /// 依賴與影響。兩邊都空就整段不畫（不佔位）。
  ///
  /// 每一項的狀態**以手上該卡的最新資料為準**（[dependencyView]），Hub 回的
  /// 那份是讀取當下的快照，別人改了狀態之後就舊了。
  Widget _dependencySection(BuildContext context, BoardSnapshot? snap) {
    if (task.dependsOn.isEmpty && task.affects.isEmpty) {
      return const SizedBox.shrink();
    }
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    BoardTask? lookup(String id) => snap?.tasks[id];

    Widget row(String id, String title, Widget trailing) => UepTap(
          key: ValueKey('dep-row-$id'),
          onTap: () => _openTask(context, id),
          child: Padding(
            padding: const EdgeInsets.symmetric(vertical: 8),
            child: Row(children: [
              Expanded(
                child: Text(title.isEmpty ? l10n.commonUnknownParenthesised : title,
                    overflow: TextOverflow.ellipsis,
                    style: UepText.sans(size: 13.5, color: s.inkTitle)),
              ),
              const SizedBox(width: 10),
              trailing,
            ]),
          ),
        );

    Widget header(String label) => Padding(
          padding: const EdgeInsets.only(top: 10),
          child: Text(label,
              style: UepText.mono(
                  size: 10, color: s.inkMute, letterSpacing: 1.6)),
        );

    final children = <Widget>[];
    if (task.dependsOn.isNotEmpty) {
      children.add(header(l10n.boardDependsOnLabel));
      for (final d in task.dependsOn) {
        final v = dependencyView(d, lookup);
        final text = switch (v.state) {
          DependencyState.done => l10n.boardDependencyDone,
          DependencyState.cancelled => l10n.boardDependencyCancelled,
          DependencyState.movedFollowing => l10n.boardDependencyMovedTo(
              v.targetTitle.isEmpty
                  ? l10n.commonUnknownParenthesised
                  : v.targetTitle),
          DependencyState.movedBlank => l10n.boardDependencyMovedBlank,
          DependencyState.unmet => l10n.boardDependencyUnmet,
        };
        children.add(row(
          d.id,
          lookup(d.id)?.title ?? d.title,
          Text(text,
              key: ValueKey('dep-state-${d.id}'),
              style: UepText.mono(
                  size: 10,
                  color: v.met ? UepColors.success : UepColors.info)),
        ));
      }
    }
    if (task.affects.isNotEmpty) {
      children.add(header(l10n.boardAffectsLabel));
      for (final a in task.affects) {
        children.add(row(
          a.id,
          lookup(a.id)?.title ?? a.title,
          _StatusChip(status: lookup(a.id)?.status ?? a.status),
        ));
      }
    }
    return Padding(
      padding: const EdgeInsets.only(top: 18),
      child: Container(
        decoration: BoxDecoration(
          border: Border(
            top: BorderSide(color: s.hairline),
            bottom: BorderSide(color: s.hairline),
          ),
        ),
        padding: const EdgeInsets.only(bottom: 4),
        child: Column(
            crossAxisAlignment: CrossAxisAlignment.start, children: children),
      ),
    );
  }

  Widget _header(BuildContext context, WidgetRef ref) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 14),
      decoration: BoxDecoration(
        color: s.bgSoft,
        border: Border(bottom: BorderSide(color: s.hairline)),
      ),
      child: Row(children: [
        Expanded(
          child: Text(
            checklistTitle.isEmpty
                ? l10n.boardTaskDrawerTitle
                : l10n.boardTaskDrawerTitleIn(checklistTitle),
            overflow: TextOverflow.ellipsis,
            style:
                UepText.mono(size: 10, color: s.inkMute, letterSpacing: 1.8),
          ),
        ),
        if (!readOnly) ...[
          UepTap(
            onTap: () => _edit(context, ref),
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 6),
              child: Text(l10n.commonEdit,
                  style: UepText.mono(
                      size: 10, color: s.inkSoft, letterSpacing: 1.4)),
            ),
          ),
          const SizedBox(width: 4),
        ],
        UepTap(
          onTap: onClose,
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 4),
            child: Text('✕',
                style: UepText.mono(size: 11.5, color: s.inkSoft)),
          ),
        ),
      ]),
    );
  }

  Widget _title(BuildContext context) {
    final s = context.uep;
    // 色軸在這裡也留著：卡片上是誰的顏色，抽屜裡就是誰的顏色
    final axisColor = switch (task.axis) {
      ClaimAxis.held || ClaimAxis.orphaned => task.claimKind.isEmpty
          ? s.ink
          : kindColor(task.claimKind, context: context),
      _ => s.hairlineStrong,
    };
    return IntrinsicHeight(
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Container(width: 2, color: axisColor),
          const SizedBox(width: 12),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(task.title,
                    style: UepText.pageTitle(color: s.inkTitle,
                        height: 1.35)),
                const SizedBox(height: 9),
                Row(children: [
                  _StatusChip(status: task.status),
                  // 阻擋（依賴未滿足）與卡住是兩件事：用 info 色的徽章分開
                  if (task.dependencyBlocked) ...[
                    const SizedBox(width: 8),
                    _DependencyChip(
                        label: AppLocalizations.of(context)
                            .boardDependencyBlockedBadge),
                  ],
                  if (task.status == 'blocked' &&
                      task.blockedByDependency) ...[
                    const SizedBox(width: 8),
                    _DependencyChip(
                        label: AppLocalizations.of(context)
                            .boardDependencyCausedBadge),
                  ],
                  if (task.priority == 'high') ...[
                    const SizedBox(width: 8),
                    Text(AppLocalizations.of(context).boardPriorityHighMark,
                        style: UepText.mono(size: 10, color: s.inkTitle)),
                  ],
                ]),
              ],
            ),
          ),
        ],
      ),
    );
  }

  /// 中繼資料。**空的列不畫**——「指定對象：（無）」比不寫更佔位置，
  /// 而這個抽屜的每一列都該是一件確實成立的事。
  Widget _meta(
      BuildContext context, WidgetRef ref, List<TaskRequest> requests) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final rows = <Widget>[];

    // 搬走的卡**留在原地顯示**（09/08 可見度規則，@開發Novia (除錯) 定），
    // 所以它需要一列說出去了哪裡——否則畫面上只剩一個「已搬走」徽章，
    // 那與「不見了」在讀者眼裡是同一件事。
    //
    // ⚠️ 去向空白是**存量會有的真實狀態**（這個功能之前搬卡不寫去向），
    // 不是壞掉。要講出來，但不能講成錯誤：那張卡還在，只是沒人說去哪。
    if (task.status == 'moved') {
      final snap = roomId != null
          ? ref.watch(boardProvider(roomId!)).value
          : ref.watch(boardByIdProvider(boardId)).value;
      final target = task.movedTo.isEmpty ? null : snap?.tasks[task.movedTo];
      rows.add(_MetaRow(
        label: l10n.boardTaskMetaMovedTo,
        // 查不到不等於不存在——目標可能在還沒載入的週期裡，或已經被刪掉。
        // 兩種都不該講成「沒有去向」，那是另一件事
        value: task.movedTo.isEmpty
            ? l10n.boardTaskMovedUnknown
            : (target?.title ?? l10n.boardTaskMovedNotInCache),
        trailing: task.movedTo.isEmpty ? l10n.boardTaskMovedBlank : '',
        trailingIsAlert: task.movedTo.isEmpty,
      ));
    }

    if (task.claimName.isNotEmpty) {
      rows.add(_MetaRow(
        label: l10n.boardTaskMetaHolder,
        value: task.claimName,
        struck: task.isOrphaned,
        kind: task.claimKind,
        trailing: task.isOrphaned
            ? (task.orphanedReasonLabel.isEmpty
                ? l10n.boardTaskGone
                : task.orphanedReasonLabel)
            : (task.claimedAt == null
                ? ''
                : l10n.boardTaskClaimedAt(relativeTime(task.claimedAt))),
        trailingIsAlert: task.isOrphaned,
      ));
    }
    if (assigneeName != null) {
      rows.add(_MetaRow(
        label: l10n.boardTaskMetaAssignee,
        value: assigneeName!,
        // 誰指定的要寫出來——「建議」不是規則，看得到是誰提的才知道份量
        trailing: task.assignedByName.isEmpty
            ? l10n.boardTaskSuggestion
            : l10n.boardTaskSuggestionBy(task.assignedByName),
      ));
    }
    for (final r in requests) {
      rows.add(_MetaRow(
        label: r.isPending
            ? l10n.boardTaskRequestPending
            : (r.isAccepted
                ? l10n.boardTaskRequestAccepted
                : l10n.boardTaskRequestDeclined),
        value: r.targetName.isEmpty ? l10n.commonSomeone : r.targetName,
        // 🔴 **拒絕留紀錄不刪除**（Hub 刻意）：提議者要分得出「他看過了
        // 說不要」與「他還沒看到」——前者要換人，後者要再等。把拒絕的
        // 那筆從畫面上拿掉，兩種處境會長得一模一樣
        trailing: r.requesterName.isEmpty
            ? ''
            : l10n.boardTaskRequestBy(
                r.requesterName, relativeTime(r.createdAt)),
        struck: r.isDeclined,
      ));
    }
    if (task.createdByName.isNotEmpty) {
      rows.add(_MetaRow(
        label: l10n.boardTaskMetaCreated,
        value: task.createdByName,
        trailing: relativeTime(task.createdAt),
      ));
    }
    if (rows.isEmpty) return const SizedBox.shrink();

    return Container(
      decoration: BoxDecoration(
        border: Border(
          top: BorderSide(color: s.hairline),
          bottom: BorderSide(color: s.hairline),
        ),
      ),
      child: Column(children: [
        for (var i = 0; i < rows.length; i++)
          Container(
            decoration: i == 0
                ? null
                : BoxDecoration(
                    border: Border(top: BorderSide(color: s.hairline))),
            child: rows[i],
          ),
      ]),
    );
  }

  /// 長出這張卡的訊息。內文從已載入的 feed 拿得到就畫，拿不到就只給路。
  ///
  /// **拿不到不是錯誤**：那則訊息可能在還沒捲到的歷史裡。跳轉本身照樣成立，
  /// 所以不要因為引不到內文就把入口一起收掉。
  Widget _source(BuildContext context, WidgetRef ref) {
    final s = context.uep;
    final seq = task.sourceSeq!;
    final rid = roomId!;
    final message = ref.watch(roomFeedProvider(rid)).bySeq(seq);

    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(AppLocalizations.of(context).boardTaskSourceMessage,
            style:
                UepText.mono(size: 10, color: s.inkMute, letterSpacing: 1.6)),
        const SizedBox(height: 8),
        UepTap(
          onTap: () => context.go('/rooms/$rid?focusSeq=$seq'),
          child: IntrinsicHeight(
            child: Row(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Container(width: 2, color: UepColors.gold),
                Expanded(
                  child: Container(
                    padding: const EdgeInsets.fromLTRB(12, 10, 12, 10),
                    decoration: BoxDecoration(
                      color: s.bgCard,
                      border: Border(
                        top: BorderSide(color: s.hairline),
                        right: BorderSide(color: s.hairline),
                        bottom: BorderSide(color: s.hairline),
                      ),
                    ),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Row(
                          crossAxisAlignment: CrossAxisAlignment.baseline,
                          textBaseline: TextBaseline.alphabetic,
                          children: [
                            if (message != null) ...[
                              Flexible(
                                child: Text(message.senderName ?? '',
                                    overflow: TextOverflow.ellipsis,
                                    style: UepText.sans(
                                        size: 13,
                                        weight: FontWeight.w600,
                                        color: s.inkTitle)),
                              ),
                              const SizedBox(width: 8),
                            ],
                            const Spacer(),
                            Text('#$seq',
                                style: UepText.mono(
                                    size: 10, color: s.inkMute)),
                          ],
                        ),
                        if (message != null) ...[
                          const SizedBox(height: 6),
                          Text(
                            message.content,
                            maxLines: 3,
                            overflow: TextOverflow.ellipsis,
                            style: UepText.serif(
                                size: 13, color: s.inkSoft, height: 1.75),
                          ),
                        ] else ...[
                          const SizedBox(height: 6),
                          Text(AppLocalizations.of(context)
                              .boardTaskSourceNotLoaded,
                              style: UepText.serif(
                                  size: 13, color: s.inkMute)),
                        ],
                        const SizedBox(height: 6),
                        Text(AppLocalizations.of(context).boardTaskJumpToRoom,
                            style: UepText.mono(
                                size: 10,
                                color: UepColors.gold,
                                letterSpacing: 1.2)),
                      ],
                    ),
                  ),
                ),
              ],
            ),
          ),
        ),
      ],
    );
  }

}

/// 底部動作列。**只給狀態轉移，不給認領**——認領在卡片上，那是掃視板子
/// 時就該按得到的東西；進到這裡的人已經在看細節了。
///
/// 出哪幾顆完全由 [taskActionsFor] 決定，這裡不做任何自己的判斷。舊版是
/// 「還沒收尾就全部出」，於是 `todo` 長出「標記完成」、`blocked` 長出
/// 「標記完成」、`done` 的重新開啟送 `todo`——四顆非法按鈕，按下去只會拿
/// 409，而當時連 409 都看不見。
class _TaskActionBar extends ConsumerStatefulWidget {
  const _TaskActionBar({
    this.requests = const [],
    required this.roomId,
    required this.boardId,
    required this.task,
  });

  /// 與這張卡有關、**與我有關**的商量。
  final List<TaskRequest> requests;

  final String? roomId;
  final String boardId;
  final BoardTask task;

  @override
  ConsumerState<_TaskActionBar> createState() => _TaskActionBarState();
}

class _TaskActionBarState extends ConsumerState<_TaskActionBar> {
  /// Hub 在上一個 409 裡說的「從這裡還能去哪」。
  ///
  /// 本機那份轉移表是副本，副本會漂移；有了這個，畫面在漂移發生時會自己
  /// 收斂回 Hub 的說法，而不是留著一顆永遠按不動的按鈕。
  Set<String>? _allowed;

  @override
  void didUpdateWidget(_TaskActionBar old) {
    super.didUpdateWidget(old);
    // 狀態變了，上一次的 allowed 是對上一個狀態說的，留著會蓋錯
    if (old.task.status != widget.task.status) _allowed = null;
  }

  /// 回答一筆請求。**拒絕也要送出去**——不回答與說不要是兩件事，
  /// 而提議者只能從這裡分辨。
  Future<void> _respond(
      BoardActions actions, TaskRequest r, bool accept) async {
    await runBoardAction(context, () async {
      await actions.resolveTaskRequest(r.id, accept: accept);
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(accept
            ? AppLocalizations.of(context).boardTaskRequestAcceptedToast
            : AppLocalizations.of(context).boardTaskRequestDeclinedToast),
      ));
    });
  }

  /// 取消這張卡的指派。
  ///
  /// 送空的 `target_participant_id`——照 supervisor 那條既有慣例，
  /// 空是「卸任」不是「沒填」。
  /// 搬到別處。**先問去哪，再搬**——[showBoardMoveDialog] 會在目標清單建一張
  /// 新卡並把這張指過去，所以這裡不必（也不可以）自己推一次 `moved`。
  Future<void> _move() async {
    final newId = await showBoardMoveDialog(
      context,
      task: widget.task,
      boardId: widget.boardId,
      roomId: widget.roomId,
    );
    if (newId == null || !mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
          content: Text(AppLocalizations.of(context).boardTaskMovedToast)),
    );
  }

  /// 對這張卡的相關人發通知。
  Future<void> _notifyPeople(BoardSnapshot snap) async {
    final picked = await showTaskNoticeDialog(context, task: widget.task, snap: snap);
    if (picked == null || !mounted) return;
    final l10n = AppLocalizations.of(context);
    final messenger = ScaffoldMessenger.of(context);
    try {
      final n = await ref.read(boardsApiProvider).notifyTask(
            widget.boardId,
            sessionKey: ref.read(appConfigProvider).deviceKey,
            taskId: widget.task.id,
            text: picked.text,
            targetActorKey: picked.targetActorKey,
          );
      messenger.showSnackBar(SnackBar(
          content: Text(
              n == 0 ? l10n.boardTaskNotifyNobody : l10n.boardTaskNotifyDone(n))));
    } on ApiException catch (e) {
      messenger.showSnackBar(SnackBar(content: Text(taskNoticeErrorText(l10n, e))));
    }
  }

  Future<void> _clearAssignee(BoardActions actions) async {
    await runBoardAction(context, () async {
      final out =
          await actions.assignTask(widget.task.id, targetParticipantId: '');
      if (out == null || !mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        // ⚠️ `cleared` 與 `assigned` 都是 false 時**不是同一件事**：
        // 只看 assigned 的話，取消成功會被講成「送出了一筆請求」
        content: Text(out.cleared
            ? AppLocalizations.of(context).boardTaskAssignCleared
            : AppLocalizations.of(context).boardTaskAssignNothingToClear),
      ));
    });
  }

  /// 板軸專用：這張卡要指到哪一間掛接房。
  ///
  /// 掛一間就回那間，不問——問一個只有一個答案的問題，得到的只有一次多餘
  /// 的點擊。多間才開選單，每一筆都寫出房名，因為「指到哪一間」正是板軸
  /// 上唯一問不出來的那件事。
  Future<String?> _pickRoom(List<AttachedRoom> rooms) async {
    if (rooms.length == 1) return rooms.first.id;
    final picked = await showDialog<AttachedRoom>(
      context: context,
      builder: (ctx) => SimpleDialog(
        title: Text(AppLocalizations.of(ctx).boardTaskPickRoomTitle,
            style: UepText.itemTitle(color: ctx.uep.inkTitle)),
        children: [
          for (final r in rooms)
            SimpleDialogOption(
              onPressed: () => Navigator.of(ctx).pop(r),
              child: Row(children: [
                Expanded(
                  child: Text(r.name.isEmpty ? r.id : r.name,
                      style: UepText.sans(size: 13.5, color: ctx.uep.ink)),
                ),
                // 封存房也列出來，但要看得出來：那間房裡的人多半已經散了，
                // 指過去的卡不會有人接。藏掉的話，多房時使用者會覺得
                // 「少了一間」而去找它
                if (r.status == 'archived')
                  Text(AppLocalizations.of(ctx).commonArchived,
                      style: UepText.mono(size: 10, color: ctx.uep.inkMute)),
              ]),
            ),
        ],
      ),
    );
    return picked?.id;
  }

  /// 挑一個房內的人，把這張卡請給他。
  ///
  /// 送出後**要說出實際發生了什麼**：管理員按下去是「已指派」，其他人是
  /// 「已送出請求，等他回覆」。兩種都正常，但說錯的話提議者會以為事情
  /// 已經定了。
  Future<void> _assign(BoardActions actions, List<AttachedRoom> rooms) async {
    // 板軸沒有「這一間房」，所以指派的第一個問題是**指到哪一間**。
    // 掛一間就不問——多問一次沒有增加任何資訊，只是多一步
    final rid = widget.roomId ?? await _pickRoom(rooms);
    if (rid == null || !mounted) return;
    // 板軸這條要現拉：房軸進來時這份早就在快取裡，板軸是第一次碰這間房。
    //
    // ⚠️ 拉不到不是空清單。**「這間房裡沒有人」與「我讀不到這間房」不是
    // 同一件事**——前者按下去也沒用，後者要講出來，不然看的人會以為那間
    // 房是空的（板軸的人未必是那間房的成員）
    final RoomDetail detail;
    try {
      detail = await ref.read(roomDetailProvider(rid).future);
    } on ApiException catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
              content: Text(AppLocalizations.of(context)
                  .boardTaskRoomMembersUnreadable(e.message))));
      return;
    }
    if (!mounted) return;
    final members = [
      for (final p in detail.participants)
        // 已離開的人指了也沒用——他收不到，那張卡只會掛著
        if (p.status == 'active') p,
    ];
    final picked = await showDialog<Participant>(
      context: context,
      builder: (ctx) => SimpleDialog(
        title: Text(AppLocalizations.of(ctx).boardTaskAssignTitle,
            style: UepText.itemTitle(color: ctx.uep.inkTitle)),
        children: [
          for (final m in members)
            SimpleDialogOption(
              onPressed: () => Navigator.of(ctx).pop(m),
              child: Row(children: [
                KindBadge(kind: m.kind, compact: true),
                const SizedBox(width: 6),
                Expanded(
                  child: Text(m.displayName,
                      style: UepText.sans(size: 13.5, color: ctx.uep.ink)),
                ),
              ]),
            ),
          if (members.isEmpty)
            Padding(
              padding: const EdgeInsets.fromLTRB(24, 8, 24, 8),
              child: Text(AppLocalizations.of(ctx).boardRoomHasNobodyElse,
                  style: UepText.serif(size: 13, color: ctx.uep.inkMute)),
            ),
        ],
      ),
    );
    if (picked == null || !mounted) return;
    await runBoardAction(context, () async {
      final out = await actions.assignTask(widget.task.id,
          targetParticipantId: picked.id);
      if (out == null || !mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(
          out.assigned
              ? AppLocalizations.of(context)
                  .boardTaskAssignedTo(picked.displayName)
              // 重按不是失敗，但要講清楚沒有生出第二筆
              : out.alreadyPending
                  ? AppLocalizations.of(context)
                      .boardTaskAssignAlreadyPending(picked.displayName)
                  : AppLocalizations.of(context)
                      .boardTaskAssignRequested(picked.displayName),
        ),
      ));
    });
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    // 兩條軸各自的身分來源：房軸帶 participant，板軸帶 session key
    final actions = widget.roomId != null
        ? ref.read(boardActionsProvider(widget.roomId!))
        : ref.read(boardActionsByIdProvider(widget.boardId));
    final items = taskActionsFor(widget.task.status, allowed: _allowed);

    // 一個動作實際上怎麼跑。**按鈕與選單共用同一條路**——分兩份寫的話，
    // 收進選單的那幾顆會慢慢長出與外露那顆不同的行為，而沒有地方會報錯。
    void run(TaskAction a) {
      // 被依賴擋住：Hub 也會拒，這裡在按下去時就講原因，不必等 409
      if (widget.task.blocksTransitionTo(a.target)) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
            content:
                Text(AppLocalizations.of(context).boardDependencyUnmetReason)));
        return;
      }
      if (a.target == 'moved') {
        // 「搬到別處」不是單純推一次狀態：去向要在同一個動作裡定下來，
        // 否則留下的是一張「搬走了、不知道去哪」的卡
        _move();
        return;
      }
      runBoardAction(
        context,
        () async {
          final changes = await actions.setTaskStatus(widget.task.id, a.target);
          if (context.mounted) showDependencyChangesToast(context, changes);
        },
        hostReasonTitle:
            AppLocalizations.of(context).hostReasonTaskStatusTitle,
        onConflict: (e) {
          // 拒絕本身要說出來，順手把按鈕修正成 Hub 認的那幾顆
          ScaffoldMessenger.of(context).showSnackBar(
              SnackBar(content: Text(boardActionMessage(context, e))));
          if (e.allowed.isNotEmpty && mounted) {
            setState(() => _allowed = e.allowed.toSet());
          }
        },
      );
    }

    // 🔴 **一次只外露一顆狀態動作**（09/08 卡 9e8e53d1：按鈕太多令人反感）。
    //
    // 判準不是「危不危險」也不是「常不常用」，而是**這個狀態下你多半要做
    // 的那一件事**：`todo` 是開始、`in_progress` 是標記完成、`blocked` 是
    // 解除卡住。那正好是 [_kTaskActions] 每一組的第一顆——那份表本來就
    // 照這個順序寫，所以這裡取 `first` 不是巧合，也不必再維護第二份名單。
    //
    // ⚠️ 過濾過的 `items` 取 `first` 仍然成立：`allowed` 只會拿掉 Hub 不認
    // 的那幾顆，剩下的相對順序不變。
    final primary = items.isEmpty ? null : items.first;
    final rest = items.skip(1).toList();

    // 「請人接手」。**兩條軸都出現**（決策 2026-09-07 裁「房選擇器」路）。
    //
    // 指派的目標是**房內身分**，而板可以掛好幾間房、也可以一間都沒掛——
    // 所以板軸上「指派給誰」沒有唯一答案。解法是**指派前先選房**：
    // 掛一間就直接用那間，掛多間先問，零房則按鈕停用並說出為什麼。
    //
    // ⚠️ 不動 server 契約（原卡另一條路是改用 actor_key）：那條與今天的
    // 憑證分離撞在同一個區域，兩邊同時動風險太高。
    //
    // ⚠️ 標籤一律是「請人接手」，**不看自己算不算管理員**。那個判準在
    // server（Hub 主持人／板 owner／房建立者），複製到 client 就是第二份
    // 會漂移的真相——按下去讓 server 回答發生了什麼，比先預測它可靠
    // （@開發Novia (Hub) 2026-09-04）。
    final settled = const ['done', 'cancelled'].contains(widget.task.status);
    // 板軸可以指到哪些房：**還掛著的才算**。`detached` 的房算進去的話，
    // 送出的指派會指向一個與這塊板已無關係的人，server 那端會拒——
    // UI 不該先製造那次失敗
    final rooms = widget.roomId != null
        ? const <AttachedRoom>[]
        : (ref.watch(boardByIdProvider(widget.boardId)).value?.liveRooms ??
                const <AttachedRoom>[])
            .toList();
    final canAssign = !settled;
    // 板軸零房：入口留著但按不動。**消失會被讀成「板軸沒有這個功能」**，
    // 而真相是「這塊板現在沒有人可以指」——後者有下一步（去掛一間房）
    final noRoomToAssign = widget.roomId == null && rooms.isEmpty;

    // 有沒有一筆**在等我回答**的。
    //
    // ⚠️ 判準是「指名我」，而 Hub 已經只回與我有關的了——所以這裡不必
    // （也不該）自己比對身分：那需要一個 UI 手上沒有的 actor_key，
    // 拼一個出來比對必然漂移。剩下要分的只是「我是被指名的那個」還是
    // 「我是提出的那個」，靠 `target_participant_id` 對本房身分即可。
    final myPid = widget.roomId == null
        ? null
        : ref.watch(identityProvider(widget.roomId!)).value?.participantId;
    final pending = widget.requests
        .where((r) => r.isPending && r.targetParticipantId == myPid)
        .firstOrNull;

    return Container(
      padding: const EdgeInsets.fromLTRB(18, 14, 18, 16),
      decoration: BoxDecoration(
        border: Border(top: BorderSide(color: s.hairline)),
      ),
      child: Row(children: [
        // 外露的只有兩種東西：**這個狀態下的主要動作**，以及**有人在等我
        // 回答**的那件事。其餘一律收進右邊的選單。
        //
        // ⚠️ 這排仍然用 Wrap 而不是 Row：外露的東西雖然少了，但標籤是中文
        // 且長度會變（「解除卡住」／「重新開啟」），420px 的抽屜沒有多到
        // 可以賭。Row 的溢位是一條黃黑斜紋，不是任何一種可用的畫面
        Expanded(
          child: Wrap(
            spacing: 8,
            runSpacing: 8,
            crossAxisAlignment: WrapCrossAlignment.center,
            children: [
              // 🔴 **有人在等我回答的話，那件事排在所有動作前面。**
              // 藏在選單裡只是「有這個功能」——被指名的人要有地方按，
              // 否則「需要對方同意」在畫面上就不成立
              if (pending != null) ...[
                _DrawerAction(
                  label: AppLocalizations.of(context).boardTaskAccept,
                  bordered: false,
                  onTap: () => _respond(actions, pending, true),
                ),
                _DrawerAction(
                  label: AppLocalizations.of(context).commonDecline,
                  bordered: true,
                  onTap: () => _respond(actions, pending, false),
                ),
              ],
              if (primary != null)
                _DrawerAction(
                  label: taskActionLabel(
                      AppLocalizations.of(context), primary.kind),
                  // 有人在等回答時，主要動作退成外框——同一排兩顆實心會讓
                  // 「先回答那件事」這個順序在畫面上消失
                  bordered: pending != null,
                  accent: primary.danger ? UepColors.error : null,
                  // 被依賴擋住時看起來停用，但仍可點——點了講原因
                  muted: widget.task.blocksTransitionTo(primary.target),
                  onTap: () => run(primary),
                ),
            ],
          ),
        ),
        _moreMenu(
          context,
          rest: rest,
          run: run,
          actions: actions,
          rooms: rooms,
          showAssign: pending == null && canAssign,
          noRoomToAssign: noRoomToAssign,
        ),
      ]),
    );
  }
}

/// 收起來的那些動作。
///
/// **停用的項目留著、不隱藏**：消失會被讀成「沒有這個功能」，而真相多半是
/// 「現在還不行」——後者有下一步（去掛一間房），前者沒有。同理，`⋯` 本身
/// 在沒有任何可收動作時才整顆不畫。
extension on _TaskActionBarState {
  Widget _moreMenu(
    BuildContext context, {
    required List<TaskAction> rest,
    required void Function(TaskAction) run,
    required BoardActions actions,
    required List<AttachedRoom> rooms,
    required bool showAssign,
    required bool noRoomToAssign,
  }) {
    final s = context.uep;
    // 只有板 owner 或房內 Supervisor 看得到；真正的守門仍在 Hub（403）
    final snap = widget.roomId != null
        ? ref.watch(boardProvider(widget.roomId!)).value
        : ref.watch(boardByIdProvider(widget.boardId)).value;
    final canNotify = snap != null &&
        (snap.myRole == 'owner' ||
            snap.supervisesAnyRoom(ref.watch(appConfigProvider).deviceKey));
    final assigned = (widget.task.assigneeParticipantId ?? '').isNotEmpty;
    final entries = <PopupMenuEntry<VoidCallback>>[];

    // 紅字（破壞性）項目一律排最下面，相對順序不變；一般項目在前。
    PopupMenuItem<VoidCallback> actionItem(TaskAction a) =>
        PopupMenuItem<VoidCallback>(
          value: () => run(a),
          height: 38,
          child: Text(taskActionLabel(AppLocalizations.of(context), a.kind),
              style: UepText.sans(
                  size: 13.5,
                  color: widget.task.blocksTransitionTo(a.target)
                      ? s.inkMute
                      : (a.danger ? UepColors.error : s.ink))),
        );
    final dangerRest = rest.where((a) => a.danger).toList();

    for (final a in rest.where((a) => !a.danger)) {
      entries.add(actionItem(a));
    }

    // 「派工」：把這張卡交給遠端的執行器（REMOTE-OPS-PLAN §6.2）。
    //
    // **只在工作房、而且那個房綁定的工作區有人在服務時出現**——Hub 對非
    // ops 房的建單是 409 `room_not_ops`，沒綁工作區是 409
    // `workspace_not_bound`，而板軸（沒有房）連派到哪裡都答不出來。停用
    // 留著在這裡沒有意義：一般房間裡「派工」不是「現在還不行」，是這件事
    // 不存在。
    final roomId = widget.roomId;
    final room = roomId == null
        ? null
        : ref.watch(roomDetailProvider(roomId)).value?.room;
    final canDispatch =
        roomId != null && (room?.canDispatchRuns ?? false);
    if (canDispatch) {
      entries.add(PopupMenuItem<VoidCallback>(
        value: () => dispatchRun(
          context,
          ref,
          roomId: roomId,
          targetRef: widget.task.id,
          targetLabel: AppLocalizations.of(context)
              .boardDispatchTargetTask(widget.task.title),
          boardId: widget.boardId,
        ),
        height: 38,
        child: Text(AppLocalizations.of(context).boardDispatchRun,
            style: UepText.sans(size: 13.5, color: s.ink)),
      ));
    }

    // 「請人接手」。**兩條軸都出現**（決策 2026-09-07 裁「房選擇器」路）。
    //
    // 指派的目標是**房內身分**，而板可以掛好幾間房、也可以一間都沒掛——
    // 所以板軸上「指派給誰」沒有唯一答案。解法是**指派前先選房**：
    // 掛一間就直接用那間，掛多間先問，零房則停用並說出為什麼。
    //
    // ⚠️ 標籤一律是「請人接手」，**不看自己算不算管理員**。那個判準在
    // server（Hub 主持人／板 owner／房建立者），複製到 client 就是第二份
    // 會漂移的真相——按下去讓 server 回答發生了什麼，比先預測它可靠
    // （@開發Novia (Hub) 2026-09-04）。
    if (showAssign) {
      if (entries.isNotEmpty) entries.add(const PopupMenuDivider());
      entries.add(PopupMenuItem<VoidCallback>(
        value: noRoomToAssign ? null : () => _assign(actions, rooms),
        enabled: !noRoomToAssign,
        height: noRoomToAssign ? 46 : 38,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(
                assigned
                    ? AppLocalizations.of(context).boardTaskAssignSomeoneElse
                    : AppLocalizations.of(context).boardTaskAssignSomeone,
                style: UepText.sans(
                    size: 13.5, color: noRoomToAssign ? s.inkMute : s.ink)),
            // 停用要說出理由，而且理由要能導向下一步
            if (noRoomToAssign)
              Text(AppLocalizations.of(context).boardTaskAssignNeedsRoom,
                  style: UepText.mono(size: 10, color: s.inkMute)),
          ],
        ),
      ));
      // 取消指派。**只在真的有指派時出現**——沒有指派時給一個取消項，
      // 是在問一個不存在的問題。
      //
      // ⚠️ 取消是管理動作，一般人按下去會 403 `not_assign_admin`。它仍然
      // 畫出來：**權限判準在 server**，UI 自己算一份會漂移，而漂移的方向
      // 如果是「藏起來」，管理員會找不到功能且沒有任何線索
      if (assigned) {
        entries.add(PopupMenuItem<VoidCallback>(
          value: () => _clearAssignee(actions),
          height: 38,
          child: Text(AppLocalizations.of(context).boardTaskAssignClear,
              style: UepText.sans(size: 13.5, color: s.ink)),
        ));
      }
    }

    if (canNotify) {
      if (entries.isNotEmpty) entries.add(const PopupMenuDivider());
      entries.add(PopupMenuItem<VoidCallback>(
        value: () => _notifyPeople(snap),
        height: 38,
        child: Text(AppLocalizations.of(context).boardTaskNotifyAction,
            style: UepText.sans(size: 13.5, color: s.ink)),
      ));
    }

    if (dangerRest.isNotEmpty) {
      if (entries.isNotEmpty) entries.add(const PopupMenuDivider());
      for (final a in dangerRest) {
        entries.add(actionItem(a));
      }
    }

    if (entries.isEmpty) return const SizedBox.shrink();

    return PopupMenuButton<VoidCallback>(
      tooltip: AppLocalizations.of(context).commonMoreActions,
      color: s.bgCard,
      padding: EdgeInsets.zero,
      position: PopupMenuPosition.under,
      onSelected: (fn) => fn(),
      itemBuilder: (_) => entries,
      child: Container(
        width: 32,
        height: 30,
        alignment: Alignment.center,
        decoration: BoxDecoration(
          border: Border.all(color: s.hairline),
          borderRadius: BorderRadius.circular(3),
        ),
        child: Text('⋯', style: UepText.sans(size: 15, color: s.inkSoft)),
      ),
    );
  }
}

class _MetaRow extends StatelessWidget {
  const _MetaRow({
    required this.label,
    required this.value,
    this.trailing = '',
    this.kind = '',
    this.struck = false,
    this.trailingIsAlert = false,
  });

  final String label;
  final String value;
  final String trailing;
  final String kind;
  final bool struck;
  final bool trailingIsAlert;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 11),
      child: Row(children: [
        SizedBox(
          width: 76,
          child: Text(label,
              style: UepText.mono(
                  size: 10, color: s.inkMute, letterSpacing: 1.4)),
        ),
        const SizedBox(width: 12),
        Flexible(
          child: Text(
            value,
            overflow: TextOverflow.ellipsis,
            style: UepText.sans(
                    size: 13.5,
                    weight: struck ? FontWeight.w400 : FontWeight.w600,
                    color: struck ? s.inkMute : s.inkTitle)
                .copyWith(
              decoration: struck ? TextDecoration.lineThrough : null,
            ),
          ),
        ),
        if (kind.isNotEmpty) ...[
          const SizedBox(width: 8),
          Text(kind.toUpperCase(),
              style: UepText.mono(
                size: 10,
                letterSpacing: 1.0,
                color: struck ? s.inkMute : kindColor(kind, context: context))),
        ],
        const Spacer(),
        if (trailing.isNotEmpty)
          Text(trailing,
              style: UepText.mono(
                  size: 10,
                  color: trailingIsAlert ? UepColors.error : s.inkMute)),
      ]),
    );
  }
}

/// 抽屜標題底下的狀態徽章。與卡片上那顆同一套規則：
/// **只有卡住與完成帶色**。
class _StatusChip extends StatelessWidget {
  const _StatusChip({required this.status});

  final String status;

  static Map<String, String> _labels(AppLocalizations l10n) => {
    'todo': l10n.boardStatusTodo,
    'in_progress': l10n.boardStatusInProgress,
    'blocked': l10n.boardStatusBlocked,
    'done': l10n.boardStatusDone,
    'cancelled': l10n.boardStatusCancelled,
    // 「已搬走」不是完成也不是取消——講錯的話，讀板的人會以為這件事
    // 在這裡做完了（done）或不做了（cancelled），而它其實在別的地方進行
    'moved': l10n.boardStatusMoved,
  };

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final (color, border, background) = switch (status) {
      'in_progress' => (s.inkTitle, s.inkMute, s.bgSoft),
      'blocked' => (
          UepColors.error,
          UepColors.error.withValues(alpha: .4),
          null,
        ),
      'done' => (
          UepColors.success,
          UepColors.success.withValues(alpha: .35),
          null,
        ),
      'cancelled' => (s.inkMute, s.hairline, null),
      // 與取消同一種淡，但**不共用**：兩者的意思不同，哪天要分開畫時
      // 這一行已經在了
      'moved' => (s.inkMute, s.hairline, null),
      _ => (s.inkMute, s.hairlineStrong, null),
    };
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
      decoration: BoxDecoration(
        color: background,
        border: Border.all(color: border),
      ),
      child: Text(_labels(AppLocalizations.of(context))[status] ?? status,
          style: UepText.mono(size: 10, color: color, letterSpacing: 1.1)),
    );
  }
}

/// 抽屜標題下的依賴徽章（阻擋、依賴造成）。info 色，與紅色的「卡住」區分。
class _DependencyChip extends StatelessWidget {
  const _DependencyChip({required this.label});

  final String label;

  @override
  Widget build(BuildContext context) => Container(
        padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
        decoration: BoxDecoration(
          color: UepColors.info.withValues(alpha: .1),
          border: Border.all(color: UepColors.info.withValues(alpha: .5)),
        ),
        child: Text(label,
            style: UepText.mono(
                size: 10, color: UepColors.info, letterSpacing: 1.1)),
      );
}

class _DrawerAction extends StatelessWidget {
  const _DrawerAction({
    required this.label,
    required this.onTap,
    this.bordered = true,
    this.accent,
    this.muted = false,
  });

  /// 看起來停用、但仍可點（點了由呼叫端講原因）。
  final bool muted;

  final String label;

  /// null ＝ 現在按不動。**按鈕仍然畫出來**：整顆藏掉的話，看的人得到的是
  /// 「這裡沒有這個功能」，而真相是「現在還不行」——後者有下一步可做，
  /// 前者沒有。停用時務必在旁邊講出理由。
  final VoidCallback? onTap;
  final bool bordered;
  final Color? accent;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final disabled = onTap == null || muted;
    return UepTap(
      onTap: onTap,
      child: Container(
        padding: bordered
            ? const EdgeInsets.symmetric(horizontal: 13, vertical: 7)
            : const EdgeInsets.symmetric(horizontal: 4, vertical: 7),
        decoration: bordered
            ? BoxDecoration(
                border: Border.all(
                    color: disabled ? s.hairline : s.hairlineStrong))
            : null,
        child: Text(label,
            style: UepText.mono(
                size: 10,
                color: disabled
                    ? s.inkMute.withValues(alpha: .5)
                    : (accent ?? s.inkSoft),
                letterSpacing: 1.4)),
      ),
    );
  }
}
