import 'dart:async';
import 'dart:io';
import 'dart:math' as math;

import 'package:desktop_drop/desktop_drop.dart';
import 'package:file_picker/file_picker.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:pasteboard/pasteboard.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../../core/host_reason.dart';
import '../../core/platform/app_platform.dart' show supportsDesktopFileDrop;
import '../../widgets/host_reason.dart';
import '../../core/config/app_settings.dart';
import '../../core/errors/api_exception.dart';
import '../../core/theme/uep_theme.dart';
import '../../core/theme/uep_tokens.dart';
import '../../core/util/image_bytes.dart';
import '../../core/util/member_nesting.dart';
import '../../core/util/relative_time.dart';
import '../../l10n/l10n.dart';
import '../../models/board.dart';
import '../../models/agent_run.dart';
import '../../models/message.dart';
import '../../models/run_message_target.dart';
import '../../models/reaction.dart';
import '../../state/proxy_questions.dart';
import '../../state/reaction_actions.dart';
import '../../state/room_questions_all_provider.dart';
import '../../api/attachments_api.dart';
import '../../api/messages_api.dart';
import '../../api/rooms_api.dart';
import '../../models/participant.dart';
import '../../models/question.dart';
import '../../state/app_providers.dart';
import '../../state/board_providers.dart';
import '../board/board_attach_dialog.dart';
import '../ops/composer_queue.dart';
import 'focus_loader.dart';
import 'focus_preview.dart';
import '../rooms/room_actions.dart';
import '../../celebration/celebration_highlight.dart';
import '../../notifications/notification_center.dart' show LiveSystemEvent;
import '../../notifications/taskbar_badge.dart';
import '../../state/messages_providers.dart';
import '../../state/notification_providers.dart';
import '../../state/highlighted_members_provider.dart';
import '../../state/rooms_providers.dart';
import '../../state/runs_providers.dart';
import '../../widgets/archive_request_banner.dart';
import '../../widgets/composer_attachments.dart';
import '../../widgets/copyable_id.dart';
import '../../widgets/export_room_button.dart';
import '../../widgets/invite_human_dialog.dart';
import '../../widgets/empty_error_states.dart';
import '../../widgets/kind_badge.dart';
import '../../widgets/mention_field.dart';
import '../../widgets/message_bubble.dart';
import '../../widgets/message_reactions.dart';
import '../../widgets/pane_divider.dart';
import '../../widgets/question_card.dart';
import '../../widgets/room_questions_pane.dart';
import '../../widgets/run_report_panel.dart';
import '../../widgets/system_message_tile.dart';
import '../../widgets/uep_button.dart';
import '../../widgets/reveal.dart';
import '../../state/composer_attachments.dart';
import '../../state/composer_drafts.dart';
import '../../state/composer_history.dart';
import '../../ws/realtime_service.dart';
import '../board/board_action_feedback.dart';
import '../board/board_create_dialog.dart';
import '../board/board_screen.dart';
import '../../widgets/uep_tap.dart';

/// 成員側欄的寬度。回報面板要貼著它的左緣，所以這個數字有第二個讀者，
/// 不能再寫死在 `Container` 裡。

/// 跳轉粗跳的落點估計。
///
/// **用已載入內容的實際總高度回推，不用寫死的每則高度。** 原本是
/// `fromBottom * 96.0`——一行字約 60px、帶圖的氣泡好幾百，往回兩百則就
/// 差出好幾個螢幕，而差到目標落在 build 範圍外時，精修那一步拿不到
/// context，整個跳轉會安靜地停在錯的地方。
///
/// `maxExtent` 由 sliver 依已 build 的 children 量測後外推，所以每重跳一輪
/// 它都更接近真值——這是重跳會收斂而不是碰運氣的原因。
///
/// [fromBottom] 目標距離最新一則有幾則（reverse list，0 = 最新）。
double estimateFocusOffset({
  required int fromBottom,
  required int total,
  required double maxExtent,
}) {
  if (total <= 1 || maxExtent <= 0 || fromBottom <= 0) return 0;
  final ratio = fromBottom / (total - 1);
  return (ratio * maxExtent).clamp(0.0, maxExtent);
}

/// 送出訊息失敗要講的話。附件在撰寫期間被刪掉（Hub 回 422
/// `attachment_not_available`）時講得出是附件的事，其餘用 Hub 的原話。
String sendErrorText(BuildContext context, ApiException e) =>
    e.code == 'attachment_not_available'
        ? AppLocalizations.of(context).chatSendAttachmentGone
        : e.message;

class ChatScreen extends ConsumerStatefulWidget {
  const ChatScreen({super.key, required this.roomId, this.focusSeq});

  final String roomId;
  final int? focusSeq;

  @override
  ConsumerState<ChatScreen> createState() => _ChatScreenState();
}

class _ChatScreenState extends ConsumerState<ChatScreen> {
  final _scroll = ScrollController();
  Timer? _heartbeat;
  Message? _replyTarget;

  /// 輸入列上方的佇列小區塊開著嗎（只有工作房有）。
  bool _queueOpen = false;

  /// 正在編輯的訊息。與 [_replyTarget] 互斥——設定其中一個就清掉另一個，
  /// 否則送出時分不出該發新訊息還是改舊的。
  Message? _editTarget;
  int _newWhileAway = 0;
  int _lastSeenCount = 0;
  int? _lastSystemCount;
  int? _highlightSeq;

  /// 掛在目前跳轉目標那一則上，讓 `_focusOn` 的第二段量得到它的實際位置。
  /// 同一時間只有一則訊息會命中 `_highlightSeq`，所以這把 GlobalKey 不會
  /// 同時出現在兩個 widget 上。
  final GlobalKey _focusKey = GlobalKey();
  Timer? _highlightTimer;
  bool _loadingOlder = false;

  /// 跳轉進行中。期間 [_onScroll] 不自動載入歷史（見 [shouldAutoLoadOlder]）。
  bool _focusing = false;

  /// 遠距跳轉的預覽（目標前後各幾則）。非 null 時訊息區改畫預覽，主列表
  /// 卸下、不會觸發往回載；「回到最新」＝清掉它。
  ({int seq, List<Message> messages})? _preview;

  /// 離底是否超過 [kJumpLatestThreshold]（「回到最新」按鈕用）。
  bool _awayFromBottom = false;
  Timer? _memberPoll;
  DateTime? _lastMemberFetch;

  /// 已經為了「這個陌生發送者」重抓過成員列的 id。
  ///
  /// 保險，不是最佳化：目前房間詳情會回**所有狀態**的成員（含已離開的
  /// 子代理），所以重抓一次之後那個 id 就認得了。但這件事是端點的行為，
  /// 不是這個畫面控制得了的——哪天它改成只回 active，這裡就會變成
  /// 「重抓 → 還是不認得 → 再重抓」的無限迴圈，而症狀是 App 對著 Hub
  /// 狂打請求，沒有任何錯誤訊息（測試端 2026-08-31 指出這個交互作用）。
  /// 記下來就永遠只會為同一個 id 打一次。
  final Set<String> _refetchedFor = {};

  /// 待送附件。先上傳、送出時才把 id 帶進訊息——見 ComposerAttachment 的說明。
  ///
  /// **不存在這顆 State 裡**：`ValueKey(roomId)` 讓 State 隨房重建，附件留在
  /// 這裡就會在切走的瞬間連同上傳一起消失。改存房間層級，見
  /// `composer_attachments.dart`。這裡只是取用的捷徑。
  ComposerAttachmentDrafts get _attachments =>
      ref.read(composerAttachmentsProvider.notifier);

  List<ComposerAttachment> get _pending => _attachments.of(widget.roomId);

  /// 拖放游標是否停在視窗上（畫提示用）。
  bool _dragging = false;
  int _localSeq = 0;

  bool get _atBottom =>
      _preview == null &&
      (!_scroll.hasClients || _scroll.position.pixels < 60);

  @override
  void initState() {
    super.initState();
    _scroll.addListener(_onScroll);
    // 標記名單從本機設定讀進來一次。放在這裡而不是 build：Notifier 在
    // build 期間改 state 會炸，而它本來就只需要讀一次
    ref.read(highlightedMembersProvider.notifier).ensureLoaded(widget.roomId);
    _startHeartbeat();
    _startMemberPoll();
    // 通知抑制的 activeRoomId 由 router 推導（見 app.dart _syncActiveRoom）——
    // 綁在這裡的話，被 push 蓋住而沒 dispose 時會繼續抑制通知
    if (widget.focusSeq != null) {
      WidgetsBinding.instance.addPostFrameCallback(
        (_) => _focusOn(widget.focusSeq!),
      );
    }
  }

  @override
  void didUpdateWidget(covariant ChatScreen old) {
    super.didUpdateWidget(old);
    if (old.roomId != widget.roomId) {
      _replyTarget = null;
      _queueOpen = false;
      _newWhileAway = 0;
      _lastSeenCount = 0;
      _lastSystemCount = null;
      _startHeartbeat();
      _startMemberPoll();
    }
    if (widget.focusSeq != null && widget.focusSeq != old.focusSeq) {
      _focusOn(widget.focusSeq!);
    }
  }

  @override
  void dispose() {
    _heartbeat?.cancel();
    _highlightTimer?.cancel();
    _memberPoll?.cancel();
    // 這裡**不再取消上傳中的附件**。從前要取消是因為結果會寫回這顆 State；
    // 現在上傳跑在 App 級的 provider 裡，切走再回來進度條接著跑。
    // 切個房間就把傳到一半的大檔砍掉重來，那才是使用者感受得到的損失。
    _scroll.dispose();
    super.dispose();
  }

  // ---------- 成員列的定期重抓 ----------

  /// 成員列原本只在「系統訊息數量變了」時重抓（見底下的 ref.listen）。
  ///
  /// **subagent 的進出不進訊息流**（設計如此，見 subagent 身分契約
  /// §2），所以那個觸發器對它們完全不作用：子代理加入時列表不會長出來、
  /// 結束時也不會消失，要離房重進才對。實際看到的是後者——一個已經結束的
  /// 子代理**繼續掛在成員列上**，那正是這份設計要消滅的殭屍成員形狀，
  /// 只是從人類這一側現形（艾斯維爾 2026-08-31 實機發現）。
  ///
  /// 這是「不進訊息流」這個決定的直接代價，不是 App 少寫了什麼——訊息流
  /// 本來就是成員列唯一的更新訊號，抽掉它就要另外給一個。
  ///
  /// 60 秒（艾斯維爾 09/29，原為 20 秒）：仍要明顯短於 subagent 的 TTL
  /// （`CHATROOM_SUBAGENT_TIMEOUT`），「已經被回收的成員」才不會在畫面上留
  /// 超過一個輪詢週期。這裡不重述那個 TTL 秒數——它改過一次（120 → 900），
  /// 而散文裡的複本不會跟著改。
  ///
  /// 這個輪詢不可以帶著任務板重拉：`boardParticipantIdProvider` 只 select
  /// 房間的封存狀態，詳情重抓而狀態沒變時不會通知 board。
  void _startMemberPoll() {
    _memberPoll?.cancel();
    _memberPoll = Timer.periodic(const Duration(seconds: 60), (_) {
      if (!mounted) return;
      ref.invalidate(roomDetailProvider(widget.roomId));
    });
  }

  // ---------- heartbeat（讓其他 agent 看到人類在線；60s 一次即可） ----------

  void _startHeartbeat() {
    _heartbeat?.cancel();
    _heartbeat = Timer.periodic(const Duration(seconds: 60), (_) async {
      final identity = ref.read(identityProvider(widget.roomId)).value;
      if (identity == null) return;
      try {
        await ref
            .read(roomsApiProvider)
            .heartbeat(widget.roomId, participantId: identity.participantId);
      } on ParticipantInvalidException {
        // 身分失效（離房 / DB 重置）→ 重新 join（§6.4）
        ref.invalidate(identityProvider(widget.roomId));
      } on ApiException {
        // 網路層問題由 realtime 狀態機處理，這裡靜默
      }
    });
  }

  // ---------- 捲動 ----------

  void _onScroll() {
    if (_atBottom && _newWhileAway != 0) {
      setState(() => _newWhileAway = 0);
    }
    final away = shouldShowJumpLatest(
      previewing: false,
      hasClients: _scroll.hasClients,
      pixels: _scroll.hasClients ? _scroll.position.pixels : 0,
    );
    if (away != _awayFromBottom) setState(() => _awayFromBottom = away);
    // reverse list：接近 maxScrollExtent = 視窗頂端 → 載入更舊的歷史
    if (shouldAutoLoadOlder(
      loading: _loadingOlder,
      focusing: _focusing,
      hasClients: _scroll.hasClients,
      pixels: _scroll.hasClients ? _scroll.position.pixels : 0,
      maxScrollExtent:
          _scroll.hasClients ? _scroll.position.maxScrollExtent : 0,
    )) {
      _loadOlder();
    }
  }

  Future<void> _loadOlder() async {
    final feed = ref.read(roomFeedProvider(widget.roomId));
    if (!feed.hasMoreHistory) return;
    _loadingOlder = true;
    try {
      await ref.read(realtimeServiceProvider).loadOlder(widget.roomId);
    } finally {
      _loadingOlder = false;
    }
  }

  /// 已經在退場了。ref.listen 會從兩個 provider 各觸發一次，沒有這個旗標
  /// 就會導航兩次、也會跳兩則 snackbar。
  bool _leaving = false;

