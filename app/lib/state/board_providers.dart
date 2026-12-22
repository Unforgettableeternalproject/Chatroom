import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../api/board_api.dart';
import '../core/errors/api_exception.dart';
import '../models/board.dart';
import '../models/board_file.dart';
import '../models/release.dart';
import '../models/stage_file.dart';
import 'app_providers.dart';
import 'messages_providers.dart';
import 'rooms_providers.dart';

/// Board 的狀態層。
///
/// **刻意全部定義在這裡而不是 `app_providers.dart`**：Board 是一整條獨立的
/// 功能線，provider 收在自己的檔案裡，這條線就不需要動到任何既有檔案。
///
/// 形狀照專案既有慣例——**非 family 的 [Notifier] 持有「房間 id → 快取」的
/// map**（同 `HighlightedMembers`），家族化的部分交給函式型 provider。
/// Riverpod 3 沒有 family 版的 AsyncNotifier 基底類別，而繞過它的寫法會
/// 讓這支檔案變成全專案唯一的特例。

final boardApiProvider = Provider((ref) => BoardApi(ref.watch(dioProvider)));

/// 每個房間的 board 快取。
///
/// 拉取一律走**增量**：帶著上次的水位問 Hub，只拿變動的那幾列
/// （見 Board 設計稿 §5）。需求要「鼓勵 agent 經常調查 board
/// 狀態」，而每次都全量拉一整塊板會讓「經常調查」變成一件該避免的事——
/// 同一個理由對 App 一樣成立，只是吃掉的是流量而不是 context。
class BoardCache extends Notifier<Map<String, BoardSnapshot>> {
  @override
  Map<String, BoardSnapshot> build() => const {};

  /// roomId → boardId。**從回應學來的，不是問來的。**
  ///
  /// v2 起一塊 Board 可以掛在多間房，快取必須以 boardId 為 key——否則同一塊
  /// 板在兩間房裡各存一份，各自推各自的水位，看起來永遠像兩塊不同的板。
  ///
  /// 但要用 boardId 當 key，得先知道它是誰，而那件事只有 Hub 說得準。
  /// 解法是讓第一次拉取（沒有對應時走全量）自己把對應帶回來；之後就直接
  /// 以 boardId 算游標。**這樣不必為了解析多打一次 API。**
  final Map<String, String> _boardIdByRoom = {};

  String? boardIdOf(String roomId) => _boardIdByRoom[roomId];

  BoardSnapshot snapshotOf(String boardId) =>
      state[boardId] ?? const BoardSnapshot();

  /// 這個房間目前看到的板。還不知道對應時回空快照——**空快照的水位是 0，
  /// 也就是「下一次拉全量」**，正是這種情況該做的事。
  BoardSnapshot snapshotForRoom(String roomId) {
    final id = _boardIdByRoom[roomId];
    return id == null ? const BoardSnapshot() : snapshotOf(id);
  }

  /// 套用一次增量，回傳合併後的快取。
  ///
  /// [roomId] 有給時順便記下對應。舊 Hub 不回 `board_id`，那時退回以房為
  /// key——遷移期間兩種 Hub 並存，這裡不能假設一定拿得到。
  BoardSnapshot apply(String boardId, BoardDelta delta, {String? roomId}) {
    final key = delta.boardId.isNotEmpty ? delta.boardId : boardId;
    if (roomId != null && key.isNotEmpty) _boardIdByRoom[roomId] = key;
    final merged = snapshotOf(key).merge(delta);
    state = {...state, key: merged};
    return merged;
  }

  /// 丟掉一塊板的快取。留著只會讓下次用一個過期的水位去要增量，
  /// 而 Hub 不會回傳那段期間已經被刪掉的列——那些卡會一直在。
  void forget(String boardId) {
    if (!state.containsKey(boardId)) return;
    state = {...state}..remove(boardId);
  }

  /// 離開房間。
  ///
  /// ⚠️ **只解除對應，不丟板的快取**——那塊板可能還掛在別的房、或正開在
  /// Board Library 裡。跟著房一起丟掉的話，另一個畫面的水位會無聲地
  /// 倒退成 0（BOARD_DESIGN §10：離開 room 不丟 Board cache）。
  void forgetRoom(String roomId) => _boardIdByRoom.remove(roomId);
}

final boardCacheProvider =
    NotifierProvider<BoardCache, Map<String, BoardSnapshot>>(BoardCache.new);

