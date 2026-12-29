import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../../core/platform/app_platform.dart';
import '../../core/theme/uep_theme.dart';
import '../../core/theme/uep_tokens.dart';
import '../../l10n/l10n.dart';
import '../../models/board.dart';
import '../../models/board_task_filter.dart';
import '../../state/app_providers.dart';
import '../../state/board_providers.dart';
import '../../state/scratchpad_providers.dart';
import 'scratchpad_screen.dart';
import '../../state/rooms_providers.dart';
import '../../widgets/board_task_card.dart';
import '../../widgets/copyable_id.dart';
import '../../widgets/empty_error_states.dart';
import '../../core/errors/api_exception.dart';
import '../../core/host_reason.dart';
import '../../api/board_api.dart' show SplitInboxResult;
import '../../widgets/board_files.dart';
import '../../widgets/kind_badge.dart';
import '../../widgets/reveal.dart';
import '../../widgets/stage_files.dart';
import '../../widgets/uep_button.dart';
import 'board_action_feedback.dart';
import '../ops/ops_actions.dart';
import 'board_objective_description.dart';
import 'board_outcome_dialog.dart';
import 'board_release_dialog.dart';
import 'board_create_dialog.dart';
import '../boards/board_delete_flow.dart';
import 'board_dependency_picker.dart';
import 'board_filter_bar.dart';
import 'board_move_dialog.dart';
import 'board_split_inbox_dialog.dart';
import 'board_task_drawer.dart';
import 'board_task_edit_dialog.dart';
import 'supervisor_panel.dart';
import '../../widgets/uep_tap.dart';

/// Board 全頁畫面（設計稿 artboard 01）。
///
/// **不做房內側欄**：board 是三層樹狀資料，塞進 400px 側欄會變成沒人想用的
/// 東西。全頁在既有的 ShellRoute 底下，桌面版左側房間列表仍在，切回聊天是
/// 一下的事。
///
/// 版面：左 Objective 清單／右單一 Objective 展開。Checklist 是可摺疊的垂直
/// 區段，**不是看板欄**——三層樹用欄位切會讓「這個週期還剩什麼」散在畫面各處。
class BoardScreen extends ConsumerStatefulWidget {
  const BoardScreen({
    super.key,
    this.roomId,
    this.boardId,
    this.focusTaskId,
  }) : assert(roomId != null || boardId != null,
            '要嘛從房間進來，要嘛直接指定一塊板');

  /// 進來就要打開的那張卡（`?task=` — 訊息裡的 `#[標題]` 點進來時帶著）。
  ///
  /// 板還沒載進來時它指不到任何東西，那時抽屜先不出現；等資料到了、重建
  /// 一次，抽屜自然就開了——**不需要等待邏輯**，因為 `_openTaskId` 留著。
  final String? focusTaskId;

  /// 從哪間房進來的。`/boards/:id` 進來時是 null——**v2 起板可以一間房都
  /// 沒掛**，所以這裡不能是必填。
  final String? roomId;

  /// 直接指定的板（權威路由）。從房間進來時是 null，由回應解析出來。
  final String? boardId;

  @override
  ConsumerState<BoardScreen> createState() => _BoardScreenState();
}

/// `filter: saturate(.35)` 的色彩矩陣（設計稿封存板）。
///
/// 亮度權重用標準的 Rec.601（.2126/.7152/.0722）——用等權重會讓綠色的
/// claude 軸退得比藍色的 codex 軸多，而封存要的是一起退，不是挑人退。
const List<double> _desaturate35 = <double>[
  0.2126 + 0.7874 * .35, 0.7152 - 0.7152 * .35, 0.0722 - 0.0722 * .35, 0, 0, //
  0.2126 - 0.2126 * .35, 0.7152 + 0.2848 * .35, 0.0722 - 0.0722 * .35, 0, 0, //
  0.2126 - 0.2126 * .35, 0.7152 - 0.7152 * .35, 0.0722 + 0.9278 * .35, 0, 0, //
  0, 0, 0, 1, 0, //
];

/// `task_already_claimed` 的現任持有者：讀結構化欄位 `detail['claim_name']`，
/// 不對訊息文字做比對（code 才是契約）。不是 [ApiException] 或名字是空的就退回
/// [fallback]。
@visibleForTesting
String claimHolderFrom(Object e, String fallback) {
  if (e is ApiException) {
    final name = e.detail['claim_name'];
    if (name is String && name.trim().isNotEmpty) return name;
  }
  return fallback;
}

class _BoardScreenState extends ConsumerState<BoardScreen> {
  /// 這個畫面是從 Board Library（`/boards/:id`）進來的，手上沒有房間。
  ///
  /// ⚠️ **那表示現在改不了東西**：item 的 claim／狀態／編輯端點維持 v1 形狀，
  /// 要的是 `X-Participant-Id`——而房內身分只有進過房才有。這裡不會替使用者
  /// 偷偷 join 一間房來湊：開一塊板不該有「順便把你加進某個聊天室」這種
  /// 副作用，而那件事發生時他不會知道。
  bool get _boardOnly => widget.roomId == null;

  /// 這個畫面正在看哪塊板。從房間進來時要等回應才知道——**還不知道時
  /// 不畫需要它的入口**，畫了按下去只會拿一個空 id。
  String? get _boardIdOrNull {
    if (widget.boardId != null) return widget.boardId;
    final id = _watchBoard().value?.boardId ?? '';
    return id.isEmpty ? null : id;
  }

  /// 這塊板上的動作。**兩條軸都有**：房軸帶房內身分，板軸帶 session key。
  ///
  /// 從前板軸是 null（「呼叫端自己處理」），而呼叫端處理的方式就是整片唯讀。
  BoardActions? get _actions => widget.roomId != null
      ? ref.read(boardActionsProvider(widget.roomId!))
      : (_boardIdOrNull == null
          ? null
          : ref.read(boardActionsByIdProvider(_boardIdOrNull!)));

  /// 這個畫面的板從哪條路徑拉。兩條路徑共用同一份快取（見 [BoardCache]），
  /// 所以從房間進與從 Library 進看到的是同一塊板、同一個水位。
  AsyncValue<BoardSnapshot> _watchBoard() => widget.roomId != null
      ? ref.watch(boardProvider(widget.roomId!))
      : ref.watch(boardByIdProvider(widget.boardId!));

  void _reloadBoard() => widget.roomId != null
      ? ref.invalidate(boardProvider(widget.roomId!))
      : ref.invalidate(boardByIdProvider(widget.boardId!));

  /// 這塊板現在能不能改。
  ///
  /// **從 Library 進來不再是唯讀的理由**（卡片端點認 `X-Session-Key` 之後）。
  /// 剩下的兩個來源是已收尾與 viewer 角色，兩者要講不同的話：前者是這段歷史
  /// 結束了，後者是這塊板上你只能看。
  BoardEditability get _editability => boardEditability(
        settled: _settled,
        role: _watchBoard().value?.myRole ?? '',
      );

  bool get _readOnly => _editability != BoardEditability.editable;

  /// 派工入口該不該出現。**兩個條件**：
  ///
  /// 1. 掛在工作房底下——Hub 對非 ops 房的建單一律 409 `room_not_ops`。
  /// 2. 這個房綁定的工作區現在有執行器在服務（`workspace_served`）——沒綁
  ///    是 409 `workspace_not_bound`，綁了但沒人服務則是一筆永遠沒有人領
  ///    的單。兩種都是按下去不會有結果的按鈕。
  ///
  /// 板軸（Board Library）進來時沒有房，一律 false：那條路上連派到哪間房
  /// 都答不出來。
  bool get _canDispatch {
    final roomId = widget.roomId;
    if (roomId == null) return false;
    final room = ref.watch(roomDetailProvider(roomId)).value?.room;
    return room?.canDispatchRuns ?? false;
  }

  /// 挑選上板的兩個出口（標成不上板／移到其他週期）能不能用。
  ///
  /// Hub 只讓「掛著這塊板、綁了工作區的工作房」裡的人類做：板軸（沒有房）
  /// 與一般聊天房按了必拿 403 `release_requires_ops_room`，所以不畫。
  bool get _canReleaseExit {
    final roomId = widget.roomId;
    if (roomId == null || _readOnly) return false;
    final room = ref.watch(roomDetailProvider(roomId)).value?.room;
    return (room?.isOps ?? false) && (room?.workspaceKey ?? '').isNotEmpty;
  }

  String? _selectedObjectiveId;

  /// 只看孤兒。**不持久化**——它是「我現在要處理這批」，不是一個偏好。
  bool _orphansOnly = false;

  /// 卡片篩選（關鍵字／狀態／依賴／認領）。同樣不持久化。
  BoardTaskFilter _filter = const BoardTaskFilter();

  /// 篩選列是否展開；預設收合，收合不影響已設的條件。
  bool _filterOpen = false;

  /// 收起來的階段。同樣不持久化：它是這一次的閱讀動作。
  final Set<String> _collapsed = {};

  /// 正被拖著走的卡（長按拖曳＝搬到別的階段／週期）。只用來讓合法的落點
  /// 先亮起來；拖曳結束一律清掉。
  BoardTask? _draggingTask;
  BoardChecklist? _draggingChecklist;

  /// 版面是否為窄版（< 900）。由 build 的 LayoutBuilder 決定。
  bool _narrow = false;

  /// 開著詳情抽屜的那張卡。
  late String? _openTaskId = widget.focusTaskId;

  /// 剛剛認領失敗的卡 → 現任持有者。顯示在卡片上當成事實。
  final Map<String, String> _conflicts = {};