  /// 拿不到身分**且**讀不到房間 → 這個房對我而言不存在，退場回列表。
  ///
  /// 走的是與「被管理員移出」完全一樣的收尾（清本機身分、退訂、回列表），
  /// 因為對使用者來說結果是同一件事：這個房他進不去了。留在原地只會看到
  /// 一個永遠在重連的空畫面。
  void _leaveIfUnreadable(WidgetRef ref) {
    if (_leaving) return;
    final identity = ref.read(identityProvider(widget.roomId));
    final detail = ref.read(roomDetailProvider(widget.roomId));
    // hasError 而不是 !hasValue：loading 中兩者都還沒有值，那是正常過程
    if (!identity.hasError || !detail.hasError) return;
    _leaving = true;
    unawaited(() async {
      final settings = ref.read(settingsRepoProvider);
      await settings.setParticipantId(widget.roomId, null);
      ref.read(realtimeServiceProvider).unsubscribe(widget.roomId);
      if (!mounted) return;
      context.go('/rooms');
      // 刻意**不轉述 Hub 的原話**。走到這裡的錯誤多半是 401
      // `participant_header_required`，而那句話（「這個畫面沒有帶上房間
      // 身分（程式問題，與 API token 無關）」）是寫給改程式的人看的——
      // 它在別的地方是對的，因為那裡確實是呼叫端漏帶標頭。這裡不是：
      // 使用者做的事是「點了一個他沒份的房」，那句話對他毫無意義。
      //
      // 🔴 **但有一種例外必須講出來**：憑證是 agent 的（403
      // `human_token_required`）。那時每一個房間都會走到這裡，而「你不是
      // 這個聊天室的成員」把人導向一個根本不存在的成員資格問題——他會去
      // 要邀請、去問自己有沒有被踢，而要做的事其實在發邀請的那一端
      // （09/12 艾斯維爾在別人的 Hub 上花了一整晚才查到這裡）。
      final identityError = ref.read(identityProvider(widget.roomId)).error;
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(identityError is HumanCredentialRequiredException
            ? AppLocalizations.of(context).chatAgentTokenNoRooms
            : AppLocalizations.of(context).chatNotAMember),
      ));
    }());
  }

  void _scrollToBottom() {
    // 預覽中：關掉預覽，主列表重新掛上時本來就在最新
    if (_preview != null) {
      setState(() {
        _preview = null;
        _awayFromBottom = false;
        _newWhileAway = 0;
      });
      return;
    }
    // 送出成功時也會走這裡，而那條路徑不保證 list 已經 attach（剛進房就
    // 發言、或畫面正在重建）。沒有 clients 時安靜跳過捲動即可——reverse
    // list 的初始位置本來就是底部，不捲也在對的地方
    if (_scroll.hasClients) {
      _scroll.animateTo(
        0,
        duration: const Duration(milliseconds: 260),
        curve: Curves.easeOut,
      );
    }
    setState(() => _newWhileAway = 0);
  }

  /// 遠距跳轉：用 `around_seq` 取目標前後各 [kFocusPreviewRadius] 則開預覽，
  /// 不動 feed（回來的是「錨點前後」，灌進 feed 會在中間留洞）。
  Future<void> _openPreview(int seq) async {
    void say(String text) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(text)));
      }
    }

    try {
      final identity = await ref.read(identityProvider(widget.roomId).future);
      final page = await ref.read(messagesApiProvider).read(
            widget.roomId,
            aroundSeq: seq,
            radius: kFocusPreviewRadius,
            participantId: identity.participantId,
          );
      if (!mounted) return;
      final list = page.messages.toList()..sort((a, b) => a.seq.compareTo(b.seq));
      if (!list.any((m) => m.seq == seq)) {
        say(AppLocalizations.of(context).chatMessageGone);
        return;
      }
      setState(() => _preview = (seq: seq, messages: list));
    } on NotFoundException {
      say(AppLocalizations.of(context).chatMessageGone);
    } catch (_) {
      say(AppLocalizations.of(context).chatFocusLoadFailed);
    }
  }

  /// 粗跳最多試幾輪。**有上限是刻意的**：估計不收斂時（例如目標附近全是
  /// 超高的圖片訊息）無限重跳會把畫面拖著上下跑，那比跳歪更糟。
  static const _focusMaxAttempts = 4;

  /// `#` 的候選：本房掛接板上的卡。
  ///
  /// **build 與送出共用這一份**——兩邊各寫一次的話，畫面上選得到的卡與
  /// 送出時認得的卡會慢慢分岔，而分岔的那些會變成 Hub 的 422（內文寫了
  /// `#[標題]` 但 card_refs 沒帶），使用者完全看不出哪裡不對。
  List<CardCandidate> _cardsFrom(BoardSnapshot? snap) {
    if (snap == null) return const [];
    return [
      // 已刪除、已取消、已搬走的不列：候選是「現在可以指誰」，不是板的
      // 完整歷史。
      //
      // ⚠️ **這份條件與 Hub 反向檢查的語料是同一組，改一邊要改兩邊**
      // （`app.py` 的 `_resolve_card_refs`）。兩邊不一致的後果不是誤判而是
      // 死局：寬的那端要求帶 ref、窄的那端不給選，而錯誤訊息會叫使用者
      // 「從候選重選一次」——候選裡根本沒有那張卡（09/09 房 seq 111）
      for (final t in snap.tasks.values)
        if (!t.deleted && t.status != 'cancelled' && t.status != 'moved')
          CardCandidate(
            boardId: snap.boardId,
            taskId: t.id,
            title: t.title,
            status: t.status,
          ),
    ];
  }

  /// 點了訊息裡的卡片指涉：導到那塊板並把那張卡打開。
  ///
  /// 預設走**房軸**（`/rooms/:roomId/board`）而不是板的權威路由——後者是
  /// 另一個分頁，跳過去就離開了 ROOMS，人回不到剛剛那段對話
  /// （艾斯維爾 09/14）。
  ///
  /// ⚠️ **但指涉只在發文當下保證指著本房的板。** 房換過板之後，舊訊息指的
  /// 是舊板，那張卡不在新板上——房軸開過去只會看到一塊沒有它的板，而且
  /// 安靜地什麼都不發生。那種情況退回板軸：離開聊天室是代價，但看得到卡。
  void _openCardRef(CardRef cardRef) {
    if (cardRef.taskId.isEmpty) return;
    final roomBoardId = ref.read(boardProvider(widget.roomId)).value?.boardId;
    final stay = cardIsOnRoomBoard(cardRef.boardId, roomBoardId ?? '');
    context.go(cardRoute(
        boardId: cardRef.boardId,
        taskId: cardRef.taskId,
        roomId: stay ? widget.roomId : null));
  }

  Future<void> _focusOn(int seq) async {
    _focusing = true;
    try {
      await _focusOnImpl(seq);
    } finally {
      _focusing = false;
    }
  }

  Future<void> _focusOnImpl(int seq) async {
    var feed = ref.read(roomFeedProvider(widget.roomId));
    final at = feed.messages.toList().indexWhere((m) => m.seq == seq);
    final mode = decideFocusMode(
      inFeed: at >= 0,
      fromBottom: at < 0 ? 0 : feed.length - 1 - at,
    );
    if (mode == FocusMode.preview) {
      await _openPreview(seq);
      return;
    }
    // 近距真跳轉：先離開預覽，等主列表掛回來
    if (_preview != null) {
      setState(() => _preview = null);
      await WidgetsBinding.instance.endOfFrame;
    }
    if (!mounted) return;
    feed = ref.read(roomFeedProvider(widget.roomId));
    final list = feed.messages.toList();
    final index = list.indexWhere((m) => m.seq == seq);
    if (index < 0) return;

    // 先標記目標，_focusKey 才會掛到那一則上——精修那一步要靠它拿到 context
    setState(() => _highlightSeq = seq);

    // 兩段式跳轉：粗跳把目標帶進 build 範圍，精修用它自己的高度對到畫面
    // 中央。ensureVisible 對還沒 build 的 item 無效，所以第一段不能省。
    //
    // 🔴 **粗跳會失手，而原本沒有人檢查它有沒有成功**（艾斯維爾 09/09 房
    // seq 22：訊息多的房間定位會偏）。失手時 `_focusKey.currentContext`
    // 是 null，精修那一步被安靜跳過，畫面就停在粗跳落到的地方——沒有錯誤、
    // 沒有提示，看起來只是「跳歪了」。所以這裡改成**重跳到量得到為止**，
    // 有上限，用完了要說出來
    BuildContext? ctx;
    // 迴圈中途目標整個消失（被刪、被捲出 feed）與「量不到位置」是兩件事，
    // 給使用者的話也不一樣——共用一句的話，他會以為只是沒對準而一直重試
    var vanished = false;
    for (var attempt = 0; attempt < _focusMaxAttempts; attempt++) {
      // 🔴 **每一輪都重新量目標在哪，不能沿用迴圈外算好的那份。**
      //
      // 粗跳往舊訊息捲時會越過 `_onScroll` 的載入門檻，`loadOlder` 補進
      // 一批 → `maxScrollExtent` 變大，而 `total` 若還是舊的，比值就偏大：
      // 偏大的比值 × 變大的總高度 = 落點越跳越往舊的方向跑，於是更容易
      // 再次觸發載入。**那不是收斂，是正回饋**，而它的觸發條件正好就是
      // 這個功能存在的理由——訊息多的房、跳很舊的釘選
      // （開發Novia (除錯) 09/09 房 seq 78 複核抓到）
      feed = ref.read(roomFeedProvider(widget.roomId));
      final round = feed.messages.toList();
      final at = round.indexWhere((m) => m.seq == seq);
      if (at < 0) {
        vanished = true;
        break;
      }
      final fromBottom = round.length - 1 - at;
      // 「載入更早的訊息…」那格也佔一個 item，`itemCount` 與
      // `maxScrollExtent` 都含它——少算一格，比值就偏大一格
      final total = round.length + (feed.hasMoreHistory ? 1 : 0);

      if (_scroll.hasClients) {
        await _scroll.animateTo(
          estimateFocusOffset(
            fromBottom: fromBottom,
            total: total,
            maxExtent: _scroll.position.maxScrollExtent,
          ),
          // 第一次給得從容一點（使用者看得出來畫面在移動），之後的重跳是
          // 修正，拖長只會讓人覺得卡住
          duration: Duration(milliseconds: attempt == 0 ? 320 : 160),
          curve: Curves.easeOut,
        );
      }
      await WidgetsBinding.instance.endOfFrame;
      if (!mounted) return;
      // 跨了 endOfFrame 這個 async gap，所以要檢查的是**那個 context 自己**
      // 還在不在（State.mounted 不能代答：目標訊息可能已經被捲出 build 範圍）
      ctx = _focusKey.currentContext;
      if (ctx != null && ctx.mounted) break;
      ctx = null;
      // 沒量到就再來一次。下一輪 feed、total 與 maxScrollExtent 一起重讀，
      // 三者同步時估計才會越來越準——**只重讀其中一個就是上面那個正回饋**
    }

    // `ctx.mounted` 在使用點再確認一次：迴圈裡那次檢查之後又跨了幾個
    // await，而目標訊息隨時可能被捲出 build 範圍
    if (ctx != null && ctx.mounted) {
      await Scrollable.ensureVisible(
        ctx,
        alignment: 0.5,
        duration: const Duration(milliseconds: 200),
        curve: Curves.easeOut,
      );
    } else {
      if (!mounted) return;
      // 用完重試仍然量不到。**這裡一定要出聲**——安靜結束的話，使用者
      // 看到的是「跳到一個看起來不對的位置」，而那與功能壞掉分不出來
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(vanished
              ? AppLocalizations.of(context).chatMessageGone
              : AppLocalizations.of(context).chatFocusMisaligned),
        ),
      );
    }
    if (!mounted) return;
    _highlightTimer?.cancel();
    _highlightTimer = Timer(const Duration(milliseconds: 1500), () {
      if (mounted) setState(() => _highlightSeq = null);
    });
  }

  /// 回報卡點下去：跳到那一輪對應的訊息（對應規則見
  /// [resolveRunMessageSeq]）。
  ///
  /// 先看已載入 feed 的 `run_id`，找不到問 Hub，Hub 答不出來才退回時間窗；
  /// 遠的由 [_focusOn] 開預覽。**對不上就安靜結束**：回報面板已經開了，
  /// 這一步只是順手，不該為它跳錯誤。
  Future<void> _focusRunReport(AgentRun run) async {
    final feed = ref.read(roomFeedProvider(widget.roomId));
    final participantId = ref.read(identityProvider(widget.roomId)).value?.participantId;
    final seq = await resolveRunMessageSeqRemote(
      run,
      feed.messages,
      fetchLastSeq: (runId) => ref
          .read(messagesApiProvider)
          .runLastMessageSeq(widget.roomId, runId,
              participantId: participantId),
    );
    if (seq == null || !mounted) return;
    await _focusOn(seq);
  }

  // ---------- 附件 ----------

  /// Hub 實際的單檔上限。伺服器沒回時退回預設值——寫死一個數字會讓人在
  /// 上限被調大之後仍然被 App 自己擋下來。
  int get _maxAttachmentBytes =>
      ref
          .read(roomDetailProvider(widget.roomId))
          .value
          ?.limits
          .maxAttachmentBytes ??
      const ServerLimits().maxAttachmentBytes;

  Future<void> _pickFiles() async {
    // file_picker 12 起 pickFiles 是靜態方法，取消時回空 list 而不是 null
    final files = await FilePicker.pickFiles();
    for (final f in files) {
      final path = f.path;
      if (path == null) continue;
      await _enqueue(filename: f.name, size: await f.length(), path: path);
    }
  }

  Future<void> _dropFiles(List<DropItem> items) async {
    final l10n = AppLocalizations.of(context);
    for (final item in items) {
      final stat = await FileStat.stat(item.path);
      // 拖進來的可能是資料夾。整包上傳不是這個功能該做的事，靜默跳過又會
      // 讓人以為是壞了，所以講一句
      if (stat.type == FileSystemEntityType.directory) {
        _toast(l10n.chatDropIsFolder(item.name));
        continue;
      }
      await _enqueue(filename: item.name, size: stat.size, path: item.path);
    }
  }

  /// 從剪貼簿取圖。回傳是否真的取到——沒有圖的話（一般文字貼上）什麼都不做。
  Future<bool> _pasteImage() async {
    final Uint8List? bytes;
    try {
      bytes = await Pasteboard.image;
    } catch (_) {
      // 平台不支援或剪貼簿被別的程式鎖住；貼上失敗不該讓輸入框壞掉
      return false;
    }
    if (bytes == null || bytes.isEmpty) return false;
    // Windows 剪貼簿給的是 BMP，直接當 png 送出去只有 App 自己讀得懂——
    // 見 toPngBytes 的說明
    final png = await toPngBytes(bytes);
    await _enqueue(
      // 剪貼簿的圖沒有檔名，用房內遞增的本機序號區分同一次對話裡的多張
      filename: '貼上的圖片-${++_localSeq}.png',
      size: png.length,
      bytes: png,
      mime: 'image/png',
    );
    return true;
  }

  Future<void> _enqueue({
    required String filename,
    required int size,
    String? path,
    Uint8List? bytes,
    String? mime,
  }) async {
    // 排隊與上傳都在 provider 裡跑（見 composer_attachments.dart）。
    // 擋下來的原因由它回傳，顯示仍然是畫面的事
    final rejected = await _attachments.enqueue(
      widget.roomId,
      filename: filename,
      size: size,
      maxBytes: _maxAttachmentBytes,
      path: path,
      bytes: bytes,
      mime: mime,
    );
    if (rejected != null && mounted) _toast(rejected);
  }

  void _removePending(ComposerAttachment a) =>
      _attachments.remove(widget.roomId, a);

  Future<void> _retryPending(ComposerAttachment a) =>
      _attachments.retry(widget.roomId, a);

  /// 群組 @ 展開成空的話講出來——例如房裡沒有人類卻發了 `@humans`。
  ///
  /// 不講的話，送出後的畫面與「成功叫到一群人」完全一樣，而發話者會就這樣
  /// 等下去。與 `unresolved_mentions`（打錯的人名）同族：**你以為叫到人了，
  /// 其實沒有**。
  void _warnEmptyGroups(PostResult sent) {
    if (sent.emptyGroups.isEmpty) return;
    final l10n = AppLocalizations.of(context);
    final names =
        sent.emptyGroups.map((g) => '@$g').join(l10n.commonListSeparator);
    _toast(l10n.chatEmptyGroupsWarn(names));
  }

  void _toast(String message) {
    if (!mounted) return;
    ScaffoldMessenger.of(context)
        .showSnackBar(SnackBar(content: Text(message)));
  }

  // ---------- 動作 ----------

  /// 送出一次編輯。
  ///
  /// 內容沒變就當作取消——送一次 PATCH 只會給那則掛上「已編輯」標記，
  /// 而使用者什麼都沒改。
  Future<void> _submitEdit(Message target, String content) async {
    if (content.trim() == target.content.trim()) {
      setState(() => _editTarget = null);
      return;
    }
    final identity = await ref.read(identityProvider(widget.roomId).future);
    try {
      await ref.read(messagesApiProvider).edit(
            target.id,
            participantId: identity.participantId,
            content: content,
          );
      if (mounted) setState(() => _editTarget = null);
    } on ApiException catch (e) {
      // 訊息照 Hub 的講法：常見情境是這則剛被別人刪掉，或房間剛被封存
      _toast(e.message);
    }
  }

  Future<void> _send(String content, List<String> mentions) async {
    // 編輯中就走編輯，不發新訊息。分岔放在這裡而不是輸入列裡：輸入列是純
    // 呈現元件，不該知道 Hub 的存在
    final editing = _editTarget;
    if (editing != null) {
      await _submitEdit(editing, content);
      return;
    }
    final identity = await ref.read(identityProvider(widget.roomId).future);
    // 只帶已上傳完成的；輸入列不讓有未完成項目時送出，這裡是第二道防線
    final attachmentIds = [
      for (final a in _pending)
        if (a.isReady && a.remoteId != null) a.remoteId!,
    ];
    try {
      final sent = await ref
          .read(messagesApiProvider)
          .post(
            widget.roomId,
            participantId: identity.participantId,
            content: content,
            mentions: mentions,
            replyTo: _replyTarget?.id,
            attachmentIds: attachmentIds,
            // 指涉**從內文回推**，不另外記使用者選過什麼。他可以手改內文、
            // 把插好的 `#[標題]` 刪掉一半——那時「內文寫了什麼」是唯一還
            // 算數的真相，而 Hub 的雙向驗證比對的也正是內文
            cardRefs: extractCardRefs(
              content,
              _cardsFrom(ref.read(boardProvider(widget.roomId)).value),
            ).map((c) => c.taskId).toList(),
          );
      _warnEmptyGroups(sent);
      _clearDraft();
      if (mounted) {
        _attachments.clear(widget.roomId);
        setState(() => _replyTarget = null);
        // 自己按下送出是明確的意圖表達：「我剛說的話在哪」比「保持原本的
        // 閱讀位置」重要。所以**無條件**回到底部，不看 _atBottom——
        // 往上翻歷史時發言卻看不到自己的訊息，正是「沒有自動捲動」的症狀
        _scrollToBottom();
      }
    } on ParticipantInvalidException {
      // 身分失效：重新 join 後重試一次（僅一次，避免無限迴圈）
      ref.invalidate(identityProvider(widget.roomId));
      final fresh = await ref.read(identityProvider(widget.roomId).future);
      try {
        await ref
            .read(messagesApiProvider)
            .post(
              widget.roomId,
              participantId: fresh.participantId,
              content: content,
              mentions: mentions,
              replyTo: _replyTarget?.id,
              attachmentIds: attachmentIds,
            );
      } on ApiException catch (e) {
        // ⚠️ **這裡要自己接。** catch 區塊裡丟出來的例外**不會**落到同一層
        // 的 sibling `on ApiException`——沒有這一段的話，重試失敗是完全
        // 沒有聲音的：草稿留著（那是對的），但畫面什麼都不說，
        // 而使用者以為訊息送出去了（@審核用Codex-2 2026-09-03）
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
              SnackBar(content: Text(sendErrorText(context, e))));
        }
        rethrow;
      }
      _clearDraft();
      if (mounted) {
        _attachments.clear(widget.roomId);
        setState(() => _replyTarget = null);
        // 自己按下送出是明確的意圖表達：「我剛說的話在哪」比「保持原本的
        // 閱讀位置」重要。所以**無條件**回到底部，不看 _atBottom——
        // 往上翻歷史時發言卻看不到自己的訊息，正是「沒有自動捲動」的症狀
        _scrollToBottom();
      }
    } on ApiException catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(sendErrorText(context, e))));
      }
      rethrow;
    }
  }

  /// 說出去了就不再是草稿。
  ///
  /// ⚠️ **只在送出成功之後叫它。** 送出前先清的話，POST 失敗時輸入框裡
  /// 還看得到那句話、倉裡卻已經空了——切個房再回來就沒了，而使用者以為
  /// 它一直在那裡（@審核用Codex-2 2026-09-02）。
  ///
  /// 這與「輸入列自己會清空顯示」是兩份狀態，兩份都要清：不清這裡的話，
  /// 下次進這個房又會把已經送出的那句話載回來。
  void _clearDraft() =>
      ref.read(composerDraftsProvider.notifier).clear(widget.roomId);

  /// 從一則訊息長出一張 Task。
  ///
  /// **這是 App 上唯一產得出 `source_seq` 的路徑。** Hub 一直收這個欄位、
  /// 卡片抽屜也一直畫著「↩ 跳回聊天室」，但 App 這側沒有任何地方生得出那個
  /// 值——agent 用 MCP 建卡時有，人只能從 board 畫面建，而那裡沒有「來源
  /// 訊息」這種東西。
  ///
  /// 走 loose task（落在「未分類」）而不是要人先挑一個階段：那個端點本來就
  /// 是為「隨手記一件事」設計的，而從一則訊息長出一張卡正是那件事。要人為
  /// 了記一件事先選好位置，實際的結果是他乾脆不記。
  Future<void> _createTaskFrom(Message m) async {
    // 訊息本身多半不是一個好的任務名，但預填讓這條路徑比複製貼上快
    final excerpt = m.content.trim().replaceAll(RegExp(r'\s+'), ' ');
    final result = await showBoardCreateDialog(
      context,
      kind: 'task',
      parentTitle: AppLocalizations.of(context).chatTaskUncategorizedFrom(m.seq),
      initialTitle: excerpt.length > 60 ? excerpt.substring(0, 60) : excerpt,
    );
    if (result == null || !mounted) return;
    final id = await runBoardAction(
      context,
      () => ref.read(boardActionsProvider(widget.roomId)).addLooseTask(
            result.title,
            description: result.description,
            priority: result.priority,
            sourceSeq: m.seq,
          ),
    );
    // 卡建在另一個畫面上，這裡不說一聲就沒有任何跡象顯示它成功了
    if (id != null && mounted) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(AppLocalizations.of(context).chatTaskAddedToBoard),
        action: SnackBarAction(
          label: AppLocalizations.of(context).chatGoSee,
          onPressed: () => context.go('/rooms/${widget.roomId}/board'),
        ),
      ));
    }
  }

  /// 加／換／取消我的表情。樂觀更新：先改畫面，失敗再還原並提示。
  /// 選到自己目前那個＝取消，選別的＝替換（每人每則只有一個）。
  Future<void> _react(Message m, String emoji) async {
    final feed = ref.read(realtimeServiceProvider).feed(widget.roomId);
    final identity = await ref.read(identityProvider(widget.roomId).future);
    final api = ref.read(messagesApiProvider);
    final ok = await reactOptimistic(
      feed: feed,
      messageId: m.id,
      fallbackBefore: m.reactions,
      emoji: emoji,
      myName: identity.displayName,
      send: (cancel) => cancel
          ? api.unreact(m.id, emoji, participantId: identity.participantId)
          : api.react(m.id, emoji, participantId: identity.participantId),
    );
    if (!ok && mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(AppLocalizations.of(context).reactionFailed)));
    }
  }

  Future<void> _showReactors(Message m, bool archived) async {
    final identity = await ref.read(identityProvider(widget.roomId).future);
    if (!mounted) return;
    await showReactorsPanel(
      context,
      canRemove: !archived,
      load: () => ref
          .read(messagesApiProvider)
          .reactors(m.id, participantId: identity.participantId),
      onRemoveMine: () async {
        final cur = ref
                .read(realtimeServiceProvider)
                .feed(widget.roomId)
                ?.byId(m.id)
                ?.reactions ??
            m.reactions;
        final mine = myReactionOf(cur);
        if (mine != null) await _react(m, mine);
      },
    );
  }

  Future<void> _togglePin(Message m) async {
    try {
      final identity = await ref.read(identityProvider(widget.roomId).future);
      final api = ref.read(messagesApiProvider);
      if (m.pinned) {
        await api.unpin(m.id, participantId: identity.participantId);
      } else {
        await api.pin(m.id, participantId: identity.participantId);
      }
    } on ApiException catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(e.message)));
      }
    }
  }

  Future<void> _delete(Message m) async {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final reasonCtl = ref.read(hostViewProvider) ? TextEditingController() : null;
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(
          l10n.chatDeleteMessageTitle,
          style: UepText.pageTitle(color: s.inkTitle),
        ),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Container(
              decoration: BoxDecoration(
                border: Border(
                  left: BorderSide(color: s.hairlineStrong, width: 2),
                ),
              ),
              padding: const EdgeInsets.only(left: 12),
              child: Align(
                alignment: Alignment.centerLeft,
                child: Text(
                  '${m.senderName ?? l10n.commonUnknownParen} · ${clockTime(m.createdAt)}　'
                  '${m.content.length > 60 ? '${m.content.substring(0, 60)}…' : m.content}',
                  style: UepText.serif(size: 14, color: s.inkMute, height: 1.8),
                ),
              ),
            ),
            const SizedBox(height: 14),
            Text(
              l10n.commonIrreversible,
              style: UepText.serif(size: 14.5, color: s.inkSoft),
            ),
            if (reasonCtl != null) ...[
              const SizedBox(height: 12),
              HostReasonField(controller: reasonCtl),
            ],
          ],
        ),
        actions: [
          UepButton(
            label: l10n.commonCancel,
            variant: UepButtonVariant.outline,
            small: true,
            onPressed: () => Navigator.of(context).pop(false),
          ),
          UepButton(
            label: l10n.commonDelete,
            variant: UepButtonVariant.danger,
            small: true,
            onPressed: () => Navigator.of(context).pop(true),
          ),
        ],
      ),
    );
    if (confirmed ?? false) {
      try {
        final identity = await ref.read(identityProvider(widget.roomId).future);
        await runWithHostReason(
          reasonCtl?.text,
          () => ref
              .read(messagesApiProvider)
              .delete(m.id, participantId: identity.participantId),
        );
      } on ApiException catch (e) {
        if (mounted) {
          ScaffoldMessenger.of(context)
              .showSnackBar(SnackBar(content: Text(e.message)));
        }
      }
    }
  }

  // ---------- build ----------

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final roomId = widget.roomId;
    final detailAsync = ref.watch(roomDetailProvider(roomId));
    // 附件要直接向 Hub 取圖，因此氣泡需要位址與 token
    final config = ref.watch(appConfigProvider);
    final messagesAsync = ref.watch(messagesProvider(roomId));
    final feed = ref.watch(roomFeedProvider(roomId));
    // 讓 join 在進房時就發生（不等第一次發言）
    final identityAsync = ref.watch(identityProvider(roomId));

    // 重連補訊完成後刷新成員與房間狀態（§4.4 步驟 [4]）
    ref.listen(connectionStatusProvider, (prev, next) {
      if (next.value is Connected && prev?.value is! Connected) {
        ref.invalidate(roomDetailProvider(roomId));
      }
    });

    // 自己的 join 完成後刷新成員：新房間常在 join 完成前就抓了 detail，
    // 成員清單會缺自己（kind 徽章全落 other、@ 選單空白）
    ref.listen(identityProvider(roomId), (prev, next) {
      if (next.hasValue && prev?.hasValue != true) {
        ref.invalidate(roomDetailProvider(roomId));
        // 進房會讓 Hub 把對應的指派標成 accepted——邀請卡該在**這一刻**消失，
        // 而不是等房間列表下一輪輪詢。走 `/rooms/...` 進來的人是從那張卡點
        // 過來的，回列表時還看到它等於「按了沒反應」
        ref.invalidate(roomListProvider);
      }
    });

    // 讀不到這個房 → 退場回列表，與「被管理員移出」同一條路。
    //
    // 🚨 **判定必須是「拿不到身分 *且* 讀不到房間」**，不能只看其中一個：
    // - 只看讀取失敗：join 還在跑的時候讀取本來就會 401
    //   （`participant_header_required` 是「還不知道你是誰」，不是
    //   「你不是成員」），那是時序，不是權限
    // - 只看 join 失敗：封存房本來就 join 不了（409），但成員仍讀得到
    //   歷史——那是刻意保留的唯讀瀏覽，不可以把人踢出去
    //
    // 兩個同時失敗才是真的沒份。實際長出這個需求的情境：主持人用主持人
    // 模式封了一個自己沒份的房，然後把模式關掉——房沒有建立者、他不是
    // 成員，於是畫面停在一個永遠讀不到的房上，只顯示「重連中」。
    ref.listen(identityProvider(roomId), (_, _) => _leaveIfUnreadable(ref));
    ref.listen(roomDetailProvider(roomId), (_, _) => _leaveIfUnreadable(ref));

    // 解封後重建人類身分：封存期間進房的 join 會收到 409，
    // 這個錯誤被 keepAlive 快取住，不清掉會讓之後所有發言都撞「已封存」
    ref.listen(roomDetailProvider(roomId), (prev, next) {
      final wasArchived = prev?.value?.room.isArchived ?? false;
      final detail = next.value;
      if (wasArchived && detail != null && !detail.room.isArchived) {
        ref.invalidate(identityProvider(roomId));
      }
    });

    // 新訊息計數（使用者不在底部時不強制捲動，顯示提示 pill）
    ref.listen(messagesProvider(roomId), (prev, next) {
      final list = next.value;
      if (list == null) return;
      final chatCount = list.where((m) => !m.isSystem).length;
      if (_lastSeenCount != 0 && chatCount > _lastSeenCount && !_atBottom) {
        setState(() => _newWhileAway += chatCount - _lastSeenCount);
      }
      _lastSeenCount = chatCount;
      // 系統訊息（加入/離開/封存/解封）到達 → 成員與房間狀態已變，刷新 detail
      final systemCount = list.where((m) => m.isSystem).length;
      if (_lastSystemCount != null && systemCount != _lastSystemCount) {
        ref.invalidate(roomDetailProvider(roomId));
      }
      _lastSystemCount = systemCount;
      // **房裡有任何動靜就重抓成員列**，不只看系統訊息。
      //
      // 系統訊息本來是成員變動的唯一訊號，但 subagent 的進出刻意不進訊息流
      // （subagent 身分契約 §2），那個訊號對它們完全不作用——結果是
      // 已經結束的子代理繼續掛在列表上，而剛加入的那個頂著「other」徽章
      // （艾斯維爾 2026-08-31 實機發現）。抽掉唯一的更新訊號，就要另外給。
      //
      // 節流 3 秒：一則訊息一次重抓在熱絡的房裡是白費的請求，而成員變動
      // 慢得多。陌生發送者不受節流限制——那是「有人在說話而我不認識他」，
      // 等三秒等於讓他的第一則發言頂著錯的徽章。
      final known = detailAsync.value?.participants;
      final ids = {
        for (final p in known ?? const <Participant>[]) ...{p.id, ...p.aliasIds},
      };
      final unknown = ids.isEmpty
          ? const <String>[]
          : [
              for (final m in list)
                if (m.senderId != null &&
                    !ids.contains(m.senderId) &&
                    !_refetchedFor.contains(m.senderId))
                  m.senderId!,
            ];
      final stranger = unknown.isNotEmpty;
      _refetchedFor.addAll(unknown);
      final now = DateTime.now();
      final due = _lastMemberFetch == null ||
          now.difference(_lastMemberFetch!) > const Duration(seconds: 3);
      if (stranger || due) {
        _lastMemberFetch = now;
        ref.invalidate(roomDetailProvider(roomId));
      }
      // 已讀 cursor：視窗開著就推進（未讀點的資料源）
      final settings = ref.read(settingsRepoProvider);
      settings.setLastReadSeq(roomId, feed.cursor);
      // 人真的在看這個房了，那些 @ 就算處理過。**只清 mention，不清問題**
      // ——問題要答了才算完，看到不算（那正是「容易被忽略」的成因）
      if (settings.pendingMentions(roomId) > 0) {
        settings.clearPendingMentions(roomId).then((_) {
          TaskbarBadge.instance.apply(
            unhandledCount(
              realtime: ref.read(realtimeServiceProvider),
              pendingInvites: ref.read(myPendingInvitesProvider).length,
              settings: settings,
            ),
          );
        });
      }
    });

    final archived =
        feed.roomStatus == 'archived' ||
        (detailAsync.value?.room.isArchived ?? false);
    final members = detailAsync.value?.participants ?? const [];
    final activeMembers = members
        .where((p) => p.isActive)
        .toList(growable: false);
    final myId = identityAsync.value?.participantId;
    final room = detailAsync.value?.room;

    final pinnedMessages = feed.messages
        .where((m) => m.pinned && !m.deleted)
        .toList(growable: false);

    final actions = MessageActions(
      onReply: (m) => setState(() {
        _replyTarget = m;
        _editTarget = null;
      }),
      onEdit: (m) => setState(() {
        _editTarget = m;
        _replyTarget = null;
      }),
      onTogglePin: _togglePin,
      onDelete: _delete,
      onCreateTask: _createTaskFrom,
      onReact: _react,
      onShowReactors: (m) => _showReactors(m, archived),
      enabled: !archived,
    );

    // 被我標記的成員：時間軸與側欄共用同一份，所以放在 provider 裡
    // （載入在 initState，build 期間不改 state）
    final highlightedIds =
        ref.watch(highlightedMembersProvider)[roomId] ?? const <String>{};
    final kindById = {
      for (final p in members) ...{
        p.id: p.kind,
        // 同 session 的舊身分（換名重進前）沿用同一 kind
        for (final alias in p.aliasIds) alias: p.kind,
      },
    };
    // 子代理的發話者 → 父層名字。歷史訊息也要對得回去，所以掃的是
    // `members`（含已離開的）而不是 activeMembers——子代理本來就是短命的，
    // 只認 active 的話它一走，它說過的話就變成無主的發言
    // aliases 也要收：父層離開後重進會拿到新的 participant id，舊 id 被
    // Hub 收進 alias_ids，而歷史 subagent 的 parent_id 指的是**舊的那個**。
    // 只收代表列的話，那些訊息會顯示「（未知）的子代理」——看起來像資料
    // 壞了，其實只是對照表少了一半（Codex review #6）
    final nameById = {
      for (final p in members) ...{
        p.id: p.displayName,
        for (final alias in p.aliasIds) alias: p.displayName,
      },
    };
    final subagentParentById = {
      for (final p in members)
        if (p.ephemeral && p.parentId != null)
          p.id: nameById[p.parentId!] ?? AppLocalizations.of(context).commonUnknownParen,
    };

    // 主列表與遠距預覽共用的單則訊息畫法。[isTarget]＝這則是跳轉目標
    // （掛 _focusKey 給真跳轉量位置、播金色呼吸）
    Widget buildItem(Message m, {required bool isTarget}) {
                    // 跳轉目標掛上 _focusKey。system 訊息也可能是
                    // 目標（釘選收據就是 system），只掛 chat 分支
                    // 會讓那些跳轉安靜地退回粗跳的誤差
                    Widget keyed(Widget tile) => isTarget
                        ? KeyedSubtree(key: _focusKey, child: tile)
                        : tile;
                    if (m.isSystem) {
                      final tile = SystemMessageTile(message: m);
                      final shown = LiveSystemEvent.celebratory
                              .contains(m.systemEvent)
                          ? CelebrationHighlight(
                              messageId: m.id, child: tile)
                          : tile;
                      // 跳轉目標是 system 訊息（回報卡的 push 通知）
                      // 時，播與一般訊息同一個金色呼吸
                      return keyed(isTarget
                          ? FocusPulse(child: shown)
                          : shown);
                    }
                    // 訊息自帶的 kind 快照優先，名冊只是備援：
                    // run 成員結束後不在名冊裡，反查會把它們的發言
                    // 退成 other
                    final kind = m.resolveSenderKind(kindById);
                    return keyed(Padding(
                      padding: const EdgeInsets.symmetric(vertical: 9),
                      child: MessageBubble(
                        message: m,
                        isSelf: myId != null && m.senderId == myId,
                        senderKind: kind,
                        actions: actions,
                        highlighted: isTarget,
                        memberHighlighted: m.senderId != null &&
                            highlightedIds.contains(m.senderId),
                        serverUrl: config.serverUrl,
                        token: config.token,
                        // 附件下載也在讀取邊界內（Hub 側 3605638）
                        participantId: myId,
                        // 附件的「加到階段」要知道是哪間房
                        roomId: widget.roomId,
                        subagentOf: m.senderId == null
                            ? null
                            : subagentParentById[m.senderId],
                        onTapCard: _openCardRef,
                        devMode: config.devMode,
                      ),
                    ));
    }

    final wide = MediaQuery.sizeOf(context).width >= 1200;

    final chatColumn = _withDropTarget(
      s,
      Column(
        children: [
          RoomHeader(
            roomId: roomId,
            roomName: room?.name ?? '…',
            topic: room?.topic ?? '',
            archived: archived,
            pinnedCount: pinnedMessages.length,
            memberCount: activeMembers.length,
            showMembersButton: !wide,
            isOps: room?.isOps ?? false,
            archivedByHost: room?.archivedByHost ?? false,
            archiveReason: room?.archiveReason ?? '',
          ),
          if (pinnedMessages.isNotEmpty && !archived)
            _PinnedStrip(roomId: roomId, latest: pinnedMessages.last),
          // 封存請求。封存房裡不會有 pending（封存時一律標 superseded），
          // 所以不必自己判斷 archived。
          // 撐高／收合：它插在訊息區上方，出現與消失都會推動整串訊息
          UepReveal(
            grow: true,
            child: switch (detailAsync.value?.archiveRequest) {
              final req? => ArchiveRequestBanner(
                  roomId: roomId,
                  request: req,
                  youAreAdmin: detailAsync.value?.youAreAdmin ?? false,
                ),
              _ => null,
            },
          ),
          Expanded(
            child: ChatMiddle(
              roomId: roomId,
              participantId: myId,
              queueOpen: _queueOpen && (room?.isOps ?? false) && !archived,
              messages: Stack(
                children: [
                  messagesAsync.when(
                    loading: () => const Center(
                      child: SizedBox(
                        width: 20,
                        height: 20,
                        child: CircularProgressIndicator(
                          strokeWidth: 2,
                          color: UepColors.gold,
                        ),
                      ),
                    ),
                    error: (e, _) => ErrorState(
                      error: e,
                      onRetry: () => ref.invalidate(messagesProvider(roomId)),
                    ),
                    data: (messages) {
                      if (messages.isEmpty) {
                        return EmptyState(title: AppLocalizations.of(context).chatNoMessages);
                      }
                      final preview = _preview;
                      if (preview != null) {
                        return _desaturateIfArchived(
                          archived,
                          SelectionArea(
                            contextMenuBuilder: (_, _) => const SizedBox.shrink(),
                            child: FocusPreview(
                              messages: preview.messages,
                              targetSeq: preview.seq,
                              itemBuilder: (m, {required isTarget}) =>
                                  buildItem(m, isTarget: isTarget),
                            ),
                          ),
                        );
                      }
                      // SelectionArea 取代各訊息自己的 SelectableText：右鍵留給訊息
                      // 選單，而選取可以跨訊息（要複製一整段對話時差很多）
                      final list = _desaturateIfArchived(
                        archived,
                        SelectionArea(
                          // **壓掉原生的選取選單。** 上面那句「右鍵留給訊息選單」
                          // 原本只是意圖——SelectionArea 在桌面端自帶一份
                          // context menu（Select all／Copy），於是右鍵會同時彈出
                          // 兩個浮層互相疊壓。
                          //
                          // 回空而不是拿掉 SelectionArea：**拖選的能力要留著**，
                          // 要砍的只有那個選單。複製整則的入口在我們自己的選單裡
                          // （「複製內容」），拖選部分文字則靠這個 SelectionArea。
                          contextMenuBuilder: (_, _) => const SizedBox.shrink(),
                          child: ListView.builder(
                            controller: _scroll,
                            reverse: true,
                            padding: const EdgeInsets.symmetric(
                              horizontal: 24,
                              vertical: 18,
                            ),
                            itemCount:
                                messages.length + (feed.hasMoreHistory ? 1 : 0),
                            itemBuilder: (context, i) {
                              if (i >= messages.length) {
                                return Padding(
                                  padding: const EdgeInsets.symmetric(
                                    vertical: 16,
                                  ),
                                  child: Center(
                                    child: MonoLabel(AppLocalizations.of(context).chatLoadOlder,
                                        size: 9),
                                  ),
                                );
                              }
                              final m = messages[messages.length - 1 - i];
                              return buildItem(m, isTarget: m.seq == _highlightSeq);
                            },
                          ),
                        ),
                      );
                      return list;
                    },
                  ),
                  if (_preview != null || _awayFromBottom || _newWhileAway > 0)
                    JumpLatestButton(
                      unread: _newWhileAway,
                      onTap: _scrollToBottom,
                    ),
                ],
              ),
            ),
          ),
          MessageComposer(
            trailingAccessory: composerQueueAccessory(
              isOps: room?.isOps ?? false,
              expanded: _queueOpen,
              onTap: () => setState(() => _queueOpen = !_queueOpen),
            ),
            // 這個房間上次沒說完的話。**只在 State 建立時讀一次**——
            // `ValueKey(roomId)` 保證換房就是新的一顆 State，所以「讀一次」
            // 與「每次換房重讀」在這裡是同一件事
            initialText: ref.read(composerDraftsProvider.notifier)
                .of(widget.roomId),
            onTextChanged: (t) => ref
                .read(composerDraftsProvider.notifier)
                .set(widget.roomId, t),
            // 上下鍵的歷史。**watch 不是 read**——每送出一則就多一筆，
            // 用 read 的話輸入框手上會一直是進畫面當下的那一份
            history: ref.watch(composerHistoryProvider)[widget.roomId] ??
                const [],
            onHistoryAdd: (t) =>
                ref.read(composerHistoryProvider.notifier)
                    .add(widget.roomId, t),
            // `#` 的候選：本房掛接板上的卡。
            //
            // **已刪除與已取消的不列**——指涉一張不存在的卡沒有意義，而
            // 候選清單是「現在可以指誰」，不是板的完整歷史。板還沒讀進來
            // （或這個房沒掛板）時是空清單，那時 `#` 不會有任何反應
            cards: _cardsFrom(ref.watch(boardProvider(widget.roomId)).value),
            members: activeMembers,
            enabled: !archived,
            replyTarget: _replyTarget,
            onCancelReply: () => setState(() => _replyTarget = null),
            // 用來判斷「自己回自己」——那種回覆 Hub 不會 tag 任何人，
            // 預覽也就不該列
            selfParticipantId: ref
                .watch(identityProvider(widget.roomId))
                .value
                ?.participantId,
            editTarget: _editTarget,
            onCancelEdit: () => setState(() => _editTarget = null),
            onSend: _send,
            // 待送附件活在房間層級的 provider 裡（見 composer_attachments.dart）
            // ——這裡 watch 它，上傳進度與完成才畫得出來
            attachments:
                ref.watch(composerAttachmentsProvider)[widget.roomId] ??
                    const [],
            // 封存房唯讀，附件入口一併收起
            onPickFiles: archived ? null : _pickFiles,
            onPasteImage: archived ? null : _pasteImage,
            onRemoveAttachment: _removePending,
            onRetryAttachment: _retryPending,
          ),
        ],
      ),
    );

    if (!wide) {
      return Scaffold(
        backgroundColor: s.bg,
        endDrawer: Drawer(
          backgroundColor: s.bgSoft,
          child: SafeArea(
            child: _MembersPanel(
              roomId: roomId,
              members: members,
              myId: myId,
              archived: archived,
              limits: detailAsync.value?.limits ?? const ServerLimits(),
              youAreAdmin: detailAsync.value?.youAreAdmin ?? false,
              isOps: room?.isOps ?? false,
              onFocusRun: _focusRunReport,
            ),
          ),
        ),
        body: chatColumn,
      );
    }
    final isOps = room?.isOps ?? false;
    return Scaffold(
      backgroundColor: s.bg,
      // 側欄寬度是拖出來的偏好，但**版面有最後決定權**：落盤的值可能是在
      // 更寬的視窗上拖的，直接用會把訊息區擠沒，所以依當下可用寬再夾一次。
      body: LayoutBuilder(builder: (context, box) {
        final sidebarWidth = clampRightPaneWidth(
          ref.watch(appConfigProvider.select((c) => c.rightPaneWidth)),
          available: box.maxWidth - kPaneDividerWidth - kMainPaneMinWidth,
        );
        final columns = Row(
          children: [
            Expanded(child: chatColumn),
            PaneDivider(
              tooltip: AppLocalizations.of(context).shellPaneResizeHint,
              // 往左拖是加寬：分隔線在側欄左邊，位移方向與寬度相反
              onDelta: (dx) => ref
                  .read(appConfigProvider.notifier)
                  .setRightPaneWidth(sidebarWidth - dx),
              onReset: () => ref
                  .read(appConfigProvider.notifier)
                  .setRightPaneWidth(kRightPaneDefaultWidth),
            ),
            Container(
              width: sidebarWidth,
              decoration: BoxDecoration(
                color: s.bgSoft,
                border: Border(left: BorderSide(color: s.line)),
              ),
              child: _MembersPanel(
                roomId: roomId,
                members: members,
                myId: myId,
                archived: archived,
                limits: detailAsync.value?.limits ?? const ServerLimits(),
                youAreAdmin: detailAsync.value?.youAreAdmin ?? false,
                isOps: isOps,
                onFocusRun: _focusRunReport,
              ),
            ),
          ],
        );
        // 回報面板疊在訊息區上方（不是側欄裡向下展開），所以掛在整列之上。
        // Esc 關閉：綁在這一層，輸入框那邊自己吃掉的 Esc（候選選單）先處理
        return !isOps
            ? columns
            : CallbackShortcuts(
                bindings: {
                  const SingleActivator(LogicalKeyboardKey.escape): () => ref
                      .read(selectedRunIdProvider.notifier)
                      .clear(roomId),
                },
                child: Stack(
                  children: [
                    columns,
                    Positioned.fill(
                      child: RunReportOverlay(
                        roomId: roomId,
                        sidebarWidth: sidebarWidth,
                      ),
                    ),
                  ],
                ),
              );
      }),
    );
  }

  /// 桌面才掛拖放。desktop_drop 只實作 windows/macos/linux/web，在 Android
  /// 上掛了會在通道呼叫時炸 MissingPluginException——那是「有支援才掛」而不是
  /// 「掛了再處理錯誤」的情境。
  Widget _withDropTarget(UepSurface s, Widget child) {
    if (!supportsDesktopFileDrop) return child;
    return DropTarget(
      onDragEntered: (_) => setState(() => _dragging = true),
      onDragExited: (_) => setState(() => _dragging = false),
      onDragDone: (detail) {
        setState(() => _dragging = false);
        _dropFiles(detail.files);
      },
      child: Stack(
        children: [
          child,
          if (_dragging)
            Positioned.fill(
              child: IgnorePointer(
                child: Container(
                  color: UepColors.gold.withValues(alpha: .08),
                  child: Center(
                    child: Container(
                      padding: const EdgeInsets.symmetric(
                        horizontal: 18,
                        vertical: 12,
                      ),
                      decoration: BoxDecoration(
                        color: s.bgCard,
                        borderRadius: BorderRadius.circular(8),
                        border: Border.all(color: UepColors.gold),
                      ),
                      child: MonoLabel(
                        AppLocalizations.of(context).chatDropToAttach,
                        size: 10,
                        color: UepColors.gold,
                        letterSpacing: 2.0,
                      ),
                    ),
                  ),
                ),
              ),
            ),
        ],
      ),
    );
  }

  Widget _desaturateIfArchived(bool archived, Widget child) {
    if (!archived) return child;
    // 設計稿：封存房內容 saturate(.35)
    const sat = 0.35;
    const r = 0.2126, g = 0.7152, b = 0.0722;
    return ColorFiltered(
      colorFilter: const ColorFilter.matrix([
        r + (1 - r) * sat,
        g * (1 - sat),
        b * (1 - sat),
        0,
        0,
        r * (1 - sat),
        g + (1 - g) * sat,
        b * (1 - sat),
        0,
        0,
        r * (1 - sat),
        g * (1 - sat),
        b + (1 - b) * sat,
        0,
        0,
        0,
        0,
        0,
        1,
        0,
      ]),
      child: child,
    );
  }
}

