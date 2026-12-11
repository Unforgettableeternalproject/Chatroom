import 'dart:async';
import 'dart:io';

import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../celebration/celebration_controller.dart';
import '../celebration/celebration_highlight.dart';
import '../celebration/celebration_logic.dart';
import '../notifications/codex_dispatcher.dart';
import '../core/config/app_settings.dart';
import '../core/util/local_host.dart';
import '../ws/realtime_service.dart';
import '../notifications/local_notifier.dart';
import '../notifications/taskbar_badge.dart';
import '../notifications/notification_center.dart';
import '../l10n/l10n.dart';
import 'app_providers.dart';
import 'notification_inbox_providers.dart';
import 'rooms_providers.dart';

/// 桌面平台才有 codex CLI 可呼叫。
bool get _canDispatchCodex =>
    Platform.isWindows || Platform.isLinux || Platform.isMacOS;

final codexDispatcherProvider = Provider<CodexDispatcher>((ref) {
  final roomsApi = ref.watch(roomsApiProvider);
  final assignmentsApi = ref.watch(assignmentsApiProvider);
  final settings = ref.read(settingsRepoProvider);
  final dispatcher = CodexDispatcher(
    (roomId) async {
      // 房間是讀取邊界（08-29 收緊）：不帶身分的房間詳情一律被擋，而這裡
      // 拿不到成員名冊的後果是**靜默的**——codexNames 變成空集合，
      // mention 轉送於是一則都投不出去，加入通知卻照投（它不比對名字）。
      final detail = await roomsApi.detail(
        roomId,
        sessionKey: ref.read(appConfigProvider).deviceKey,
        participantId: settings.participantId(roomId),
      );
      final kinds = <String, String>{};
      final codexNames = <String>{};
      final allNames = <String>{};
      final activeIds = <String, String>{};
      for (final p in detail.participants) {
        kinds[p.id] = p.kind;
        for (final alias in p.aliasIds) {
          kinds[alias] = p.kind; // 改名重進的舊 id 也對得上
        }
        allNames.add(p.displayName);
        // 只收 codex／gemini：代送 heartbeat 不可替同名的人類或其他 agent 續命
        if (p.status == 'active' &&
            (p.kind == 'codex' || p.kind == 'gemini')) {
          activeIds[p.displayName] = p.id;
        }
        final prev = p.previousName;
        if (prev != null) allNames.add(prev);
        if (p.kind == 'codex' && p.status == 'active') {
          codexNames.add(p.displayName);
        }
      }
      return RoomMembers(
        kinds: kinds,
        codexNames: codexNames,
        allNames: allNames,
        activeIds: activeIds,
        idleTimeout: detail.limits.idleTimeout,
      );
    },
    fetchSessions: assignmentsApi.scanSessions,
    heartbeat: (roomId, participantId) =>
        roomsApi.heartbeat(roomId, participantId: participantId),
    // 水位落盤：Hub 在訂閱時會推當前 board 水位，不記住的話每次
    // App／Hub 重啟都會把現況當成新變動再喚醒一次，而已經進 Codex
    // queue 的東西撤不回來
    onBoardNotified: (roomId, seq) =>
        unawaited(settings.setBoardNotifiedSeq(roomId, seq)),
    fetchGeminiAssignments: (sessionKey) {
      final tail = sessionKey.length > 8
          ? sessionKey.substring(sessionKey.length - 8)
          : sessionKey;
      // 與 Codex 同一套報到：帶 kind／host 才會被歸進指派 UI 的「本機、活躍」；
      // label 是探索到的佔位，不可蓋掉 agy 自報的名字
      return assignmentsApi.listForSession(
        sessionKey,
        kind: 'gemini',
        label: 'Gemini-$tail',
        host: localHostName,
        labelFallback: true,
      );
    },
    fetchAssignments: (threadId) {
      final tail = threadId.length > 8
          ? threadId.substring(threadId.length - 8)
          : threadId;
      return assignmentsApi.listForSession(
        threadId,
        kind: 'codex',
        label: 'Codex-$tail',
        // 這個呼叫會把 thread 登記進 Hub 名錄；不帶 host 的話它會被歸進
        // 指派 UI 的「其他裝置」（預設收起），使用者在自己的機器上找不到
        // 自己的 agent
        host: localHostName,
        // ⚠️ 這個 label 是**探索到的**：App 只是在 writer lock 目錄看到一個
        // 檔案，它不知道那個 agent 叫什麼。不標記的話，Codex 用
        // CHATROOM_DEFAULT_NAME 自報的 `Codex-Sol` 會在 10 秒內被這裡編出來
        // 的尾碼蓋掉，名單上永遠只看得到十六進位
        labelFallback: true,
      );
    },
  );
  unawaited(settings.removeLegacyCodexDispatch());
  dispatcher
    ..enabled = _canDispatchCodex
    ..threadOverride = settings.codexDispatchThread;
  return dispatcher;
});

