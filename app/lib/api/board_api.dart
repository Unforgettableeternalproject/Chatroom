import 'package:dio/dio.dart';

import '../models/board.dart';
import '../models/board_file.dart';
import '../models/board_contributions.dart';
import '../models/release.dart';
import '../models/stage_file.dart';
import 'api_client.dart';

/// [BoardApi.splitInbox] 的結果。
class SplitInboxResult {
  const SplitInboxResult({required this.objectiveId, this.newInboxObjectiveId});

  /// 拆出來的獨立週期。
  final String objectiveId;

  /// Hub 補開的新空白頁；沒補（拆的是歷史頁）為 null。
  final String? newInboxObjectiveId;
}

/// Board REST。契約見 Board 設計稿 §6。
///
/// 子資源路徑不帶 room_id（`/api/board/tasks/{id}`）是刻意的：id 是全域唯一
/// 的 uuid，room 從那一列自己查得到，讓 client 同時傳兩個只是給它一次傳錯的
/// 機會。既有的 `/api/messages/{id}/pin` 就是這個形狀。
class BoardApi {
  BoardApi(this._dio);

  final Dio _dio;

  /// 板軸的卡片操作要嘛帶房內身分、要嘛帶 session key。
  ///
  /// **兩條路都要在**：從聊天室進來的人手上有 participant_id，從 Board
  /// Library 進來的人沒有房，只有 session key。Hub 的 `_actor_from_headers`
  /// 優先讀 session_key、participant_id 當退路——所以這裡有什麼就帶什麼，
  /// 房軸照舊送 participant_id，語意不變。
  ///
  /// 少了 session key 那條的後果不是「某個動作失敗」，是**整塊板從 Library
  /// 進去只能看**——而那正是艾斯維爾指出的「Board 沒有綁房間就必定唯讀」。
  static Options _auth(String? participantId, String? sessionKey) => Options(
        headers: {
          'X-Participant-Id': ?participantId,
          'X-Session-Key': ?sessionKey,
        },
      );

  /// 讀 board。[afterBoardSeq] 為 0 時 Hub 回全量（`full: true`）。
  ///
  /// 回應含軟刪除的列（`deleted: true`）作為 tombstone，
  /// 交給 [BoardSnapshot.merge] 處理。
  Future<BoardDelta> fetch(
    String roomId, {
    int afterBoardSeq = 0,
    String? participantId,
  }) =>
      unwrap(() async {
        final res = await _dio.get<Map<String, dynamic>>(
          '/api/rooms/$roomId/board',
          queryParameters: {
            'after_board_seq': afterBoardSeq,
            // 🔴 **人類的畫面要看全量**（卡 442f3813）。
            //
            // Hub 的預設從 `659e9ff0` 起收窄成「只回進行中的週期」，那是為
            // **agent 讀板會爆量**修的（274,701 字元讀不動）。但 App 走同一
            // 支端點——於是人類打開板也只剩本週期，先前的全不見了，而畫面上
            // 沒有任何一句話說它們去哪了（艾斯維爾 09/07 實機發現）。
            //
            // ⚠️ 這是「為 A 修的預設值改到了 B」：兩個讀者共用一支端點，
            // 而其中一個沒有讀取上限問題。**UI 明確表態要全量**，agent 那側
            // 的收窄不動——不是把 Hub 的預設改回去
            'include_settled': true,
          },
          options: Options(headers: {
            'X-Participant-Id': ?participantId,
          }),
        );
        return BoardDelta.fromJson(res.data ?? const {});
      });