  Future<void> _claim(String taskId) async {
    final actions = _actions!;
    try {
      final r = await actions.claim(taskId);
      if (!mounted) return;
      setState(() => _conflicts.remove(taskId));
      if (r?.reclaimed == true) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
            content:
                Text(AppLocalizations.of(context).boardTaskReclaimedToast)));
      }
    } catch (e) {
      if (!mounted) return;
      // 依賴還沒完成不是「被別人搶先」：講原因，不要畫成有人贏了
      if (e is ApiException && e.code == 'dependencies_unmet') {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
            content: Text(boardActionMessage(context, e))));
        return;
      }
      // 領不到是正常結果，不是錯誤畫面：把「誰贏了」畫回卡片上
      setState(() => _conflicts[taskId] = _holderFrom(e));
    }
  }

  /// 從 409 取出現任持有者。取不到就講一句誠實的話，不要留白。
  String _holderFrom(Object e) =>
      claimHolderFrom(e, AppLocalizations.of(context).boardClaimConflictOther);

  /// 開一張新卡。三層共用同一個對話框，差別只在它會長在哪。
  Future<void> _create(String kind,
      {String? parentId, String? parentTitle}) async {
    // 只有卡片有依賴／影響；板還沒載到就沒有候選，不出這兩欄
    final snap = kind != 'task'
        ? null
        : (widget.roomId != null
            ? ref.read(boardProvider(widget.roomId!)).value
            : ref.read(boardByIdProvider(widget.boardId!)).value);
    final result = await showBoardCreateDialog(context,
        kind: kind,
        parentTitle: parentTitle,
        dependencies:
            snap == null ? null : DependencyEditSpec.fromSnapshot(snap));
    if (result == null) return;
    await _submitCreate(kind, parentId, result);
  }

  /// 送出建立。**與對話框分開**是為了讓「重新開啟並繼續」能原樣重送一次，
  /// 而不是要人把剛剛打的字再打一遍。
  Future<void> _submitCreate(
      String kind, String? parentId, BoardCreateResult result) async {
    final actions = _actions!;
    try {
      switch (kind) {
        case 'objective':
          final id = await actions.addObjective(result.title,
              description: result.description);
          // 新開的週期直接選起來——建立完的下一個動作幾乎一定是往裡面加東西
          if (id != null && mounted) setState(() => _selectedObjectiveId = id);
        case 'checklist':
          await actions.addChecklist(parentId!, result.title,
              description: result.description);
        case 'task':
          await actions.addTask(parentId!, result.title,
              description: result.description,
              priority: result.priority,
              dependsOn: result.dependsOn,
              affects: result.affects,
              onDependencyChanges: (changes) {
                if (mounted) showDependencyChangesToast(context, changes);
              });
      }
    } on ConflictException catch (e) {
      if (!mounted) return;
      // 收尾的容器拒收。被擋下來的人要拿得到往下走的路——Hub 在拒絕裡就
      // 附上了「哪一層擋的、要打回哪個狀態」，這裡照著它做，不自己猜：
      // 擋的可能是**祖父層**（週期已收尾、階段還開著），那時該重開的不是
      // 眼前這個階段
      final blocked = e.detail['item_id'] as String?;
      final blockedKind = e.detail['kind'] as String?;
      // ⚠️ 週期凍結（`objective_closed`）**不給「重開並重試」**：解凍只有
      // 「打回」那一條，而那是人要自己決定的一次動作，不是一顆重試按鈕
      // 順手做掉的副作用
      if (e.code == 'container_settled' && blocked != null) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(e.message),
          action: SnackBarAction(
            label: AppLocalizations.of(context).boardReopenAndRetry,
            onPressed: () =>
                _reopenAndRetry(blockedKind, blocked, kind, parentId, result),
          ),
        ));
        return;
      }
      ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(boardActionMessage(context, e))));
    } on ApiException catch (e) {
      // 沒有這個 catch 的話，失敗只會拋進 framework，畫面上什麼都不會發生
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(boardActionMessage(context, e))));
    }
  }

  /// 把被擋下的那一層打回進行中，然後原樣重送。
  ///
  /// **重開是一個明確的動作，由人按下去**——這正是「拒收」勝過「自動打回
  /// 父層」的地方：週期被拖回未完成這件事，要有人真的決定它。
  Future<void> _reopenAndRetry(String? blockedKind, String blockedId,
      String kind, String? parentId, BoardCreateResult result) async {
    final actions = _actions!;
    // 這兩個動作都回 void，所以用旗標判成敗——`runBoardAction` 回 null 只
    // 代表「沒有值」，在 void 的情況下分不出失敗
    var reopened = false;
    await runBoardAction(context, () async {
      if (blockedKind == 'objective') {
        await actions.reopenObjective(blockedId);
      } else {
        await actions.setChecklistStatus(blockedId, 'open');
      }
      reopened = true;
    });
    // 重開自己也可能被拒（例如週期已取消）。那時 runBoardAction 已經說過
    // 話了，不要再往下送一次必然失敗的建立
    if (!reopened || !mounted) return;
    await _submitCreate(kind, parentId, result);
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final async = _watchBoard();

    final body = Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          _header(context, async.value),
          Expanded(
            child: async.when(
              // 🔴 **重算時不要把整棵樹換成轉圈圈**（想法板
              // scratchpad_screen 修過同一件事）。
              //
              // `boardProvider` watch 了 WS 水位（`boardSignalProvider`）與
              // `boardParticipantIdProvider`（只在封存狀態變了才通知，成員
              // 輪詢不會再牽動它）。依賴一動就是 reload，
              // `skipLoadingOnReload` 預設 false ⇒ 畫面真的閃過 loading，底下
              // 所有 State 一起 dispose。
              //
              // 使用者看到的是「**按了加素材、選好檔，畫面自己刷新一下，
              // 檔案就不見了**」（2026-09-29）——選檔對話框開著的那段時間
              // 剛好夠碰上一次。
              skipLoadingOnReload: true,
              loading: () => const Center(child: CircularProgressIndicator()),
              // 「你還不是這塊板的成員」**不是錯誤，是狀態**——房裡的人本來
              // 就不自動是板成員（艾斯維爾裁決 A+）。畫成紅色的錯誤 + 重試
              // 按鈕的話，看的人會一直按那顆按鈕，而它一百次都不會成功。
              error: (e, _) => e is BoardAccessException
                  ? _NotAMember(error: e)
                  : ErrorState(error: e, onRetry: () => _reloadBoard()),
              data: (snap) {
                final objectives = snap.sortedObjectives;
                if (objectives.isEmpty) return _emptyBoard(context);

                // 判準在 model（`defaultObjective`）——「進板先看哪一個」
                // 是規格不是版面細節，放這裡的話它會與測試分開演化
                //
                // 被指名要打開某張卡時（`?task=`），先跳到那張卡所屬的週期：
                // 少了這一步，抽屜開在前景、背景卻停在預設週期，看起來像
                // 「卡不在這塊板上」。
                final selected = objectives.firstWhere(
                  (o) => o.id == _selectedObjectiveId,
                  orElse: () =>
                      objectiveOfTask(snap, widget.focusTaskId) ??
                      defaultObjective(objectives)!,
                );
                return LayoutBuilder(builder: (context, c) {
                  // 窄螢幕收掉左欄，只留展開的那一條
                  final wide = c.maxWidth >= 900;
                  _narrow = !wide;
                  final detail = _objectivePane(context, snap, selected);
                  final board = wide
                      ? Row(
                          crossAxisAlignment: CrossAxisAlignment.stretch,
                          children: [
                            SizedBox(
                              width: 300,
                              child: _objectiveList(
                                  context, snap, objectives, selected),
                            ),
                            Container(width: 1, color: s.hairline),
                            Expanded(child: detail),
                          ],
                        )
                      : Column(
                          crossAxisAlignment: CrossAxisAlignment.stretch,
                          children: [
                            _objectiveSwitcher(context, objectives, selected),
                            Expanded(child: detail),
                          ],
                        );

                  // 🔑 **抽屜是浮起來的，不是版面裡的一欄。**
                  //
                  // 設計稿 artboard 03 畫得很清楚：抽屜底下那塊板是**被遮罩
                  // 的**（`opacity: .35`），不是被擠窄的。第一版做成 Row 的
                  // 第三欄，結果在 1267px 的視窗上中間只剩 274px——「未分類」
                  // 四個字直排成一行，30px 的標題把整欄吃光。
                  //
                  // 板的寬度**不該由抽屜開不開決定**：同一塊板在抽屜開闔之間
                  // 重排一次，讀的人會失去自己剛才在看哪一張卡。
                  return Stack(children: [
                    board,
                    // 抽屜與遮罩一起淡入淡出。**不做位移**：位移吃的是整塊
                    // child，遮罩跟著移開會在左緣露出一條沒遮到的板
                    Positioned.fill(
                      child: UepReveal(
                        child: _drawer(context, snap, c.maxWidth),
                      ),
                    ),
                  ]);
                });
              },
            ),
          ),
        ],
      );

    // 抽屜畫得出來時，系統返回只關抽屜（條件與 [_drawer] 相同：卡不在了
    // 就沒有抽屜，返回照常）
    final openTask = async.value?.tasks[_openTaskId];
    final drawerOpen = openTask != null && !openTask.deleted;

    final page = Scaffold(
      backgroundColor: s.bg,
      // 已收尾的板整塊降飽和——顏色在這塊板上都是「誰在上面、還要做什麼」，
      // 而這裡兩件事都已經結束了。它是歷史，不是待辦
      body: _settled
          ? ColorFiltered(
              colorFilter: const ColorFilter.matrix(_desaturate35),
              child: body,
            )
          : body,
    );
    return PopScope(
      canPop: !drawerOpen,
      onPopInvokedWithResult: (didPop, _) {
        if (!didPop && mounted) setState(() => _openTaskId = null);
      },
      child: page,
    );
  }


  /// 拖曳排序。
  ///
  /// ⚠️ **只有看到完整清單時才准拖。**
  ///
  /// `reorder` 只更新傳進去的那些 id，**沒傳的卡 `order_index` 完全不動**。
  /// 所以篩選（例如「只看孤兒」）之下拖動不會弄丟任何卡，它會產生
  /// **重複而交錯的 order_index**：送出的那幾張拿到 0、1、2，畫面外那些
  /// 還停在原本的 0、1、2。之後讀出來的順序就是未定義的。
  ///
  /// 那比資料遺失更難查——**沒有任何一列是錯的，錯的是它們之間的關係**，
  /// 而畫面上只會顯得「順序怪怪的」，不像出過事。
  ///
  /// 這道守門只能在 UI：Hub 分不出「你只想動這兩張」與「你被篩選矇住了」，
  /// 而前者是合法的部分排序，擋掉它是錯的。
  /// ⚠️ 排除 `_orphansOnly` 原本只是「篩選過的清單拖曳沒有意義」，但它
  /// 同時守住了另一件事：**篩選過的清單送出去就是子集合**，而 Hub 依收到
  /// 的順序寫 order_index，沒送的保留舊值 ⇒ 兩批號碼交錯，順序變成未定義
  /// （@審核用Codex-2 #411 第 3 條）。拿掉這個條件的人要先解決那一半。
  ///
  /// 卡片篩選（[_filter]）是同一個理由：篩過的清單就是子集合。
  ///
  /// 手機（平台偵測回 null）一律不給拖：卡片按下即拖會把上下滑動變成重排
  /// 並寫回 Hub。長按搬移不受影響。
  bool get _canReorder =>
      ref.read(appPlatformProvider) != null &&
      !_readOnly &&
      !_orphansOnly &&
      !_filter.isActive &&
      _boardIdOrNull != null;

  /// 把 [ids] 依 Flutter 的 old/new index 語意搬一格，然後整批送出。
  ///
  /// Hub 是整批套用（有一張不屬於這塊板就整批退回），所以這裡不做樂觀更新
  /// 之外的補償：成功就重拉，失敗就重拉——兩種情況畫面都會回到 Hub 說的
  /// 那個順序，不會停在一個只有本機看得到的排列上。
  /// [to] 是 `onReorderItem` 的語意：**移除之後**的最終位置。
  Future<void> _reorder(String kind, List<String> ids, int from, int to) =>
      _reorderIds(kind, reorderedIdsAt(ids, from, to));

  Future<void> _reorderIds(String kind, List<String> next) async {
    try {
      await ref.read(boardsApiProvider).reorder(
            _boardIdOrNull!,
            sessionKey: ref.read(appConfigProvider).deviceKey,
            kind: kind,
            ids: next,
          );
    } on ApiException catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context)
          .showSnackBar(SnackBar(content: Text(e.message)));
    }
    _reloadBoard();
  }

  /// 畫面上只排得動一部分時用這條：[all] 是這個範疇裡的每一個 id，
  /// [movable] 是拖得動的那幾個。拖曳算在 [movable] 上，送出去的是完整順序。
  Future<void> _reorderPartial(String kind, List<String> all,
      List<String> movable, int from, int to) =>
      _reorderIds(kind, spliceOrder(all, reorderedIdsAt(movable, from, to)));

  /// 可拖曳的卡片清單。不能拖時退回原本的 Column——**不要留一個拖不動的
  /// 拖曳把手**，那比沒有把手更讓人以為壞了。
  Widget _taskList(BoardSnapshot snap, List<BoardTask> tasks,
      {required bool frozen}) {
    // 拖曳也是寫入（`reorder` 會改 order_index）⇒ 凍結的週期裡連把手都
    // 不給，不然拖一次就是一次 409 再彈回原位
    if (!_canReorder || frozen || tasks.length < 2) {
      return Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [for (final t in tasks) _movableCard(snap, t, frozen)],
      );
    }
    return ReorderableListView(
      shrinkWrap: true,
      physics: const NeverScrollableScrollPhysics(),
      buildDefaultDragHandles: false,
      onReorderItem: (from, to) => _reorder(
          'task', [for (final t in tasks) t.id], from, to),
      children: [
        for (var i = 0; i < tasks.length; i++)
          ReorderableDragStartListener(
            key: ValueKey(tasks[i].id),
            index: i,
            child: _movableCard(snap, tasks[i], frozen),
          ),
      ],
    );
  }

  // ---------- 拖曳搬卡 ----------
  //
  // 互動：同一張卡上**按下就拖＝清單內重排**（ReorderableDragStartListener，
  // 立即起拖）；**按住不動約 0.3 秒再拖＝搬家**（LongPressDraggable），可放到
  // 同週期的其他開著的階段，或左欄某個進行中的週期。兩者在手勢競技場裡
  // 互斥：先位移的是重排，先計時到的是搬家，不會同時觸發。

  /// 這張卡現在拖得走嗎。凍結的週期底下任何寫入都 409，所以不給。
  bool _canMoveByDrag(BoardTask t, bool frozen) =>
      !_readOnly && !frozen && _boardIdOrNull != null && t.isMovable;

  Widget _movableCard(BoardSnapshot snap, BoardTask t, bool frozen) {
    final card = _taskCard(snap, t, frozen: frozen);
    if (!_canMoveByDrag(t, frozen)) return card;
    final s = context.uep;
    return LongPressDraggable<BoardTask>(
      data: t,
      delay: const Duration(milliseconds: 300),
      onDragStarted: () => setState(() => _draggingTask = t),
      onDragEnd: (_) {
        if (mounted) setState(() => _draggingTask = null);
      },
      childWhenDragging: Opacity(opacity: .35, child: card),
      feedback: Material(
        color: Colors.transparent,
        child: Container(
          width: 300,
          padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 11),
          decoration: BoxDecoration(
            color: s.bgCard,
            border: Border.all(color: UepColors.gold),
            boxShadow: const [
              BoxShadow(blurRadius: 12, color: Color(0x33000000)),
            ],
          ),
          child: Text(t.title,
              maxLines: 2,
              overflow: TextOverflow.ellipsis,
              style: UepText.sans(size: 13.5, color: s.inkTitle)),
        ),
      ),
      child: card,
    );
  }

  /// 把 [child]（一個階段區段）做成搬卡的落點。只有合法的目標接受放下：
  /// 開著的階段、不是這張卡原本待的那份（[canMoveTaskInto]）、週期沒凍結。
  /// 拖曳中合法的落點先淡淡描邊，游標移上去再加亮。
  Widget _stageDropTarget(BoardChecklist c, bool frozen, Widget child) {
    if (_readOnly || frozen) return child;
    bool ok(BoardTask? t) => t != null && canMoveTaskInto(t, c);
    return DragTarget<BoardTask>(
      onWillAcceptWithDetails: (d) => ok(d.data),
      onAcceptWithDetails: (d) => _moveTaskTo(d.data, c.id),
      builder: (_, candidate, _) {
        final hot = candidate.isNotEmpty;
        final armed = ok(_draggingTask);
        return DecoratedBox(
          decoration: BoxDecoration(
            border: Border.all(
              color: hot
                  ? UepColors.gold
                  : armed
                      ? UepColors.gold.withValues(alpha: .35)
                      : Colors.transparent,
              width: hot ? 2 : 1,
            ),
          ),
          child: child,
        );
      },
    );
  }

  /// 這個階段現在能不能新增素材。「新增素材」按鈕與 OS 檔案拖放共用這一個
  /// 判斷：新增只有房軸有（附件要上傳到一間房），凍結或唯讀時都收。
  bool _canAddStageFile(bool frozen) =>
      !(_readOnly || frozen || widget.roomId == null || _actions == null) &&
      _boardIdOrNull != null;

  /// 這個階段現在能不能「從檔案庫挑」。與 [_canAddStageFile] 同一組唯讀／
  /// 凍結條件，但**不要求房軸**：從庫裡挑不必上傳，板軸的寫入身分
  /// （session key，見 [_actions]）足以呼叫掛接。
  bool _canPickStageFile(bool frozen) =>
      !(_readOnly || frozen || _actions == null) && _boardIdOrNull != null;

  /// 把 [child]（一個階段區段）做成 OS 檔案的落點，放下的檔案掛成該階段的
  /// 素材。不能新增素材時不掛（[StageFileDropTarget] 收到 null 就原樣回傳）。
  Widget _stageFileDropTarget(BoardChecklist c, bool frozen, Widget child) {
    return StageFileDropTarget(
      onDrop: !_canAddStageFile(frozen)
          ? null
          : (items) => dropAttachStageFiles(
                context,
                boardId: _boardIdOrNull!,
                checklistId: c.id,
                roomId: widget.roomId!,
                actions: _actions!,
                items: items,
              ),
      child: child,
    );
  }

  /// 拖到階段上放下：等同「搬到別處」，只是目標已經由落點決定。
  /// 新卡接在目標階段最後面——Hub 沒有「建卡時指定位置」，要放到放下的位置
  /// 得再等重拉後補一次 reorder，那條路失敗時會留下半套順序，所以不做。
  Future<void> _moveTaskTo(BoardTask t, String targetChecklistId) async {
    final actions = _actions;
    if (actions == null) return;
    final newId = await runBoardAction(
      context,
      () => actions.moveTask(
        t.id,
        targetChecklistId: targetChecklistId,
        title: t.title,
        description: t.description,
        priority: t.priority,
      ),
    );
    if (!mounted) return;
    // newId 為 null：失敗（runBoardAction 已經說過）或沒有可用身分
    if (newId != null) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(AppLocalizations.of(context).boardTaskMovedToast)));
    }
    _reloadBoard();
  }

  /// 左欄週期這個落點收不收 [data]（卡或階段）。
  bool _objectiveAccepts(Object? data, BoardObjective o) => switch (data) {
        BoardTask t => t.isMovable,
        BoardChecklist c => canMoveChecklistInto(c, o),
        _ => false,
      };

  /// 階段拖到左欄某個週期上放下：整段（連底下的卡）搬過去。
  Future<void> _dropChecklistOnObjective(
      BoardChecklist c, BoardObjective o) async {
    final actions = _actions;
    if (actions == null) return;
    final done = await runBoardAction<bool>(context, () async {
      await actions.moveChecklist(c.id, objectiveId: o.id);
      return true;
    });
    if (!mounted) return;
    if (done == true) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content:
              Text(AppLocalizations.of(context).boardChecklistMoved(o.title))));
    }
    _reloadBoard();
  }

  /// 把 [handle]（階段標題列上的一塊）做成長按拖曳的起點。
  /// 與卡一致：按住約 0.3 秒再拖；立即位移則仍是把手的同週期重排。
  Widget _stageDragSource(BoardChecklist c, Widget handle) {
    final s = context.uep;
    return LongPressDraggable<BoardChecklist>(
      data: c,
      delay: const Duration(milliseconds: 300),
      onDragStarted: () => setState(() => _draggingChecklist = c),
      onDragEnd: (_) {
        if (mounted) setState(() => _draggingChecklist = null);
      },
      feedback: Material(
        color: Colors.transparent,
        child: Container(
          width: 260,
          padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 11),
          decoration: BoxDecoration(
            color: s.bgCard,
            border: Border.all(color: UepColors.gold),
            boxShadow: const [
              BoxShadow(blurRadius: 12, color: Color(0x33000000)),
            ],
          ),
          child: Text(c.title,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: UepText.sans(
                  size: 14, weight: FontWeight.w600, color: s.inkTitle)),
        ),
      ),
      child: handle,
    );
  }

  /// 拖到左欄某個週期上放下：問要掛到那個週期的哪個階段（同「搬到別處」
  /// 對話框，週期已預選）。
  Future<void> _dropOnObjective(BoardTask t, BoardObjective o) async {
    final boardId = _boardIdOrNull;
    if (boardId == null) return;
    final newId = await showBoardMoveDialog(
      context,
      task: t,
      boardId: boardId,
      roomId: widget.roomId,
      initialObjectiveId: o.id,
    );
    if (!mounted) return;
    if (newId != null) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(AppLocalizations.of(context).boardTaskMovedToast)));
    }
    _reloadBoard();
  }

  /// 這塊板是不是唯讀的歷史。
  ///
  /// 🔴 **v2 遷移必改：訊號源會變，但這裡不會有任何地方報錯。**
  ///
  /// v1 是一房一板，房封存了板就沒有別的入口，所以「房封存 ⇒ 板唯讀」成立。
  /// **v2 把這條反過來**（`BOARD_DESIGN.md` §3.2 + 驗收條件 2）：
  ///
  /// > room 封存：該 room 唯讀；**Board 仍可從其他 room 或 Board Library 編輯**。
  ///
  /// 一塊 Board 掛 A、B 兩房，A 封存後 B 照樣在寫它。屆時這個 getter 會讓
  /// 從 A 進來的人看到一塊整片變灰、動作全收的板——**而那塊板是活的**。
  /// 畫面說了一件不成立的事，而且不會有任何測試或例外抓得到。
  ///
  /// ⇒ Hub 一有 `board.status` 就改看它。§11 的遷移八步沒有一步會撞到這裡，
  /// 所以這段註解是它唯一的守衛。
  /// 板自己是不是已收尾（有結局）。
  ///
  /// ⚠️ **不是房間的。** 曾經看的是 `roomDetailProvider` 的房狀態，那在 v2
  /// 是錯的軸：一塊板掛在 A（已封存）與 B（活著）兩間房時，從 A 進來的人
  /// 會看到一塊整片變灰、動作全收的板——**而那塊板是活的**。畫面說了一件
  /// 不成立的事，沒有任何測試或例外抓得到。
  ///
  /// 看 delta 的 `board.outcome`；板沒有封存狀態了。
  bool get _settled => _watchBoard().value?.isSettled ?? false;

  /// 週期凍結時那一行短提示。沒凍結就是空字串。
  ///
  /// **判準在 model（`BoardObjective.frozen`），這裡只負責挑話講**——
  /// 「已取消」與「已完成」要講的是另一句：這兩種週期**打不回**（Hub 只讓
  /// review／verified 走 reopen），叫人去打回是把他送去按一顆必然失敗的
  /// 按鈕。
  String _frozenHint(BuildContext context, BoardObjective o) {
    final l10n = AppLocalizations.of(context);
    return switch (o.status) {
      'review' => l10n.boardObjectiveFrozenHint(l10n.boardObjectiveStateReview),
      // 上過板的週期打不回：不能叫人去按那顆不存在的按鈕
      'verified' when o.releaseLocked => l10n.boardObjectiveFrozenLocked,
      'verified' =>
        l10n.boardObjectiveFrozenHint(l10n.boardObjectiveStateVerified),
      'done' => l10n.boardObjectiveFrozenDone,
      'cancelled' => l10n.boardObjectiveFrozenCancelled,
      _ => '',
    };
  }

  /// 詳情抽屜。**卡不在了就自己關掉**——它可能被刪掉、或被別人移走，
  /// 留一個指向不存在的卡的抽屜會定在最後一次的畫面上不動。
  Widget? _drawer(BuildContext context, BoardSnapshot snap, double maxWidth) {
    if (_openTaskId == null) return null;
    final task = snap.tasks[_openTaskId];
    if (task == null || task.deleted) return null;
    void close() => setState(() => _openTaskId = null);
    // 抽屜是從卡片開的，而卡片的凍結狀態在它的**祖父層**——週期收尾之後
    // 底下每一張卡都不可寫（Hub 409 `objective_closed`）。這裡不查的話，
    // 板面上的入口都收了，抽屜裡那一排照樣按得下去
    final objective = objectiveOfTask(snap, task.id);
    final frozen = objective?.frozen ?? false;
    // 回的是抽屜的內容，疊放與過場由呼叫端的 [UepReveal] 負責。
    // `SizedBox.expand`：外面那層疊法給的是鬆約束，不撐開的話遮罩的高度會
    // 縮成抽屜那麼高，底下的板就露出來了
    return SizedBox.expand(
      child: Row(children: [
          // 遮罩：點板子的任何地方就關掉抽屜。**它同時是那句「底下這塊還在，
          // 只是現在不是主角」**——設計稿用 opacity .35 講同一件事
          Expanded(
            child: GestureDetector(
              onTap: close,
              child: ColoredBox(
                color: Colors.black.withValues(alpha: .45),
              ),
            ),
          ),
          BoardTaskDrawer(
            roomId: widget.roomId,
            boardId: _boardIdOrNull ?? '',
            task: task,
            // 抽屜不吃滿整個視窗：留一段板子看得到，才知道自己還在板上
            width: maxWidth < 480 ? maxWidth : 420,
            checklistTitle: snap.checklists[task.checklistId]?.title ?? '',
            assigneeName: _assigneeName(task),
            readOnly: _readOnly || frozen,
            // 點依賴／影響裡的卡：切換抽屜，並把背景帶到那張卡所屬的週期
            onOpenTask: (id) => setState(() {
              _openTaskId = id;
              final o = objectiveOfTask(snap, id);
              if (o != null) _selectedObjectiveId = o.id;
            }),
            // 唯讀的兩個來源要講不同的話：封存是「這塊板結束了」，凍結是
            // 「這個週期收尾了，打回就能再改」——後者有下一步
            readOnlyReason:
                frozen && objective != null ? _frozenHint(context, objective) : '',
            onClose: close,
          ),
        ],
      ),
    );
  }

  /// 被指定者的顯示名稱。
  ///
  /// ⚠️ 從**現在還在房裡的人**查，查不到就是 null。Hub 刻意不為
  /// `assignee_participant_id` 存名字快照——指定是「現在該由誰做」，
  /// 人不在了就該看得出這個指定已經沒有意義。
  String? _assigneeName(BoardTask task) {
    final id = task.assigneeParticipantId;
    if (id == null) return null;
    // 沒有房就沒有成員名冊可查。指定者的名字本來就只從「現在還在房裡的
    // 人」查得到，這裡回 null 與「人已經不在了」是同一種答案
    if (widget.roomId == null) return null;
    final members = ref.read(roomDetailProvider(widget.roomId!)).value
            ?.participants ??
        const [];
    for (final p in members) {
      if (p.id == id && p.isActive) return p.displayName;
    }
    return null;
  }

  /// 頁首（設計稿 artboard 01，56px）。
  ///
  /// **「← 回到聊天室」是這條列存在的主要理由**：board 是全頁，沒有這個入口
  /// 就只剩系統返回鍵。房名跟著，讓人知道自己在哪個房間的板上
  /// ——桌面版同時開著好幾個房間時，光看板子是分不出來的。
  Widget _header(BuildContext context, BoardSnapshot? snap) {
    final s = context.uep;
    // 從 Library 進來時沒有房。標題退回板上掛著的房名——
    // ⚠️ 這是**權宜**：delta 還沒帶 board.name（已向 Hub 提，房內 #110）。
    // 欄位到了就直接顯示板名，這幾行連同 fallback 一起刪掉。
    final room = widget.roomId == null
        ? null
        : ref.watch(roomDetailProvider(widget.roomId!)).value?.room;
    final attached = snap?.liveRooms.toList() ?? const [];
    final title = TitleWithId(
      // 板有自己的名字了（Hub c72c92d）。房名只是它還沒送到時的退路
      title: snap?.name.isNotEmpty == true
          ? snap!.name
          : (room?.name ??
              (attached.isEmpty
                  ? AppLocalizations.of(context).boardLibraryTitle
                  : attached.first.name)),
      titleStyle: UepText.pageTitle(color: s.inkTitle),
      id: snap?.boardId ?? '',
      showId: ref.watch(appConfigProvider.select((c) => c.devMode)) &&
          snap != null &&
          snap.boardId.isNotEmpty,
    );
    final libraryLabel = Text(AppLocalizations.of(context).boardLibraryTitle,
        style: UepText.mono(size: 10, color: s.inkMute, letterSpacing: 1.6));
    final badges = <Widget>[
      // ⚠️ **「＋ 新週期」不在這裡**，雖然設計稿把它畫在頁首右上。
      //
      // 設計稿那個位置成立的前提是右上角還有 SUPERVISOR 膠囊陪著它；實機上
      // supervisor 多半沒有指定，那顆按鈕就孤懸在一片空白的右上角，
      // 而它作用的對象（Objective 清單）在畫面的最左邊。
      //
      // 移到左欄 `OBJECTIVES` 那一行——**動作要靠近它會產生結果的地方**。
      // 從 Library 進來時改不了東西。**要講出來而且要講對原因**——
      // 不講的話按鈕都在卻按不動；講成「沒有權限」的話人會去找一個
      // 不存在的權限問題
      // 掛接的聊天室。**有掛沒掛是同一個徽章的兩種文字**——它們回答的是
      // 同一個問題（這塊板現在被哪些對話用著），分成兩個元件只會讓其中
      // 一個被忘記更新（艾斯維爾 2026-09-03）。
      //
      // ⚠️ 判準是「**真的有沒有掛活著的房**」，不是「你從板軸進來」。
      // 從前那個徽章寫「唯讀 · 未從聊天室進入」，用 `_boardOnly` 判剛好
      // 成立；文案改成「未掛接聊天室」之後條件沒跟著改，它就變成一句
      // 事實上錯誤的話：板掛著兩間房，從 BOARDS 分頁進去照樣說沒掛。
      if (!_settled)
        _AttachedRoomsBadge(
          count: attached.length,
          onTap: attached.isEmpty
              ? null
              : () => _showAttachedRooms(context, attached),
        ),
      if (_editability == BoardEditability.viewer) ...[
        const SizedBox(width: 8),
        const _ViewerBadge(),
      ],
      // 結局（N-2／N-3）。**只有 owner 看得到這個入口**——宣告「這件事
      // 做完了」是所有權層級的動作，而 Hub 那邊限人類 owner（App 的操作者
      // 本來就是人，所以這裡只判 owner；403 `human_only` 是兜底不是判準）。
      //
      // 已經有結局時它變成一個狀態顯示＋重新打開的入口：**收尾是可逆的**，
      // 不可逆的只有刪除。沒有回頭路的話，人會為了怕按錯而乾脆不收尾，
      // 而那正好讓這個功能等於不存在
      //
      // 🔴 條件從前是「只有 owner 看得到」，於是**非 owner 在任何地方都
      // 看不出這塊板有沒有結局**（Bernie 2026-09-07：封存房回去看時右上角
      // 沒有標記；封存只是最明顯的切面）。結局是**事實**，不是權限——
      // 誰都該看得到，能不能改它才是權限。
      //
      // ⚠️ 這是今天在 App 端的第四次同一個形狀：把「狀態顯示」與「動作
      // 入口」綁在同一個旗標上。前三次是板軸的收尾動作、封存房的指派入口、
      // supervisor 的追蹤入口——症狀都一樣：**東西不見了，畫面上沒有
      // 任何一句話說為什麼**。
      if (_boardIdOrNull != null &&
          (snap?.myRole == 'owner' || (snap?.outcome ?? '').isNotEmpty)) ...[
        const SizedBox(width: 8),
        _OutcomePill(
          outcome: snap?.outcome ?? '',
          // 非 owner 是唯讀展示。**畫一顆按下去 403 的膠囊比不畫更糟**：
          // 他會以為自己該有辦法改，然後去找那個辦法
          onTap: snap?.myRole == 'owner'
              ? () => showBoardOutcomeDialog(
                    context,
                    boardId: _boardIdOrNull!,
                    current: snap?.outcome ?? '',
                  )
              : null,
          // 前置條件由 server 判、UI 只轉述（`outcome_eligible`）。已經
          // 收尾的走 reopen，那條不受前置管，所以 blockReason 是空的
          blockReason: (snap != null && !snap.canDeclareOutcome)
              ? snap.outcomeBlockReason
              : '',
          // 從沒掛過房的板宣告不了結局，改給 owner 一個「放棄」（直接刪除）
          onAbandon: snap?.myRole == 'owner' &&
                  snap != null &&
                  !snap.canDeclareOutcome &&
                  snap.outcomeBlockReason == 'never_attached'
              ? () async {
                  final deleted = await confirmAndDeleteBoard(
                    context,
                    ref,
                    boardId: _boardIdOrNull!,
                    boardName: snap.name,
                    abandon: true,
                  );
                  if (deleted && context.mounted) context.go('/rooms');
                }
              : null,
        ),
      ],
      // supervisor 只在真的有指定時出現。沒有指定就不畫一個空殼——
      // 「沒有人在收摘要」與「有人但名字讀不到」不是同一件事
      // ⚠️ **沒有指定時也要有入口**，只是換一句話。舊版只在有 supervisor
      // 時畫這顆膠囊，於是「指派一個人來看著」這件事在畫面上完全不存在
      // ——功能做了，但沒有人找得到它
      // ⚠️ **板軸不畫 SUPERVISOR。** Supervisor 是 per-room 的
      // （艾斯維爾 2026-09-03），而板軸上沒有「這一間房」可言——在這裡
      // 給一個指派入口，等於在那條契約上開一個後門，而那個後門看起來
      // 跟正門一樣。板掛三間房就有三個 supervisor，板軸要顯示的是彙整
      // （另一張票），不是一個可以指派的位置
      if (!_boardOnly && _boardIdOrNull != null) ...[
        const SizedBox(width: 8),
        _SupervisorPill(
          // 房軸站在某一間房裡，那就講**這間房**的 supervisor——
          // Supervisor 是 per-room 的，板上那個是另一回事
          // ⚠️ 這裡曾經有一條退路：房軸拿不到時改讀頂層 `snap.supervisor`。
          // 那個欄位讀的是 server 的 `board.supervisor_*`，而它**恆空**
          // （2026-09-05 查生產庫 0 筆），所以那條退路從來沒有退到任何
          // 東西——留著只會讓人以為板層級還有一份 supervisor 可以退。
          // 板軸的彙整在 supervisor 面板裡，唯讀（`roomSupervisors`）
          name: _roomSupervisor(snap)?.displayName ?? '',
          onTap: () => showSupervisorPanel(context,
              boardId: _boardIdOrNull!, roomId: widget.roomId),
        ),
      ],
    ];
    final actions = <Widget>[
      // 檔案庫（這塊板用過的檔）。和設定鈕同一種形式：頁首鈕進子路由。
      // 所有成員都進得去；寫入權限在檔案庫頁裡另判
      if (_boardIdOrNull != null) ...[
        const SizedBox(width: 8),
        IconButton(
          key: const ValueKey('board-files-entry'),
          tooltip: AppLocalizations.of(context).boardFilesTitle,
          visualDensity: VisualDensity.compact,
          icon: Icon(Icons.folder_open_outlined, size: 18, color: s.inkSoft),
          onPressed: () => context.go(widget.roomId != null
              ? '/rooms/${widget.roomId}/board/files'
                  '?board=${_boardIdOrNull!}'
              : '/boards/${_boardIdOrNull!}/files'),
        ),
      ],
      // 設定鈕固定在最右：上面那排徽章（聊天室、Supervisor）排在它左邊。
      // 所有成員都進得去——非 owner 看到的是唯讀與貢獻紀錄
      if (_boardIdOrNull != null) ...[
        const SizedBox(width: 8),
        IconButton(
          tooltip: AppLocalizations.of(context).boardSettingsTitle,
          visualDensity: VisualDensity.compact,
          icon: Icon(Icons.settings_outlined, size: 18, color: s.inkSoft),
          onPressed: () => context.go(widget.roomId != null
              ? '/rooms/${widget.roomId}/board/settings'
                  '?board=${_boardIdOrNull!}'
              : '/boards/${_boardIdOrNull!}/settings'),
        ),
      ],
    ];
    // 從房間進來：回得去
    final back = <Widget>[
      if (widget.roomId != null) ...[
        _HeaderAction(
          label: AppLocalizations.of(context).boardBackToRoom,
          onTap: () => context.go('/rooms/${widget.roomId}'),
        ),
        const SizedBox(width: 16),
        Container(width: 1, height: 20, color: s.hairline),
        const SizedBox(width: 16),
      ],
    ];
    final decoration = BoxDecoration(
      color: s.bgSoft,
      border: Border(bottom: BorderSide(color: s.hairline)),
    );
    return LayoutBuilder(builder: (context, c) {
      if (c.maxWidth >= 900) {
        return Container(
          height: 56,
          padding: const EdgeInsets.symmetric(horizontal: 18),
          decoration: decoration,
          child: Row(children: [
            ...back,
            Flexible(child: title),
            const SizedBox(width: 12),
            libraryLabel,
            const Spacer(),
            ...badges,
            ...actions,
          ]),
        );
      }
      // 窄版兩列：返回／標題／檔案／設定一列，徽章另起一列換行
      return Container(
        padding: const EdgeInsets.fromLTRB(12, 4, 12, 8),
        decoration: decoration,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            ConstrainedBox(
              constraints: const BoxConstraints(minHeight: 44),
              child: Row(children: [
                // 板軸沒有「回到哪間房」，窄版畫面上仍要有路回清單
                if (widget.roomId == null)
                  IconButton(
                    tooltip: AppLocalizations.of(context).commonBack,
                    visualDensity: VisualDensity.compact,
                    icon:
                        Icon(Icons.arrow_back, size: 18, color: s.inkSoft),
                    onPressed: () => context.go('/rooms'),
                  )
                else ...[
                  // 英文或大字級時這個字很長，不限寬的話右側按鈕會被擠出去
                  ConstrainedBox(
                    constraints:
                        BoxConstraints(maxWidth: c.maxWidth * .35),
                    child: back.first,
                  ),
                  ...back.skip(1),
                ],
                Expanded(child: title),
                ...actions,
              ]),
            ),
            Wrap(
              spacing: 8,
              runSpacing: 6,
              crossAxisAlignment: WrapCrossAlignment.center,
              children: [
                libraryLabel,
                for (final w in badges)
                  if (w is! SizedBox) w,
              ],
            ),
          ],
        ),
      );
    });
  }

  /// 掛接的聊天室列表。**點一間就切過去**——那是這個清單存在的理由：
  /// 板不再屬於單一房間，「它還被哪些對話用著」只有這裡看得到。
  ///
  /// 已解除掛接的房**照樣列出來但標明**：那段歷史真的發生過，而「從來沒掛過」
  /// 與「掛過又拿掉了」是兩件事。
  Future<void> _showAttachedRooms(
      BuildContext context, List<AttachedRoom> rooms) {
    return showDialog<void>(
      context: context,
      builder: (ctx) {
        final s = ctx.uep;
        return SimpleDialog(
          backgroundColor: s.bgCard,
          title: Text(AppLocalizations.of(ctx).boardAttachedRoomsTitle,
              style: UepText.itemTitle(color: s.inkTitle)),
          children: [
            for (final r in rooms)
              SimpleDialogOption(
                onPressed: r.detached
                    ? null
                    : () {
                        Navigator.of(ctx).pop();
                        context.go('/rooms/${r.id}');
                      },
                child: Row(children: [
                  Text('◫',
                      style: UepText.mono(
                          size: 10.5,
                          color: r.detached ? s.inkMute : s.inkSoft)),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      r.name.isEmpty
                          ? AppLocalizations.of(ctx).commonUnnamed
                          : r.name,
                      style: UepText.serif(
                        size: 13.5,
                        color: r.detached ? s.inkMute : s.ink),
                    ),
                  ),
                  // 現在站在哪一間，講出來——不然點進去會發現「怎麼沒動」
                  if (r.id == widget.roomId)
                    MonoLabel(AppLocalizations.of(ctx).boardRoomCurrent,
                        size: 8.5, letterSpacing: 1.0),
                  if (r.detached)
                    MonoLabel(AppLocalizations.of(ctx).boardRoomDetached,
                        size: 8.5, letterSpacing: 1.0),
                  if (!r.detached && r.status == 'archived')
                    MonoLabel(AppLocalizations.of(ctx).boardBadgeArchived,
                        size: 8.5, letterSpacing: 1.0),
                ]),
              ),
          ],
        );
      },
    );
  }

  /// 這間房綁的 supervisor（板軸進來時沒有「這間房」可言 ⇒ null）。
  BoardActorRef? _roomSupervisor(BoardSnapshot? snap) =>
      widget.roomId == null
          ? null
          : snap?.attachedRooms[widget.roomId!]?.supervisor;

  // ---------- 左：Objective 清單 ----------

  Widget _objectiveList(BuildContext context, BoardSnapshot snap,
      List<BoardObjective> objectives, BoardObjective selected,
      {VoidCallback? onPicked}) {
    final s = context.uep;
    // 未分類在左欄只出現一次：使用中的那頁。已完成的未分類頁是歷史，
    // 從週期內的頁面切換進去，不混進「已完成」名單
    final inboxId = snap.currentInbox?.id;
    final active = objectives
        .where((o) => o.status != 'done' && (!o.isInbox || o.id == inboxId))
        .toList();
    final done =
        objectives.where((o) => o.status == 'done' && !o.isInbox).toList();
    // 看著未分類的任何一頁，左欄都亮「未分類」那一列
    bool isSelected(BoardObjective o) =>
        o.id == selected.id || (o.isInbox && selected.isInbox);

    // 左欄的底色比主區暗一階——它是索引不是內容，退後一層才不會跟右邊搶
    return Container(
      color: s.bgSoft,
      child: ListView(
        padding: EdgeInsets.zero,
        children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(16, 14, 12, 11),
            child: Row(children: [
              Expanded(
                child: MonoLabel(
                    AppLocalizations.of(context)
                        .boardObjectiveActiveCount(active.length),
                    color: s.inkMute, letterSpacing: 2.2),
              ),
              if (!_readOnly && (_actions?.canAddObjective ?? false))
                _BarButton(
                    label: AppLocalizations.of(context).boardNewObjective,
                    onTap: () {
                      // 窄版在底部面板裡：先收面板再開對話框，
                      // 不然建立完面板還停在舊的清單上
                      onPicked?.call();
                      _create('objective');
                    }),
            ]),
          ),
          if (_canReorder && active.length > 1)
            ReorderableListView(
              shrinkWrap: true,
              physics: const NeverScrollableScrollPhysics(),
              buildDefaultDragHandles: false,
              // ⚠️ 畫面上只有 active 那幾條拖得動，但**送出去的是完整順序**。
              // 只送子集合的話，沒送的那些保留舊 order_index ⇒ 兩批號碼交錯，
              // 而沒有任何一列是錯的，錯的是它們之間的關係
              // （@開發 Novia (Hub) 2026-09-02，@審核用Codex-2 #411 第 3 條）。
              // 已完成的週期留在原位，不會被這次拖曳擠到最後
              onReorderItem: (from, to) => _reorderPartial(
                  'objective',
                  // ⚠️ 母體是**這塊板上每一個沒被刪掉的週期**，含被取消的
                  // 那些。`objectives` 走的是 sortedObjectives，那條會濾掉
                  // cancelled——送那一份的話 Hub 的全集檢查會回 409
                  // `reorder_incomplete`（Hub `510d6ed` 起），而在那之前
                  // 它是靜默的：被取消的週期保留舊 order_index，與新的
                  // 0、1、2 直接重疊
                  snap.allObjectiveIdsInOrder,
                  [for (final o in active) o.id],
                  from,
                  to),
              children: [
                for (var i = 0; i < active.length; i++)
                  ReorderableDragStartListener(
                    key: ValueKey(active[i].id),
                    index: i,
                    child: _objectiveTile(
                        context, snap, active[i], isSelected(active[i]),
                        onPicked: onPicked),
                  ),
              ],
            )
          else
            for (final o in active)
              _objectiveTile(context, snap, o, isSelected(o),
                  onPicked: onPicked),
          // 完成的週期退成一份名單：它們不再需要被點開，但要看得到做過什麼
          if (done.isNotEmpty) ...[
            Padding(
              padding: const EdgeInsets.fromLTRB(16, 22, 16, 10),
              child: MonoLabel(
                  AppLocalizations.of(context)
                      .boardObjectiveDoneCount(done.length),
                  color: s.inkMute, letterSpacing: 2.2),
            ),
            Opacity(
              opacity: .5,
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  for (final o in done)
                    UepTap(
                      onTap: () {
                        setState(() => _selectedObjectiveId = o.id);
                        onPicked?.call();
                      },
                      child: Padding(
                        padding: const EdgeInsets.fromLTRB(16, 3, 16, 3),
                        child: Text(o.title,
                            overflow: TextOverflow.ellipsis,
                            style:
                                UepText.sans(size: 13.5, color: s.inkSoft)),
                      ),
                    ),
                ],
              ),
            ),
          ],
          // 想法板放在左欄最下面：它是這塊板的**旁邊**，不是某個週期底下的
          // 東西。放進週期裡的話，「還沒想好要放哪個週期」的想法就無處可去
          // ——而那正是它存在的理由
          if (_boardIdOrNull != null) ...[
            const SizedBox(height: 26),
            Padding(
              padding: const EdgeInsets.fromLTRB(16, 0, 16, 0),
              child: ScratchpadSection(
                boardId: _boardIdOrNull!,
                canEdit: !_readOnly,
                // 房軸進來的就留在房軸——否則左欄會跳去 BOARDS 分頁
                roomId: widget.roomId,
              ),
            ),
          ],
          const SizedBox(height: 24),
        ],
      ),
    );
  }

  /// 窄版的週期切換列：左欄收掉之後唯一的入口。點開底部面板，
  /// 裡面就是寬版左欄的同一份清單（選取走同一條 `_selectedObjectiveId`）。
  Widget _objectiveSwitcher(BuildContext context,
      List<BoardObjective> objectives, BoardObjective selected) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    return Material(
      color: s.bgSoft,
      child: UepTap(
        key: const ValueKey('board-objective-switcher'),
        onTap: () => _openObjectivePicker(context, selected),
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 10),
          decoration: BoxDecoration(
            border: Border(bottom: BorderSide(color: s.hairline)),
          ),
          child: Row(children: [
            MonoLabel(l10n.boardObjectiveLabel,
                color: s.inkMute, letterSpacing: 2.2),
            const SizedBox(width: 12),
            Expanded(
              child: Text(selected.title,
                  overflow: TextOverflow.ellipsis,
                  style: UepText.sans(
                      size: 14.5,
                      weight: FontWeight.w600,
                      color: s.inkTitle)),
            ),
            Icon(Icons.arrow_drop_down, color: s.inkMute),
          ]),
        ),
      ),
    );
  }

  Future<void> _openObjectivePicker(
      BuildContext context, BoardObjective fallback) {
    return showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      constraints: BoxConstraints(
          maxHeight: MediaQuery.of(context).size.height * .8),
      builder: (sheetContext) => Consumer(builder: (_, sheetRef, _) {
        // 面板開著時板會重算（建立、排序），用自己的 ref 跟著看，
        // 不停在開啟當下的快照
        final snap = (widget.roomId != null
                ? sheetRef.watch(boardProvider(widget.roomId!))
                : sheetRef.watch(boardByIdProvider(widget.boardId!)))
            .value;
        if (snap == null) return const SizedBox.shrink();
        final objectives = snap.sortedObjectives;
        if (objectives.isEmpty) return const SizedBox.shrink();
        final selected = objectives.firstWhere(
            (o) => o.id == _selectedObjectiveId,
            orElse: () => objectives.any((o) => o.id == fallback.id)
                ? fallback
                : objectives.first);
        return _objectiveList(context, snap, objectives, selected,
            onPicked: () => Navigator.of(sheetContext).pop());
      }),
    );
  }

  Widget _objectiveTile(BuildContext context, BoardSnapshot snap,
      BoardObjective o, bool selected, {VoidCallback? onPicked}) {
    final s = context.uep;
    final stats = _statsOf(snap, o);
    // 搬卡的落點：只有進行中（active / review）的週期接受，同
    // [BoardSnapshot.moveTargetObjectives] 與「搬到別處」對話框
    final accepts = !_readOnly &&
        _boardIdOrNull != null &&
        (o.status == 'active' || o.status == 'review');
    final tile = UepTap(
      onTap: () {
        setState(() => _selectedObjectiveId = o.id);
        onPicked?.call();
      },
      child: Container(
        padding: const EdgeInsets.fromLTRB(14, 13, 15, 14),
        decoration: BoxDecoration(
          // 選中不換底色而是**加一層金調**：換 bgCard 會讓它看起來像卡片，
          // 而它是清單的一列
          color: selected ? UepColors.gold.withValues(alpha: .07) : null,
          border: Border(
            left: BorderSide(
              color: selected ? UepColors.gold : Colors.transparent,
              width: 2,
            ),
            bottom: BorderSide(color: s.hairline),
          ),
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Expanded(
                  child: Text(o.title,
                      style: UepText.sans(
                          size: 14.5,
                          weight: FontWeight.w600,
                          height: 1.5,
                          color: o.status == 'done'
                              ? s.inkMute
                              : selected
                                  ? s.inkTitle
                                  : s.ink)),
                ),
                // ⚠️ 這兩個標籤第一版寫反了。`review` 是「送審完、**等人類
                // 確認**」，`verified` 是「已確認、**等人類按完成**」——
                // 兩者都只有人類推得動，所以**兩者都是金色**。
                // 讓 verified 退成灰色會變成畫面主動說「已經好了」，
                // 而那個週期其實還停在倒數第二格（測試端 2026-09-01 指出）。
                if (o.status == 'review') ...[
                  const SizedBox(width: 9),
                  _ObjectiveBadge(
                      label: AppLocalizations.of(context).boardAwaitVerify,
                      gold: true),
                ] else if (o.status == 'verified') ...[
                  const SizedBox(width: 9),
                  _ObjectiveBadge(
                      label: AppLocalizations.of(context).boardAwaitClose,
                      gold: true),
                ],
              ],
            ),
            const SizedBox(height: 9),
            Row(children: [
              Text(
                o.status == 'done'
                    ? AppLocalizations.of(context)
                        .boardObjectiveSummaryEnded(stats.summary(context))
                    : stats.summary(context),
                style: UepText.mono(size: 10, color: s.inkMute),
              ),
              // 孤兒直接寫在清單上——它是「看起來有人在做、實際上沒有」，
              // 價值全在於有人在點開之前就注意到
              if (stats.orphans > 0) ...[
                const SizedBox(width: 8),
                _Dot(color: s.inkMute),
                const SizedBox(width: 8),
                Text(
                    AppLocalizations.of(context)
                        .boardEntryHintOrphans(stats.orphans),
                    style:
                        UepText.mono(size: 10, color: UepColors.error)),
              ],
            ]),
            const SizedBox(height: 9),
            // 2px 的進度條：清單上唯一能一眼看出「這條走到哪」的東西
            _ProgressBar(
              ratio: stats.total == 0 ? 0 : stats.done / stats.total,
              color: switch (o.status) {
                'active' => UepColors.gold,
                'review' || 'verified' => UepColors.goldSoft,
                _ => s.inkSoft,
              },
            ),
          ],
        ),
      ),
    );
    if (!accepts) return tile;
    // 同一個落點收兩種東西：卡（active／review 的週期）與階段（只收 active）
    return DragTarget<Object>(
      onWillAcceptWithDetails: (d) => _objectiveAccepts(d.data, o),
      onAcceptWithDetails: (d) {
        final data = d.data;
        if (data is BoardTask) _dropOnObjective(data, o);
        if (data is BoardChecklist) _dropChecklistOnObjective(data, o);
      },
      builder: (_, candidate, _) => DecoratedBox(
        position: DecorationPosition.foreground,
        decoration: BoxDecoration(
          border: Border.all(
            color: candidate.isNotEmpty
                ? UepColors.gold
                : (_draggingTask != null ||
                        (_draggingChecklist != null &&
                            canMoveChecklistInto(_draggingChecklist!, o)))
                    ? UepColors.gold.withValues(alpha: .35)
                    : Colors.transparent,
            width: candidate.isNotEmpty ? 2 : 1,
          ),
        ),
        child: tile,
      ),
    );
  }

  // ---------- 右：單一 Objective 展開 ----------

  Widget _objectivePane(
      BuildContext context, BoardSnapshot snap, BoardObjective o) {
    final s = context.uep;
    final stats = _statsOf(snap, o);
    final checklists = snap.checklistsOf(o.id);

    // 「只看孤兒」只在橫幅（有孤兒）存在時有退出入口；孤兒歸零或切到沒有
    // 孤兒的週期時橫幅會消失，所以這裡一併回到正常檢視，免得被困在空清單
    if (_orphansOnly && stats.orphans == 0) _orphansOnly = false;

    // 抬頭、說明、進度與孤兒橫幅跟著卡片一起捲（小視窗下它們會吃掉大半個
    // 欄位）；只有篩選列釘在頂端
    return CustomScrollView(
      slivers: [
        SliverToBoxAdapter(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              _objectiveHeader(context, snap, o, stats),
              if (o.status == 'active' && (o.release?.blockedReopened ?? false))
                Padding(
                  padding: const EdgeInsets.fromLTRB(kBoardPaneGutter, 8, kBoardPaneGutter, 0),
                  child: Text(
                      AppLocalizations.of(context).boardReleaseBlockedReopened,
                      style: UepText.mono(size: 11, color: UepColors.error)),
                ),
              if (stats.orphans > 0) _orphanBanner(context, snap, o, stats),
            ],
          ),
        ),
        SliverPersistentHeader(
          pinned: true,
          delegate: _PinnedBarDelegate(
            height: kBoardFilterToggleHeight,
            color: s.bg,
            child: BoardFilterToggle(
              filter: _filter,
              open: _filterOpen,
              onTap: () => setState(() => _filterOpen = !_filterOpen),
            ),
          ),
        ),
        // 收合時條件照樣生效（[_filter] 不動），只是不畫輸入列
        if (_filterOpen)
          SliverToBoxAdapter(
            child: BoardFilterBar(
              filter: _filter,
              onChanged: (f) => setState(() => _filter = f),
            ),
          ),
        SliverPadding(
          padding: const EdgeInsets.fromLTRB(kBoardPaneGutter, 8, kBoardPaneGutter, 48),
          sliver: SliverList(
            delegate: SliverChildListDelegate([
              if (_filter.isActive &&
                  _filter.apply(_tasksOf(snap, o)).isEmpty)
                Padding(
                  padding: const EdgeInsets.only(bottom: 12),
                  child: Text(AppLocalizations.of(context).boardFilterNoMatch,
                      key: const ValueKey('board-filter-no-match'),
                      style: UepText.mono(size: 11.5, color: s.inkMute)),
                ),
              // 凍結沿著三層往下傳：Hub 擋的是「這個週期底下的任何寫入」，
              // 所以階段與任務的入口也要一起收（判準在 `o.frozen`，不在
              // 這裡各自比對狀態）
              // 未分類是 Hub 墊的一格、不是使用者排出來的階段：固定排在最前面、
              // 沒有把手；拖曳只重排其餘階段，送出去的仍是含它與被取消階段的
              // 完整順序（見 [_reorderStages]）
              for (final c in checklists)
                if (c.isUncategorised)
                  _looseTasks(context, snap, c, frozen: o.frozen),
              _stageList(context, snap, o,
                  [for (final c in checklists) if (!c.isUncategorised) c]),
              // 空的時候才在這裡再給一次入口——抬頭那顆已經在了，
              // 兩顆一樣的按鈕只會讓人懷疑它們是不是不同的東西
              if (checklists.isEmpty) ...[
                Padding(
                  padding: const EdgeInsets.only(bottom: 12),
                  child: Text(AppLocalizations.of(context).boardNoChecklistYet,
                      style: UepText.mono(size: 11.5, color: s.inkMute)),
                ),
                if (o.acceptsNewChecklists)
                  Align(
                    alignment: Alignment.centerLeft,
                    child: _BarButton(
                      label: AppLocalizations.of(context).boardNewChecklist,
                      onTap: _readOnly
                          ? null
                          : () => _create('checklist',
                              parentId: o.id, parentTitle: o.title),
                    ),
                  ),
              ],
            ]),
          ),
        ),
      ],
    );
  }

  /// 按鈕之間插固定間距，**尾端不留空**——尾端多一格就會讓這排的右緣
  /// 比卡片列往內縮。
  List<Widget> _gapped(List<Widget> items) => [
        for (var i = 0; i < items.length; i++) ...[
          if (i > 0) const SizedBox(width: 8),
          items[i],
        ],
      ];

  /// 階段清單。可以拖就是 ReorderableListView（把手在每段標題列最前面），
  /// 否則退回 Column——不留拖不動的把手。凍結的週期連 `reorder` 都 409，
  /// 所以也不給。
  Widget _stageList(BuildContext context, BoardSnapshot snap, BoardObjective o,
      List<BoardChecklist> stages) {
    if (!_canReorder || o.frozen || stages.length < 2) {
      return Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          for (final c in stages)
            _checklistSection(context, snap, c, frozen: o.frozen),
        ],
      );
    }
    return ReorderableListView(
      shrinkWrap: true,
      physics: const NeverScrollableScrollPhysics(),
      buildDefaultDragHandles: false,
      onReorderItem: (from, to) => _reorderStages(
          snap.allChecklistIdsInOrder(o.id),
          [for (final c in stages) c.id],
          from,
          to),
      children: [
        for (var i = 0; i < stages.length; i++)
          KeyedSubtree(
            key: ValueKey('stage-${stages[i].id}'),
            child: _checklistSection(context, snap, stages[i],
                frozen: o.frozen, reorderIndex: i),
          ),
      ],
    );
  }

  /// 母體是**這個週期底下每一個沒刪掉的階段**，含被取消的與未分類；畫面上
  /// 只有 [movable] 這幾個拖得動，其餘留在原位（同 `_reorderPartial`）。
  Future<void> _reorderStages(
          List<String> all, List<String> movable, int from, int to) =>
      _reorderPartial('checklist', all, movable, from, to);

  /// 週期抬頭（設計稿 artboard 01 右上）：標題、描述、收尾動作、進度。
  ///
  /// 收尾動作放在**標題右邊**而不是另外框一塊——它是這個週期的動作，
  /// 跟標題同一層；獨立成框會變成第四個層級。
  Widget _objectiveHeader(BuildContext context, BoardSnapshot snap,
      BoardObjective o, _Stats stats) {
    final s = context.uep;
    return Container(
      padding: const EdgeInsets.fromLTRB(kBoardPaneGutter, 22, kBoardPaneGutter, 18),
      decoration: BoxDecoration(
        border: Border(bottom: BorderSide(color: s.hairline)),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          // **兩條軸都畫。** 收尾動作（＋階段／送審／確認／結束週期）
          // 的端點都收 `X-Session-Key`，板軸拿得到身分
          // （`BoardActions.forBoard`），沒有理由只給房軸。
          //
          // 🔴 這裡曾經掛著 `if (!_boardOnly)`：那是板軸還沒有 `_actions`
          // 的年代留下的——當時 `_closeoutActions` 第一行就 `_actions!`，
          // 在 build 期炸開會讓**整頁灰掉**（2026-09-03）。後來身分那半
          // 補上了、函式自己也改成先取值再判 null，這道守衛卻沒跟著拆，
          // 於是變成「從 Board 分頁進去就沒有那組按鈕」
          // （Bernie 2026-09-07 想法板 e86dd552）。
          //
          // ⚠️ 這種殘留沒有任何症狀可看：不灰屏、不報錯、按鈕也不是
          // 灰的——它就是**不存在**，而那與「這塊板現在不能送審」
          // 在畫面上長得一模一樣。
          if (_narrow) ...[
            // 窄版：收尾按鈕跟標題擠不下同一列
            _objectiveTitle(context, snap, o),
            const SizedBox(height: 10),
            _closeoutActions(context, o, stats),
          ] else
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Expanded(child: _objectiveTitle(context, snap, o)),
                const SizedBox(width: 18),
                _closeoutActions(context, o, stats),
              ],
            ),
          // 說明放在標題／按鈕那一列的下方、佔滿整個窗格寬度，
          // 不被擠在左欄裡讓右半邊空著
          if (o.description.isNotEmpty) ...[
            const SizedBox(height: 8),
            ObjectiveDescription(text: o.description),
          ],
          const SizedBox(height: 14),
          Row(children: [
            Expanded(
              child: _ProgressBar(
                ratio: stats.total == 0 ? 0 : stats.done / stats.total,
                color: UepColors.gold,
              ),
            ),
            const SizedBox(width: 14),
            Text(
                AppLocalizations.of(context)
                    .boardDoneOfTotal(stats.done, stats.total),
                style: UepText.mono(size: 10, color: s.inkSoft)),
          ]),
        ],
      ),
    );
  }

  Widget _objectiveTitle(
      BuildContext context, BoardSnapshot snap, BoardObjective o) {
    final s = context.uep;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(o.title,
            maxLines: 2,
            overflow: TextOverflow.ellipsis,
            style: UepText.pageTitle(color: s.inkTitle,
                height: 1.25)),
        if (ref.watch(appConfigProvider.select((c) => c.devMode)))
          CopyableId(value: o.id),
        if (o.isInbox) _inboxPageBar(context, snap, o),
      ],
    );
  }

  /// 未分類的頁面切換列：目前頁／歷史頁的下拉，與「拆成獨立週期」的選單。
  ///
  /// 順序號依完成時間排（[BoardSnapshot.inboxHistory]），不用 `page_no`——
  /// 拆頁之後它會有缺號。歷史頁由新到舊，「目前」排最前。
  Widget _inboxPageBar(
      BuildContext context, BoardSnapshot snap, BoardObjective o) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final history = snap.inboxHistory;
    final current = snap.currentInbox;
    final canSplit = !_readOnly && _actions != null;

    String labelOf(BoardObjective page) {
      final n = history.indexWhere((h) => h.id == page.id) + 1;
      final date = _monthDay(page.completedAt);
      return date == null
          ? l10n.boardInboxPageLabelNoDate(n)
          : l10n.boardInboxPageLabel(n, date);
    }

    final selectedLabel =
        history.any((h) => h.id == o.id) ? labelOf(o) : l10n.boardInboxCurrentPage;
    if (history.isEmpty && !canSplit) return const SizedBox.shrink();

    return Padding(
      padding: const EdgeInsets.only(top: 8),
      child: Row(mainAxisSize: MainAxisSize.min, children: [
        if (history.isNotEmpty)
          PopupMenuButton<String>(
            key: const ValueKey('inbox-page-switcher'),
            tooltip: l10n.boardInboxPagesTooltip,
            onSelected: (id) => setState(() => _selectedObjectiveId = id),
            itemBuilder: (_) => [
              if (current != null)
                PopupMenuItem(
                    value: current.id,
                    child: Text(l10n.boardInboxCurrentPage)),
              for (final h in history.reversed)
                PopupMenuItem(value: h.id, child: Text(labelOf(h))),
            ],
            child: Row(mainAxisSize: MainAxisSize.min, children: [
              Text(selectedLabel,
                  style: UepText.mono(size: 11.5, color: s.inkSoft)),
              Icon(Icons.arrow_drop_down, size: 20, color: s.inkMute),
            ]),
          ),
        if (canSplit)
          PopupMenuButton<String>(
            key: const ValueKey('inbox-page-menu'),
            icon: Icon(Icons.more_horiz, size: 18, color: s.inkMute),
            padding: EdgeInsets.zero,
            onSelected: (_) => _splitInbox(o),
            itemBuilder: (_) => [
              PopupMenuItem(
                  value: 'split', child: Text(l10n.boardInboxSplit)),
            ],
          ),
      ]),
    );
  }

  /// ISO 時間 → `MM/DD`（本地時區）；解析不了回 null。
  String? _monthDay(String? iso) {
    final t = DateTime.tryParse(iso ?? '')?.toLocal();
    if (t == null) return null;
    return '${t.month.toString().padLeft(2, '0')}/'
        '${t.day.toString().padLeft(2, '0')}';
  }

  /// 把一頁未分類拆成獨立週期，成功後選到拆出來的那個。
  ///
  /// Hub 回 `new_inbox_objective` 表示拆的是使用中頁、已補一張新空白頁；
  /// 那張頁由板重拉帶回，不在這裡另外處理。
  Future<void> _splitInbox(BoardObjective o) async {
    final actions = _actions;
    if (actions == null) return;
    final input = await showSplitInboxDialog(context);
    if (input == null || !mounted) return;
    final r = await runBoardAction<SplitInboxResult?>(
      context,
      () => runWithHostReason(
          input.reason, () => actions.splitInbox(o.id, input.title)),
    );
    if (r == null || !mounted) return;
    setState(() => _selectedObjectiveId = r.objectiveId);
  }

  /// 改週期的標題與敘述（09/08 卡 32f26b75）。
  ///
  /// **共用卡片那個對話框**（`showTaskEditDialog`）：週期、階段、卡片要問的
  /// 是同一件事，各做一個的話文案與「空字串＝清空」那條規則會各自漂移。
  ///
  /// ⚠️ 沒資格改的人這裡**照樣看得到按鈕**，按下去由 Hub 回 403
  /// `not_board_editor`。權限判準（owner／supervisor／建立者三軸）在 server，
  /// 複製到 client 就是第二份會漂移的真相——而漂移的方向如果是「藏起來」，
  /// 有資格的人會找不到功能且沒有任何線索。
  Future<void> _editObjective(BoardObjective o) async {
    final actions = _actions;
    if (actions == null) return;
    final edit = await showTaskEditDialog(context,
        title: o.title, description: o.description);
    // 什麼都沒改就不要送——`_board_patch` 會照樣寫一次，board_seq 前進，
    // 所有看板的人收到一次「有東西變了」而畫面上什麼都沒變
    if (edit == null || edit.isEmpty || !mounted) return;
    await runBoardAction(
      context,
      () => actions.updateObjective(o.id,
          title: edit.title, description: edit.description),
    );
  }

  /// 改階段的標題與敘述。與 [_editObjective] 同一組規則。
  Future<void> _editChecklist(BoardChecklist c) async {
    final actions = _actions;
    if (actions == null) return;
    final edit = await showTaskEditDialog(context,
        title: c.title, description: c.description);
    if (edit == null || edit.isEmpty || !mounted) return;
    await runBoardAction(
      context,
      () => actions.updateChecklist(c.id,
          title: edit.title, description: edit.description),
    );
  }

  /// 送審 → 確認 → 完成（設計稿 artboard 05）。
  ///
  /// ⚠️ **人類與 agent 看到的不是同一件事**：確認那顆按鈕只有人類有。
  /// 這個畫面本身跑在人類的 App 上，所以按鈕在；agent 走 MCP，那邊根本
  /// 沒有 verify 工具——不是按了才失敗。
  Widget _closeoutActions(
      BuildContext context, BoardObjective o, _Stats stats) {
    final s = context.uep;
    // 第二道防線。呼叫點已經擋了，但這裡再擋一次是刻意的——**在 build 裡
    // 用 `!` 的代價不是一個錯誤訊息，是整頁畫不出來**，而那種畫面不會告訴
    // 任何人是哪一行造成的
    final actions = _actions;
    if (actions == null) return const SizedBox.shrink();
    // 條件本人在 BoardSnapshot.canReviewObjective——放 model 才咬得住測試，
    // 在這裡複製一份判斷的話，測試測到的只會是那份副本
    final canReview = stats.canReview;

    final align = _narrow ? TextAlign.left : TextAlign.right;
    return Column(
      crossAxisAlignment:
          _narrow ? CrossAxisAlignment.start : CrossAxisAlignment.end,
      children: [
        // 封存的板不給任何轉移——它是歷史。按鈕留著只會讓人按下去拿 409
        if (!_readOnly)
        _actionRow([
          // 送審之後也不收——`review` / `verified` 加進來的階段是 open 的，
          // 而閘只在送審那一刻驗過一次：週期會一路走到 done，底下卻掛著一段
          // 從沒做完的東西。要加就先按「打回」
          // 改名／改敘述。**收尾了也還能改**——那與「還能不能往裡面加東西」
          // 是兩件事：一個週期做完之後才發現標題打錯字，沒有理由改不了
          // 🔴 **凍結之後連改標題都不行。** 這裡曾經是「收尾了也還能改」
          // ——那條在 Hub 收緊之前成立（2026-09-21 起非 active 的週期一律
          // 409 `objective_closed`）。留著的話它是一顆按下去必然失敗的
          // 按鈕，而旁邊那行提示已經說了要先打回
          // 未分類不能改名（Hub 回 `inbox_rename_forbidden`），改名的入口是
          // 頁面切換旁的「拆成獨立週期」
          if (!o.frozen && !o.isInbox) ...[
            _BarButton(
              label: AppLocalizations.of(context).commonEdit,
              onTap: () => _editObjective(o),
            ),
            const SizedBox(width: 8),
          ],
          if (o.acceptsNewChecklists) ...[
            _BarButton(
              label: AppLocalizations.of(context).boardNewChecklist,
              onTap: () =>
                  _create('checklist', parentId: o.id, parentTitle: o.title),
            ),
            const SizedBox(width: 8),
          ],
          if (o.status == 'active')
            _BarButton(
              label: AppLocalizations.of(context).boardObjectiveReview,
              // 條件未滿時按鈕是死的，而且底下寫著為什麼
              onTap: canReview
                  ? () => runBoardAction(
                      context, () => actions.reviewObjective(o.id))
                  : null,
            )
          else if (o.status == 'review') ...[
            _BarButton(
                label: AppLocalizations.of(context).boardObjectiveReopen,
                onTap: () => runBoardAction(
                    context, () => actions.reopenObjective(o.id),
                    hostReasonTitle: AppLocalizations.of(context)
                        .hostReasonReopenObjectiveTitle)),
            const SizedBox(width: 8),
            _BarButton(
              label: AppLocalizations.of(context).boardObjectiveVerify,
              accent: true,
              // 確認走對話框：這一步可以順便上板，而「能不能上板」要先問過
              // Hub（見 showObjectiveVerifyDialog）。失敗的話在對話框裡講，
              // 不用 runBoardAction 那層 snackbar
              onTap: () => showObjectiveVerifyDialog(context,
                  actions: actions, objectiveId: o.id),
            ),
          ] else if (o.status == 'verified') ...[
            // 「打回」在 verified 也要在。旁邊那行提示叫人先打回才能改，而
            // 打回的入口從前只畫在 review——提示指向一顆畫面上不存在的按鈕，
            // 人會去找一個沒有的東西。
            //
            // 🔴 **`done` 與 `cancelled` 沒有這一格**：Hub 只讓 review／
            // verified 走 reopen，完成的週期是永久唯讀。畫了就是一顆必然
            // 失敗的按鈕，所以那兩個狀態的提示也不提「打回」
            //
            // 🔴 **上過板的週期也沒有這一格**：Hub 回 409
            // `objective_release_locked`，沒上完的階段改走標成不上板／移走
            if (!o.releaseLocked) ...[
              _BarButton(
                  label: AppLocalizations.of(context).boardObjectiveReopen,
                  onTap: () => runBoardAction(
                      context, () => actions.reopenObjective(o.id),
                      hostReasonTitle: AppLocalizations.of(context)
                          .hostReasonReopenObjectiveTitle)),
              const SizedBox(width: 8),
            ],
            // 上板失敗後週期已是 verified，這是唯一能再來一次的入口
            ..._releaseEntry(context, o, actions),
            _BarButton(
              label: AppLocalizations.of(context).boardObjectiveComplete,
              accent: true,
              // 有上板記錄而最近一筆沒成功：Hub 回 409 `release_not_done`，
              // 按鈕先停用，原因寫在底下的提示
              onTap: (o.completeBlockedByRelease || o.completeBlockedByStages)
                  ? null
                  : () => runBoardAction(
                      context, () => actions.completeObjective(o.id),
                      hostReasonTitle: AppLocalizations.of(context)
                          .hostReasonCompleteObjectiveTitle),
            ),
          ],
        ]),
        const SizedBox(height: 10),
        // 凍結的理由排在收尾提示前面：它回答的是「為什麼下面的東西都動
        // 不了」，而那是看到這個畫面的人第一個會問的事
        if (o.frozen)
          Text(_frozenHint(context, o),
              textAlign: align,
              style: UepText.mono(size: 10, color: s.inkSoft)),
        if (o.frozen) const SizedBox(height: 4),
        Text(_closeoutHint(context, o, stats),
            textAlign: align,
            style: UepText.mono(size: 10, color: s.inkMute)),
      ],
    );
  }

  /// 收尾按鈕列：寬版一列靠右；窄版換行（間距改由 Wrap 給）。
  Widget _actionRow(List<Widget> items) => _narrow
      ? Wrap(
          spacing: 8,
          runSpacing: 8,
          crossAxisAlignment: WrapCrossAlignment.center,
          children: [
            for (final w in items)
              if (w is! SizedBox) w,
          ],
        )
      : Row(mainAxisSize: MainAxisSize.min, children: items);

  /// 「上板」入口：條件在 [BoardObjective.canOfferRelease]。
  ///
  /// 整條合併：只在 verified 且從沒上板過（補上板）時出現，上板失敗不給入口、
  /// 只提示打回重新送審。挑選上板：只要還有階段待上板就在（上過板也一樣），
  /// 全部上完才收起來。打回路徑沒了（已鎖定）時不講「打回後重新送審」。
  List<Widget> _releaseEntry(
      BuildContext context, BoardObjective o, BoardActions actions) {
    final l10n = AppLocalizations.of(context);
    return [
      if (o.lastReleaseFailed && !o.releaseLocked) ...[
        Text(l10n.boardReleaseLastFailed,
            style: UepText.mono(size: 10, color: UepColors.error)),
        const SizedBox(width: 8),
      ],
      if (o.canOfferRelease) ...[
        _BarButton(
          label: l10n.opsRelease,
          onTap: () => showObjectiveReleaseDialog(context,
              actions: actions, objectiveId: o.id),
        ),
        const SizedBox(width: 8),
      ],
    ];
  }

  String _closeoutHint(
      BuildContext context, BoardObjective o, _Stats stats) {
    final l10n = AppLocalizations.of(context);
    return switch (o.status) {
      // 說的是**擋住送審的那件事**。原本寫「N 張未完成」，而真正擋著的是
      // 清單沒收尾——照著它做完所有卡，按鈕依然不會亮
      'active' when o.isInbox && stats.stagesOpen + stats.stagesDone == 0 =>
        l10n.boardCloseoutInboxEmpty,
      // 未分類的階段是 Hub 墊的那一格（畫面上數不到），不叫人去開階段
      'active' when stats.stages == 0 && !o.isInbox =>
        l10n.boardCloseoutNoStage,
      'active' when stats.stagesOpen > 0 => [
          l10n.boardCloseoutStagesOpen(stats.stagesOpen),
          if (stats.remaining > 0) l10n.boardCloseoutRemaining(stats.remaining),
          if (stats.orphans > 0) l10n.boardCloseoutOrphans(stats.orphans),
        ].join(' · '),
      'active' when stats.stagesDone == 0 => l10n.boardCloseoutAllCancelled,
      'active' => l10n.boardCloseoutReadyForReview,
      'review' => l10n.boardCloseoutInReview,
      // 已上過板、還有階段沒處理：講還剩幾個
      'verified' when o.completeBlockedByStages =>
        l10n.boardCompleteStagesPending(o.releaseRemaining),
      'verified' when o.completeBlockedByRelease =>
        l10n.boardCompleteNeedsRelease,
      'verified' => l10n.boardCloseoutVerified,
      'done' => l10n.boardCloseoutDone,
      _ => '',
    };
  }

  /// 孤兒橫幅。設計稿把它放在最上面，因為它是這塊板上最需要有人接手的東西。
  Widget _orphanBanner(BuildContext context, BoardSnapshot snap,
      BoardObjective o, _Stats stats) {
    final s = context.uep;
    final orphans = _tasksOf(snap, o).where((t) => t.isOrphaned).toList();
    // 每張卡各自說自己的原因——「因閒置移出」與「session 已結束」不是同
    // 一件事，混成一句「有人離開了」就等於沒說
    final lines = orphans
        .take(3)
        .map((t) => '${t.claimName} '
            '${t.orphanedReasonLabel.isEmpty
                ? AppLocalizations.of(context).boardTaskGone
                : t.orphanedReasonLabel}')
        .toSet()
        .join('，');

    // 橫貫整寬的一條帶，不是左邊框的方塊：它講的是整塊板的狀況，
    // 不從屬於底下任何一段
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: kBoardPaneGutter, vertical: 11),
      decoration: BoxDecoration(
        color: UepColors.error.withValues(alpha: .07),
        border: Border(
          bottom:
              BorderSide(color: UepColors.error.withValues(alpha: .25)),
        ),
      ),
      child: Row(
        children: [
          Text(
              AppLocalizations.of(context).boardOrphanBanner(stats.orphans),
              style: UepText.mono(
                  size: 10, color: UepColors.error, letterSpacing: 1.4)),
          if (lines.isNotEmpty) ...[
            const SizedBox(width: 12),
            // Expanded 而不是 Flexible + Spacer：兩者各分一半剩餘空間，
            // 文字用不滿的那一半就變成按鈕右邊的空白，右緣對不齊卡片列
            Expanded(
              child: Text(AppLocalizations.of(context).boardOrphanLines(lines),
                  overflow: TextOverflow.ellipsis,
                  style: UepText.serif(size: 13.5, color: s.inkSoft)),
            ),
          ] else
            const Spacer(),
          const SizedBox(width: 12),
          _BarButton(
            label: _orphansOnly
                ? AppLocalizations.of(context).boardShowAll
                : AppLocalizations.of(context).boardShowOrphansOnly,
            onTap: () => setState(() => _orphansOnly = !_orphansOnly),
          ),
        ],
      ),
    );
  }

  // ---------- Checklist 區段 ----------

  Widget _taskCard(BoardSnapshot snap, BoardTask t,
          {required bool frozen}) =>
      BoardTaskCard(
        task: t,
        conflict: _conflicts[t.id],
        assigneeName: _assigneeName(t),
        // 名字的權威在板成員表，卡上那份是快照。查不到就傳 null，
        // 卡片自己退回快照——舊 Hub 與 v1 路徑都沒有 members[]
        holder: snap.memberOf(
            t.claimActorKey.isEmpty ? null : t.claimActorKey),
        devMode: ref.watch(appConfigProvider.select((c) => c.devMode)),
        onTap: () => setState(() => _openTaskId = t.id),
        isMineToReclaim: snap.reclaimable.any((r) => r.id == t.id),
        // 認領／釋出同樣是這個週期底下的寫入。**追蹤不算**：watch 寫的是
        // 「誰在等這張卡的消息」，不動卡本身，凍結的週期照樣看得到進展
        onClaim: (t.isClaimable && !_readOnly && !frozen)
            ? () => _claim(t.id)
            : null,
        onRelease: (t.isHeld && !_readOnly && !frozen)
            ? () => runBoardAction(
                context,
                () => _actions!
                    .release(t.id))
            : null,
        // 零掛接房的板**不支援追蹤**（裁決 #392 ③）。停用並說明原因，
        // 不是讓他追得成然後永遠等不到——「可以追但收不到」比「不能追」
        // 糟得多，前者要等到卡完成才發現，而那時他已經在等了
        onToggleWatch: _canWatch(snap) ? () => _toggleWatch(t) : null,
        watchBlockedReason: _watchBlockedReason(snap),
      );

  /// 追蹤要有落點。**判準與文案都在 model**（`boardWatchBlockedReason`）——
  /// 在這裡複製一份的話，能不能按與旁邊寫什麼會各自演化，而它們是同一個
  /// 判斷的兩面。
  bool _canWatch(BoardSnapshot snap) =>
      _boardIdOrNull != null && boardWatchBlockedReason(snap).isEmpty;

  String _watchBlockedReason(BoardSnapshot snap) =>
      _boardIdOrNull == null ? '' : boardWatchBlockedReason(snap);

  Future<void> _toggleWatch(BoardTask t) async {
    final api = ref.read(watchApiProvider);
    final key = ref.read(appConfigProvider).deviceKey;
    try {
      if (t.watching) {
        await api.unwatch(_boardIdOrNull!,
            sessionKey: key, itemKind: 'task', itemId: t.id);
      } else {
        await api.watch(_boardIdOrNull!,
            sessionKey: key, itemKind: 'task', itemId: t.id);
      }
      // **不做樂觀更新。** watch/unwatch 會推進 board_seq，重拉就會拿到
      // 正確的 watching 與 watcher_count——自己先改的話，失敗時畫面會
      // 停在一個「看起來成功了」的狀態
      _reloadBoard();
    } on ApiException catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context)
          .showSnackBar(SnackBar(content: Text(e.message)));
    }
  }

  /// 「未分類」那一層：**只藏中間那格，卡片平鋪在週期底下**（艾斯維爾裁
  /// 決 #13）。整個週期藏掉會讓人找不到自己隨手記的東西。
  ///
  /// 它不是使用者安排出來的階段，是 Hub 為了滿足三層結構墊的一格，所以
  /// 沒有標題列、沒有「＋ 任務」——隨手記那條路徑在聊天室裡，不在這裡。
  ///
  /// ⚠️ 唯一留下來的是收尾：它在 Hub 眼裡仍是一份 Checklist，**沒收尾就
  /// 送不出審**。藏了那一層又不給收尾的入口，週期會永遠卡在送審前一步，
  /// 而畫面上完全看不出是什麼擋著。
  Widget _looseTasks(BuildContext context, BoardSnapshot snap,
      BoardChecklist c, {required bool frozen}) {
    final s = context.uep;
    var tasks = snap.tasksOf(c.id);
    if (_orphansOnly) tasks = tasks.where((t) => t.isOrphaned).toList();
    tasks = _filter.apply(tasks);
    if (tasks.isEmpty) return const SizedBox.shrink();

    final loose = tasks.where((t) => !t.isSettled).length;
    return _stageDropTarget(c, frozen, Padding(
      padding: const EdgeInsets.only(bottom: 20),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          _taskList(snap, tasks, frozen: frozen),
          if (!_readOnly && !frozen && c.status == 'open' && loose == 0)
            Padding(
              padding: const EdgeInsets.only(top: 8),
              child: Align(
                alignment: Alignment.centerLeft,
                child: _BarButton(
                  label: AppLocalizations.of(context).boardCloseUncategorised,
                  onTap: () => runBoardAction(
                      context,
                      () => _actions!
                          .completeChecklist(c.id),
                      hostReasonTitle: AppLocalizations.of(context)
                          .hostReasonChecklistStatusTitle),
                ),
              ),
            )
          else if (!_readOnly && !frozen && c.status == 'open')
            Padding(
              padding: const EdgeInsets.only(top: 6),
              child: Text(
                  AppLocalizations.of(context).boardUncategorisedOpen(loose),
                  style: UepText.mono(size: 10, color: s.inkMute)),
            ),
        ],
      ),
    ));
  }

  /// 挑選上板：階段的上板狀態，以及已鎖定週期的兩個出口。
  ///
  /// 狀態標籤只在挑選模式（Hub 給了 `release_state`）出現，`none`（沒有東西
  /// 可上）不標。兩個出口只給 `pending` 的階段；`skipped` 的給「取消不上板」。
  /// 週期凍結時階段那一排動作都收掉，所以這一行是凍結後唯一還能動的地方。
  Widget _releaseStageLine(BuildContext context, BoardSnapshot snap,
      BoardChecklist c, BoardObjective? owner) {
    final state = c.releaseState;
    if (!const {'released', 'partial', 'pending', 'skipped'}.contains(state)) {
      return const SizedBox.shrink();
    }
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final canExit =
        owner != null && owner.canOfferReleaseExits && _canReleaseExit;
    final targets = (canExit && state == 'pending')
        ? (snap.objectives.values
            .where((x) => canMoveChecklistInto(c, x))
            .toList()
          ..sort((a, b) => a.orderIndex.compareTo(b.orderIndex)))
        : const <BoardObjective>[];
    final done = c.releaseReleasedCount ?? 0;
    final need = c.releaseRequiredCount ?? 0;
    final label = switch (state) {
      'released' => l10n.boardReleaseStateReleased,
      'partial' when need > 0 =>
        l10n.boardReleaseStatePartialCount(done, need),
      'partial' => l10n.boardReleaseStatePartial,
      'skipped' when done > 0 => l10n.boardReleaseStateSkippedReleased(done),
      'skipped' => l10n.boardReleaseStateSkipped,
      // 沒有 commit 的階段：不是「待上板」，沒東西可上，只能不上板或移走
      _ when c.releaseRequiredCount == 0 => l10n.boardReleaseStateNoCommit,
      _ => l10n.boardReleaseStatePending,
    };
    final tone = switch (state) {
      'partial' || 'pending' => UepColors.gold,
      _ => s.inkMute,
    };
    return Padding(
      padding: const EdgeInsets.only(top: 6),
      child: Wrap(
        spacing: 10,
        runSpacing: 6,
        crossAxisAlignment: WrapCrossAlignment.center,
        children: [
          Text(label,
              key: ValueKey('stage-release-state-${c.id}'),
              style: UepText.mono(size: 10, color: tone, letterSpacing: 1.4)),
          if (state == 'skipped' && c.releaseSkipReason.isNotEmpty)
            Text(l10n.boardReleaseSkipReasonLine(c.releaseSkipReason),
                style: UepText.serif(size: 12.5, color: s.inkMute, height: 1.5)),
          if (canExit && state == 'pending') ...[
            targets.isEmpty
                ? Tooltip(
                    message: l10n.boardReleaseNoDeferTarget,
                    child: _BarButton(label: l10n.boardReleaseStageDefer),
                  )
                : _BarButton(
                    label: l10n.boardReleaseStageDefer,
                    onTap: () => _deferStage(c, targets)),
          ],
          // 部分已上版的階段也能標：意思是剩下的不上；只有移動限 pending
          if (canExit && (state == 'pending' || state == 'partial'))
            _BarButton(
                label: l10n.boardReleaseStageSkip,
                onTap: () => _skipStage(c)),
          if (canExit && state == 'skipped')
            _BarButton(
                label: l10n.boardReleaseStageUnskip,
                onTap: () => runBoardAction(
                    context, () => _actions!.unskipReleaseStage(c.id))),
        ],
      ),
    );
  }

  Future<void> _skipStage(BoardChecklist c) async {
    final actions = _actions;
    if (actions == null) return;
    final reason = await showReleaseSkipDialog(context, stageTitle: c.title);
    if (reason == null || !mounted) return;
    await runBoardAction(
        context, () => actions.skipReleaseStage(c.id, reason: reason));
  }

  Future<void> _deferStage(
      BoardChecklist c, List<BoardObjective> targets) async {
    final actions = _actions;
    if (actions == null) return;
    final id = await showReleaseDeferDialog(context,
        stageTitle: c.title,
        targets: [for (final t in targets) (id: t.id, title: t.title)]);
    if (id == null || !mounted) return;
    final done = await runBoardAction<bool>(context, () async {
      await actions.deferReleaseStage(c.id, objectiveId: id);
      return true;
    });
    if (!mounted || done != true) return;
    final title = targets.firstWhere((t) => t.id == id).title;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(AppLocalizations.of(context).boardChecklistMoved(title))));
  }

  Widget _checklistSection(BuildContext context, BoardSnapshot snap,
      BoardChecklist c, {required bool frozen, int? reorderIndex}) {
    final s = context.uep;
    var tasks = snap.tasksOf(c.id);
    if (_orphansOnly) tasks = tasks.where((t) => t.isOrphaned).toList();
    tasks = _filter.apply(tasks);
    if ((_orphansOnly || _filter.isActive) && tasks.isEmpty) {
      return const SizedBox.shrink();
    }

    // 取消或搬走的卡不進分母——它已經不在這份清單的帳上
    // （同 BoardSnapshot.countableTasks）
    final counted =
        snap.tasksOf(c.id).where((t) => !t.leftThisList).toList();
    final done = counted.where((t) => t.isDone).length;
    final total = counted.length;

    final collapsed = _collapsed.contains(c.id);

    // 階段能不能長按拖去別的週期（未分類、凍結都不行）
    final owner = snap.objectives[c.objectiveId];
    final draggable = !_readOnly &&
        _boardIdOrNull != null &&
        owner != null &&
        canDragChecklist(c, owner);
    Widget dragSource(Widget w) => draggable ? _stageDragSource(c, w) : w;

    final lead = <Widget>[
      // 階段拖曳把手（只有可重排時才有）
      if (reorderIndex != null)
        ReorderableDragStartListener(
          index: reorderIndex,
          child: Tooltip(
            message: AppLocalizations.of(context).boardStageDragHandle,
            child: MouseRegion(
              cursor: SystemMouseCursors.grab,
              child: Padding(
                padding: const EdgeInsets.only(right: 6),
                child: dragSource(Icon(Icons.drag_indicator,
                    size: 16, color: s.inkMute)),
              ),
            ),
          ),
        ),
      // 摺疊控制。三層樹在一個週期有五、六個階段時就會超過一屏，
      // 沒有它就只能一直捲
      UepTap(
        onTap: () => setState(() {
          if (collapsed) {
            _collapsed.remove(c.id);
          } else {
            _collapsed.add(c.id);
          }
        }),
        child: SizedBox(
          width: 16,
          child: Text(collapsed ? '＋' : '−',
              style: UepText.mono(size: 10, color: s.inkMute)),
        ),
      ),
      // 創建者放在提示裡：派工的 agent 問問題時問的就是他
      Builder(builder: (context) {
        final dev =
            ref.watch(appConfigProvider.select((c) => c.devMode));
        final tip = Tooltip(
          message: c.createdByName.isEmpty
              ? AppLocalizations.of(context)
                  .boardChecklistCreatorUnknown
              : AppLocalizations.of(context)
                  .boardChecklistCreatedBy(c.createdByName),
          child: dragSource(TitleWithId(
            title: c.title,
            titleStyle: UepText.sans(
                size: 15,
                weight: FontWeight.w600,
                color: s.inkTitle),
            id: c.id,
            gap: 8,
            showId: dev,
            plainOverflow: null,
          )),
        );
        // 關閉時與原本一致：標題不加 Flexible
        return dev || _narrow ? Flexible(child: tip) : tip;
      }),
      const SizedBox(width: 12),
      Text('$done / $total DONE',
          style: UepText.mono(
              size: 10, color: s.inkMute, letterSpacing: 1.4)),
      // 收尾與否要看得見——送審擋在它上面，而卡片全綠時最容易
      // 以為已經收好了
      // 素材數（0 不顯示）。掛在階段上的東西整段共用，
      // 收起來的時候也要看得出它有沒有
      if (c.files.isNotEmpty) ...[
        const SizedBox(width: 10),
        StageFileCount(count: c.files.length),
      ],
      if (c.isDone) ...[
        const SizedBox(width: 8),
        Text(AppLocalizations.of(context).boardChecklistDone,
            style: UepText.mono(
                size: 10, color: UepColors.gold, letterSpacing: 1.4)),
      ],
    ];
    // 🔴 **週期凍結 ⇒ 階段這一整排都收掉**（編輯／派工／收尾／
    // 取消／重新開啟）。Hub 對這些一律 409 `objective_closed`，
    // 而「重新開啟階段」尤其要收：它看起來正是那個解凍的動作，
    // 按下去卻打不開任何東西——真正的解凍在上面一層（打回週期）
    final buttons = <Widget>[
      if (!_readOnly && !frozen) ...[
        _BarButton(
            label: AppLocalizations.of(context).commonEdit,
            onTap: () => _editChecklist(c)),
        // 階段的收尾。**沒有這個入口，週期就送不出審**——Hub 的送審
        // 閘驗的是 Checklist 收尾了沒，而 completeChecklist() 一直
        // 有實作、一直沒有呼叫端，於是每一份清單都永遠停在 open
        // 派工：把整個階段交給遠端的執行器（§6.2 的 `stage` 模板，
        // 但模板由對話框選）。**收尾／取消的階段不給派**——那一段
        // 已經結束了，派出去的 agent 會對著一份沒有人在等的工作做
        if (_canDispatch && c.status == 'open') ...[
          _BarButton(
            label: AppLocalizations.of(context).boardDispatchRun,
            onTap: () => dispatchRun(
              context,
              ref,
              roomId: widget.roomId!,
              targetRef: c.id,
              targetLabel: AppLocalizations.of(context)
                  .boardDispatchTargetStage(c.title),
              boardId: _boardIdOrNull ?? '',
            ),
          ),
        ],
        // 加素材的入口在素材清單底部（見 StageFilesList.onAdd）：
        // 要加東西的人是先看過已經有什麼才決定加的
        if (c.status == 'open') ...[
          _BarButton(
            label: AppLocalizations.of(context).boardChecklistClose,
            onTap: () => runBoardAction(
                context,
                () => _actions!
                    .completeChecklist(c.id),
                hostReasonTitle: AppLocalizations.of(context)
                    .hostReasonChecklistStatusTitle),
          ),
          _BarButton(
            label: AppLocalizations.of(context).boardChecklistCancel,
            onTap: () => runBoardAction(
                context,
                () => _actions!
                    .setChecklistStatus(c.id, 'cancelled'),
                hostReasonTitle: AppLocalizations.of(context)
                    .hostReasonChecklistStatusTitle),
          ),
        ] else if (c.status == 'done') ...[
          _BarButton(
            label: AppLocalizations.of(context).boardChecklistReopen,
            onTap: () => runBoardAction(
                context,
                () => _actions!
                    .setChecklistStatus(c.id, 'open'),
                hostReasonTitle: AppLocalizations.of(context)
                    .hostReasonChecklistStatusTitle),
          ),
        ],
      ],
      // 🔴 **收尾了就不再收新卡。**
      //
      // 送審閘驗的是 Checklist 的狀態，不是底下 Task 的狀態 ⇒ 一份
      // done 的清單底下躺著一張 todo 的卡時，週期照樣送得出去、
      // 確認得了、完成得掉：板上寫著全部做完，實際上有一件沒做，
      // 而且沒有任何地方會報錯。
      //
      // 這是 B4 的鏡像——那次是「母體數錯」，這次是「**收尾之後母體
      // 還會變**」。閘沒寫錯，是驗的那一刻與事實變動的那一刻之間有縫。
      //
      // 要往這裡加東西，先按旁邊那顆「重新開啟階段」。**讓人明確做一
      // 次「我要重開這一段」，比幫他默默把週期拖回未完成好**——按下
      // 「＋ 任務」的人不會預期自己撤銷了一次驗收。
      if (c.acceptsNewTasks && !frozen)
        _BarButton(
          label: AppLocalizations.of(context).boardNewTask,
          onTap: () =>
              _create('task', parentId: c.id, parentTitle: c.title),
        ),
    ];

    return _stageFileDropTarget(c, frozen, _stageDropTarget(c, frozen, Padding(
      padding: const EdgeInsets.only(bottom: 20),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (_narrow) ...[
            Row(children: lead),
            if (buttons.isNotEmpty) ...[
              const SizedBox(height: 8),
              Wrap(spacing: 8, runSpacing: 8, children: buttons),
            ],
          ] else
            Row(
              children: [
                ...lead,
                const SizedBox(width: 12),
                // 標題與動作之間拉一條線：讓每一段的抬頭在視覺上自成一列
                Expanded(child: Container(height: 1, color: s.hairline)),
                const SizedBox(width: 12),
                ..._gapped(buttons),
              ],
            ),
          _releaseStageLine(context, snap, c, owner),
          if (collapsed) const SizedBox(height: 4),
          if (!collapsed) ...[
          if (_boardIdOrNull != null) ...[
            const SizedBox(height: 10),
            StageFilesList(
              boardId: _boardIdOrNull!,
              checklistId: c.id,
              files: c.files,
              // 素材也是這個週期底下的寫入——凍結時一起收
              actions: (_readOnly || frozen) ? null : _actions,
              participantId: widget.roomId == null
                  ? null
                  : ref.watch(boardParticipantIdProvider(widget.roomId!)).value,
              // 板軸（`/boards/:id`）沒有房 ⇒ 沒有 participant，身分只有
              // session key。不帶的話素材點開一律是「身分待定」
              useSessionKey: widget.roomId == null,
              readOnly: _readOnly || frozen,
              // 新增素材**只有房軸有**：附件要上傳到一間房，而 Board
              // Library 那條路上連上傳到哪裡都答不出來（見
              // pickAndAttachStageFile）
              onAdd: !_canAddStageFile(frozen)
                  ? null
                  : () => pickAndAttachStageFile(
                        context,
                        boardId: _boardIdOrNull!,
                        checklistId: c.id,
                        roomId: widget.roomId!,
                        actions: _actions!,
                      ),
              onPickFromLibrary: !_canPickStageFile(frozen)
                  ? null
                  : () => pickBoardFileForStage(
                        context,
                        boardId: _boardIdOrNull!,
                        roomId: widget.roomId,
                        checklistId: c.id,
                        attachedAttachmentIds: {
                          for (final f in c.files) f.attachmentId,
                        },
                        actions: _actions!,
                      ),
            ),
          ],
          const SizedBox(height: 10),
          _taskList(snap, tasks, frozen: frozen),
          if (tasks.isEmpty)
            Text(AppLocalizations.of(context).boardNoTaskYet,
                style: UepText.mono(size: 10.5, color: s.inkMute)),
          ],
        ],
      ),
    )));
  }

  /// 空板（設計稿 artboard 08）。要邀請人開始，而不是看起來壞掉。
  Widget _emptyBoard(BuildContext context) {
    final s = context.uep;
    final palette =
        uepZonePalettes[zoneForRoomId(widget.roomId ?? widget.boardId!)]!;
    return Center(
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 380),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            // 房間 zone 色的「卷」。空畫面需要一個焦點，而它同時
            // 說出這是哪個房間的板
            Opacity(
              opacity: .5,
              child: Text(AppLocalizations.of(context).boardGlyphScroll,
                  style: UepText.pageTitle(color: palette.soft)),
            ),
            const SizedBox(height: 16),
            Text(
              _readOnly
                  ? AppLocalizations.of(context).boardEmptyArchived
                  : AppLocalizations.of(context).boardEmpty,
              textAlign: TextAlign.center,
              style: UepText.serif(size: 14.5, color: s.inkSoft, height: 2),
            ),
            if (!_readOnly && (_actions?.canAddObjective ?? false)) ...[
              const SizedBox(height: 16),
              UepButton(
                  label: AppLocalizations.of(context).boardNewObjective,
                  onPressed: () => _create('objective')),
            ],
          ],
        ),
      ),
    );
  }

  // ---------- 聚合 ----------

  List<BoardTask> _tasksOf(BoardSnapshot snap, BoardObjective o) =>
      snap.tasksOfObjective(o.id);

  _Stats _statsOf(BoardSnapshot snap, BoardObjective o) {
    final checklists = snap.checklistsOf(o.id);
    final tasks = _tasksOf(snap, o);
    final done = tasks.where((t) => t.isDone).length;
    // 取消與搬走都不進分母（`leftThisList`）——兩者都不是「還沒做完」
    final left = tasks.where((t) => t.leftThisList).length;
    return _Stats(
      // 「N 階段」數的是**看得見的**那些：未分類那一格畫面上不存在，
      // 把它算進去，數字就會跟畫面對不起來（同 B3 的母體問題）
      stages: checklists.where((c) => !c.isUncategorised).length,
      // ⚠️ 收尾與送審相反，**必須含未分類**——Hub 的閘算它。排除它的話
      // 按鈕會亮而拿 409，那正是這次要修掉的形狀
      // 可見的清單都不是 cancelled，所以「不是 done」就是還開著
      stagesOpen: checklists.where((c) => !c.isDone).length,
      stagesDone: checklists.where((c) => c.isDone).length,
      canReview: snap.canReviewObjective(o.id),
      // ⚠️ 分母同樣扣掉取消。這裡原本只有 `remaining` 扣、`total` 沒扣——
      // 同一個概念在同一個函式裡有兩種算法，而 `total` 是進度條的分母，
      // 於是取消過卡的週期永遠填不滿（艾斯維爾 2026-09-02）
      total: tasks.length - left,
      done: done,
      // 取消／搬走的不算「還沒做完」——它們已經不在這份清單的帳上
      remaining: tasks.length - done - left,
      orphans: tasks.where((t) => t.isOrphaned).length,
    );
  }
}