/// WS 推來的 board 水位（這個房間的）。
///
/// 三層裡的第二層半——**只有水位，沒有內容**。[boardProvider] watch 它，
/// 數字一變就自然重建並拉增量，所以**畫面那側一行都不用改**。
///
/// ⚠️ 這條線曾經只存在於註解裡：`boardProvider` 的說明寫著「由 `/updates`
/// 或 WebSocket 捎回的 `board_seq` 觸發」，而那個觸發從來沒有被實作
/// （2026-09-01 查出，Hub 的 WS、App 的監聽、這裡的 invalidate 三層都缺）。
final boardSignalProvider =
    StreamProvider.autoDispose.family<int, String>((ref, roomId) {
  return ref
      .watch(realtimeServiceProvider)
      .boardChanged
      .where((e) => e.roomId == roomId)
      .map((e) => e.boardSeq);
});

/// 讀 board 該用哪一份身分。**規則本人在這裡，provider 只做接線。**
///
/// 回傳 `null` ＝「照常 join 拿一份新的」；非 null ＝「用本機這一份，不要
/// join」。判斷留在 provider 裡的話就只能連著整張 provider 圖一起測，而那
/// 份測試會脆到沒有人願意動它。
///
/// 封存房沒有本機身分時直接丟——那是真的讀不到，不是可以退而求其次的情況。
String? savedIdentityForBoard({required bool archived, required String? saved}) {
  if (!archived) return null;
  if (saved == null || saved.isEmpty) {
    throw const ArchivedWithoutIdentityException();
  }
  return saved;
}

/// 讀 board 用的房內身分。
///
/// 🔴 **封存房不能 join**：Hub 的 join 一開頭就 `_room_or_404`（不允許封存）
/// ⇒ 409 `room_archived`。而 [identityProvider] 無條件 join ⇒ 封存房的 board
/// 讀取必定失敗。
///
/// 但封存只禁止**寫入**，讀取端點自己寫明了「封存房照樣讀得到」。唯讀瀏覽
/// 需要的只是「我曾經是誰」，那份 id 就在本機設定裡——拿它去讀，不必也不能
/// 再 join 一次。
///
/// 沒有那份 id 表示從沒進過這個房間，封存之後也加不進去了。那是真的讀不到，
/// 錯誤要照實說，**不可以退回 join 讓它拿一個會誤導人的 409**。
final boardParticipantIdProvider =
    FutureProvider.autoDispose.family<String, String>((ref, roomId) async {
  // ⚠️ 一定要 await，**不能讀 `.value`**：房間詳情還在載入時 `.value` 是
  // null，那會把封存房判成 active 而去 join，拿一個 409 回來並被快取——
  // 也就是這個 provider 存在的理由本身。第一次進房正是它還在載入的時候
  //
  // 🔴 **用 selectAsync 只取「封存與否」，不 watch 整份詳情的 `.future`**：
  // 聊天室的成員輪詢會定期 invalidate 房間詳情，watch `.future` 的話每次都
  // 讓這裡重建 ⇒ [boardProvider] 跟著重拉一次 board。selectAsync 在重抓期間
  // 不通知、結果相同時也不通知；第一次載入時仍會等到真正的值才回，上面那條
  // 「不能讀 `.value`」的理由照樣成立。
  final archived = await ref.watch(roomDetailProvider(roomId)
      .selectAsync((d) => d.room.status == 'archived'));
  final saved = savedIdentityForBoard(
    archived: archived,
    saved: ref.read(settingsRepoProvider).participantId(roomId),
  );
  return saved ??
      (await ref.watch(identityProvider(roomId).future)).participantId;
});