  Future<String> addObjective(
    String roomId, {
    String? participantId,
    String? sessionKey,
    required String title,
    String description = '',
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/rooms/$roomId/board/objectives',
          data: {'title': title, 'description': description},
          options: _auth(participantId, sessionKey),
        );
        return res.data!['id'] as String;
      });

  Future<String> addChecklist(
    String objectiveId, {
    String? participantId,
    String? sessionKey,
    required String title,
    String description = '',
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/board/objectives/$objectiveId/checklists',
          data: {'title': title, 'description': description},
          options: _auth(participantId, sessionKey),
        );
        return res.data!['id'] as String;
      });

  /// 記一件事，不指定掛在哪裡——Hub 會把「未分類」那兩層備妥再掛上去。
  ///
  /// **`sourceSeq` 是這條路徑存在的理由**：一張卡最後總會變成一句沒有上下文
  /// 的話，而決定它的討論還在聊天室裡。從一則訊息長出一張卡時，那個 seq 是
  /// 回去的路——board UI 上建的卡拿不到它，因為那裡沒有「來源訊息」這個東西。
  Future<String> addLooseTask(
    String roomId, {
    String? participantId,
    String? sessionKey,
    required String title,
    String description = '',
    String priority = 'normal',
    int? sourceSeq,
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/rooms/$roomId/board/tasks',
          data: {
            'title': title,
            'description': description,
            'priority': priority,
            'source_seq': ?sourceSeq,
          },
          options: _auth(participantId, sessionKey),
        );
        return res.data!['id'] as String;
      });

  Future<String> addTask(
    String checklistId, {
    String? participantId,
    String? sessionKey,
    required String title,
    String description = '',
    String priority = 'normal',
    int? sourceSeq,
    String? assigneeParticipantId,
    List<String>? dependsOn,
    List<String>? affects,
    void Function(List<DependencyChange> changes)? onDependencyChanges,
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/board/checklists/$checklistId/tasks',
          data: {
            'title': title,
            'description': description,
            'priority': priority,
            'source_seq': ?sourceSeq,
            'assignee_participant_id': ?assigneeParticipantId,
            // 不送＝不動；空清單＝清空。建立時沒設定就整個欄位不送
            'depends_on': ?dependsOn,
            'affects': ?affects,
          },
          options: _auth(participantId, sessionKey),
        );
        onDependencyChanges
            ?.call(DependencyChange.listFrom(res.data?['dependency_changes']));
        return res.data!['id'] as String;
      });

  /// 改欄位。**改不到 `status`**——狀態轉移一律走 [setTaskStatus]。
  ///
  /// Hub 的 PATCH model 是 `extra="forbid"`，多塞 `status` 會回 422 而不是
  /// 安靜忽略（那正是它該有的行為：一個欄位兩條寫入路徑，遲早有一條漏掉
  /// 守門檢查）。
  ///
  /// `dependsOn`／`affects` 是整份覆寫：null＝不動，空清單＝清空。回傳這次寫入
  /// 造成的依賴連動（`dependency_changes`），沒有就是空清單。
  Future<List<DependencyChange>> updateTask(
    String taskId, {
    String? participantId,
    String? sessionKey,
    String? title,
    String? description,
    String? priority,
    String? assigneeParticipantId,
    List<String>? dependsOn,
    List<String>? affects,
  }) =>
      unwrap(() async {
        final res = await _dio.patch<Map<String, dynamic>>(
          '/api/board/tasks/$taskId',
          data: {
            'title': ?title,
            'description': ?description,
            'priority': ?priority,
            'assignee_participant_id': ?assigneeParticipantId,
            'depends_on': ?dependsOn,
            'affects': ?affects,
          },
          options: _auth(participantId, sessionKey),
        );
        return DependencyChange.listFrom(res.data?['dependency_changes']);
      });

  /// 改一個**週期**的標題／敘述（09/08 卡 32f26b75）。
  ///
  /// 端點與守門在 Hub 早就有（`_board_patch` + `_board_can_edit`，`2f0a06a`
  /// 收緊到 owner／supervisor／建立者）——缺的一直只有 App 這一側。沒資格時
  /// 回 403 `not_board_editor`。
  ///
  /// ⚠️ **null 與空字串是兩件事**：null＝沒動它（Hub 跳過），空字串＝清空。
  /// 把「沒改」送成空字串的話，只改標題的人會發現敘述不見了。
  Future<void> updateObjective(
    String objectiveId, {
    String? participantId,
    String? sessionKey,
    String? title,
    String? description,
  }) =>
      unwrap(() async {
        await _dio.patch<Map<String, dynamic>>(
          '/api/board/objectives/$objectiveId',
          data: {'title': ?title, 'description': ?description},
          options: _auth(participantId, sessionKey),
        );
      });

  /// 把「未分類」的一頁拆成獨立週期（`POST /api/board/objectives/{id}/split_inbox`）。
  ///
  /// 目前頁或歷史頁都可以拆。拆的是使用中頁時 Hub 會補一張新的空白頁，
  /// 回應帶 `new_inbox_objective`。會被退回的 code：`not_inbox_page`、
  /// `inbox_title_reserved`、`title_required`。
  Future<SplitInboxResult> splitInbox(
    String objectiveId, {
    String? participantId,
    String? sessionKey,
    required String title,
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/board/objectives/$objectiveId/split_inbox',
          data: {'title': title},
          options: _auth(participantId, sessionKey),
        );
        final data = res.data ?? const <String, dynamic>{};
        final fresh = data['new_inbox_objective'];
        return SplitInboxResult(
          objectiveId: (data['id'] as String?) ?? objectiveId,
          newInboxObjectiveId: fresh is Map ? fresh['id'] as String? : null,
        );
      });

  /// 改一個**階段**的標題／敘述。與 [updateObjective] 同一組規則。
  Future<void> updateChecklist(
    String checklistId, {
    String? participantId,
    String? sessionKey,
    String? title,
    String? description,
  }) =>
      unwrap(() async {
        await _dio.patch<Map<String, dynamic>>(
          '/api/board/checklists/$checklistId',
          data: {'title': ?title, 'description': ?description},
          options: _auth(participantId, sessionKey),
        );
      });

  /// 推 Task 的狀態（todo / in_progress / blocked / done / cancelled）。
  ///
  /// 轉移不合法時 Hub 回 409 `invalid_transition`，並在
  /// [ConflictException.allowed] 裡告訴你從現在這個狀態還能去哪——
  /// **拿它畫按鈕，不要在 App 這側複製一份轉移表**：那份副本會與 Hub 各自
  /// 演化，而畫面上多一顆按不動的按鈕不會有任何地方報錯。
  ///
  /// 回傳這次狀態變更造成的依賴連動（`dependency_changes`）。
  Future<List<DependencyChange>> setTaskStatus(
    String taskId, {
    String? participantId,
    String? sessionKey,
    required String status,
    String movedTo = '',
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/board/tasks/$taskId/status',
          // 去向只在 `moved` 時有意義，而且 Hub 那側是**選填**：空字串等於
          // 「搬走了但還沒說去哪」，那是它認得的中間狀態。所以空的時候
          // 整個欄位不送——送一個空字串與不送同義，但少送就少一個
          // 「這裡到底有沒有設定過」的問題
          data: {
            'status': status,
            if (status == 'moved' && movedTo.isNotEmpty) 'moved_to': movedTo,
          },
          options: _auth(participantId, sessionKey),
        );
        return DependencyChange.listFrom(res.data?['dependency_changes']);
      });

  /// 推 Checklist 的狀態（open / done / cancelled）。
  Future<void> setChecklistStatus(
    String checklistId, {
    String? participantId,
    String? sessionKey,
    required String status,
  }) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/board/checklists/$checklistId/status',
          data: {'status': status},
          options: _auth(participantId, sessionKey),
        );
      });

  /// 把階段搬到另一個週期（`POST /api/board/checklists/{id}/move`）。
  ///
  /// 會被退回的 code（409）：`checklist_has_active_run`、
  /// `checklist_uncategorised_immovable`、`objective_closed`、
  /// `move_same_objective`、`move_cross_board`。
  Future<void> moveChecklist(
    String checklistId, {
    String? participantId,
    String? sessionKey,
    required String objectiveId,
  }) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/board/checklists/$checklistId/move',
          data: {'objective_id': objectiveId},
          options: _auth(participantId, sessionKey),
        );
      });

  /// 認領一張 Task。
  ///
  /// ⚠️ **會失敗，而且失敗是正常結果**——Hub 端是條件式 UPDATE（CAS），
  /// 併發時只有一個人會成功，其餘拿到 409 `task_already_claimed`。
  /// 呼叫端要處理 [ApiException]，不要當成錯誤畫面。
  ///
  /// 回應的 `reclaimed` 為 true 表示這張是**自己上一世**領走的。
  Future<BoardClaimResult> claim(
    String taskId, {
    String? participantId,
    String? sessionKey,
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/board/tasks/$taskId/claim',
          options: _auth(participantId, sessionKey),
        );
        return BoardClaimResult(
          reclaimed: (res.data?['reclaimed'] as bool?) ?? false,
        );
      });

  Future<void> release(String taskId, {String? participantId, String? sessionKey}) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/board/tasks/$taskId/release',
          options: _auth(participantId, sessionKey),
        );
      });

  /// 完成 ＝ 推到 `done`，不是另一條路徑。Hub 那側也是同一個端點——
  /// 「完成」在使用者眼裡就是改狀態，多一條路只是多一個會漏掉守門的地方。
  Future<void> completeTask(String taskId,
          {String? participantId, String? sessionKey}) =>
      setTaskStatus(taskId,
          participantId: participantId,
          sessionKey: sessionKey,
          status: 'done');

  Future<void> completeChecklist(String checklistId,
          {String? participantId, String? sessionKey}) =>
      setChecklistStatus(checklistId,
          participantId: participantId,
          sessionKey: sessionKey,
          status: 'done');

  /// Objective 的三段：送審 → 確認 → 完成。
  ///
  /// [verify] 只有人類成員能呼叫（Hub 回 403 `human_only`）——「確認無誤」
  /// 在這個專案的實際意義是跑測試、看畫面、判斷有沒有踩到坑。
  Future<void> reviewObjective(String objectiveId,
          {String? participantId, String? sessionKey}) =>
      _objectiveAction(objectiveId, 'review', participantId, sessionKey);

  /// [release] 非 null 時：先 verify，成功後同一筆請求裡建立 release run。
  /// 任一道閘沒過就整筆 4xx，**週期不會被 verify**——兩件事要嘛一起成立，
  /// 要嘛都不發生，不然人會看到一個已確認卻沒上板的週期而不知道缺了哪一步。
  Future<void> verifyObjective(String objectiveId,
          {String? participantId,
          String? sessionKey,
          ReleaseRequest? release}) =>
      _objectiveAction(objectiveId, 'verify', participantId, sessionKey,
          data: release == null ? null : {'release': release.toJson()});

  /// 這個週期能不能上板、有哪些候選 repo。
  ///
  /// **按下確認之前先問一次**：候選是「本週期 commit 過的 repo」，那份清單
  /// 只有 Hub 算得出來；穩定分支則來自線上執行器回報的 dashboard。
  Future<ReleaseCandidates> releaseCandidates(String objectiveId,
          {String? participantId, String? sessionKey}) =>
      unwrap(() async {
        final res = await _dio.get<Map<String, dynamic>>(
          '/api/board/objectives/$objectiveId/release/candidates',
          options: _auth(participantId, sessionKey),
        );
        return ReleaseCandidates.fromJson(res.data ?? const {});
      });

  /// 已經 verify 過的週期補一次上板（不再動狀態）。
  Future<void> createRelease(String objectiveId,
          {String? participantId,
          String? sessionKey,
          required ReleaseRequest release}) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/board/objectives/$objectiveId/release',
          data: release.toJson(),
          options: _auth(participantId, sessionKey),
        );
      });

  /// 挑選上板的出口一：把階段標成「不上板」（`POST .../release-skip`）。
  /// 週期要已上過板、階段要是 `pending`；[reason] 必填（至多 500 字）。
  Future<void> skipReleaseStage(String checklistId,
          {String? participantId,
          String? sessionKey,
          required String reason}) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/board/checklists/$checklistId/release-skip',
          data: {'reason': reason},
          options: _auth(participantId, sessionKey),
        );
      });

  /// 取消「不上板」標記，階段回到 `pending`。
  Future<void> unskipReleaseStage(String checklistId,
          {String? participantId, String? sessionKey}) =>
      unwrap(() async {
        await _dio.delete<Map<String, dynamic>>(
          '/api/board/checklists/$checklistId/release-skip',
          options: _auth(participantId, sessionKey),
        );
      });

  /// 挑選上板的出口二：把階段整個延到同一塊板另一個進行中的週期
  /// （`POST .../release-defer`）。
  Future<void> deferReleaseStage(String checklistId,
          {String? participantId,
          String? sessionKey,
          required String objectiveId}) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/board/checklists/$checklistId/release-defer',
          data: {'objective_id': objectiveId},
          options: _auth(participantId, sessionKey),
        );
      });

  Future<void> completeObjective(String objectiveId,
          {String? participantId, String? sessionKey}) =>
      _objectiveAction(objectiveId, 'complete', participantId, sessionKey);

  Future<void> reopenObjective(String objectiveId,
          {String? participantId, String? sessionKey}) =>
      _objectiveAction(objectiveId, 'reopen', participantId, sessionKey);

  Future<void> cancelObjective(String objectiveId,
          {String? participantId, String? sessionKey}) =>
      _objectiveAction(objectiveId, 'cancel', participantId, sessionKey);

  Future<void> _objectiveAction(
    String id,
    String action,
    String? pid,
    String? sessionKey, {
    Map<String, dynamic>? data,
  }) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/board/objectives/$id/$action',
          data: data,
          options: _auth(pid, sessionKey),
        );
      });

  Future<void> deleteTask(String taskId, {String? participantId, String? sessionKey}) =>
      unwrap(() async {
        await _dio.delete<Map<String, dynamic>>(
          '/api/board/tasks/$taskId',
          options: _auth(participantId, sessionKey),
        );
      });

  Future<void> deleteChecklist(String id, {String? participantId, String? sessionKey}) =>
      unwrap(() async {
        await _dio.delete<Map<String, dynamic>>(
          '/api/board/checklists/$id',
          options: _auth(participantId, sessionKey),
        );
      });

  Future<void> deleteObjective(String id, {String? participantId, String? sessionKey}) =>
      unwrap(() async {
        await _dio.delete<Map<String, dynamic>>(
          '/api/board/objectives/$id',
          options: _auth(participantId, sessionKey),
        );
      });

  /// 設定或取消**這間房**的 supervisor。限房間管理者。
  ///
  /// 指的是誰用 `targetParticipantId` 講——**不是 session_key**。那個值
  /// Hub 刻意不外流（隱私），所以 UI 手上從來就沒有它：端點只收 session_key
  /// 的那段期間，這支方法沒有任何呼叫端，指派選單也就做不出來，而症狀是
  /// 「介面上沒有指派入口」，看起來像忘了做（艾斯維爾 2026-09-03）。
  ///
  /// 傳 null／空字串＝取消指派。
  Future<void> setSupervisor(
    String roomId, {
    String? participantId,
    String? sessionKey,
    String? targetParticipantId,
  }) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/rooms/$roomId/board/supervisor',
          data: {
            'session_key': '',
            'participant_id': targetParticipantId ?? '',
          },
          options: _auth(participantId, sessionKey),
        );
      });

  /// 請這個人接手這張卡（N-4）。
  ///
  /// 🔴 **同一支端點兩種結果**：管理員（Hub 主持人／板 owner／卡所在房的
  /// 建立者）直接寫上去，其他人生出一筆待對方回應的請求。
  ///
  /// ⚠️ **不要在呼叫前自己判斷「我算不算管理員」再挑端點。** 那個判準在
  /// server，複製到 client 就是第二份會漂移的真相——而漂移的那一半沒有人
  /// 在看。按下去，看 [TaskAssignOutcome.assigned] 說發生了什麼
  /// （@開發Novia (Hub) 2026-09-04）。
  Future<TaskAssignOutcome> assignTask(
    String taskId, {
    String? participantId,
    String? sessionKey,
    /// 空字串 ＝ **取消指派**（照 `BoardSupervisorSet` 的既有慣例：
    /// 空是「卸任」，不是「這個欄位沒填」）。
    ///
    /// ⚠️ 取消是**管理動作**——一般人按下去會 403 `not_assign_admin`。
    /// 讓任何人都清得掉的話，指派等於沒有效力
    /// （@開發Novia (Hub) 2026-09-04）。
    required String targetParticipantId,
    String note = '',
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/board/tasks/$taskId/assign',
          data: {
            'target_participant_id': targetParticipantId,
            'target_session_key': '',
            'note': note,
          },
          options: _auth(participantId, sessionKey),
        );
        final d = res.data ?? const {};
        final req = d['request'] as Map<String, dynamic>?;
        return TaskAssignOutcome(
          assigned: (d['assigned'] as bool?) ?? false,
          cleared: (d['cleared'] as bool?) ?? false,
          alreadyPending: (d['already_pending'] as bool?) ?? false,
          request: req == null ? null : TaskRequest.fromJson(req),
        );
      });

  /// 回答一筆請求。**只有被指名的人答得動**——少了那道門，「需要對方
  /// 同意」等於沒有。
  Future<void> resolveTaskRequest(
    String requestId, {
    String? participantId,
    String? sessionKey,
    required bool accept,
  }) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/board/task-requests/$requestId/resolve',
          data: {'accept': accept},
          options: _auth(participantId, sessionKey),
        );
      });
}