// ---------- middle ----------

/// 輸入列以上、標頭以下的那一段：訊息區、待答問題、佇列小區塊。
///
/// 待答與佇列的高度上限依**這一段實際分到的高度**算——鍵盤彈出時這一段會
/// 縮，用螢幕高算的話會把輸入列擠出畫面。輸入列刻意不在 [LayoutBuilder]
/// 裡面，高度變動不會重建它。
class ChatMiddle extends StatelessWidget {
  const ChatMiddle({
    super.key,
    required this.roomId,
    required this.participantId,
    required this.queueOpen,
    required this.messages,
  });

  final String roomId;
  final String? participantId;
  final bool queueOpen;
  final Widget messages;

  @override
  Widget build(BuildContext context) => LayoutBuilder(
        builder: (context, box) {
          final h = box.maxHeight;
          return Column(
            children: [
              Expanded(child: messages),
              // 下方兩塊合起來最多到這裡，再多就在區塊裡捲；訊息區留一點
              ConstrainedBox(
                constraints:
                    BoxConstraints(maxHeight: h - math.min(64.0, h * .4)),
                child: SingleChildScrollView(
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      if (participantId != null)
                        PendingQuestions(
                          roomId: roomId,
                          participantId: participantId!,
                          maxListHeight: math.max(80.0, h * .6),
                        ),
                      // 佇列資料只在小區塊自己裡面 watch：在外層 watch 的話，
                      // 每次輪詢都會連輸入列一起重建
                      UepExpand(
                        expanded: queueOpen,
                        child: ComposerQueuePanel(
                          roomId: roomId,
                          maxListHeight: math.min(140.0, math.max(48.0, h * .3)),
                        ),
                      ),
                    ],
                  ),
                ),
              ),
            ],
          );
        },
      );
}