class _Stats {
  const _Stats({
    required this.stages,
    required this.stagesOpen,
    required this.stagesDone,
    required this.canReview,
    required this.total,
    required this.done,
    required this.remaining,
    required this.orphans,
  });

  final int stages;

  /// 還沒收尾的階段數。**送審擋在這個數字上**，不是擋在剩幾張卡上。
  final int stagesOpen;
  final int stagesDone;
  final bool canReview;
  final int total;
  final int done;
  final int remaining;
  final int orphans;

  String summary(BuildContext context) =>
      AppLocalizations.of(context).boardObjectiveSummary(stages, total);
}

/// 從 Board Library 進來、手上沒有房內身分。
///
/// 與已收尾的狀態分開是刻意的：**同樣是不能改，原因不一樣，處置也不一樣。**
/// 已收尾是「這段歷史結束了」，這個是「你要從掛著它的某間房進去才能動手」。
/// 講成同一句話的人會去找一個不存在的狀態。
class _AttachedRoomsBadge extends StatelessWidget {
  const _AttachedRoomsBadge({required this.count, this.onTap});

  final int count;

  /// null＝一間都沒掛，沒有東西可以列。**徽章還在**，只是換一句話：
  /// 「這塊板沒掛任何聊天室」本身就是要說出來的事實。
  final VoidCallback? onTap;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final empty = count == 0;
    return Tooltip(
      message: empty
          // **事實陳述，不是限制。** 板上的變更不會叫醒任何人（通知走房），
          // 追蹤者只能自己回來看。改是改得動的
          ? AppLocalizations.of(context).boardNoAttachedRoomTooltip
          : AppLocalizations.of(context).boardSeeAttachedRoomsTooltip,
      child: UepTap(
        onTap: onTap,
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
          decoration: BoxDecoration(border: Border.all(color: s.hairline)),
          child: Text(
            empty
                ? AppLocalizations.of(context).boardNoAttachedRoom
                : AppLocalizations.of(context).boardAttachedRooms(count),
            style: UepText.mono(
                size: 10, color: s.inkMute, letterSpacing: 1.4),
          ),
        ),
      ),
    );
  }
}