/// 按下「請他接手」之後**實際發生了什麼**。
///
/// 兩種結果不是錯誤與成功，是兩條都正常的路：直接指派了，或送出了一筆
/// 商量。畫面要說得出是哪一種——說錯的話，提議者會以為事情已經定了。
class TaskAssignOutcome {
  const TaskAssignOutcome({
    this.assigned = false,
    this.cleared = false,
    this.alreadyPending = false,
    this.request,
  });

  /// 直接寫到卡上了（提出者是管理員）。
  final bool assigned;

  /// 取消掉了。**`assigned` 也是 false，但那是兩件相反的事**——
  /// 只看 `assigned` 的話，取消成功會被畫成「送出了一筆請求」。
  final bool cleared;

  /// 這筆請求**早就存在**。不是失敗——同一張卡對同一個人重按，
  /// Hub 回原本那筆而不是再生一筆。
  final bool alreadyPending;

  /// 生出來（或早就存在）的那筆請求。[assigned] 為真時是 null。
  final TaskRequest? request;
}

class BoardClaimResult {
  const BoardClaimResult({this.reclaimed = false});

  /// 這張卡是同一把 session_key 上一世領走的。UI 要講出來——agent 或人
  /// 才知道該先去讀那張卡的描述，而不是從頭開始。
  final bool reclaimed;
}