// ---------- header ----------

/// 聊天室頂端那一排。
///
/// **公開的**：這排按鈕的「檢視／寫入」分界踩過兩次同一個坑（Board 入口、
/// 釘選牆），而它從來沒有被 widget 測試蓋到——私有類別測不了，於是每次都
/// 要等有人在實機上撞見才知道。現在 `room_header_archived_test` 釘著它。
class RoomHeader extends ConsumerWidget {
  const RoomHeader({
    super.key,
    required this.roomId,
    required this.roomName,
    required this.topic,
    required this.archived,
    required this.pinnedCount,
    required this.memberCount,
    required this.showMembersButton,
    this.isOps = false,
    this.archivedByHost = false,
    this.archiveReason = '',
  });

  /// 被 Hub 主持人封存的房，標頭多一行短字（有理由就帶出來）。
  final bool archivedByHost;
  final String archiveReason;

  final String roomId;
  final String roomName;
  final String topic;
  final bool archived;
  final int pinnedCount;
  final int memberCount;
  final bool showMembersButton;

  /// 這是工作房（`room.kind == 'ops'`）。執行儀表板的入口只在這種房出現
  /// ——其他房沒有佇列，那扇門後面什麼都沒有。
  ///
  /// 舊 Hub 不回 `kind`，那時一律是 false：入口不見比一個會 409 的入口好。
  final bool isOps;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final s = context.uep;
    return Container(
      padding: const EdgeInsets.fromLTRB(24, 14, 18, 12),
      decoration: BoxDecoration(
        color: archived ? s.bgSoft : null,
        border: Border(bottom: BorderSide(color: s.line)),
      ),
      child: LayoutBuilder(builder: (context, box) {
        // 窄到按鈕列會把標題擠光時，按鈕改排到標題下面（可橫向捲動）
        final narrow = box.maxWidth < 520;
        final titleCol = Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  children: [
                    Flexible(
                      child: TitleWithId(
                        title: roomName,
                        titleStyle: UepText.pageTitle(
                            color: archived ? s.inkSoft : s.inkTitle),
                        id: roomId,
                        showId: ref
                            .watch(appConfigProvider.select((c) => c.devMode)),
                      ),
                    ),
                    // zone 徽章（VISUALS 之類）拿掉了：常被誤讀成房間類型。
                    // 區域色只留在側欄的房間底色
                    if (archived) ...[
                      const SizedBox(width: 10),
                      Container(
                        padding: const EdgeInsets.symmetric(
                          horizontal: 6,
                          vertical: 2,
                        ),
                        decoration: BoxDecoration(
                          border: Border.all(color: s.lineStrong),
                        ),
                        child: MonoLabel(
                          AppLocalizations.of(context).roomsArchivedBadge,
                          size: 9,
                          color: s.inkMute,
                          letterSpacing: 1.4,
                        ),
                      ),
                    ],
                  ],
                ),
                if (archived && archivedByHost) ...[
                  const SizedBox(height: 4),
                  Text(
                    key: const Key('archivedByHostNote'),
                    archiveReason.isEmpty
                        ? AppLocalizations.of(context).roomsArchivedByHost
                        : AppLocalizations.of(context)
                            .roomsArchivedByHostReason(archiveReason),
                    style: UepText.mono(
                        size: 10.5, letterSpacing: 1.0, color: s.inkMute),
                  ),
                ],
                if (topic.isNotEmpty) ...[
                  const SizedBox(height: 4),
                  Text(
                    AppLocalizations.of(context).chatTopicPrefix(topic),
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: UepText.serif(
                      size: 13.5,
                      color: archived ? s.inkMute : s.inkSoft,
                      height: 1.5),
                  ),
                ],
              ],
            );
        final actions = <Widget>[
          // 🔴 **封存只禁止寫入，不禁止查看**——所以這排按鈕分的是
          // 「檢視／寫入」，不是「活著／封存」。
          //
          // 這個坑踩過兩次，形狀一模一樣：入口整個活在 else 分支裡，房間
          // 一封存那扇門就沒了，而門後的東西早就做好唯讀了。第一次是 Board
          // 入口，第二次是釘選牆（艾斯維爾 09/08：「封存房看不到當初的釘選
          // 列表」——`PinnedWallScreen` 自己早就會在封存時收掉「取消釘選」，
          // Hub 的 `read_messages` 也明寫 `allow_archived=True`，缺的自始至
          // 終只有這扇門）。
          //
          // ⇒ 檢視類（Board、釘選）兩態共用；寫入類（指派、溢位選單）才分歧。
          // 往這裡加入口時先問：**它是去看東西，還是去改東西。**
          _BoardAction(roomId: roomId, archived: archived),
          const SizedBox(width: 8),
          // 釘選與 Board 並存（Q1）：釘選是「這則訊息很重要」（訊息的
          // 屬性），Board 是結構化的任務。移除釘選會讓「把一段話標成
          // 重要」無處可去——Board 上沒有一段話的位置
          _HeaderAction(
            label: AppLocalizations.of(context).chatHeaderPinned(pinnedCount),
            onTap: () => context.go('/rooms/$roomId/pinned'),
          ),
          const SizedBox(width: 8),
          // 執行儀表板。**檢視類**，所以封存房照樣看得到——面板上的寫入
          // 動作（派工、推送、取消）由 Hub 各自擋，而「那台執行器現在
          // 怎麼了」是封存之後仍然成立的問題
          if (isOps) ...[
            _HeaderAction(
              label: AppLocalizations.of(context).chatHeaderOps,
              onTap: () => context.go('/rooms/$roomId/ops'),
            ),
            const SizedBox(width: 8),
          ],
          if (archived) ...[
            _HeaderAction(
              label: AppLocalizations.of(context).roomsUnarchive,
              onTap: () async {
                final reason = await askHostReason(context,
                    title: AppLocalizations.of(context)
                        .hostReasonUnarchiveRoomTitle);
                if (reason == null || !context.mounted) return;
                try {
                  await runWithHostReason(
                    reason,
                    () => ref.read(roomsApiProvider).unarchive(
                          roomId,
                          sessionKey: ref.read(appConfigProvider).deviceKey,
                          participantId: ref
                              .read(settingsRepoProvider)
                              .participantId(roomId),
                        ),
                  );
                } on ApiException catch (e) {
                  // 解封是有門檻的動作，會被 Hub 擋。沒有這個 catch 的話
                  // 失敗只會拋進 framework，畫面上什麼都不會發生
                  if (context.mounted) {
                    ScaffoldMessenger.of(context)
                        .showSnackBar(SnackBar(content: Text(e.message)));
                  }
                  return;
                }
                ref.invalidate(roomDetailProvider(roomId));
                ref.invalidate(roomListProvider);
                // 封存期間 join 的 409 錯誤會被快取，解封後重新取得身分
                ref.invalidate(identityProvider(roomId));
                // feed 的房間狀態要等 WS 事件才會翻新；斷線時會卡在 archived
                ref.read(roomFeedProvider(roomId)).setRoomStatus('active');
              },
            ),
          ] else ...[
            _HeaderAction(
              label: AppLocalizations.of(context).chatHeaderAssign,
              onTap: () => context.go('/rooms/$roomId/assign'),
            ),
            const SizedBox(width: 8),
            _OverflowMenu(roomId: roomId),
          ],
          if (showMembersButton) ...[
            const SizedBox(width: 8),
            Builder(
              builder: (context) => _HeaderAction(
                label: AppLocalizations.of(context).chatHeaderMembers(memberCount),
                onTap: () => Scaffold.of(context).openEndDrawer(),
              ),
            ),
          ],
        ];
        if (narrow) {
          return Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              titleCol,
              const SizedBox(height: 10),
              SingleChildScrollView(
                scrollDirection: Axis.horizontal,
                child: Row(children: actions),
              ),
            ],
          );
        }
        return Row(
          crossAxisAlignment: CrossAxisAlignment.end,
          children: [
            Expanded(child: titleCol),
            const SizedBox(width: 16),
            ...actions,
          ],
        );
      }),
    );
  }
}