/// 一個房間的 board。invalidate 它＝拉一次增量並合併。
final boardProvider =
    FutureProvider.autoDispose.family<BoardSnapshot, String>((ref, roomId) async {
  // WS 說板動了就重建自己 → 拉一次增量。**只 watch 水位不 watch 內容**：
  // 內容留在 GET /board 那條路上，WS 才不會變成 board 的第二個真相來源。
  //
  // 水位沒動時這個 watch 什麼都不做；自己動作之後 BoardActions 已經
  // invalidate 過一次，WS 那則隨後到會再拉一次增量——那次是空的，成本
  // 遠低於「漏掉別人的變更」。
  ref.watch(boardSignalProvider(roomId));

  // 房間是讀取邊界，board 也算房內內容 ⇒ 要房內身分。
  // 封存房走既有那份，不能 join——理由見 boardParticipantIdProvider
  final pid = await ref.watch(boardParticipantIdProvider(roomId).future);
  final cache = ref.read(boardCacheProvider.notifier);
  // 這裡用 read 不用 watch：watch 自己的輸出會讓每次合併都觸發一次重拉。
  //
  // 帶快取水位要增量。**這裡曾經一律帶 0**（止血 B，2026-09-03）：
  //
  //   快取以 board_id 為 key（v2 刻意：兩條路徑進到同一塊板要看到同一份），
  //   而當時**房軸的 delta 只含這間房的卡**。兩件事各自都成立，湊在一起
  //   會壞——從 A 房進板把共用水位推到最新，切到 B 房時拿那個水位去要增量，
  //   Hub 只回該水位之後的變動 ⇒ **B 房自己的卡一張都不會來**，畫面上留著
  //   A 房的內容。沒有錯誤、沒有空白，看起來像「這個房的卡不見了」
  //   （艾斯維爾 2026-09-03 實機）。
  //
  // 🔴 **前提在 Hub `0876746` 消失了：房軸回的是整塊板。** 兩軸語意對齊
  // 之後，共用快照與共用水位不再矛盾——止血也就沒有必要再付「每次進房重拉
  // 整塊板」那個代價。撤除依據不是測試綠，是除錯端 2026-09-05 在 8788 打
  // 真 HTTP 的實測（A 房全量回兩間房的卡、B 房帶水位的增量正確地回空）。
  //
  // 空板時 `resumeFrom` 自己回 0（見它的說明）——拿著高水位空等的話畫面會
  // 永遠是空的，而且不報錯。
  final known = cache.snapshotForRoom(roomId).resumeFrom;
  final delta = await ref
      .watch(boardApiProvider)
      .fetch(roomId, afterBoardSeq: known, participantId: pid);
  return cache.apply(cache.boardIdOf(roomId) ?? roomId, delta, roomId: roomId);
});

/// 以 board_id 讀的板（v2 權威路徑，Board Library 與 `/boards/:id` 用）。
///
/// 與 [boardProvider] 共用同一份快取——**兩條路徑進到同一塊板時看到的必須
/// 是同一份**，否則從 Library 點進去與從房間點進去會顯示不同的水位。
final boardByIdProvider =
    FutureProvider.autoDispose.family<BoardSnapshot, String>((ref, boardId) async {
  final cache = ref.read(boardCacheProvider.notifier);
  // 外部變更要能叫醒這一頁。
  //
  // ⚠️ **這是半個解法，缺的那半在 Hub。** WS 的 board 事件是以 room 為軸
  // （`WsBoardEvent.roomId`），所以這裡只能訂閱這塊板**目前掛著的那些房**
  // ——已經知道對應之後才訂得到，而**一間房都沒掛的板完全沒有通道**。
  // 那種板從 Library 開著時，別人的變更不會推過來，畫面會停在舊快照。
  // 要真的補上需要 board_id 級的通知（審核用Codex 房內 #277 提出）。
  final watched = cache.snapshotOf(boardId).liveRooms.map((r) => r.id).toSet();
  for (final rid in watched) {
    ref.watch(boardSignalProvider(rid));
  }
  final known = cache.snapshotOf(boardId).resumeFrom;
  final delta = await ref.watch(boardsApiProvider).fetch(
        boardId,
        afterBoardSeq: known,
        sessionKey: ref.watch(appConfigProvider).deviceKey,
      );
  return cache.apply(boardId, delta);
});

/// board 上的動作。每一個都在成功之後 invalidate [boardProvider]，
/// 讓變更以「Hub 說了算」的形式回到畫面上，而不是本機先猜一份。
class BoardActions {
  /// 房軸：從某間聊天室進來，身分是那間房的 participant。
  BoardActions(this._ref, this.roomId) : boardId = null;

  /// 板軸：從 Board Library 進來，**沒有房**，身分是 session key。
  ///
  /// 這條路存在之前，`/boards/:id` 進去的板一律唯讀——判準是「你從哪條網址
  /// 進來」，跟板有沒有掛房、跟你是不是 owner 都無關。那正是艾斯維爾指出的
  /// 「Board 沒有綁房間就必定是唯讀」（2026-09-03）。
  BoardActions.forBoard(this._ref, String this.boardId) : roomId = null;

  final Ref _ref;
  final String? roomId;
  final String? boardId;

  BoardApi get _api => _ref.read(boardApiProvider);

  /// 房軸的身分。**板軸是 null，而那不是失敗**——那時身分走 [_sk]。
  Future<String?> _pid() async => roomId == null
      ? null
      : (await _ref.read(identityProvider(roomId!).future)).participantId;