/// 房裡的人打開一塊他還不是成員的板。
///
/// 這一頁存在的理由：**403 在這裡是常態而不是故障**。沒有它的話，
/// 房內成員按下 Board 按鈕會看到一個紅色的「權限不足」，而他既不知道
/// 那是正常的，也不知道下一步該找誰。
class _NotAMember extends StatelessWidget {
  const _NotAMember({required this.error});

  final BoardAccessException error;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final name = error.boardName;
    return Center(
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 32),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(AppLocalizations.of(context).boardGlyphScroll,
                style: UepText.pageTitle(color: s.inkMute)),
            const SizedBox(height: 14),
            Text(
              name.isEmpty
                  ? AppLocalizations.of(context).boardNotMemberUnnamed
                  : AppLocalizations.of(context).boardNotMember(name),
              textAlign: TextAlign.center,
              style: UepText.serif(size: 14.5, color: s.inkSoft, height: 1.8),
            ),
            const SizedBox(height: 8),
            Text(
              // 講得出「找誰」才有用。只說「沒有權限」的人會去翻設定頁
              AppLocalizations.of(context).boardAskOwnerToAdd,
              textAlign: TextAlign.center,
              style: UepText.sans(size: 13, color: s.inkMute, height: 1.6),
            ),
          ],
        ),
      ),
    );
  }
}