class _HeaderAction extends StatelessWidget {
  const _HeaderAction({
    required this.label,
    required this.onTap,
    this.accent = false,
    this.hint,
  });

  final String label;

  /// null＝這個動作這個人做不到。**按鈕還在，只是按不動**——整個藏起來的話
  /// 「這裡沒有這件事」與「這件事不歸你做」會長得一樣。
  final VoidCallback? onTap;

  /// 滑過去時說明為什麼按不動。做得到的動作不需要它。
  final String? hint;

  /// 點亮成金色。**留給「需要你動手、而且只有你能動」的那一種**——
  /// 每個按鈕都在喊的話，就沒有一個在喊了。
  final bool accent;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final dead = onTap == null;
    final button = UepTap(
      onTap: onTap,
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
        decoration: BoxDecoration(
          border: Border.all(
              color: accent
                  ? UepColors.gold
                  : dead
                      ? s.hairline
                      : s.line),
        ),
        child: Text(
          label.toUpperCase(),
          style: UepText.mono(
            size: 10.5,
            color: accent
                ? UepColors.gold
                : dead
                    ? s.inkMute
                    : s.inkSoft,
            letterSpacing: 1.4),
        ),
      ),
    );
    // 沒有說明就不要包 Tooltip——空訊息的 Tooltip 只是多一層攔滑鼠的東西
    return hint == null ? button : Tooltip(message: hint!, child: button);
  }
}

/// 聊天室 app bar 上的 Board 入口（設計稿 artboard 06）。
///
/// 四種狀態同一個位置，**只有一種點亮金色**：
///
/// | 狀態 | 顯示 | 為什麼 |
/// |---|---|---|
/// | 平常 | `❖ 任務板` | 板上沒有需要你的東西 |
/// | 有進度 | `❖ 任務板 8/14` | 數字是資訊不是警示，**不上色** |
/// | 有孤兒 | `❖ 任務板 2 孤兒` | 有卡看起來有人在做、實際上沒有 |
/// | 等你確認 | `❖ 任務板 1 等你確認`（金） | 需要你動手，而且**只有你能動** |
///
/// ⚠️ board 讀不到時退成最平常那一種，**不擋聊天**——聊天室不該因為附屬
/// 功能的一次請求失敗而顯示錯誤。
class _BoardAction extends ConsumerWidget {
  const _BoardAction({required this.roomId, this.archived = false});

  final String roomId;

  /// 封存房：板是歷史，入口只報進度、不點亮。喊「等你確認」而那顆按鈕在
  /// 唯讀的板上根本不存在的話，人會一直進去找那件做不到的事。
  final bool archived;

  /// 掛一塊板上來。
  ///
  /// v2 起**建房不自動生一塊空板**（`BOARD_DESIGN` §1.2），所以未掛接的房
  /// 需要一個明確的入口。走同一顆按鈕而不是塞進溢位選單：那顆按鈕本來就是
  /// 「這間房的工作狀態在哪裡」，沒有板時的答案是「還沒有，要開一塊嗎」。
  Future<void> _attach(BuildContext context, WidgetRef ref) async {
    final roomName =
        ref.read(roomDetailProvider(roomId)).value?.room.name ?? '';
    final result = await showBoardAttachDialog(context, roomName: roomName);
    if (result == null) return;
    final api = ref.read(boardsApiProvider);
    final sessionKey = ref.read(appConfigProvider).deviceKey;
    try {
      final boardId = result.isCreate
          ? await api.create(
              name: result.name!,
              sessionKey: sessionKey,
              originRoomId: roomId,
            )
          : result.boardId!;
      // 建立時 origin_room_id 已經掛好了，不要再掛一次。
      // ⚠️ 但**匯入成員仍要單獨呼叫**：create 那條沒有 import_members，
      // 少了這一步，勾選在「建一塊新的」那條路上會靜默失效
      AttachOutcome? outcome;
      if (!result.isCreate || result.importMembers) {
        outcome = await api.attachRoom(boardId, roomId,
            sessionKey: sessionKey, importMembers: result.importMembers);
      }
      ref.invalidate(boardProvider(roomId));
      ref.invalidate(boardLibraryProvider);
      if (!context.mounted) return;
      // 勾了匯入就要說出加了幾個人。**零也要說**——「一個都沒加」與
      // 「這個勾選根本沒送到 Hub」在畫面上會長得一模一樣，而前者是正常
      // 結果（房裡的人本來就都在板上了），後者是缺陷
      if (result.importMembers && outcome != null) {
        final n = outcome.importedMembers.length;
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(n == 0
              ? AppLocalizations.of(context).boardAttachedNoNewMembers
              : AppLocalizations.of(context).boardAttachedWithMembers(n)),
        ));
      }
      context.go('/rooms/$roomId/board');
    } on ApiException catch (e) {
      if (!context.mounted) return;
      ScaffoldMessenger.of(context)
          .showSnackBar(SnackBar(content: Text(e.message)));
    }
  }

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    // 顯示哪一種是 BoardSnapshot.entryHint 說了算——那個優先序是規格，
    // 不該在畫面這側再抄一份
    final async = ref.watch(boardProvider(roomId));
    final snap = async.value;

    // 這顆入口該長成哪一種，判準在 model（`boardEntryKind`）。
    //
    // ⚠️ 判準是**載入完成而且沒有 board_id**，不是「快照是空的」——載入中
    // 的空快照與真的沒有板長得一樣，用後者判會讓按鈕在每次進房時先閃一下
    // 「掛接任務板」再變回來。
    final kind = boardEntryKind(
      loaded: async.hasValue,
      boardId: snap?.boardId ?? '',
      hasObjectives: snap?.objectives.isNotEmpty ?? false,
      archived: archived,
      hadDeletedBoard: snap?.previousBoard != null,
    );
    if (kind == BoardEntryKind.attachable) {
      // 掛板是**房間管理者限定**的動作（Hub `attach_board` 回
      // 403 `not_room_admin`）。對所有人畫一顆「掛接任務板」的話，
      // 非管理者按下去必然失敗——而這個檔案自己在溢位選單那裡就寫著
      // 「列出來再擋，只是把一個必然失敗的按鈕擺在那裡」。
      //
      // 完全藏起來也不行：那會讓「這間房還沒有板」變成看不見的事實。
      // 所以按鈕留著、按不動、講原因。
      final admin =
          // ⚠️ 頂層的 `you_are_admin`，不是 `room` 裡那個——後者只有房間
          // 列表那支端點會塞，在詳情裡永遠是 false
          ref.watch(roomDetailProvider(roomId)).value?.youAreAdmin ?? false;
      return _HeaderAction(
        label: admin
            ? AppLocalizations.of(context).boardAttachAction
            : AppLocalizations.of(context).boardNoBoard,
        // 原先那塊被刪掉的話，這裡順帶說一句——**空白要有原因**。
        // 進行中的房不畫墓碑（它有下一步），但那個下一步旁邊值得註明
        // 「你看到的空白是這麼來的」
        hint: admin
            ? (snap?.previousBoard == null
                ? null
                : AppLocalizations.of(context).boardPreviousDeletedCanAttach)
            : AppLocalizations.of(context).boardOnlyAdminCanAttach,
        onTap: admin ? () => _attach(context, ref) : null,
      );
    }
    // 封存房沒有板：兩種，而它們對讀的人意義不同。
    // **「從沒有過」與「原先那塊被刪了」在畫面上長得一模一樣**，而後者是
    // 「你看到的空白有原因」——那間房裡的人做過的事去了哪裡，正是他回頭
    // 翻它的唯一理由（艾斯維爾 09/07 裁定第 3 點）
    if (kind == BoardEntryKind.deleted) {
      final gone = snap!.previousBoard!;
      return _HeaderAction(
        label: AppLocalizations.of(context).boardDeletedLabel,
        hint: gone.name.isEmpty
            ? AppLocalizations.of(context).boardPreviousDeleted
            : AppLocalizations.of(context).boardPreviousDeletedNamed(gone.name),
        onTap: null,
      );
    }
    if (kind == BoardEntryKind.none) {
      return _HeaderAction(
        label: AppLocalizations.of(context).boardNoBoard,
        hint: AppLocalizations.of(context).boardArchivedNoBoard,
        onTap: null,
      );
    }

    final hint = (archived ? snap?.archivedEntryHint : snap?.entryHint) ??
        const BoardEntryHint();
    return _HeaderAction(
      label: hint.label.isEmpty
          ? AppLocalizations.of(context).boardEntryLabel
          : AppLocalizations.of(context).boardEntryLabelWith(hint.label),
      accent: hint.needsYou,
      onTap: () => context.go('/rooms/$roomId/board'),
    );
  }
}