  /// 板軸的身分。房軸不送，語意維持原樣（Hub 優先讀 session_key，
  /// 兩個都送會讓房軸的行為悄悄改變）。
  String? get _sk =>
      roomId == null ? _ref.read(appConfigProvider).deviceKey : null;

  /// 開得了新週期嗎。**兩條軸都可以。**
  ///
  /// ⚠️ 這個 getter 曾經回 `roomId != null`——因為以為板軸沒有建立入口。
  /// 實際上 `POST /api/boards/{bid}/objectives` 一直都在（`app.py:6042`），
  /// 那是今天第五次「以為 server 缺、其實早就有」。留著這個 getter 是為了
  /// 讓畫面仍有一個地方問這件事，不是為了擋。
  bool get canAddObjective => true;

  void _reload() => roomId != null
      ? _ref.invalidate(boardProvider(roomId!))
      : _ref.invalidate(boardByIdProvider(boardId!));

  /// 認領一張 Task。
  ///
  /// **領不到是正常結果**（別人先領走了），Hub 那端是條件式 UPDATE，併發時
  /// 本來就只有一個人會成功。呼叫端要把 409 當成一次結果而不是錯誤畫面。
  ///
  /// 回傳的 `reclaimed` 表示這張是自己上一世領走的——UI 要講出來，
  /// 領的人才知道該先去讀那張卡的描述而不是從頭開始。
  Future<BoardClaimResult?> claim(String taskId) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    final result = await _api.claim(taskId, participantId: pid, sessionKey: _sk);
    _reload();
    return result;
  }

  Future<void> release(String taskId) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await _api.release(taskId, participantId: pid, sessionKey: _sk);
    _reload();
  }

  /// 改一張卡的標題與敘述（艾斯維爾 09/08）。
  ///
  /// ⚠️ **不走這裡改狀態**——Hub 的 PATCH model 是 `extra="forbid"`，
  /// 多送一個 `status` 會回 422。一個欄位兩條寫入路徑，遲早有一條漏掉守門。
  ///
  /// 兩個欄位都是選填：只改標題時不要把敘述一起送成空字串，那會**清掉**它
  /// （`_board_patch` 只跳過 null，空字串是一個真的值）。
  ///
  /// `dependsOn`／`affects` 同一條規則：null＝沒動，空清單＝清空。回傳這次
  /// 寫入造成的依賴連動，呼叫端用 [showDependencyChangesToast] 告知。
  Future<List<DependencyChange>> updateTask(String taskId,
      {String? title,
      String? description,
      List<String>? dependsOn,
      List<String>? affects}) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return const [];
    final changes = await _api.updateTask(taskId,
        participantId: pid,
        sessionKey: _sk,
        title: title,
        description: description,
        dependsOn: dependsOn,
        affects: affects);
    _reload();
    return changes;
  }

  /// 改一個週期的標題與敘述（09/08 卡 32f26b75）。規則與 [updateTask]
  /// 完全一樣：兩個欄位都選填，**null＝沒動它、空字串＝清空**。
  ///
  /// 沒資格改時 Hub 回 403 `not_board_editor`（owner／supervisor／建立者
  /// 三軸，`_board_can_edit`）。**判準不複製到這裡**——UI 自己算一份就是
  /// 第二份會漂移的真相。
  Future<void> updateObjective(String objectiveId,
      {String? title, String? description}) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await _api.updateObjective(objectiveId,
        participantId: pid,
        sessionKey: _sk,
        title: title,
        description: description);
    _reload();
  }

  /// 把「未分類」的一頁拆成獨立週期。成功回結果（含 Hub 補的新空白頁）。
  Future<SplitInboxResult?> splitInbox(String objectiveId, String title) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    final r = await _api.splitInbox(objectiveId,
        participantId: pid, sessionKey: _sk, title: title);
    _reload();
    return r;
  }

  /// 改一個階段的標題與敘述。與 [updateObjective] 同一組規則。
  Future<void> updateChecklist(String checklistId,
      {String? title, String? description}) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await _api.updateChecklist(checklistId,
        participantId: pid,
        sessionKey: _sk,
        title: title,
        description: description);
    _reload();
  }

  /// 推 Task 的狀態。轉移不合法時丟 [ConflictException]，其 `allowed`
  /// 會說出從現在這裡還能去哪——呼叫端拿它畫按鈕，不要自己複製轉移表。
  /// 回傳這次狀態變更造成的依賴連動。
  Future<List<DependencyChange>> setTaskStatus(String taskId, String status,
      {String movedTo = ''}) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return const [];
    final changes = await _api.setTaskStatus(taskId, participantId: pid,
          sessionKey: _sk, status: status, movedTo: movedTo);
    _reload();
    return changes;
  }

  /// 把一張卡搬去別的地方做：**先在目標清單建一張新卡，再把舊卡推成
  /// `moved` 並指向它**。回傳新卡 id。
  ///
  /// ⚠️ **這個順序不可以反過來。** 先推 `moved` 的話，後面任何一步失敗都會
  /// 留下一張「搬走了、去向空白」的卡——而那正是它會從清單上消失又追不回來
  /// 的原因（09/08 的 bug 卡）。先建新卡的話，最壞情況是多一張沒人指向的
  /// 卡：它看得見、改得動、刪得掉。
  Future<String?> moveTask(
    String taskId, {
    required String targetChecklistId,
    required String title,
    String description = '',
    String priority = 'normal',
  }) async {
    final newId = await addTask(targetChecklistId, title,
        description: description, priority: priority);
    if (newId == null) return null;
    try {
      await setTaskStatus(taskId, 'moved', movedTo: newId);
    } on ApiException catch (e) {
      // 第二步倒了。新卡留著（見 [MoveHalfDoneException] 為什麼不補償），
      // 但**這件事必須說出來**——沉默的話使用者只會看到「失敗了」然後重按，
      // 於是目標清單多出第二張一模一樣的卡
      throw MoveHalfDoneException(newId, e);
    }
    return newId;
  }

  /// 請這個人接手這張卡（N-4）。
  ///
  /// ⚠️ **回傳值要看**：同一支端點兩種結果——管理員直接指派，其他人生出
  /// 一筆待回應的請求。畫面得說得出是哪一種，說錯的話提議者會以為事情
  /// 已經定了。
  Future<TaskAssignOutcome?> assignTask(
    String taskId, {
    required String targetParticipantId,
    String note = '',
  }) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    final out = await _api.assignTask(taskId,
        participantId: pid,
        sessionKey: _sk,
        targetParticipantId: targetParticipantId,
        note: note);
    _reload();
    return out;
  }

  /// 回答一筆請求。**只有被指名的人答得動**（Hub 擋，UI 不重算那個判準）。
  Future<void> resolveTaskRequest(String requestId,
      {required bool accept}) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await _api.resolveTaskRequest(requestId,
        participantId: pid, sessionKey: _sk, accept: accept);
    _reload();
  }

  Future<void> completeTask(String taskId) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await _api.completeTask(taskId, participantId: pid, sessionKey: _sk);
    _reload();
  }

  /// 把階段（連同底下的卡）搬到另一個週期。
  Future<void> moveChecklist(String checklistId,
      {required String objectiveId}) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await _api.moveChecklist(checklistId,
        participantId: pid, sessionKey: _sk, objectiveId: objectiveId);
    _reload();
  }

  Future<void> completeChecklist(String checklistId) =>
      setChecklistStatus(checklistId, 'done');

  /// Checklist：open / done / cancelled。三態之間 Hub 都收，限制在人：
  /// 打回已完成的清單只有人類做得到，取消只有建立者或人類。
  Future<void> setChecklistStatus(String checklistId, String status) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await _api.setChecklistStatus(checklistId,
        participantId: pid,
          sessionKey: _sk, status: status);
    _reload();
  }

  Future<String?> addObjective(String title, {String description = ''}) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    // 兩條軸各有自己的建立端點：房軸 `/api/rooms/{rid}/board/objectives`
    // （要房內身分），板軸 `/api/boards/{bid}/objectives`（要 session key）
    final String id;
    if (roomId != null) {
      if (pid == null) return null;
      id = await _api.addObjective(roomId!,
          participantId: pid, title: title, description: description);
    } else {
      id = await _ref.read(boardsApiProvider).addObjective(
            boardId!,
            sessionKey: _sk!,
            title: title,
            description: description,
          );
    }
    _reload();
    return id;
  }

  Future<String?> addChecklist(String objectiveId, String title,
      {String description = ''}) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    final id = await _api.addChecklist(objectiveId,
        participantId: pid,
          sessionKey: _sk, title: title, description: description);
    _reload();
    return id;
  }

  /// 從一則訊息記一件事。卡片會指回那則討論（[sourceSeq]），並落在
  /// 「未分類」——為了記一件事先蓋兩層，實務上的結果是根本不記。
  Future<String?> addLooseTask(
    String title, {
    String description = '',
    String priority = 'normal',
    int? sourceSeq,
  }) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    if (roomId == null || pid == null) return null;
    final id = await _api.addLooseTask(
      roomId!,
      participantId: pid,
      title: title,
      description: description,
      priority: priority,
      sourceSeq: sourceSeq,
    );
    _reload();
    return id;
  }

  Future<String?> addTask(
    String checklistId,
    String title, {
    String description = '',
    String priority = 'normal',
    int? sourceSeq,
    String? assigneeParticipantId,
    List<String>? dependsOn,
    List<String>? affects,
    void Function(List<DependencyChange> changes)? onDependencyChanges,
  }) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    final id = await _api.addTask(
      checklistId,
      participantId: pid,
          sessionKey: _sk,
      title: title,
      description: description,
      priority: priority,
      sourceSeq: sourceSeq,
      assigneeParticipantId: assigneeParticipantId,
      dependsOn: dependsOn,
      affects: affects,
      onDependencyChanges: onDependencyChanges,
    );
    _reload();
    return id;
  }

  /// Objective 的三段。[verify] 只有人類成員能按（Hub 回 403 `human_only`），
  /// 所以呼叫它的按鈕在 agent 的畫面上不該出現——不是按了才失敗。
  Future<void> reviewObjective(String id) async =>
      _objective(id, (api, pid) => api.reviewObjective(id, participantId: pid, sessionKey: _sk));

  /// [release] 帶著的話，確認的同時對這個工作區的 repo 上板（C6）。
  /// 候選與閘都在 Hub：這裡不預先判斷哪些 repo 上得了。
  Future<void> verifyObjective(String id, {ReleaseRequest? release}) async =>
      _objective(
          id,
          (api, pid) => api.verifyObjective(id,
              participantId: pid, sessionKey: _sk, release: release));

  /// 已確認的週期補一次上板（不動週期狀態）。閘都在 Hub。
  Future<void> createRelease(String id, ReleaseRequest release) async =>
      _objective(
          id,
          (api, pid) => api.createRelease(id,
              participantId: pid,
              sessionKey: _sk,
              release: release));

  /// 這個週期能不能上板、有哪些候選 repo。拿不到身分時回 null。
  Future<ReleaseCandidates?> releaseCandidates(String id) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    return _api.releaseCandidates(id, participantId: pid, sessionKey: _sk);
  }

  /// 挑選上板的出口：標成不上板／取消標記／延到別的週期。閘都在 Hub。
  Future<void> skipReleaseStage(String checklistId,
      {required String reason}) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await _api.skipReleaseStage(checklistId,
        participantId: pid, sessionKey: _sk, reason: reason);
    _reload();
  }

  Future<void> unskipReleaseStage(String checklistId) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await _api.unskipReleaseStage(checklistId,
        participantId: pid, sessionKey: _sk);
    _reload();
  }

  Future<void> deferReleaseStage(String checklistId,
      {required String objectiveId}) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await _api.deferReleaseStage(checklistId,
        participantId: pid, sessionKey: _sk, objectiveId: objectiveId);
    _reload();
  }

  Future<void> completeObjective(String id) async => _objective(
      id, (api, pid) => api.completeObjective(id, participantId: pid, sessionKey: _sk));

  Future<void> reopenObjective(String id) async =>
      _objective(id, (api, pid) => api.reopenObjective(id, participantId: pid, sessionKey: _sk));

  Future<void> _objective(
      String id, Future<void> Function(BoardApi, String?) run) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await run(_api, pid);
    _reload();
  }

  Future<void> deleteTask(String taskId) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await _api.deleteTask(taskId, participantId: pid, sessionKey: _sk);
    _reload();
  }

  /// 把一份已上傳的附件掛到階段上。
  ///
  /// [boardId] 要由呼叫端傳進來：房軸的 [BoardActions] 手上只有房，而板的
  /// id 是**從回應學來的**（見 [BoardCache]）——畫面知道它的時候比這裡早。
  ///
  /// 成功之後重拉板，`files` 跟著 checklist 一起回來。**不做樂觀更新**：
  /// 素材列上要顯示的「誰掛的」與 `created_at` 都由 Hub 決定。
  Future<StageFile?> addStageFile(
    String boardId,
    String checklistId, {
    required String attachmentId,
    String note = '',
  }) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    final file = await _ref.read(boardsApiProvider).addStageFile(
          boardId,
          checklistId,
          attachmentId: attachmentId,
          note: note,
          participantId: pid,
          sessionKey: _sk,
        );
    _reload();
    return file;
  }

  /// 改一份素材的備註。[fileId] 是掛接關係的 id，不是 attachment_id。
  ///
  /// 與 [addStageFile] 同樣**不做樂觀更新**：成功之後重拉板，畫面上那一行
  /// 由 Hub 回來的內容決定。
  Future<StageFile?> updateStageFileNote(
    String boardId,
    String checklistId,
    String fileId, {
    required String note,
  }) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    final file = await _ref.read(boardsApiProvider).updateStageFileNote(
          boardId,
          checklistId,
          fileId,
          note: note,
          participantId: pid,
          sessionKey: _sk,
        );
    _reload();
    return file;
  }

  /// 卸除一份素材。[fileId] 是掛接關係的 id，不是 attachment_id。
  Future<void> removeStageFile(
    String boardId,
    String checklistId,
    String fileId,
  ) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return;
    await _ref.read(boardsApiProvider).removeStageFile(
          boardId,
          checklistId,
          fileId,
          participantId: pid,
          sessionKey: _sk,
        );
    _reload();
  }

  /// 板的檔案庫寫入後的重整：重拉板（水位前進），並叫檔案庫清單重抓。
  ///
  /// 沒掛房的板沒有 WS 通道，不主動叫檔案庫重抓的話，自己剛做的寫入要等
  /// 下一次板的刷新才看得到。
  void _reloadFiles(String boardId) {
    _reload();
    _ref.invalidate(
        boardFilesProvider((boardId: boardId, roomId: roomId)));
  }

  /// 把一份已上傳的附件登記進檔案庫，**不掛階段**。
  Future<BoardFileRegistered?> registerBoardFile(
    String boardId, {
    required String attachmentId,
  }) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    final r = await _ref.read(boardsApiProvider).registerBoardFile(
          boardId,
          attachmentId: attachmentId,
          participantId: pid,
          sessionKey: _sk,
        );
    _reloadFiles(boardId);
    return r;
  }

  /// 從檔案庫刪檔（本體一併刪除）。成功與 404（已不在庫裡）都重抓清單。
  Future<BoardFileDeleted?> deleteBoardFile(
    String boardId,
    String attachmentId,
  ) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    try {
      final r = await _ref.read(boardsApiProvider).deleteBoardFile(
            boardId,
            attachmentId,
            participantId: pid,
            sessionKey: _sk,
          );
      _reloadFiles(boardId);
      return r;
    } on ApiException catch (e) {
      if (e.code == 'board_file_not_found') _reloadFiles(boardId);
      rethrow;
    }
  }

  /// 改檔案庫裡一份檔的顯示名／備註／隱藏。只送有給的欄位。
  Future<BoardFileUpdated?> updateBoardFile(
    String boardId,
    String attachmentId, {
    String? displayName,
    String? note,
    bool? hidden,
  }) async {
    final pid = await _pid();
    if (pid == null && _sk == null) return null;
    final r = await _ref.read(boardsApiProvider).updateBoardFile(
          boardId,
          attachmentId,
          displayName: displayName,
          note: note,
          hidden: hidden,
          participantId: pid,
          sessionKey: _sk,
        );
    _reloadFiles(boardId);
    return r;
  }
}