/// 你在這塊板上是 viewer。
///
/// 與「沒從聊天室進來」分開：那個從房間進去就解決了，這個不會——
/// 要板的 owner 把你升成 editor。講成同一句話的人會一直重試同一條路。
class _ViewerBadge extends StatelessWidget {
  const _ViewerBadge();

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    return Tooltip(
      // A+ 之後「不是板成員」是進房者的預設狀態，所以這顆徽章會從罕見
      // 變常態——它要講的是「下一步怎麼辦」，不是「你的身分是什麼」
      message: AppLocalizations.of(context).boardViewerTooltip,
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
        decoration: BoxDecoration(border: Border.all(color: s.hairline)),
        child: Text(AppLocalizations.of(context).boardViewerBadge,
            style:
                UepText.mono(size: 10, color: s.inkMute, letterSpacing: 1.4)),
      ),
    );
  }
}

/// Objective 清單上的狀態徽章。
///
/// ⚠️ **只有需要人類動一下的兩個狀態是金色**（`review`／`verified`），
/// 其餘一律中性。金色在這塊板上等於「這件事在等你」，濫用它就等於沒有。
class _ObjectiveBadge extends StatelessWidget {
  const _ObjectiveBadge({required this.label, this.gold = false});

  final String label;
  final bool gold;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final color = gold ? UepColors.gold : s.inkSoft;
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 5, vertical: 2),
      decoration: BoxDecoration(
        border: Border.all(
            color: gold
                ? UepColors.gold.withValues(alpha: .45)
                : s.hairlineStrong),
      ),
      child: Text(label,
          style: UepText.mono(size: 10, color: color, letterSpacing: 1.1)),
    );
  }
}