/// Board Library（v2）。
///
/// 與 [BoardApi] 分開是因為它們的**軸不一樣**：BoardApi 目前以 room 為入口
/// （v2 換軸後會改成 board_id），這支從一開始就只認 board_id，沒有 room 的
/// 概念——Board Library 裡沒有 room participant 可言，Hub 直接從已認證的
/// session 解析 actor_key（`BOARD_DESIGN.md` §8）。
class BoardsApi {
  BoardsApi(this._dio);

  final Dio _dio;

  /// 在板上直接開一個週期。**板軸的建立入口**，權限看 `board_member`。
  ///
  /// 房軸那支（`/api/rooms/{rid}/board/objectives`）需要房內身分，所以從
  /// Board Library 進來的人用不了它。少了這條，Library 上開的新板要先掛
  /// 一間房才長得出第一條週期——而「先建板、之後再決定掛去哪」正是 v2
  /// 的正常路徑。
  Future<String> addObjective(
    String boardId, {
    required String sessionKey,
    required String title,
    String description = '',
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/boards/$boardId/objectives',
          data: {'title': title, 'description': description},
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        return (res.data?['id'] as String?) ?? '';
      });

  /// 永久刪除這塊板。**不可復原**，限板 owner。
  ///
  /// 只有已收尾（有結局）的板刪得掉；未收尾時 Hub 回 409 `board_not_settled`。
  Future<void> delete(String boardId, {required String sessionKey}) =>
      unwrap(() => _dio.delete(
            '/api/boards/$boardId',
            options: Options(headers: {'X-Session-Key': sessionKey}),
          ));