/// 檔案庫清單的鍵：板 id，加上「從哪間房進來」（板軸為 null）。
///
/// 房軸讀檔案庫帶房內身分、板軸帶 session key，所以身分來源也是鍵的一部分。
typedef BoardFilesKey = ({String boardId, String? roomId});

/// 一塊板的檔案庫。**一律連隱藏的一起拿**，「顯示已隱藏」是前端的切換，
/// 切換時不必重打。
///
/// 板的水位前進時重抓（檔案庫沒有自己的通道，板有變動才會動它）。重抓期間
/// 舊清單留在 `.value` 上——畫面不要在重抓時整片換成轉圈圈。
///
/// 房軸用 [boardParticipantIdProvider]（封存房不能 join），不是
/// `BoardActions._pid()`。
final boardFilesProvider = FutureProvider.autoDispose
    .family<List<BoardFile>, BoardFilesKey>((ref, key) async {
  ref.watch(boardCacheProvider.select((m) => m[key.boardId]?.boardSeq ?? 0));
  final api = ref.watch(boardsApiProvider);
  final roomId = key.roomId;
  if (roomId != null) {
    final pid = await ref.watch(boardParticipantIdProvider(roomId).future);
    return api.boardFiles(key.boardId,
        includeHidden: true, participantId: pid);
  }
  return api.boardFiles(key.boardId,
      includeHidden: true, sessionKey: ref.watch(appConfigProvider).deviceKey);
});