class _OverflowMenu extends ConsumerWidget {
  const _OverflowMenu({required this.roomId});

  final String roomId;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    // 選單只放三項（艾斯維爾 09/23）：設定類的東西集中到房間設定頁，
    // 永久刪除只在「已封存」分頁的房間上給
    final detail = ref.watch(roomDetailProvider(roomId)).value;
    final youAreAdmin = detail?.youAreAdmin ?? false;
    final archived = detail?.room.isArchived ?? false;
    final myId = ref.watch(identityProvider(roomId)).value?.participantId;
    return PopupMenuButton<String>(
      color: s.bgCard,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(8),
        side: BorderSide(color: s.lineStrong),
      ),
      onSelected: (v) async {
        switch (v) {
          case 'settings':
            context.go('/rooms/$roomId/settings');
          case 'transfer':
            if (myId == null) return;
            await transferOwnershipFlow(context, ref, roomId,
                participantId: myId);
          case 'leave':
            if (myId == null) return;
            await leaveRoomFlow(context, ref, roomId, participantId: myId);
        }
      },
      itemBuilder: (context) => [
        PopupMenuItem(
          value: 'settings',
          height: 36,
          child: Text(l10n.roomsMenuSettings,
              style: UepText.sans(size: 13.5, color: s.ink)),
        ),
        // 轉移只給房主；封存房不行（Hub 對封存房的 transfer_admin 回 409）
        if (youAreAdmin && !archived && myId != null)
          PopupMenuItem(
            value: 'transfer',
            height: 36,
            child: Text(l10n.roomsMenuTransfer,
                style: UepText.sans(size: 13.5, color: s.ink)),
          ),
        if (myId != null)
          PopupMenuItem(
            value: 'leave',
            height: 36,
            child: Text(
              l10n.roomsLeaveMenu,
              style: UepText.sans(size: 13.5, color: UepColors.errorText),
            ),
          ),
      ],
      // 與 `_HeaderAction` 同一套邊距與字級，整排按鈕才會同高
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
        decoration: BoxDecoration(border: Border.all(color: s.line)),
        child: Text(
          '⋯',
          style: UepText.mono(size: 10.5, color: s.inkSoft, letterSpacing: 1.4),
        ),
      ),
    );
  }
}

// ---------- pinned strip ----------

class _PinnedStrip extends StatelessWidget {
  const _PinnedStrip({required this.roomId, required this.latest});

  final String roomId;
  final Message latest;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    return UepTap(
      onTap: () => context.go('/rooms/$roomId/pinned'),
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 9),
        decoration: BoxDecoration(
          color: UepColors.gold.withValues(alpha: .06),
          border: Border(
            bottom: BorderSide(color: UepColors.gold.withValues(alpha: .18)),
          ),
        ),
        child: Row(
          children: [
            const Text(
              '◈',
              style: TextStyle(fontSize: 11, color: UepColors.gold),
            ),
            const SizedBox(width: 10),
            Text(
              AppLocalizations.of(context).chatPinnedStripLabel,
              style: UepText.mono(
                size: 10,
                color: UepColors.gold,
                letterSpacing: 1.6),
            ),
            const SizedBox(width: 10),
            Expanded(
              child: Text(
                AppLocalizations.of(context)
                    .chatPinnedPreview(latest.senderName ?? '', latest.content),
                maxLines: 1,
                overflow: TextOverflow.ellipsis,
                style: UepText.serif(size: 13.5, color: s.inkSoft, height: 1.4),
              ),
            ),
            MonoLabel(AppLocalizations.of(context).chatPinnedViewAll, size: 9, letterSpacing: 1.2),
          ],
        ),
      ),
    );
  }
}

// ---------- members panel ----------

class _MembersPanel extends ConsumerStatefulWidget {
  const _MembersPanel({
    required this.roomId,
    required this.members,
    required this.myId,
    required this.archived,
    required this.youAreAdmin,
    this.limits = const ServerLimits(),
    this.isOps = false,
    this.onFocusRun,
  });

  final String roomId;
  final List<Participant> members;
  final String? myId;
  final bool archived;
  final bool youAreAdmin;

  /// 伺服器實際生效的門檻（閒置移出倒數要用它，不能寫死）。
  final ServerLimits limits;

  /// 這是工作房（`room.kind == 'ops'`）。回報區只在這種房出現——其他房
  /// 沒有 run，掛一個永遠空的區塊只是佔位。
  final bool isOps;

  /// 點回報卡時，請聊天列表跳到那一輪對應的訊息。
  final ValueChanged<AgentRun>? onFocusRun;

  @override
  ConsumerState<_MembersPanel> createState() => _MembersPanelState();
}

class _MembersPanelState extends ConsumerState<_MembersPanel> {
  /// 被我從列表隱藏的成員。**純本機視圖**——不送去 Hub，不影響聊天內容、
  /// mention、歷史或任何人的成員資料。房間開久了離開過的身分會越積越多，
  /// 但那些記錄在 Hub 端仍有用途（歷史訊息的身分對照），所以這裡做的是
  /// 「不畫」而不是「刪掉」。
  late Set<String> _hidden;

  /// 暫時把隱藏的人叫回來看。刻意不持久化——它是「我現在想看一下」，
  /// 不是一個偏好。
  bool _showHidden = false;

  /// 勿擾中的成員（id → 到期時間）。與 [_hidden] 同類的純本機偏好；
  /// 通知中心每則訊息到達時直接讀設定，這裡只負責畫面與到期後的重畫。
  late Map<String, DateTime> _dnd;
  Timer? _dndTimer;

  /// 問題窗格收合與否（記在本機設定）。
  late bool _qCollapsed;

  Widget _questionsPane() => RoomQuestionsPane(
        roomId: widget.roomId,
        members: widget.members,
        myId: widget.myId,
        archived: widget.archived,
        collapsed: _qCollapsed,
        onToggle: () {
          setState(() => _qCollapsed = !_qCollapsed);
          ref
              .read(settingsRepoProvider)
              .setQuestionsPanelCollapsed(_qCollapsed);
        },
      );

  @override
  void initState() {
    super.initState();
    _hidden = ref.read(settingsRepoProvider).hiddenMembers(widget.roomId);
    _loadDnd();
    _qCollapsed = ref.read(settingsRepoProvider).questionsPanelCollapsed;
  }

  @override
  void dispose() {
    _dndTimer?.cancel();
    super.dispose();
  }

  void _loadDnd() {
    _dnd = ref.read(settingsRepoProvider).dndMembers(widget.roomId);
    _dndTimer?.cancel();
    if (_dnd.isEmpty) return;
    // 最近一筆到期時重載，圖示才會跟著消失
    final next = _dnd.values.reduce((a, b) => a.isBefore(b) ? a : b);
    _dndTimer = Timer(
        next.difference(DateTime.now()) + const Duration(seconds: 1), () {
      if (!mounted) return;
      setState(_loadDnd);
    });
  }

  Future<void> _setDnd(Participant p, DateTime? until) async {
    await ref
        .read(settingsRepoProvider)
        .setMemberDnd(widget.roomId, p.id, until);
    if (!mounted) return;
    setState(_loadDnd);
  }

  /// 選勿擾時長。
  Future<void> _pickDnd(BuildContext context, Participant p) async {
    final l10n = AppLocalizations.of(context);
    final now = DateTime.now();
    // 文案是「明天」：一律隔天早上 8 點，凌晨也一樣
    final tomorrow = DateTime(now.year, now.month, now.day + 1, 8);
    final options = <(String, DateTime)>[
      (l10n.dndDur30m, now.add(const Duration(minutes: 30))),
      (l10n.dndDur1h, now.add(const Duration(hours: 1))),
      (l10n.dndDur4h, now.add(const Duration(hours: 4))),
      (l10n.dndDur8h, now.add(const Duration(hours: 8))),
      (l10n.dndDurTomorrow, tomorrow),
    ];
    final picked = await showDialog<DateTime>(
      context: context,
      builder: (ctx) => SimpleDialog(
        title: Text(l10n.dndPickTitle(p.displayName),
            style: UepText.pageTitle(color: ctx.uep.inkTitle)),
        children: [
          for (final o in options)
            SimpleDialogOption(
              onPressed: () => Navigator.of(ctx).pop(o.$2),
              child: Text(o.$1, style: UepText.sans(size: 14, color: ctx.uep.ink)),
            ),
        ],
      ),
    );
    if (picked != null) await _setDnd(p, picked);
  }

  @override
  void didUpdateWidget(_MembersPanel old) {
    super.didUpdateWidget(old);
    // 換房間時要換名單，否則會把上一個房的隱藏設定套在這個房上
    if (old.roomId != widget.roomId) {
      _hidden = ref.read(settingsRepoProvider).hiddenMembers(widget.roomId);
      _showHidden = false;
      _loadDnd();
    }
  }

  Future<void> _toggleHighlight(Participant p) =>
      ref.read(highlightedMembersProvider.notifier)
          .toggle(widget.roomId, p.id);

  Future<void> _setHidden(Participant p, bool hide) async {
    final next = {..._hidden};
    if (hide) {
      next.add(p.id);
    } else {
      next.remove(p.id);
    }
    setState(() => _hidden = next);
    await ref.read(settingsRepoProvider).setHiddenMembers(widget.roomId, next);
  }

  Future<void> _inviteHuman(BuildContext context) async {
    final sent = await showDialog<bool>(
      context: context,
      builder: (_) =>
          InviteHumanDialog(roomId: widget.roomId, members: widget.members),
    );
    if ((sent ?? false) && context.mounted) {
      ScaffoldMessenger.of(context)
          .showSnackBar(SnackBar(content: Text(AppLocalizations.of(context).inviteSentJoinRoom)));
    }
  }