/// 2px 的進度條。滿格用一條線講完「還剩多少」，不佔垂直空間。
class _ProgressBar extends StatelessWidget {
  const _ProgressBar({required this.ratio, required this.color});

  final double ratio;
  final Color color;

  @override
  Widget build(BuildContext context) {
    return SizedBox(
      height: 2,
      child: Row(children: [
        Expanded(
          flex: (ratio.clamp(0, 1) * 1000).round(),
          child: ColoredBox(color: color),
        ),
        Expanded(
          flex: 1000 - (ratio.clamp(0, 1) * 1000).round(),
          child: ColoredBox(color: context.uep.hairline),
        ),
      ]),
    );
  }
}

/// 3px 的分隔圓點。
class _Dot extends StatelessWidget {
  const _Dot({required this.color});

  final Color color;

  @override
  Widget build(BuildContext context) => Container(
        width: 3,
        height: 3,
        decoration: BoxDecoration(color: color, shape: BoxShape.circle),
      );
}

/// 頁首上的動作。[bordered] 的那種是主要動作（設計稿只有「＋ 新週期」是）。
class _HeaderAction extends StatelessWidget {
  const _HeaderAction({required this.label, required this.onTap});

  final String label;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    return UepTap(
      onTap: onTap,
      child: Padding(
        padding: EdgeInsets.zero,
        child: Text(label,
            maxLines: 1,
            overflow: TextOverflow.ellipsis,
            style: UepText.mono(
                size: 10.5, color: s.inkSoft, letterSpacing: 1.3)),
      ),
    );
  }
}