  /// 宣告這塊板的結局：`completed` / `abandoned`，或空字串把它重新打開。
  ///
  /// **一支端點三個轉換**（Hub 刻意不拆成三支：一個欄位多條寫入路徑，遲早
  /// 有一條漏掉檢查，而漏掉的那條不會報錯）。
  ///
  /// 🚨 **限人類 owner**（403 `human_only`），照 Objective `verified` 那道閘
  /// 的同一個理由：判斷「這件事真的做完了嗎」的實際意義是跑測試、看畫面、
  /// 確認沒踩到坑。App 的操作者本來就是人，所以 UI 只要對 owner 畫；那個
  /// 403 是兜底，不是 UI 的判準。
  ///
  /// **可逆**——不可逆的只有刪除。重新打開一樣留事件，否則板上會出現
  /// 「它什麼時候又活過來的」這種查不到的問題。
  Future<String> setOutcome(
    String boardId, {
    required String sessionKey,
    required String outcome,
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/boards/$boardId/outcome',
          data: {'outcome': outcome},
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        return (res.data?['outcome'] as String?) ?? outcome;
      });

  /// 幫這塊板註冊自訂的想法板標籤。
  ///
  /// **註冊與「自由輸入」是兩件事**：註冊是一次明確的動作，之後段落仍然
  /// 從選單挑。選單內容變成「預設 ∪ 這塊板自訂的」，不是一個空白輸入框
  /// ——不然 bug／Bug／BUG／錯誤 會一起長出來，而那不會報錯，只會讓分堆
  /// 慢慢失效。
  Future<BoardTagsResult> addTags(
    String boardId, {
    required String sessionKey,
    required List<String> tags,
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/boards/$boardId/tags',
          data: {'tags': tags},
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        return BoardTagsResult.fromJson(res.data ?? const {});
      });