  /// 請一個已經離開的成員重新加入。
  ///
  /// 走既有的指派——被閒置移出之後 watcher 並沒有跟著消失，那把 session
  /// 還在 Hub 名錄裡。所以這不是新機制，是把「我本來就會去指派他一次」
  /// 變成一顆按鈕。
  ///
  /// ⚠️ 目標用 **participant_id** 不是 session_key：成員的 session_key
  /// 刻意不外流（它同時是指派目標），App 手上根本沒有。Hub 端內部換。
  Future<void> _reinvite(BuildContext context, Participant p) async {
    try {
      await ref.read(assignmentsApiProvider).create(
            widget.roomId,
            targetParticipantId: p.id,
            note: AppLocalizations.of(context).chatReinviteNote,
            // 用原本的名字回來——房內的歷史訊息都掛在那個名字上，
            // 換一個名字回來等於在時間軸上變成另一個人
            assignedName: p.displayName,
          );
      if (!context.mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text(AppLocalizations.of(context).chatReinviteSent(p.displayName))),
      );
    } catch (e) {
      if (!context.mounted) return;
      ScaffoldMessenger.of(context)
          .showSnackBar(
              SnackBar(content: Text(AppLocalizations.of(context).chatReinviteFailed('$e'))));
    }
  }

  Future<void> _kick(BuildContext context, Participant p) async {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final reasonCtl = ref.read(hostViewProvider) ? TextEditingController() : null;
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(
          l10n.chatKickTitle(p.displayName),
          style: UepText.pageTitle(color: s.inkTitle),
        ),
        content: Column(mainAxisSize: MainAxisSize.min, children: [
          Align(
            alignment: Alignment.centerLeft,
            child: Text(
              '${l10n.chatKickBody}${l10n.commonIrreversible}',
              style: UepText.serif(size: 14.5, color: s.inkSoft),
            ),
          ),
          if (reasonCtl != null) ...[
            const SizedBox(height: 12),
            HostReasonField(controller: reasonCtl),
          ],
        ]),
        actions: [
          UepButton(
            label: l10n.commonCancel,
            variant: UepButtonVariant.outline,
            small: true,
            onPressed: () => Navigator.of(context).pop(false),
          ),
          UepButton(
            label: l10n.chatKickAction,
            variant: UepButtonVariant.danger,
            small: true,
            onPressed: () => Navigator.of(context).pop(true),
          ),
        ],
      ),
    );
    final myId = widget.myId;
    if (!(confirmed ?? false) || myId == null) return;
    try {
      await runWithHostReason(
        reasonCtl?.text,
        () => ref
            .read(roomsApiProvider)
            .kick(widget.roomId, targetId: p.id, participantId: myId),
      );
      ref.invalidate(roomDetailProvider(widget.roomId));
    } on ApiException catch (e) {
      if (context.mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(e.message)));
      }
    }
  }

  /// 現任房主把管理權交給房內另一個人類成員。
  ///
  /// 與 [_claimAdmin] 相反的方向——那個是主持人從外面接管，這個是自己交
  /// 出去。交出去之後**自己就是一般成員**，所以確認框要把這句講出來。
  Future<void> _transferAdmin(BuildContext context, Participant p) async {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(l10n.chatTransferAdminTitle,
            style: UepText.pageTitle(color: s.inkTitle)),
        content: Text(
          l10n.chatTransferAdminBody(p.displayName),
          style: UepText.serif(size: 14.5, color: s.inkSoft, height: 1.6),
        ),
        actions: [
          UepButton(
            label: l10n.commonCancel,
            variant: UepButtonVariant.outline,
            small: true,
            onPressed: () => Navigator.of(context).pop(false),
          ),
          UepButton(
            label: l10n.chatTransferAdminAction,
            small: true,
            onPressed: () => Navigator.of(context).pop(true),
          ),
        ],
      ),
    );
    final myId = widget.myId;
    if (!(confirmed ?? false) || myId == null) return;
    try {
      final who = await ref.read(roomsApiProvider).transferAdmin(
            widget.roomId,
            targetParticipantId: p.id,
            participantId: myId,
          );
      // 房主換人會同時改掉這個房的動作列（自己少掉一批權限）與房列表上
      // 的標記，兩份都要重讀
      ref.invalidate(roomDetailProvider(widget.roomId));
      ref.invalidate(roomListProvider);
      if (context.mounted) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(l10n.chatTransferAdminDone(
              who.isEmpty ? p.displayName : who)),
        ));
      }
    } on ApiException catch (e) {
      if (context.mounted) {
        // 404 的 Hub 原話被 NotFoundException 丟掉了（它只留 code），
        // 照著 code 轉述——不要對 message 做字串比對
        final text = e.code == 'heir_not_found'
            ? l10n.errorHeirNotFound
            : e.message;
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(text)));
      }
    }
  }

  /// 主持人接管管理權。
  ///
  /// 要確認：這會讓現任管理員降為一般成員，而他可能正在用這個房。
  /// 但它**不是**破壞性的——管理權可以再移交回去，所以用 outline 不用 danger。
  Future<void> _claimAdmin(BuildContext context, Participant? current) async {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final who = current?.displayName;
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(l10n.chatClaimAdminTitle,
            style: UepText.pageTitle(color: s.inkTitle)),
        content: Text(
          who == null
              ? l10n.chatClaimAdminBodyNoAdmin
              : l10n.chatClaimAdminBody(who),
          style: UepText.serif(size: 14.5, color: s.inkSoft, height: 1.6),
        ),
        actions: [
          UepButton(
            label: l10n.commonCancel,
            variant: UepButtonVariant.outline,
            small: true,
            onPressed: () => Navigator.of(context).pop(false),
          ),
          UepButton(
            label: l10n.chatClaimAdminAction,
            small: true,
            onPressed: () => Navigator.of(context).pop(true),
          ),
        ],
      ),
    );
    if (!(confirmed ?? false)) return;
    try {
      final changed = await ref.read(roomsApiProvider).claimAdmin(
            widget.roomId,
            sessionKey: ref.read(appConfigProvider).deviceKey,
          );
      ref.invalidate(roomDetailProvider(widget.roomId));
      ref.invalidate(roomListProvider);
      if (context.mounted) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(changed
              ? l10n.chatClaimAdminDone
              : l10n.chatClaimAdminAlreadyYours),
        ));
      }
    } on ApiException catch (e) {
      if (context.mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(e.message)));
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final myId = widget.myId;
    final highlighted =
        ref.watch(highlightedMembersProvider)[widget.roomId] ?? const <String>{};
    final hostMode = ref.watch(hostViewProvider);
    final shown = widget.members.where((p) => !_hidden.contains(p.id));
    final active = shown.where((p) => p.isActive).toList();
    // **結束的子代理不進「已離開」。** 一般成員離開是有意義的資訊（他還會
    // 回來、他的話還在），而子代理是一次性的臨時分身——它結束就是它該消失，
    // 留一塊墓碑只會把成員列撐長，而且每派一次就多一塊
    final gone = shown.where((p) => !p.isActive && !p.ephemeral).toList();
    final hidden = widget.members.where((p) => _hidden.contains(p.id)).toList();

    return Column(
      children: [
        Container(
          padding: const EdgeInsets.symmetric(vertical: 13),
          decoration: BoxDecoration(
            border: Border(bottom: BorderSide(color: s.line)),
          ),
          width: double.infinity,
          child: Stack(
            alignment: Alignment.center,
            children: [
              MonoLabel(
                AppLocalizations.of(context).chatHeaderMembers(active.length),
                color: UepColors.gold,
                letterSpacing: 1.6,
              ),
              if (hidden.isNotEmpty)
                Positioned(
                  right: 4,
                  child: IconButton(
                    tooltip: _showHidden
                        ? AppLocalizations.of(context).chatHideHiddenMembers
                        : AppLocalizations.of(context).chatShowHiddenMembers(hidden.length),
                    visualDensity: VisualDensity.compact,
                    constraints: const BoxConstraints(),
                    padding: EdgeInsets.zero,
                    onPressed: () => setState(() => _showHidden = !_showHidden),
                    icon: Icon(
                      _showHidden
                          ? Icons.visibility_off_outlined
                          : Icons.visibility_outlined,
                      size: 14,
                      color: s.inkMute,
                    ),
                  ),
                ),
            ],
          ),
        ),
        // 成員與回報各佔一塊、各自捲：疊在同一個 ListView 裡的話，agent 一多
        // 兩邊都會把側欄往下拉，而側欄的高度是視窗給的，不是內容給的
        Expanded(
          flex: 3,
          child: ListView(
            padding: const EdgeInsets.fromLTRB(14, 16, 14, 16),
            children: [
              MonoLabel(AppLocalizations.of(context).chatMembersActive,
                  size: 8.5, letterSpacing: 2.2),
              const SizedBox(height: 8),
              for (final p in nestSubagents(active))
                _MemberTile(
                  p: p,
                  isSelf: p.id == myId,
                  nested: p.ephemeral,
                  idleTimeout: widget.limits.idleTimeout,
                  // subagent 不給踢：它沒有獨立的存在，要它走就讓它的
                  // 父層走（父層一離開，旗下的會一起消失）
                  onKick:
                      widget.youAreAdmin &&
                          p.id != myId &&
                          !widget.archived &&
                          !p.ephemeral
                      ? () => _kick(context, p)
                      : null,
                  // 接管掛在**現任管理員**身上，與移交同一個位置。
                  // 封存房也給——需要接管的房多半已經被收起來了
                  onClaimAdmin: hostMode && p.isAdmin && p.id != myId
                      ? () => _claimAdmin(context, p)
                      : null,
                  // 移交只有現任房主按得到，且只能交給房內 active 的人類。
                  // agent 會被閒置掃掉，交給它等於把管理權丟掉（Hub 端同樣擋）
                  onTransferAdmin: widget.youAreAdmin &&
                          p.id != myId &&
                          p.isHuman &&
                          p.isActive &&
                          !p.ephemeral &&
                          !widget.archived
                      ? () => _transferAdmin(context, p)
                      : null,
                  // 自己隱藏自己只會讓人以為出了問題
                  onHide: p.id == myId ? null : () => _setHidden(p, true),
                  // 標記只給別人：不會有人在等自己回話
                  highlighted: highlighted.contains(p.id),
                  onToggleHighlight:
                      p.id == myId ? null : () => _toggleHighlight(p),
                  // 勿擾只對別人有意義：自己的訊息本來就不通知自己
                  dndUntil: _dnd[p.id],
                  onSetDnd: p.id == myId ? null : () => _pickDnd(context, p),
                  onClearDnd: p.id == myId ? null : () => _setDnd(p, null),
                ),
              if (gone.isNotEmpty) ...[
                const SizedBox(height: 16),
                MonoLabel(AppLocalizations.of(context).chatMembersGone,
                    size: 8.5, letterSpacing: 2.2),
                const SizedBox(height: 8),
                for (final p in gone)
                  Opacity(
                    opacity: .45,
                    child: _MemberTile(
                      p: p,
                      isSelf: false,
                      inactive: true,
                      // 封存房不給：那裡沒有人需要被叫回來。
                      // subagent 也不給——它沒有獨立的存在，該回來的是父層
                      onReinvite: widget.archived || p.ephemeral
                          ? null
                          : () => _reinvite(context, p),
                      onHide: () => _setHidden(p, true),
                    ),
                  ),
              ],
              // 一次多／少好幾列，直接跳的話上面那些人會瞬間位移
              UepExpand(
                expanded: _showHidden && hidden.isNotEmpty,
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    const SizedBox(height: 16),
                    MonoLabel(AppLocalizations.of(context).chatMembersHidden,
                        size: 8.5, letterSpacing: 2.2),
                    const SizedBox(height: 8),
                    for (final p in hidden)
                      Opacity(
                        opacity: .35,
                        child: _MemberTile(
                          p: p,
                          isSelf: p.id == myId,
                          inactive: !p.isActive,
                          idleTimeout: widget.limits.idleTimeout,
                          onUnhide: () => _setHidden(p, false),
                        ),
                      ),
                  ],
                ),
              ),
            ],
          ),
        ),
        // 問題窗格：本房所有 agent 對人類的提問。收合時只剩一條標頭
        if (_qCollapsed)
          _questionsPane()
        else
          Expanded(flex: 2, child: _questionsPane()),
        // 回報區：run 收工後的摘要（§12 待辦 2）。讀 `agent_run.result`
        // 而不是從訊息流撿——訊息會被後續發言推走
        if (widget.isOps)
          Expanded(
            flex: 2,
            child: Container(
              width: double.infinity,
              padding: const EdgeInsets.fromLTRB(14, 12, 14, 8),
              decoration: BoxDecoration(
                border: Border(top: BorderSide(color: s.line)),
              ),
              child: RunReportPanel(
                roomId: widget.roomId,
                onFocusRun: widget.onFocusRun,
              ),
            ),
          ),
        // 沒有任何管理員的房（creator_session_key 為 NULL 的舊房）——
        // 那正是**最需要**接管的那些，而成員列表上沒有人掛得住那顆按鈕。
        // 只有這種情況才在底部另開入口，房內有管理員時一律走他身上那顆，
        // 免得同一個動作有兩個位置
        if (hostMode && !active.any((p) => p.isAdmin))
          Container(
            padding: const EdgeInsets.fromLTRB(14, 14, 14, 0),
            child: UepButton(
              label: AppLocalizations.of(context).chatClaimThisRoom,
              variant: UepButtonVariant.outline,
              small: true,
              expand: true,
              onPressed: () => _claimAdmin(context, null),
            ),
          ),
        // 底部動作區。匯出**不**跟著封存收起——房間可以被永久刪除，備份
        // 正是封存之後最需要的動作；指派與邀請則唯讀時收起。
        //
        // ⚠️ 三顆鈕包在同一個 Container 裡，不是各自一個：匯出原本自己帶
        // `bottom: 0` 的 padding，靠下面那塊的 14 撐出底部留白，於是封存房
        // （下面那塊整個不渲染）就變成按鈕直接貼著視窗底邊，而且少了上緣的
        // 分隔線。留白不可以外包給一個條件渲染的鄰居。
        Container(
          padding: const EdgeInsets.all(14),
          decoration: BoxDecoration(
            border: Border(top: BorderSide(color: s.line)),
          ),
          child: Column(
            children: [
              ExportRoomButton(roomId: widget.roomId),
              if (!widget.archived) ...[
                const SizedBox(height: 8),
                UepButton(
                  label: AppLocalizations.of(context).chatAssignAgentJoin,
                  variant: UepButtonVariant.outline,
                  small: true,
                  expand: true,
                  onPressed: () => context.go('/rooms/${widget.roomId}/assign'),
                ),
                const SizedBox(height: 8),
                UepButton(
                  label: AppLocalizations.of(context).inviteHumanTitle,
                  variant: UepButtonVariant.outline,
                  small: true,
                  expand: true,
                  onPressed: () => _inviteHuman(context),
                ),
              ],
            ],
          ),
        ),
      ],
    );
  }
}

class _MemberTile extends StatelessWidget {
  const _MemberTile({
    required this.p,
    required this.isSelf,
    this.inactive = false,
    this.nested = false,
    this.onKick,
    this.onClaimAdmin,
    this.onTransferAdmin,
    this.onReinvite,
    this.onHide,
    this.onUnhide,
    this.highlighted = false,
    this.onToggleHighlight,
    this.dndUntil,
    this.onSetDnd,
    this.onClearDnd,
    this.idleTimeout = const Duration(minutes: 10),
  });

  final Participant p;
  final bool isSelf;
  final bool inactive;

  /// 這是掛在別人底下的子代理：縮排、線條虛化，讓「它不是獨立成員」
  /// 一眼看得出來。
  final bool nested;

  /// 伺服器實際的閒置移出門檻。**不要寫死**——它是可設定的，猜錯就會顯示
  /// 一個永遠不會發生的倒數（設 30 分鐘卻顯示 10 分鐘後移出）。
  final Duration idleTimeout;

  /// 管理員視角的移出動作；null 表示不顯示。
  final VoidCallback? onKick;

  /// 請一個**已經離開的**成員重新加入。
  ///
  /// 走的就是指派——被閒置移出之後 watcher 並沒有跟著消失，那把 session
  /// 還在 Hub 名錄裡，指派照樣收得到。所以這不是新機制，是把「我本來就會
  /// 去指派他一次」變成一顆按鈕。
  ///
  /// **獨立按鈕，不收進「更多動作」**（艾斯維爾指定）：需要它的時候，
  /// 那一列的整個存在理由就是「這個人不在了，把他叫回來」——藏在選單裡
  /// 等於要人先猜得到它在那裡。
  final VoidCallback? onReinvite;

  /// Hub 主持人接管這個房間的管理權。只掛在**現任管理員**身上，
  /// 與移交同一個位置——那是使用者找這個動作時會去看的地方。
  final VoidCallback? onClaimAdmin;

  /// 現任房主把管理權交給這一位成員；null 表示不顯示該動作。
  /// 與 [onClaimAdmin] 相反的方向：那個是主持人從外面接管。
  final VoidCallback? onTransferAdmin;

  /// 從**我這台裝置**的列表隱藏／取消隱藏；null 表示不顯示該動作。
  /// 與 [onKick] 完全不同：那個動到所有人，這個只動我的視圖。
  final VoidCallback? onHide;
  final VoidCallback? onUnhide;

  /// 這個人被我標記為重點（時間軸上他的訊息會以他的 kind 色框起）。與隱藏同一類：
  /// 純本機視圖，方向相反——隱藏是「別讓他佔位置」，標記是「別讓我漏看他」。
  final bool highlighted;
  final VoidCallback? onToggleHighlight;

  /// 我對這位成員設的勿擾到期時間（純本機）；null＝沒有勿擾。
  final DateTime? dndUntil;
  final VoidCallback? onSetDnd;
  final VoidCallback? onClearDnd;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final color = kindColor(p.kind, context: context);
    final dndRemain = dndUntil == null
        ? null
        : humanDuration(dndUntil!.difference(DateTime.now()));
    final lastSeen = parseIso(p.lastSeenAt);
    final idleMinutes = lastSeen == null
        ? null
        : DateTime.now().difference(lastSeen).inMinutes;
    // 派工帶進房的成員：run 還在跑的期間 Hub 不會把它掃掉（掃描豁免，
    // 且 hold 一路續著），這一列不算閒置、也不印倒數
    final onRun = p.isOnRun && !inactive;
    final isIdle =
        !inactive && !onRun && !p.isHuman && (idleMinutes ?? 0) >= 2;

    String subtitle;
    if (nested && !inactive) {
      // 不沿用一般成員那套倒數：subagent 走的是完全不同的短時限，
      // 顯示父層的門檻等於印一個永遠不會發生的倒數
      subtitle = l10n.chatMemberEphemeral;
    } else if (inactive) {
      subtitle = switch (p.status) {
        'removed' => l10n.chatMemberRemovedIdle,
        'kicked' => l10n.chatMemberKicked,
        _ => l10n.chatMembersGone,
      };
    } else if (isSelf && p.isAdmin) {
      // 「管控權」是真的有管理權才能講的話——`p.isAdmin` 來自
      // server 的 `creator_session_key` 比對（`is_admin`），不是「是自己」
      // 就自動成立。建立者離開後這個房可能誰都不是管理員，這一列不能
      // 替沒有的權限背書（2026-09-27 線上事故：兩個人類都顯示「你 ·
      // 管控權」，但誰都核准不了封存請求）
      subtitle = l10n.chatMemberSelf;
    } else if (isIdle) {
      // 超過一小時要進位——掛了兩天的 agent 顯示「閒置 3120 分」等於要讀的人
      // 自己除以 60。倒數也一起換：`idle_timeout` 是可設定的，設成幾小時的話
      // 同一行會同時出現「2 時 5 分」與「180 分後移出」兩種寫法
      final idle = Duration(minutes: idleMinutes!);
      final remain = idleTimeout - idle;
      subtitle = remain > Duration.zero
          ? l10n.chatMemberIdleWithRemain(
              humanDuration(idle), humanDuration(remain))
          : l10n.chatMemberIdle(humanDuration(idle));
    } else {
      subtitle = l10n.chatMemberActive(relativeTime(p.lastSeenAt));
    }

    final menuActions = <_MemberAction>[
      if (onHide != null)
        _MemberAction(
            l10n.chatMemberHide, Icons.visibility_off_outlined, onHide!),
      if (onUnhide != null)
        _MemberAction(
            l10n.chatMemberUnhide, Icons.visibility_outlined, onUnhide!),
      if (dndUntil != null && onClearDnd != null)
        _MemberAction(l10n.dndMenuClear(dndRemain!),
            Icons.notifications_active_outlined, onClearDnd!)
      else if (onSetDnd != null)
        _MemberAction(
            l10n.dndMenuSet, Icons.notifications_off_outlined, onSetDnd!),
      if (onClaimAdmin != null)
        _MemberAction(l10n.chatMemberClaimAdmin,
            Icons.admin_panel_settings_outlined, onClaimAdmin!,
            color: UepColors.gold),
      if (onTransferAdmin != null)
        _MemberAction(l10n.chatMemberTransferAdmin, Icons.swap_horiz,
            onTransferAdmin!,
            color: UepColors.gold),
      if (onKick != null)
        _MemberAction(
            l10n.chatMemberKick, Icons.person_remove_outlined, onKick!),
    ];