final boardActionsProvider = Provider.family<BoardActions, String>(
    (ref, roomId) => BoardActions(ref, roomId));

/// 板軸的動作（Board Library / `/boards/:id`）。與 [boardActionsProvider]
/// 是同一個類別的兩種身分來源，不是兩套邏輯。
final boardActionsByIdProvider = Provider.family<BoardActions, String>(
    (ref, boardId) => BoardActions.forBoard(ref, boardId));

/// 這個房間有幾張孤兒 Task（持有者已經不在房裡）。
///
/// 拉成獨立 provider 是因為它要畫在**進 board 之前**看得到的地方：
/// 一張看起來有人在做、實際上沒有的卡，價值全在於有人注意到它。
final orphanedTaskCountProvider =
    Provider.autoDispose.family<int, String>((ref, roomId) {
  final snap = ref.watch(boardProvider(roomId)).value;
  if (snap == null) return 0;
  // 母體是「畫面上看得到的」那些。拿整張 tasks map 的話，被取消的週期底下
  // 那些卡會永遠計進來——app bar 寫著 N 孤兒，進板一張也找不到
  return snap.visibleTasks.where((t) => t.isOrphaned).length;
});

/// 我這把 session 上一世領走、還掛在那裡的 Task。
///
/// **不自動認回**——agent 重啟多半是上一輪出事了，自動把一份它已經完全沒有
/// 記憶的工作扛回身上，board 會顯示「有人在做」而實際上沒有。
final reclaimableTasksProvider =
    Provider.autoDispose.family<List<ReclaimableTask>, String>((ref, roomId) =>
        ref.watch(boardProvider(roomId)).value?.reclaimable ?? const []);