/// SUPERVISOR 膠囊。它是「誰在收這塊板的摘要」，不是一個動作，所以不可點。
///
/// Hub 目前只給名字（沒有 kind），所以那顆點是中性的——**不要拿名字去猜種類**，
/// 猜錯的話它會用別人的顏色說「他是 claude」。
/// 板的結局：沒有時是一個入口，有了之後是狀態＋重新打開的入口。
///
/// ⚠️ **與「封存」並存而不是取代它**（見 [BoardSummary.outcome]）：封存說的
/// 是還能不能改，這裡說的是這件事後來怎麼了。
class _OutcomePill extends StatelessWidget {
  const _OutcomePill({
    required this.outcome,
    required this.onTap,
    this.blockReason = '',
    this.onAbandon,
  });

  final String outcome;

  /// 從沒掛過房時 owner 的出口：放棄（直接刪除）。非 null 時被擋的膠囊
  /// 可按，tooltip 同時說明可放棄。
  final VoidCallback? onAbandon;

  /// 現在宣告不了的理由：`never_attached` / `still_attached` / `''`。
  ///
  /// 有值時膠囊變成不可按，但**仍然畫出來**。整顆藏掉的話 owner 看到的是
  /// 一個功能不見了，而不是一個有理由的暫時擋下——這包一直在抓的就是這種
  /// 「畫面上什麼都沒說」的失效。理由要講得出下一步做什麼。
  final String blockReason;