final notificationCenterProvider = Provider<NotificationCenter>((ref) {
  final service = ref.watch(realtimeServiceProvider);
  final center = NotificationCenter(
    service.subscribe,
    service.unsubscribe,
    service.setParticipantId,
  );
  ref.onDispose(center.dispose);
  return center;
});

/// 通知管線的啟動器：AppShell watch 一次即生效。
///
/// - 房間列表載入後，跟隨所有「已加入」（本機有 participant 快取）的房間
/// - 通知事件 → OS 通知（LocalNotifier）
/// - 房間活動 → 節流刷新房間列表（未讀紅點、排序）
final notificationBootstrapProvider = Provider<void>((ref) {
  final center = ref.watch(notificationCenterProvider);
  final settings = ref.read(settingsRepoProvider);

  center.mode = settings.notifyMode;
  center.isMemberMuted = settings.isMemberDnd;
  // 系統匣選單改的通知模式走 AppConfigNotifier（它碰不到這裡：通知中心
  // 經 realtime 反過來依賴 appConfigProvider），所以由這邊接住那次變更
  ref.listen(appConfigProvider.select((c) => c.notifyModeRevision), (_, _) {
    center.mode = settings.notifyMode;
  });

  // Codex 轉送：同一條事件流的第二個出口（app 即本機 agent 的通知樞紐）。
  // 宣告提前到 followJoined 之前——房名要在跟房的當下就餵給它，
  // 而不是等房裡有人講話
  final dispatcher = ref.watch(codexDispatcherProvider);

  void followJoined() {
    final rooms = ref.read(roomListProvider('active')).value?.rooms;
    if (rooms == null) return;
    final joined = rooms
        .where((r) => settings.participantId(r.id) != null)
        .toList();
    for (final r in joined) {
      center.follow(
        r.id,
        roomName: r.name,
        myParticipantId: settings.participantId(r.id),
        myDisplayName: settings.displayName(r.id),
      );
    }
    center.retainOnly(joined.map((r) => r.id).toSet());
    // board 通知要講得出房名，而安靜的房間永遠不會有訊息批次餵它
    dispatcher.rememberRoomNames({for (final r in joined) r.id: r.name});
    // 冷啟動時把「上次通知到哪裡」回填，否則 Hub 訂閱推來的當前水位會被
    // 當成新變動，每次重啟都重新喚醒一次
    dispatcher.seedBoardWatermarks({
      for (final r in joined) r.id: ?settings.boardNotifiedSeq(r.id),
    });
  }

  followJoined();
  ref.listen(roomListProvider('active'), (_, next) => followJoined());

  // 角標的數字。ref.watch 會在來源變動時重建這個 Provider，所以
  // apply() 自然跟著 feed / 邀請 / mention 的變化走
  int currentUnhandled() => unhandledCount(
        realtime: ref.read(realtimeServiceProvider),
        pendingInvites: ref.read(myPendingInvitesProvider).length,
        settings: settings,
      );
  unawaited(TaskbarBadge.instance.apply(currentUnhandled()));

  final notifSub =
      center.notifications.listen((n) => LocalNotifier.instance.show(n));

  // 被 @ 了就記一筆——toast 會過去，這一筆要留到人真的去看那個房間。
  // 只計 mention 不計一般訊息：徽章要對應「等著我做決定的事」，
  // 每一則訊息都算的話它永遠不會歸零，然後就跟沒有一樣。
  //
  // 來源是 mentionsOfMe 而不是 notifications：後者被「正在看這個房 + 前景」
  // 抑制，而那正是兩個人在同一個房裡對話互相 @ 的當下——徽章於是一次都不會
  // 亮。抑制的對象是打擾，不是待辦。真的在看的話 ChatScreen 會清掉這一筆。
  final mentionSub = center.mentionsOfMe.listen((roomId) async {
    await settings.addPendingMention(roomId);
    await TaskbarBadge.instance.apply(currentUnhandled());
  });

  final codexSub = center.fresh.listen(dispatcher.handle);

  // 通知中心的新通知 → OS 通知。首批（歷史）不會從這條流出來；通知模式、
  // 前景與「通知頁正開著」的抑制見 shouldToastInbox
  final inboxSub =
      ref.read(notificationInboxProvider.notifier).fresh.listen((batch) {
    if (!shouldToastInbox(
      mode: center.mode,
      foreground: center.foreground,
      pageOpen: ref.read(notificationsPageOpenProvider),
      seeded: true,
    )) {
      return;
    }
    // 一次湧進很多就只投最新幾則，其餘在通知頁看
    final shown = batch.length > 5 ? batch.sublist(batch.length - 5) : batch;
    for (final n in shown) {
      final route = n.targetRoute;
      LocalNotifier.instance.show(RoomNotification(
        roomId: n.roomId,
        roomName: n.sourceLabel.isEmpty
            ? L10n.current.notificationsTitle
            : n.sourceLabel,
        body: n.summary,
        mentioned: false,
        target: route == null ? null : 'path:$route',
      ));
    }
  });

  // 慶祝：加入／任務完成／派工成功。開關與派工房都在事件到達當下才讀，
  // 設定改了或房間列表更新後不必重建這條管線。
  final celebrationSub = center.liveSystemEvents.listen((e) {
    final rooms = ref.read(roomListProvider('active')).value?.rooms;
    final roomIsOps = rooms?.any((r) => r.id == e.roomId && r.isOps) ?? false;
    if (shouldCelebrate(
      e.message,
      enabled: ref.read(appConfigProvider).celebrationMode,
      roomIsOps: roomIsOps,
    )) {
      // 只標示真的放出去的那一則；被節流丟掉的不標
      if (ref.read(celebrationControllerProvider).celebrate()) {
        ref.read(celebrationHighlightsProvider.notifier).mark(e.message.id);
      }
    }
  });
  // board 變動走 WS 的獨立事件，不在訊息流裡——沒接這條的話，agent 只有在
  // 自己呼叫 chatroom_wait 時才知道板子動了，而它正是醒不過來才需要被通知。
  final codexBoardSub = ref
      .watch(realtimeServiceProvider)
      .boardChanged
      .listen((e) => unawaited(dispatcher.handleBoardChange(e.roomId, e.boardSeq)));
  // writer locks 是本機 Codex session 的存活名錄。逐一向 Hub 報到並查指派，
  // 才能讓 UI 選到每個 thread，且把 assignment 精準 queue 給被選中的 session。
  unawaited(dispatcher.pollAssignments());
  final codexAssignmentPoll = Timer.periodic(
    const Duration(seconds: 10),
    (_) => unawaited(dispatcher.pollAssignments()),
  );

  // 活動 → 刷新房間列表。節流：一批訊息只打一次 REST
  Timer? refreshDebounce;
  final activitySub = center.activity.listen((_) {
    refreshDebounce?.cancel();
    refreshDebounce = Timer(const Duration(seconds: 2), () {
      ref.invalidate(roomListProvider('active'));
      // 順便重算角標：問題集合與邀請都可能在這段期間變過
      unawaited(TaskbarBadge.instance.apply(currentUnhandled()));
    });
  });

  ref.onDispose(() {
    notifSub.cancel();
    mentionSub.cancel();
    codexSub.cancel();
    inboxSub.cancel();
    celebrationSub.cancel();
    codexBoardSub.cancel();
    // board 的 debounce／max-wait 計時器要收掉，否則它們會在一個已經沒有
    // 人在聽的 dispatcher 上繼續燒
    dispatcher.dispose();
    codexAssignmentPoll.cancel();
    activitySub.cancel();
    refreshDebounce?.cancel();
  });
});


/// 未處理項目總數——工作列角標的數字。
///
/// 「未處理」不是「未讀」：問題卡片被滑過去但沒答，它仍然算在裡面。那正是
/// 使用者抱怨「容易被忽略」的那件事，把它排除等於把這個機制關掉。
///
/// 三個來源，都是**還等著人做決定**的東西：
/// - 待答問題（已訂閱房間的 feed；Hub 已排除過期題，過期會自動減）
/// - 待處理邀請（接受或婉拒都還沒做）
/// - 被 @ 但還沒去看的訊息
/// 參數收實際依賴而不是 Ref：Provider 端拿到的是 `Ref`、畫面端是
/// `WidgetRef`，兩者不能互換，而這個數字兩邊都要算。
int unhandledCount({
  required RealtimeService realtime,
  required int pendingInvites,
  required SettingsRepository settings,
}) {
  final questions =
      realtime.feeds.fold<int>(0, (sum, f) => sum + f.questions.length);
  return questions + pendingInvites + settings.totalPendingMentions;
}