// ─────────────────────────────────────────────────────────────────
// Board Library（v2）
// ─────────────────────────────────────────────────────────────────

final boardsApiProvider = Provider((ref) => BoardsApi(ref.watch(dioProvider)));

/// Board Library 清單，分進行中（active）與已收尾（settled）。
///
/// ⚠️ **Hub 還沒有 `/api/boards` 之前這支會回 404**，畫面必須把它呈現成
/// 「這個功能還沒開」而不是一片空白——空清單與端點不存在看起來一模一樣，
/// 而那正是最難查的一種畫面。見 `boardLibraryUnavailable`。
/// ⚠️ 主持人模式切換時要重撈——清單的內容會從「我有份的板」變成「所有人
/// 的板」。dio 的 interceptor 是每次請求現讀開關的，但 **provider 不 watch
/// 就不會知道該重跑**（`roomListProvider` 那邊同一條，ROOMS 補了、BOARDS
/// 漏了）。漏掉的後果有兩層：清單不會多出東西（功能等於沒作用），而且沿用
/// 的舊回應 `host_view` 是 false ⇒ banner 亮起「伺服器沒有照做」，
/// **指著一個完全無辜的方向**（2026-09-05）。
/// [view] 是**分頁**：`active` / `settled`。
///
/// `active` 對應 Hub 的 `status`（板沒有封存狀態了）；`settled`（已收尾，
/// 有結局）是以 `outcome` 篩出來的。
final boardLibraryProvider =
    FutureProvider.autoDispose.family<BoardListResult, String>(
  (ref, view) async {
    ref.watch(hostViewProvider);
    final api = ref.watch(boardsApiProvider);
    final key = ref.watch(appConfigProvider).deviceKey;
    if (view != 'settled') {
      return api.list(status: view, sessionKey: key);
    }
    // ⚠️ 這裡的 client 端過濾**與「不要在 client 過濾已收尾的板」不衝突**，
    // 差別在於資料有沒有被送過來：
    //
    //   - 拿**預設清單**（Hub 已經濾掉收尾的）去篩 ⇒ 那一頁永遠是空的
    //   - 帶 `outcome=any` 拿到全部再挑 ⇒ 它們真的在手上
    //
    // 之所以要挑，是因為 Hub 只有 `any`（全部）沒有「只要有結局的」。
    // server 若之後出 `outcome=settled`，這三行就可以拿掉。
    final all = await api.list(status: '', outcome: 'any', sessionKey: key);
    return BoardListResult(
      boards: [
        for (final b in all.boards)
          if (b.isSettled) b,
      ],
      youAreHost: all.youAreHost,
      hostView: all.hostView,
    );
  },
);

/// 這個錯誤是不是「Hub 還沒實作 Board Library」而不是真的壞了。
///
/// 遷移期間兩種情況會同時存在於不同的 Hub，而使用者對它們該有的反應
/// 完全不同：前者是等，後者是修。
bool boardLibraryUnavailable(Object error) => error is NotFoundException;