  /// 撤掉一個板自訂標籤。**預設集合刪不掉**（422 `tag_is_default`）。
  ///
  /// 🔴 還有段落在用時 Hub 回 409 `tag_in_use`，並附上 `block_ids` 與
  /// `pad_ids`。那兩份清單是這個做法的重點：擋下來而已是把問題換個地方
  /// 放，**擋下來並指得出是哪幾則**才給得出出口——否則標籤用過一次就
  /// 永久鎖死。呼叫端要把它們畫出來。
  Future<BoardTagsResult> removeTag(
    String boardId,
    String tag, {
    required String sessionKey,
  }) =>
      unwrap(() async {
        final res = await _dio.delete<Map<String, dynamic>>(
          '/api/boards/$boardId/tags/${Uri.encodeComponent(tag)}',
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        return BoardTagsResult.fromJson(res.data ?? const {});
      });

  /// Board Library 清單。
  ///
  /// [status] 為 `active` / `archived`。**Board 的封存與 room 的封存是兩件
  /// 事**：封存的房裡照樣可以寫它掛著的 Board，反過來也一樣。
  ///
  /// ⚠️ [sessionKey] 走 **`X-Session-Key` header，不是 query**。
  /// `/api/rooms` 收的是 query（`?session_key=`），照那邊複製過來會拿 400
  /// `session_key_required`，而那句話讀起來像身分壞了，其實只是放錯位置。
  /// Board Library 沒有 room participant，Hub 直接從這把 key 解析 actor_key。
  /// [outcome] 空字串＝照 Hub 的預設**只看未收尾的板**；`any` 撈全部；
  /// `completed` / `abandoned` 只看那一種。
  ///
  /// ⚠️ **不要在 client 端過濾已收尾的板**：Hub 預設就沒把它們送過來，
  /// 篩一份沒有它們的清單篩不出它們——「已收尾」那一頁會永遠是空的。
  Future<BoardListResult> list({
    required String sessionKey,
    String status = 'active',
    String outcome = '',
  }) =>
      unwrap(() async {
        final res = await _dio.get<Map<String, dynamic>>(
          '/api/boards',
          queryParameters: {
            'status': status,
            if (outcome.isNotEmpty) 'outcome': outcome,
          },
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        final items = (res.data?['boards'] as List?) ?? const [];
        return BoardListResult(
          boards: items
              .map((e) => BoardSummary.fromJson(e as Map<String, dynamic>))
              .toList(),
          youAreHost: (res.data?['you_are_host'] as bool?) ?? false,
          hostView: (res.data?['host_view'] as bool?) ?? false,
        );
      });

  /// 以 board_id 讀 delta。v2 的權威路徑。
  Future<BoardDelta> fetch(
    String boardId, {
    required String sessionKey,
    int afterBoardSeq = 0,
  }) =>
      unwrap(() async {
        final res = await _dio.get<Map<String, dynamic>>(
          '/api/boards/$boardId',
          // 同房軸那支：人類的畫面要全量（442f3813）。**兩條軸都要帶**——
          // 只補一條的話，從聊天室進去看得到歷史、從 BOARDS 分頁進去看不到，
          // 而那種不一致比兩邊都缺更難查
          queryParameters: {
            'after_board_seq': afterBoardSeq,
            'include_settled': true,
          },
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        return BoardDelta.fromJson(res.data ?? const {});
      });

  /// 建 Board。帶 [originRoomId] 時該房自動掛接，建立者成為 owner。
  Future<String> create({
    required String name,
    required String sessionKey,
    String? originRoomId,
    String visibility = 'public',
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/boards',
          data: {
            'name': name,
            'origin_room_id': ?originRoomId,
            'visibility': visibility,
          },
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        return (res.data?['id'] as String?) ?? '';
      });

  /// 把一間房掛上這塊 Board。
  /// [importMembers] 把該房**當下的** active participants 加為 board editor。
  ///
  /// 「當下的」是這個設計的重點：之後才加入那間房的人**不會**自動拿到權限。
  /// 房間成員資格若能持續推導出板的寫入權，掛接一塊板就等於把它的寫入權
  /// 發給那間房未來的所有人，而那不是掛接的人做過的決定。
  ///
  /// 不覆寫既有成員的角色（已經是 owner 的不會被降成 editor）。
  /// 掛接。回傳「已經掛著了嗎」與「匯入了誰」。
  ///
  /// ⚠️ `import_members` 是 **query**，不是 body。Hub 那端的簽名是
  /// `import_members: bool = False`（FastAPI 的原始型別預設收 query），
  /// 塞進 body 的話它讀到的永遠是預設值 `false`——**不會報錯**，
  /// 只是那個核取方塊靜靜地沒有任何效果（2026-09-02）。
  Future<AttachOutcome> attachRoom(
    String boardId,
    String roomId, {
    required String sessionKey,
    bool importMembers = false,
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/boards/$boardId/rooms/$roomId',
          queryParameters: {'import_members': importMembers},
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        return AttachOutcome.fromJson(res.data ?? const {});
      });

  /// 解除掛接。**不刪 Board 的任何資料**——重新掛接看得到原狀態。
  Future<void> detachRoom(
    String boardId,
    String roomId, {
    required String sessionKey,
  }) =>
      unwrap(() async {
        await _dio.delete<Map<String, dynamic>>(
          '/api/boards/$boardId/rooms/$roomId',
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
      });

  /// 批次排序。
  ///
  /// **整批送、整批套用**：Hub 那端有一張卡不屬於這塊板就整批退回 404，
  /// 不會套用一半。部分成功會讓 client 拿到一個它無法解讀的順序——排序
  /// 本來就是整批語意，不是 N 次獨立更新。
  ///
  /// [ids] 是**排好之後的完整順序**，index 就是 order_index。
  Future<void> reorder(
    String boardId, {
    required String sessionKey,
    required String kind,
    required List<String> ids,
  }) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/boards/$boardId/reorder',
          data: {
            'kind': kind,
            'items': [
              for (var i = 0; i < ids.length; i++)
                {'id': ids[i], 'order_index': i},
            ],
          },
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
      });

  // 【2026-09-05 移除】`setSupervisor`（board-scoped）連同
  // `POST /api/boards/{bid}/supervisor` 一起退場（server `3a5979b`）：
  // Supervisor 一律 per-room，指派走 `BoardApi.setSupervisor`（房軸那支）。
  //
  // ⚠️ 它 docstring 裡那條「display_name／actor_kind 一定要送，Hub 當快照
  // 存不會反查」**在房軸那支仍然成立**——Supervisor 可以不是板成員、也不在
  // 任何掛接房裡，不送就沒有任何地方查得回他的名字。

  /// 送一則判斷或建議。
  ///
  /// 回傳 `delivered`：目標**不在任何掛接房**時是 false。
  /// ⚠️ **這個值一定要讓送出的人看到。** 假裝送到了，他會以為對方已經知道
  /// 了——而那是他接下來所有判斷的前提。
  /// ⚠️ 欄位名是 `target_actor_key` / `text`，**不是** `to_actor_key` /
  /// `content`（後者是 delta 回來時的名字）。送出與讀回用的不是同一組名字，
  /// 這點實測過——猜的話拿 422，而 422 的訊息會說「這些欄位不被允許」，
  /// 讀起來像是自己送錯了東西。
  ///
  /// ⚠️ [targetActorKey] **不可以是空的**：Hub 的 `min_length=1`，空字串與
  /// 不帶都是 422。delta 那側雖然有「空 = 對整塊板講」的語意，但送出這側
  /// 目前**沒有廣播**——呼叫端必須指定收件者。
  Future<bool> sendDirective(
    String boardId, {
    required String sessionKey,
    required String text,
    String? targetActorKey,
    String? itemId,
    String? itemKind,
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/boards/$boardId/directives',
          data: {
            'text': text,
            'target_actor_key': targetActorKey ?? '',
            'item_id': ?itemId,
            'item_kind': ?itemKind,
          },
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        return (res.data?['delivered'] as bool?) ?? false;
      });

  /// 對一張任務卡的相關人發通知（`POST /directives`，`item_kind=task`）。
  ///
  /// [targetActorKey] 空＝該卡的追蹤者∪認領者∪被指派者（Hub 排除送出者自己）。
  /// 回傳實際進收件匣的人數；403 `not_board_supervisor`、404 任務不在板上、
  /// 409 `room_archived`、422 內容為空由呼叫端依 code 翻成文案。
  Future<int> notifyTask(
    String boardId, {
    required String sessionKey,
    required String taskId,
    required String text,
    String targetActorKey = '',
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/boards/$boardId/directives',
          data: {
            'text': text,
            'item_kind': 'task',
            'item_id': taskId,
            'target_actor_key': targetActorKey,
          },
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        return ((res.data?['notified_inbox'] as List?) ?? const []).length;
      });

  /// 改板的名字（c271c7ff，決策 2026-09-07 定契約）。權限是**板 owner**。
  ///
  /// 回傳更新後的名字——呼叫端拿它當事實，不要拿自己送出去的那份，
  /// 兩者在 Hub 做了正規化（trim、長度截斷）之後就不是同一個字串了。
  Future<String> rename(
    String boardId, {
    required String sessionKey,
    required String name,
  }) =>
      unwrap(() async {
        final res = await _dio.patch<Map<String, dynamic>>(
          '/api/boards/$boardId',
          data: {'name': name.trim()},
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        // 🔴 回應是扁平的 `{ok, board_id, board_seq, name, changed}`，
        // 不是包一層 `board`——同 rooms 那支，這是我先寫 App 半邊時猜錯的
        // 形狀。⚠️ 沒有實際變更時（`changed: []`）Hub **不回 name**，
        // 那時退回送出的值才是對的
        return (res.data?['name'] as String?) ?? name.trim();
      });

  /// 改板的名稱與描述（任務板設定頁）。權限是**板 owner**，只送有變的欄位。
  ///
  /// 週期凍結管不到這裡：它改的是板本身，
  /// 不是任何一個週期底下的東西。
  Future<void> updateSettings(
    String boardId, {
    required String sessionKey,
    String? name,
    String? description,
    int? digestIntervalSec,
    bool resetDigestInterval = false,
    bool? fileCleanupEnabled,
    int? fileCleanupKeepCycles,
  }) =>
      unwrap(() async {
        await _dio.patch<Map<String, dynamic>>(
          '/api/boards/$boardId',
          data: {
            'name': ?name?.trim(),
            'description': ?description,
            // 秒數；resetDigestInterval 明確送 null＝改回 Hub 預設
            'digest_interval_sec': ?digestIntervalSec,
            if (resetDigestInterval) 'digest_interval_sec': null,
            'file_cleanup_enabled': ?fileCleanupEnabled,
            'file_cleanup_keep_cycles': ?fileCleanupKeepCycles,
          },
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
      });

  /// 設定頁的資料：板的名稱／描述／我的角色，加上貢獻紀錄與每人統計。
  /// 板成員才讀得到（403 `not_board_member`）。
  Future<BoardContributions> contributions(
    String boardId, {
    required String sessionKey,
    int limit = 50,
    int offset = 0,
  }) =>
      unwrap(() async {
        final res = await _dio.get<Map<String, dynamic>>(
          '/api/boards/$boardId/contributions',
          queryParameters: {'limit': limit, 'offset': offset},
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        return BoardContributions.fromJson(res.data ?? const {});
      });

  /// 把 owner 交給別人。**限現任 owner。**
  ///
  /// owner 是這塊板唯一不靠掛接關係的權限來源（`_board_role` 開頭就認它），
  /// 所以它是「這塊板還有沒有人管得動」的最後一道保險——交接要能做，
  /// 否則換一份工作、換一個 session 就把板鎖死了。
  Future<void> transferOwner(
    String boardId, {
    required String sessionKey,
    required String targetActorKey,
  }) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/boards/$boardId/owner',
          data: {'target_actor_key': targetActorKey},
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
      });

  /// 一個階段上的素材。
  ///
  /// **板讀回來時 checklist 已經帶著 `files`**（契約 §Hub 端點），所以這條
  /// 路只在需要單獨重讀一個階段時用——例如剛掛完一份、還不想為它重拉整塊板。
  ///
  /// 身分兩條都收：從聊天室進來的人手上是 participant_id，從 Board Library
  /// 進來的人只有 session key。Hub 的 `_actor_from_headers` 優先讀後者。
  Future<List<StageFile>> stageFiles(
    String boardId,
    String checklistId, {
    String? participantId,
    String? sessionKey,
  }) =>
      unwrap(() async {
        final res = await _dio.get<Map<String, dynamic>>(
          '/api/boards/$boardId/checklists/$checklistId/files',
          options: _actor(participantId, sessionKey),
        );
        return StageFile.listFrom(res.data?['files']);
      });

  /// 把一份已經上傳好的附件掛到階段上。
  ///
  /// [attachmentId] 來自既有的上傳端點（`POST /api/rooms/{rid}/attachments`）
  /// ——**這裡不上傳檔案**，上傳與掛接是兩次請求，中間那段時間附件已經在
  /// 房裡但還不屬於任何階段。
  ///
  /// ⚠️ 同一份附件重複掛同一個階段時 Hub 回 **409 `stage_file_exists`**。
  /// 那不是錯誤，是「它已經在上面了」——呼叫端要照這個意思講。
  Future<StageFile> addStageFile(
    String boardId,
    String checklistId, {
    required String attachmentId,
    String note = '',
    String? participantId,
    String? sessionKey,
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/boards/$boardId/checklists/$checklistId/files',
          data: {'attachment_id': attachmentId, 'note': note},
          options: _actor(participantId, sessionKey),
        );
        final file = res.data?['file'];
        return file is Map<String, dynamic>
            ? StageFile.fromJson(file)
            : StageFile(
                id: '',
                checklistId: checklistId,
                attachmentId: attachmentId,
                filename: '檔案',
                note: note,
              );
      });

  /// 改一份已掛素材的備註。
  ///
  /// [fileId] 是掛接關係的 id（`StageFile.id`），不是 attachment_id——同一份
  /// 附件可以掛在好幾個階段上，改錯一個會動到別的階段那一列。
  /// 沒資格修改時 Hub 回 403（掛的人本人、人類成員或主持人才行）。
  Future<StageFile?> updateStageFileNote(
    String boardId,
    String checklistId,
    String fileId, {
    required String note,
    String? participantId,
    String? sessionKey,
  }) =>
      unwrap(() async {
        final res = await _dio.patch<Map<String, dynamic>>(
          '/api/boards/$boardId/checklists/$checklistId/files/$fileId',
          data: {'note': note},
          options: _actor(participantId, sessionKey),
        );
        final file = res.data?['file'];
        return file is Map<String, dynamic> ? StageFile.fromJson(file) : null;
      });

  /// 卸除一份素材。**附件本身不會被刪**——它仍在房裡，只是不再屬於這個階段。
  ///
  /// [fileId] 是掛接關係的 id（`StageFile.id`），不是 attachment_id。
  /// 沒資格卸除時 Hub 回 403（掛的人本人、人類成員或主持人才行）。
  Future<void> removeStageFile(
    String boardId,
    String checklistId,
    String fileId, {
    String? participantId,
    String? sessionKey,
  }) =>
      unwrap(() async {
        await _dio.delete<Map<String, dynamic>>(
          '/api/boards/$boardId/checklists/$checklistId/files/$fileId',
          options: _actor(participantId, sessionKey),
        );
      });

  /// 這塊板的檔案庫（用過的檔）。依 `last_used_at` 新到舊。
  ///
  /// [includeHidden] 為 true 時連隱藏的也回；預設不含。身分兩條都收，
  /// 規則同 [stageFiles]。
  Future<List<BoardFile>> boardFiles(
    String boardId, {
    bool includeHidden = false,
    String? participantId,
    String? sessionKey,
  }) =>
      unwrap(() async {
        final res = await _dio.get<Map<String, dynamic>>(
          '/api/boards/$boardId/files',
          queryParameters: {if (includeHidden) 'include_hidden': 1},
          options: _actor(participantId, sessionKey),
        );
        return BoardFile.listFrom(res.data?['files']);
      });

  /// 把一份已上傳到掛接房的附件登記進檔案庫，**不掛階段**。
  ///
  /// 上傳走既有的 `POST /api/rooms/{rid}/attachments`，這裡只登記。已在
  /// 檔案庫時 Hub 冪等回現況（`created: false`）。不受週期凍結限制。
  Future<BoardFileRegistered> registerBoardFile(
    String boardId, {
    required String attachmentId,
    String? participantId,
    String? sessionKey,
  }) =>
      unwrap(() async {
        final res = await _dio.post<Map<String, dynamic>>(
          '/api/boards/$boardId/files',
          data: {'attachment_id': attachmentId},
          options: _actor(participantId, sessionKey),
        );
        return BoardFileRegistered.fromJson(res.data ?? const {});
      });

  /// 改檔案庫裡一份檔的顯示名、備註、隱藏狀態。
  ///
  /// ⚠️ **只送有給的欄位**：Hub 把 `null` 當成「這欄沒帶且不合法」回 422
  /// `board_file_patch_empty`，所以沒要改的欄位不能送 null。空字串是有意義
  /// 的值（清掉顯示名／備註）。
  Future<BoardFileUpdated> updateBoardFile(
    String boardId,
    String attachmentId, {
    String? displayName,
    String? note,
    bool? hidden,
    String? participantId,
    String? sessionKey,
  }) =>
      unwrap(() async {
        final res = await _dio.patch<Map<String, dynamic>>(
          '/api/boards/$boardId/files/$attachmentId',
          data: {
            'display_name': ?displayName,
            'note': ?note,
            'hidden': ?hidden,
          },
          options: _actor(participantId, sessionKey),
        );
        return BoardFileUpdated.fromJson(res.data ?? const {});
      });

  /// 預覽自動清理：開啟或改成 [keepCycles] 會立刻清掉幾個附件（只讀）。
  /// 超出 1–20 回 400 `invalid_file_cleanup_keep_cycles`。
  Future<FileCleanupPreview> fileCleanupPreview(
    String boardId, {
    required String sessionKey,
    int? keepCycles,
  }) =>
      unwrap(() async {
        final res = await _dio.get<Map<String, dynamic>>(
          '/api/boards/$boardId/files/cleanup-preview',
          queryParameters: {'keep_cycles': ?keepCycles},
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
        return FileCleanupPreview.fromJson(res.data ?? const {});
      });

  /// 從檔案庫刪檔（`DELETE /api/boards/{id}/files/{attachment_id}`）。
  ///
  /// 本體一律刪除：所有板的階段掛接與檔案庫項目一起摘掉，聊天訊息裡那份
  /// 顯示已刪除。會被退回的 code：403 `human_only`、404 `board_file_not_found`。
  Future<BoardFileDeleted> deleteBoardFile(
    String boardId,
    String attachmentId, {
    String? participantId,
    String? sessionKey,
  }) =>
      unwrap(() async {
        final res = await _dio.delete<Map<String, dynamic>>(
          '/api/boards/$boardId/files/$attachmentId',
          options: _actor(participantId, sessionKey),
        );
        return BoardFileDeleted.fromJson(res.data ?? const {});
      });

  /// 兩條身分都帶得上的 options。素材可以從房軸掛（聊天室裡的附件）也可以
  /// 從板軸掛（Board Library），而這支 API 兩邊都會被呼叫。
  static Options _actor(String? participantId, String? sessionKey) => Options(
        headers: {
          'X-Participant-Id': ?participantId,
          'X-Session-Key': ?sessionKey,
        },
      );

  /// Hub 主持人把一塊**無主**的板接管到自己身上。限主持人模式
  /// （`X-Host-View` 由 api_client 依開關自動帶）。
  ///
  /// ⚠️ owner 還活著時 Hub 回 **409 `board_has_owner`**，detail 帶
  /// `owner_display_name` 與 `owner_last_seen_at`——**那兩個欄位要顯示出來**：
  /// 「A，20 分鐘前還在」與「審核Novia，昨天之後沒再出現」會讓人做出完全
  /// 不同的決定，而只說「這塊板有 owner」兩者長得一樣。
  ///
  /// 另外，判準是「owner 那把 key 現在活不活著」⇒ **agent 的板在它離線期間
  /// 就是無主狀態**。那是這個設計的必然性質，不是缺陷。
  Future<void> claimOwner(String boardId, {required String sessionKey}) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/boards/$boardId/owner/claim',
          options: Options(headers: {'X-Session-Key': sessionKey}),
        );
      });
}