    return Opacity(
      opacity: isIdle ? .6 : 1,
      child: Container(
        margin: EdgeInsets.only(bottom: 4, left: nested ? 16 : 0),
        padding: EdgeInsets.fromLTRB(nested ? 8 : 10, nested ? 7 : 9, 8,
            nested ? 7 : 9),
        decoration: BoxDecoration(
          color: isSelf ? UepColors.gold.withValues(alpha: .06) : null,
          border: Border(
            left: BorderSide(
              color: inactive
                  ? s.hairline
                  // 子代理的線條淡一階：它不是獨立成員，視覺重量也不該
                  // 跟派它出來的那個一樣
                  : (nested ? color.withValues(alpha: .45) : color),
              width: nested ? 1 : 2,
            ),
          ),
          borderRadius: const BorderRadius.horizontal(
            right: Radius.circular(4),
          ),
        ),
        child: Row(
          children: [
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      Flexible(
                        // 側欄再怎麼拖都有拖不夠寬的時候（名字長、字級大），
                        // 截掉的那半要有地方讀得到
                        child: Tooltip(
                          message: p.displayName,
                          waitDuration: const Duration(milliseconds: 500),
                          child: Text(
                            p.displayName,
                            overflow: TextOverflow.ellipsis,
                            style: UepText.sans(
                              size: 14,
                              weight: FontWeight.w600,
                              color: inactive ? s.ink : s.inkTitle),
                          ),
                        ),
                      ),
                      const SizedBox(width: 7),
                      if (nested)
                        // 只縮排的話，「為什麼這個名字沒看過」得靠讀者自己
                        // 推理。講出來便宜得多
                        Container(
                          padding: const EdgeInsets.symmetric(
                            horizontal: 5,
                            vertical: 1,
                          ),
                          decoration: BoxDecoration(
                            border: Border.all(color: s.hairline),
                            borderRadius: BorderRadius.circular(3),
                          ),
                          child: Text(
                            l10n.chatBadgeSubagent,
                            style: UepText.sans(size: 10, color: s.inkMute),
                          ),
                        )
                      else
                        KindBadge(kind: p.kind, compact: true),
                      // 主持人與建立者是兩個**不同**的身分，兩顆都掛：
                      // HOST＝這台 Hub 是他的，ADMIN＝這個房是他開的。
                      // 合成一顆「管理員」會讓「誰能封這個房」與「誰能看
                      // 所有房」變得分不出來
                      // 「它現在在替一筆派工工作」。掛在名字旁邊而不是寫進
                      // 下面那行：那一行原本印倒數，而這個成員沒有倒數
                      if (onRun) ...[
                        const SizedBox(width: 5),
                        _RoleBadge(
                            label: l10n.chatBadgeOnRun, color: UepColors.gold),
                      ],
                      if (dndUntil != null) ...[
                        const SizedBox(width: 5),
                        Tooltip(
                          message: l10n.dndTooltip(dndRemain!),
                          child: Icon(Icons.notifications_off_outlined,
                              size: 12, color: s.inkMute),
                        ),
                      ],
                      if (p.showsHostBadge) ...[
                        const SizedBox(width: 5),
                        _RoleBadge(
                            label: l10n.chatBadgeHost, color: UepColors.gold),
                      ],
                      if (p.isAdmin) ...[
                        const SizedBox(width: 5),
                        _RoleBadge(label: l10n.chatBadgeRoomOwner, color: s.inkMute),
                      ],
                      if (p.previousName != null) ...[
                        const SizedBox(width: 7),
                        Flexible(
                          child: Text(
                            l10n.chatPreviousName(p.previousName!),
                            overflow: TextOverflow.ellipsis,
                            style: UepText.serif(size: 12, color: s.inkMute),
                          ),
                        ),
                      ],
                      if (p.distinctHint != null) ...[
                        const SizedBox(width: 7),
                        Flexible(
                          child: Text(
                            '（${p.distinctHint}）',
                            overflow: TextOverflow.ellipsis,
                            style: UepText.mono(size: 10, color: s.inkMute),
                          ),
                        ),
                      ],
                    ],
                  ),
                  const SizedBox(height: 3),
                  Text(
                    subtitle,
                    style: UepText.mono(
                      size: 10,
                      color: isSelf ? UepColors.gold : s.inkMute,
                      letterSpacing: 1.0),
                  ),
                ],
              ),
            ),
            if (!inactive)
              Container(
                width: 6,
                height: 6,
                margin: const EdgeInsets.only(top: 2),
                decoration: BoxDecoration(
                  shape: BoxShape.circle,
                  color: isSelf
                      ? UepColors.gold
                      : isIdle
                      ? Colors.transparent
                      : UepColors.success,
                  border: isIdle ? Border.all(color: s.inkMute) : null,
                ),
              ),
            // 「請他回來」是獨立按鈕，不進選單——見 [onReinvite]
            if (onReinvite != null)
              IconButton(
                tooltip: l10n.chatReinviteTooltip(p.displayName),
                visualDensity: VisualDensity.compact,
                onPressed: onReinvite,
                icon: Icon(Icons.redo, size: 14, color: UepColors.gold),
              ),
            if (onToggleHighlight != null)
              IconButton(
                tooltip: highlighted
                    ? l10n.chatUnhighlight
                    : l10n.chatHighlightMember,
                visualDensity: VisualDensity.compact,
                onPressed: onToggleHighlight,
                icon: Icon(
                  highlighted ? Icons.star : Icons.star_border,
                  size: 14,
                  color: highlighted ? color : s.inkMute,
                ),
              ),
            // 其餘動作收進選單。名字長一點的成員（agent 那些）在這個寬度下
            // 本來就只剩一行的餘裕，四顆圖示並排會把名字擠成省略號。
            // 標記留在外面沒有收進來：它同時是**狀態顯示**，收進選單就看不
            // 出誰被標記了。
            if (menuActions.isNotEmpty)
              PopupMenuButton<VoidCallback>(
                tooltip: l10n.chatMoreActions,
                padding: EdgeInsets.zero,
                iconSize: 14,
                splashRadius: 14,
                position: PopupMenuPosition.under,
                icon: Icon(Icons.more_horiz, size: 14, color: s.inkMute),
                onSelected: (cb) => cb(),
                itemBuilder: (_) => [
                  for (final a in menuActions)
                    PopupMenuItem<VoidCallback>(
                      value: a.onTap,
                      height: 36,
                      child: Row(
                        children: [
                          Icon(a.icon, size: 14, color: a.color ?? s.inkMute),
                          const SizedBox(width: 8),
                          Text(
                            a.label,
                            style: UepText.sans(
                              size: 13,
                              color: a.color ?? s.ink),
                          ),
                        ],
                      ),
                    ),
                ],
              ),
          ],
        ),
      ),
    );
  }
}

/// 指名問「我」的待答問題。
///
/// 位置刻意在輸入框正上方而不是訊息流裡：問題是待辦不是對話，混進時間軸會被
/// 後續訊息推走看不見——而「人沒看到」正是 agent 轉回自己 session 重複發問的
/// 起點，也就是這整個機制要消除的東西。
class PendingQuestions extends ConsumerStatefulWidget {
  const PendingQuestions({
    super.key,
    required this.roomId,
    required this.participantId,
    this.maxListHeight = double.infinity,
  });

  final String roomId;
  final String participantId;

  /// 外層版面給的清單高度上限。
  final double maxListHeight;

  @override
  ConsumerState<PendingQuestions> createState() => PendingQuestionsState();
}

class PendingQuestionsState extends ConsumerState<PendingQuestions> {
  /// 暫時收合。**不持久化**——它是「我現在想先看聊天」，不是一個偏好；
  /// 而未答的問題一直存在，下次進房該重新看到。
  bool _collapsed = false;

  /// 每題一把 key：「聚焦」要找到那張卡，也讓代答卡與本人卡增減時
  /// 各自的輸入狀態不會錯位到別題。
  final _cardKeys = <String, GlobalKey>{};

  Future<void> _respond(
    String id,
    String kind,
    String answer, [
    List<String> selected = const [],
    List<String> attachmentIds = const [],
    String extra = '',
  ]) async {
    final isProxy =
        ref.read(proxyQuestionsProvider)[widget.roomId]?.containsKey(id) ??
        false;
    try {
      await ref
          .read(questionsApiProvider)
          .answer(
            id,
            kind: kind,
            answer: answer,
            extra: extra,
            selected: selected,
            attachmentIds: attachmentIds,
            participantId: widget.participantId,
          );
      // 代答成功：卡片收掉（窗格那邊的列表由 questions_changed 重抓）
      if (isProxy) {
        ref.read(proxyQuestionsProvider.notifier).remove(widget.roomId, id);
      }
    } on ApiException catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(
            AppLocalizations.of(context).chatAnswerFailed(e.message),
          ),
        ),
      );
    } finally {
      // 失敗（例如 409 已被別人答掉）也要重抓：代答卡要跟著列表消失
      if (isProxy) ref.invalidate(roomAllQuestionsProvider(widget.roomId));
    }
  }

  /// 回答問題時選檔並上傳。走與訊息附件同一條 API——附件屬於房間而不是
  /// 訊息，所以上傳完就可以掛到答案上（Hub 會驗它屬於這個房）。
  Future<List<UploadedAttachment>> _pickAnswerFiles() async {
    // file_picker 12 起 pickFiles 是靜態方法，取消時回空 list 而不是 null
    final files = await FilePicker.pickFiles();
    final api = ref.read(attachmentsApiProvider);
    final out = <UploadedAttachment>[];
    for (final f in files) {
      final path = f.path;
      if (path == null) continue;
      try {
        out.add(
          await api.uploadPath(
            widget.roomId,
            participantId: widget.participantId,
            path: path,
            filename: f.name,
          ),
        );
      } on ApiException catch (e) {
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(
              content: Text(
                AppLocalizations.of(context)
                    .chatUploadFailedNamed(f.name, e.message),
              ),
            ),
          );
        }
      }
    }
    return out;
  }

  Widget _card(
    Question q,
    Set<String> onRunAskers, {
    required bool isProxy,
    String? targetName,
  }) {
    final l10n = AppLocalizations.of(context);
    String? banner;
    if (isProxy) {
      final target = (targetName?.isNotEmpty ?? false)
          ? targetName
          : (q.targetName ?? _memberName(q.targetId));
      banner = target == null
          ? l10n.qAskerToTarget(q.askerName ?? '?', l10n.qTargetAnyone)
          : l10n.qProxyCardBanner(target);
    }
    return QuestionCard(
      key: _cardKeys.putIfAbsent(q.id, GlobalKey.new),
      question: q,
      showAsker: !isProxy,
      banner: banner,
      onClose: isProxy
          ? () => ref
                .read(proxyQuestionsProvider.notifier)
                .remove(widget.roomId, q.id)
          : null,
      onAnswer: (kind, answer, selected, files, extra) =>
          _respond(q.id, kind, answer, selected, files, extra),
      onSkip: () => _respond(q.id, 'skip', ''),
      askerOnRun: q.askerName != null && onRunAskers.contains(q.askerName),
      onPickFiles: _pickAnswerFiles,
    );
  }

  String? _memberName(String? id) {
    if (id == null) return null;
    final members =
        ref.read(roomDetailProvider(widget.roomId)).value?.participants ??
        const <Participant>[];
    for (final p in members) {
      if (p.id == id) return p.displayName;
    }
    return null;
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final own =
        ref.watch(roomQuestionsProvider(widget.roomId)).value ?? const [];
    final ownIds = {for (final q in own) q.id};
    final proxied =
        ref.watch(proxyQuestionsProvider)[widget.roomId] ??
        const <String, ProxyEntry>{};
    // 代答題以最新的列表為準：已被答掉／過期／取消就不再顯示並移除。
    // 列表還沒回來時先用點選當下的那份
    final latest = proxied.isEmpty
        ? null
        : ref.watch(roomAllQuestionsProvider(widget.roomId)).value;
    if (proxied.isNotEmpty) {
      ref.listen(roomAllQuestionsProvider(widget.roomId), (_, next) {
        final list = next.value;
        if (list == null) return;
        final byId = {for (final q in list) q.id: q};
        for (final id in proxied.keys) {
          if (!(byId[id]?.isPending ?? false)) {
            ref.read(proxyQuestionsProvider.notifier).remove(widget.roomId, id);
          }
        }
      });
    }
    final latestById = {for (final q in latest ?? const <Question>[]) q.id: q};
    final proxyList = <Question>[
      for (final e in proxied.entries)
        // 本人的題目已經有自己的那張卡，不能重複出現
        if (!ownIds.contains(e.key) &&
            (latest == null || (latestById[e.key]?.isPending ?? false)))
          latestById[e.key] ?? e.value.question,
    ];
    final questions = [...own, ...proxyList];
    ref.listen(questionFocusProvider, (_, req) {
      if (req == null || req.roomId != widget.roomId) return;
      if (_collapsed) setState(() => _collapsed = false);
      WidgetsBinding.instance.addPostFrameCallback((_) {
        final ctx = _cardKeys[req.questionId]?.currentContext;
        if (ctx != null && ctx.mounted) {
          Scrollable.ensureVisible(
            ctx,
            duration: const Duration(milliseconds: 200),
          );
        }
      });
    });
    if (questions.isEmpty) return const SizedBox.shrink();
    // 問題本身只帶 asker_name，所以「它是不是派工跑出來的臨時 agent」要回
    // 房內成員去查（名字在 active 成員裡是唯一的）。查不到就當一般成員——
    // 已離開的提問者不該讓卡片改口
    final onRunAskers = {
      for (final p
          in ref.watch(roomDetailProvider(widget.roomId)).value?.participants ??
              const <Participant>[])
        if (p.isActive && p.isOnRun) p.displayName,
    };

    return Container(
      decoration: BoxDecoration(
        border: Border(top: BorderSide(color: s.line)),
      ),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          // 標題列在收合時仍然看得見——問題被藏起來而沒有任何痕跡的話，
          // 就回到了這整個機制要消除的那件事：人沒看到，agent 重複發問
          UepTap(
            onTap: () => setState(() => _collapsed = !_collapsed),
            child: Padding(
              padding: const EdgeInsets.fromLTRB(16, 8, 12, 8),
              child: Row(
                children: [
                  MonoLabel(
                    AppLocalizations.of(context)
                        .chatPendingQuestions(questions.length),
                    size: 9,
                    color: UepColors.gold,
                    letterSpacing: 1.6,
                  ),
                  const Spacer(),
                  MonoLabel(
                    _collapsed
                        ? AppLocalizations.of(context).commonExpand
                        : AppLocalizations.of(context).commonCollapse,
                    size: 8.5,
                    color: s.inkMute,
                    letterSpacing: 1.4,
                  ),
                  const SizedBox(width: 6),
                  Icon(
                    _collapsed ? Icons.expand_less : Icons.expand_more,
                    size: 15,
                    color: s.inkMute,
                  ),
                ],
              ),
            ),
          ),
          // 收合時整塊（最高 420）會消失，輸入框整條跟著跳位
          UepExpand(
            expanded: !_collapsed,
            child: ConstrainedBox(
              // 不限高的話，多題或長題會把輸入框整個擠出畫面，而外層是
              // Column 不能捲——使用者既看不完問題也打不了字（實機回報）
              constraints: BoxConstraints(
                maxHeight: math.min(
                  (MediaQuery.sizeOf(context).height * .4).clamp(160.0, 420.0),
                  widget.maxListHeight,
                ),
              ),
              // Column 而不是 ListView：卡片都要建出來，「聚焦」才找得到那張
              // （題目少，不需要惰性建立）
              child: SingleChildScrollView(
                padding: const EdgeInsets.only(bottom: 4),
                child: Column(
                  children: [
                    for (final q in questions)
                      _card(
                        q,
                        onRunAskers,
                        isProxy: !ownIds.contains(q.id),
                        targetName: proxied[q.id]?.targetName,
                      ),
                  ],
                ),
              ),
            ),
          ),
        ],
      ),
    );
  }
}

/// 變更說話方式。回傳 (style, text)；取消時回 null。
///
/// 自訂的內容**留在對話框裡**而不是選了才問：切到自訂再跳出第二個視窗，
/// 使用者會先失去剛剛看的那四個說明。
/// 成員列的「更多動作」選單項。
class _MemberAction {
  const _MemberAction(this.label, this.icon, this.onTap, {this.color});

  final String label;
  final IconData icon;
  final VoidCallback onTap;

  /// 需要強調時的顏色（接管管理權）；null 走預設的淡色。
  final Color? color;
}

/// 成員名字旁邊的身分標籤（HOST / ADMIN）。
///
/// 刻意做成外框而不是實心：實心的色塊在名字旁邊會搶掉名字本身，而這裡
/// 要回答的是「這個人是誰」，身分是附註。
class _RoleBadge extends StatelessWidget {
  const _RoleBadge({required this.label, required this.color});

  final String label;
  final Color color;

  @override
  Widget build(BuildContext context) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 5, vertical: 1),
      decoration: BoxDecoration(
        border: Border.all(color: color.withValues(alpha: .55)),
        borderRadius: BorderRadius.circular(3),
      ),
      child: Text(
        label,
        style: UepText.mono(size: 10, color: color, letterSpacing: 1.1),
      ),
    );
  }
}