  /// null ＝ **唯讀展示**（非 owner）。結局是事實，誰都看得到；改它才是
  /// 所有權層級的動作。
  ///
  /// ⚠️ 與 [blockReason] 不是同一件事：那個是「你有權，但現在還不能宣告」，
  /// 講得出下一步；這個是「這顆膠囊對你只是資訊」，沒有下一步可做。
  final VoidCallback? onTap;

  /// 擋下來的理由怎麼講給人聽。
  static String _reasonText(AppLocalizations l10n, String reason) =>
      switch (reason) {
        'still_attached' => l10n.boardOutcomeBlockedStillAttached,
        'never_attached' => l10n.boardOutcomeBlockedNeverAttached,
        _ => l10n.boardOutcomeBlockedGeneric,
      };

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final done = outcome == 'completed';
    final settled = outcome.isNotEmpty;
    final blocked = blockReason.isNotEmpty;
    final c = blocked
        ? s.inkMute.withValues(alpha: .5)
        : settled
            ? (done ? UepColors.gold : s.inkMute)
            : s.inkMute;
    final pill = Container(
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
      decoration: BoxDecoration(
        color: settled && !blocked ? c.withValues(alpha: .10) : null,
        border: Border.all(
            color: settled && !blocked ? c.withValues(alpha: .5) : s.hairline),
        borderRadius: BorderRadius.circular(999),
      ),
      child: Text(
        // 沒有結局時講「宣告結局」而不是「完成」——那顆按鈕不是「按了就
        // 完成」，是「去決定它的結局」，而其中一個選項是廢止
        settled
            ? (done
                ? AppLocalizations.of(context).boardOutcomeCompleted
                : AppLocalizations.of(context).boardOutcomeAbandoned)
            : AppLocalizations.of(context).boardOutcomeTitle,
        style: UepText.mono(size: 10, letterSpacing: 1.1, color: c),
      ),
    );
    if (blocked) {
      final tip = Tooltip(
          message: _reasonText(AppLocalizations.of(context), blockReason),
          child: pill);
      if (onAbandon == null) return tip;
      return UepTap(
        onTap: onAbandon,
        borderRadius: BorderRadius.circular(999),
        child: tip,
      );
    }
    // 唯讀：不包 InkWell。包了的話它會有點擊水波，而那在畫面上就是
    // 「這裡可以按」——按下去卻什麼都不會發生
    if (onTap == null) return pill;
    return UepTap(
      onTap: onTap,
      borderRadius: BorderRadius.circular(999),
      child: pill,
    );
  }
}

class _SupervisorPill extends StatelessWidget {
  const _SupervisorPill({
    required this.name,
    required this.onTap,
  });

  /// 現任 Supervisor 的名字。空字串＝還沒指定。
  final String name;

  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final empty = name.isEmpty;
    return UepTap(
      onTap: onTap,
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
        decoration: BoxDecoration(
          border: Border.all(color: s.hairline),
          borderRadius: BorderRadius.circular(999),
        ),
        child: Row(mainAxisSize: MainAxisSize.min, children: [
          Text('◎',
              style: UepText.mono(
                  size: 10, color: empty ? s.inkMute : s.inkSoft)),
          const SizedBox(width: 8),
          // 名字很長時（窄版徽章列）省略，不撐破
          Flexible(
            child: Text(
              overflow: TextOverflow.ellipsis,
              // 沒有指定時講「未指派」而不是留一個空的「SUPERVISOR · 」——
              // 後者看起來像名字讀不出來，而那是完全不同的一件事
              empty
                  ? AppLocalizations.of(context).boardSupervisorPillNone
                  : AppLocalizations.of(context)
                      .boardSupervisorPill(name.toUpperCase()),
              style: UepText.mono(
                  size: 10,
                  color: empty ? s.inkMute : s.inkSoft,
                  letterSpacing: 1.2),
            ),
          ),
        ]),
      ),
    );
  }
}

/// 釘在捲動清單頂端的固定高度列（篩選列）；要有底色，不然捲上來的卡會透出來。
class _PinnedBarDelegate extends SliverPersistentHeaderDelegate {
  _PinnedBarDelegate(
      {required this.height, required this.color, required this.child});

  final double height;
  final Color color;
  final Widget child;

  @override
  double get minExtent => height;
  @override
  double get maxExtent => height;

  @override
  Widget build(BuildContext context, double shrinkOffset, bool overlaps) =>
      Material(color: color, child: child);

  @override
  bool shouldRebuild(_PinnedBarDelegate old) => true;
}

class _BarButton extends StatelessWidget {
  const _BarButton({required this.label, this.onTap, this.accent = false});

  final String label;

  /// null＝這顆按鈕是死的（條件未滿）。旁邊的說明會講為什麼。
  final VoidCallback? onTap;
  final bool accent;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final enabled = onTap != null;
    final color = !enabled
        ? s.inkMute
        : accent
            ? UepColors.gold
            : s.ink;
    return UepTap(
      onTap: onTap,
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
        decoration: BoxDecoration(
          border: Border.all(color: color.withValues(alpha: enabled ? .5 : .2)),
          borderRadius: BorderRadius.circular(3),
        ),
        child: Text(label,
            style: UepText.mono(size: 10.5, color: color, letterSpacing: .5)),
      ),
    );
  }
}

/// 一張任務卡的網址。**從哪裡點進來，就留在哪一軸**——與 [padRoute] 同一
/// 條規則，理由也一樣。
///
/// 板軸（`/boards/:bid?task=`）是權威路徑，但它會讓 `AppShell` 的
/// `selectedBoardId` 有值 ⇒ 左欄從 ROOMS 跳到 BOARDS。從聊天室點 `#[標題]`
/// 進來的人因此離開了那段對話，而且回去要自己找路（艾斯維爾 2026-09-14）。
///
/// 卡片指涉只指得到「這個房間掛接的板」，所以從房軸開它不會指錯地方。
String cardRoute({
  required String boardId,
  required String taskId,
  String? roomId,
}) =>
    roomId != null
        ? '/rooms/$roomId/board?task=$taskId'
        : '/boards/$boardId?task=$taskId';

/// 這則指涉指的板，還是這間房**現在**掛著的那一塊嗎。
///
/// 🔴 房可以更換任務板（`board_switch`），而舊訊息裡的指涉仍指著舊板。
/// 不比對就一律走房軸的話，那張卡不在新板上——畫面開了一塊沒有它的板，
/// 而 chip 看起來完全正常：卡沒被刪，`card_preview.status` 還是 `ok`，
/// 所以它可以點、點了什麼都不會發生，也不會報錯。
///
/// ⚠️ **本房的板是空的時候不能當成「同一塊」**（審核用Codex 09/14 指出）。
/// 空有兩種來源：板還沒載到，以及**這間房根本沒掛板**（板可以被 detach，
/// 而舊訊息的指涉會活過那次卸除）。後者走房軸只會開出一個「還沒掛板」的
/// 畫面，那張卡依然看不到——與這條 bug 原本的症狀一模一樣。
///
/// `refBoardId` 為空則相反，當成同一塊：那是舊版 Hub 不回 `board_id` 的
/// 遺留（那時 `cardRefs` 本來就是空的，chip 不會出現），真的發生時走板軸
/// 會組出 `/boards/?task=` 這種壞網址，房軸至少還是個能看的畫面。
bool cardIsOnRoomBoard(String refBoardId, String roomBoardId) =>
    refBoardId.isEmpty || refBoardId == roomBoardId;
