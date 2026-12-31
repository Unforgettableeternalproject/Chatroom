import 'dart:async';

import 'package:connectivity_plus/connectivity_plus.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../../core/config/app_settings.dart';
import '../../core/theme/uep_theme.dart';
import '../../core/theme/uep_tokens.dart';
import '../../notifications/taskbar_badge.dart';
import '../../core/diagnostics/input_diagnostics.dart';
import '../../l10n/l10n.dart';
import '../../state/app_providers.dart';
import '../../state/notification_inbox_providers.dart';
import '../../state/notification_providers.dart';
import '../../state/reconnect_update.dart';
import '../../state/rooms_providers.dart';
import '../../widgets/pane_divider.dart';
import '../../widgets/reconnect_update_dialog.dart';
import '../../widgets/uep_button.dart';
import '../../widgets/version_banner.dart';
import '../../state/host_kit_providers.dart';
import '../../state/kit_installer.dart';
import '../../state/runner_kit_providers.dart';
import '../../state/mcp_kit_providers.dart';
import '../../widgets/connection_pill.dart';
import '../boards/board_list_screen.dart';
import '../rooms/room_list_screen.dart';
import '../../widgets/uep_tap.dart';

/// 設定不完整的診斷結果——`null` 表示設定齊全。
///
/// 判準刻意涵蓋「存過但沒存完」：router 的首次啟動導向只看「曾經存過
/// server URL」，token 是空的照樣放行進主畫面，接著每一支 API 都 401
/// （除非那台 Hub 自己也沒設 token——那是完全開放模式，空 token 反而通），
/// 而畫面上只有一片空房間列表——**看起來像沒有房間，不像沒有設定**。
String? settingsGapMessage({
  required bool hasServerConfig,
  required String serverUrl,
  required String token,
}) {
  if (!hasServerConfig || serverUrl.trim().isEmpty) {
    return L10n.current.shellSettingsGapNoUrl;
  }
  if (token.trim().isEmpty) {
    return L10n.current.shellSettingsGapNoToken;
  }
  return null;
}

/// 左欄目前站在 BOARDS 分頁（false＝ROOMS）。放在 provider 是因為窄版的
/// `/rooms` 首頁與寬版左欄是不同的 widget，而窄版看板頁上兩者都可能不在。
class LeftPaneBoardsTab extends Notifier<bool> {
  @override
  bool build() => false;

  void set(bool boards) => state = boards;
}

final leftPaneBoardsTabProvider =
    NotifierProvider<LeftPaneBoardsTab, bool>(LeftPaneBoardsTab.new);

/// 窄版上需要自己接系統返回的位置：它們與 `/rooms` 同層，不攔就直接退出 App。
final _backToHomeRoute = RegExp(r'^(/boards/[^/]+|/notices)$');

/// 桌機雙欄 / 手機堆疊的分流（go_router ShellRoute 的 shell）。
/// 也負責生命週期與網路恢復時叫醒重連（UI-DESIGN §4.2 的三個觸發點之二）。
class AppShell extends ConsumerStatefulWidget {
  const AppShell({
    super.key,
    required this.child,
    this.location = '',
    this.selectedRoomId,
    this.selectedBoardId,
  });

  final Widget child;

  /// 目前路由的 path。
  final String location;
  final String? selectedRoomId;

  /// 正在看哪塊 Board（`/boards/:boardId`）。左欄的 BOARDS 分頁靠它標選取。
  final String? selectedBoardId;

  @override
  ConsumerState<AppShell> createState() => _AppShellState();
}

class _AppShellState extends ConsumerState<AppShell>
    with WidgetsBindingObserver {
  StreamSubscription<List<ConnectivityResult>>? _connectivity;
  StreamSubscription<String>? _kicked;

  /// 設定缺口警告在這個 shell 的生命週期內只彈一次——關掉之後不再打斷，
  /// 但下次啟動仍會再提醒（設定沒補齊，問題就還在）。
  bool _warnedSettingsGap = false;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    // 卡 `7d3db264`：**視窗前後景的第二次嘗試**。
    //
    // `didChangeAppLifecycleState` 在 Windows 桌面對「別的視窗跳到前面」
    // 完全不觸發（除錯 09/07 實測 0 筆），所以那條抓手是空的。這裡改監聽
    // `FocusManager`——Flutter 收到 view focus 變化時會經它取消 primary
    // focus，**如果**引擎有把視窗失焦傳下來的話。
    //
    // ⚠️ **它也可能是空的，我沒有實機驗過。** 但它有第二個作用而且那個
    // 一定成立：**primaryFocus 變成 null 的那一刻**會被記下來，而
    // 「游標還在閃、卻打不出字」正是「primaryFocus 沒變、但打不進去」——
    // 兩者在 log 上分得出來，這比只有一條 focus 線索多一個維度
    FocusManager.instance.addListener(_traceAppFocus);
    _connectivity =
        Connectivity().onConnectivityChanged.listen((results) {
      final online = results.any((r) => r != ConnectivityResult.none);
      if (online) ref.read(realtimeServiceProvider).retryNow();
    });
    _kicked = ref.read(realtimeServiceProvider).kicked.listen(_onKicked);
    _followSelection(
        boardId: widget.selectedBoardId, roomId: widget.selectedRoomId);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _syncForeground(WidgetsBinding.instance.lifecycleState);
      _warnIfSettingsIncomplete();
    });
  }

  @override
  void didUpdateWidget(AppShell old) {
    super.didUpdateWidget(old);
    _followSelection(
      boardId: widget.selectedBoardId != old.selectedBoardId
          ? widget.selectedBoardId
          : null,
      roomId: widget.selectedRoomId != old.selectedRoomId
          ? widget.selectedRoomId
          : null,
    );
  }

  /// 導到一塊 Board 上時分頁自己跟過去——否則左欄還停在 ROOMS，右邊已經是
  /// Board 了，而選取的那一列在看不見的另一個分頁裡。進房間則跟回 ROOMS。
  void _followSelection({String? boardId, String? roomId}) {
    final bool boards;
    if (roomId != null) {
      boards = false;
    } else if (boardId != null) {
      boards = true;
    } else {
      return;
    }
    // build 期間不能改 provider，延後一拍
    Future.microtask(() {
      if (mounted) ref.read(leftPaneBoardsTabProvider.notifier).set(boards);
    });
  }

  /// 被管理員移出：本機也要跟著退場。
  ///
  /// Hub 那半早就擋了（訂閱被拒、REST 403），但 App 完全沒接那個錯誤，
  /// 於是畫面停在被踢的前一刻——內容都還在、只是不再更新，看起來像
  /// 「踢出沒有生效」。房間是邊界，不能只是名冊，而邊界要兩邊都認。
  Future<void> _onKicked(String roomId) async {
    final settings = ref.read(settingsRepoProvider);
    // 清掉本機身分：留著的話房間列表仍把它當「已加入」，通知中心也會
    // 繼續跟隨它，而每一次訂閱都只會再被拒一次
    await settings.setParticipantId(roomId, null);
    await settings.clearPendingMentions(roomId);
    ref.read(notificationCenterProvider).retainOnly(
          ref.read(notificationCenterProvider).followedRoomIds
            ..remove(roomId),
        );
    ref.read(realtimeServiceProvider).unsubscribe(roomId);
    ref.invalidate(roomListProvider('active'));
    if (!mounted) return;
    // 正在看那個房就請出來——留在一個讀不到內容的畫面上只會看到空白
    if (widget.selectedRoomId == roomId) context.go('/rooms');
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(AppLocalizations.of(context).shellKickedOut)));
  }

  /// 前景狀態餵給通知中心。**只有 `resumed` 算前景**——`inactive`（視窗
  /// 失焦）與 `hidden`（最小化／被切走）都要讓通知照發。
  ///
  /// 初始值刻意從 `lifecycleState` 取而不是預設 true：`didChangeAppLifecycleState`
  /// 只在**變化時**觸發，App 若不是在前景啟動的，那個猜來的 true 就一直錯著，
  /// 而錯的方向是「把通知吃掉」。
  ///
  /// ⚠️ 殘餘缺口：視窗**有焦點但被別的視窗完全蓋住**時，Flutter 眼中仍是
  /// `resumed`。那種情況要靠平台端的可見性查詢，目前沒有接。
  void _syncForeground(AppLifecycleState? state) {
    if (state == null) return;
    ref.read(notificationCenterProvider).foreground =
        state == AppLifecycleState.resumed;
  }

  Future<void> _clearPendingMentions(String roomId) async {
    final settings = ref.read(settingsRepoProvider);
    if (settings.pendingMentions(roomId) == 0) return;
    await settings.clearPendingMentions(roomId);
    await TaskbarBadge.instance.apply(unhandledCount(
      realtime: ref.read(realtimeServiceProvider),
      pendingInvites: ref.read(myPendingInvitesProvider).length,
      settings: settings,
    ));
  }

  /// 設定沒填完就進到主畫面時，把「為什麼什麼都看不到」講出來。
  ///
  /// 不靠 router 擋——擋不住的正是這一類：URL 存了、token 沒存，
  /// `hasServerConfig` 為真，人就進來了，然後對著空畫面猜。
  Future<void> _warnIfSettingsIncomplete() async {
    if (_warnedSettingsGap || !mounted) return;
    final config = ref.read(appConfigProvider);
    final gap = settingsGapMessage(
      hasServerConfig: ref.read(settingsRepoProvider).hasServerConfig,
      serverUrl: config.serverUrl,
      token: config.token,
    );
    if (gap == null) return;
    _warnedSettingsGap = true;
    final goSettings = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(AppLocalizations.of(context).shellSetupIncompleteTitle,
            style: UepText.pageTitle(color: context.uep.inkTitle)),
        content: Text(
          AppLocalizations.of(context).shellSetupIncompleteBody(gap),
          style: UepText.serif(size: 14.5, color: context.uep.inkSoft),
        ),
        actions: [
          UepButton(
            label: AppLocalizations.of(context).commonLater,
            variant: UepButtonVariant.outline,
            small: true,
            onPressed: () => Navigator.of(context).pop(false),
          ),
          UepButton(
            label: AppLocalizations.of(context).shellGoSettings,
            small: true,
            onPressed: () => Navigator.of(context).pop(true),
          ),
        ],
      ),
    );
    if (goSettings == true && mounted) context.push('/settings');
  }

  @override
  void dispose() {
    _connectivity?.cancel();
    _kicked?.cancel();
    FocusManager.instance.removeListener(_traceAppFocus);
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  /// 全域焦點的變化。與 composer 自己那條 `focus` 是**兩個層級**：
  /// 那條說「輸入框認為自己有沒有焦點」，這條說「整個 App 現在把焦點放在
  /// 哪裡、或根本沒有」。症狀是前者說有、而字打不進去，所以兩條都要。
  ///
  /// **不記 widget 的細節**，只記「有沒有」與型別名——debugLabel 可能含
  /// 使用者資料。
  void _traceAppFocus() {
    final f = FocusManager.instance.primaryFocus;
    InputDiagnostics.instance.log('appfocus', {
      'has': f != null,
      'node': f == null ? '-' : f.runtimeType.toString(),
    });
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    // ⚠️ **這一格在 Windows 桌面是空的**——實測（除錯 09/07）：讓 App 失去
    // 前景三秒再回來，`didChangeAppLifecycleState` 一次都沒觸發。留著是因為
    // 它在其他平台仍然有效，而且成本是零；**但別把它當成「視窗前後景」的
    // 抓手**，那條走 `_traceAppFocus`
    InputDiagnostics.instance.lifecycle(state.name);
    if (state == AppLifecycleState.resumed) {
      ref.read(realtimeServiceProvider).retryNow();
      // 回到前景＝人來看了，正在看的那個房的待處理 mention 算處理過。
      // 清除原本只掛在「有新訊息進來」上，所以「開著房間但沒有新訊息」
      // 時那個數字會一直掛著——那正是回頭來看的人最常遇到的情況。
      final roomId = ref.read(notificationCenterProvider).activeRoomId;
      if (roomId != null) unawaited(_clearPendingMentions(roomId));
    }
    _syncForeground(state);
  }

  @override
  Widget build(BuildContext context) {
    // 啟動通知管線（跟隨已加入房間 → OS 通知 / 未讀刷新）
    ref.watch(notificationBootstrapProvider);
    // 斷線重連後若 App／本機 Hub 有可更新的版本就問一次（問題在 state 裡，
    // 這裡負責彈 Dialog）
    ref.listen(reconnectUpdateProvider, (previous, next) {
      if (next != null && previous == null) {
        unawaited(askReconnectUpdate(context, ref, next));
      }
    });
    ref.watch(reconnectUpdateProvider);
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final wide = MediaQuery.sizeOf(context).width >= 900;
    final themeMode =
        ref.watch(appConfigProvider.select((c) => c.themeMode));

    final scaffold = Scaffold(
      backgroundColor: s.bg,
      // 安全區只在這裡扣一次：底下各頁的 AppBar 就不會再留一次狀態列高度
      body: SafeArea(child: Column(children: [
        // 版本對不上時的警示。放在最上方、所有畫面之上——這條訊息要回答的
        // 是「我看到的東西是不是最新的」，而那個疑問發生在你發現功能不見
        // 的當下，不是在你想起要去翻設定的時候
        const VersionBanner(),
        // top bar
        Container(
          height: 56,
          padding: const EdgeInsets.symmetric(horizontal: 18),
          decoration: BoxDecoration(
            color: s.bgSoft,
            border: Border(bottom: BorderSide(color: s.line)),
          ),
          child: Row(children: [
            // logo 自帶深色圓底與留白，所以不再加外框——原本那個金色方框
            // 是為了讓一個孤零零的「U」站得住，圖本身撐得住的話它只是雜訊
            Image.asset('assets/logo.png',
                width: 22, height: 22, filterQuality: FilterQuality.medium),
            // 窄版把寬度讓給連線狀態與按鈕
            if (wide) ...[
              const SizedBox(width: 9),
              Text('CHATROOM',
                  style: UepText.mono(
                      size: 11.5, color: s.inkSoft, letterSpacing: 2.0)),
            ] else
              const SizedBox(width: 12),
            Expanded(
              child: Align(
                alignment: Alignment.centerRight,
                child: ConnectionPill(compact: !wide),
              ),
            ),
            const SizedBox(width: 12),
            _TopIconButton(
              tooltip: themeMode == ThemeModePref.dark
                  ? l10n.shellThemeToLight
                  : l10n.shellThemeToDark,
              icon: themeMode == ThemeModePref.dark
                  ? Icons.dark_mode_outlined
                  : Icons.light_mode_outlined,
              onTap: () =>
                  ref.read(appConfigProvider.notifier).toggleTheme(),
            ),
            const SizedBox(width: 8),
            const NotificationBell(),
            const SizedBox(width: 8),
            // 主機控制台的入口。**沒有 host-kit 時整個不存在**，不是變灰
            // ——絕大多數使用者是成員不是主持人，他們機器上本來就沒有那包，
            // 而一個永遠按不動的按鈕比沒有這個功能更糟
            // 主持包或 MCP 接入，有任一個就顯示——一個人可以同時是主持人
            // 與成員，而兩者都沒有的人（例如只裝了 App 去連別人的 Hub）
            // 這個入口對他沒有任何意義
            // 🔴 裝得了 kit 的機器上這個入口**一直都在**：那頁現在是唯一
            // 能把三包裝起來的地方，而「還沒裝」正是最需要它的時候。
            if (ref.watch(kitInstallSupportedProvider) ||
                ref.watch(hostKitProvider).value != null ||
                ref.watch(mcpKitProvider).value != null ||
                ref.watch(runnerKitProvider).value != null) ...[
              _TopIconButton(
                tooltip: l10n.hostConsoleTitle,
                icon: Icons.dns_outlined,
                onTap: () => context.push('/host'),
              ),
              const SizedBox(width: 8),
            ],
            _TopIconButton(
              tooltip: l10n.settingsTitle,
              icon: Icons.settings_outlined,
              onTap: () => context.push('/settings'),
            ),
            const SizedBox(width: 8),
            _TopIconButton(
              tooltip: l10n.helpTooltip,
              icon: Icons.help_outline,
              onTap: () => context.push('/help/main'),
            ),
          ]),
        ),
        Expanded(
          child: wide
              // 側欄寬度是使用者拖出來的，但**版面仍有最後決定權**：落盤的
              // 值可能是在更寬的視窗上拖的，直接用會把主內容擠沒。
              ? LayoutBuilder(builder: (context, box) {
                  final width = clampLeftPaneWidth(
                    ref.watch(
                        appConfigProvider.select((c) => c.leftPaneWidth)),
                    available: box.maxWidth -
                        kPaneDividerWidth -
                        kMainPaneMinWidth,
                  );
                  return Row(children: [
                    SizedBox(
                      width: width,
                      child: Container(
                        decoration: BoxDecoration(
                          border: Border(right: BorderSide(color: s.line)),
                        ),
                        child: LeftPane(
                          selectedRoomId: widget.selectedRoomId,
                          selectedBoardId: widget.selectedBoardId,
                        ),
                      ),
                    ),
                    PaneDivider(
                      tooltip: l10n.shellPaneResizeHint,
                      // 以**當下畫出來的寬度**為基準加位移，不是以偏好值：
                      // 被視窗夾住時那兩個值不一樣，拿偏好值當基準會讓第一格
                      // 拖曳跳回夾住前的寬度
                      onDelta: (dx) => ref
                          .read(appConfigProvider.notifier)
                          .setLeftPaneWidth(width + dx),
                      onReset: () => ref
                          .read(appConfigProvider.notifier)
                          .setLeftPaneWidth(kLeftPaneDefaultWidth),
                    ),
                    Expanded(child: widget.child),
                  ]);
                })
              : widget.child,
        ),
      ])),
    );

    // 殼層沒有 AppBar，狀態列圖示的明暗要自己跟著主題
    final dark = Theme.of(context).brightness == Brightness.dark;
    return AnnotatedRegion<SystemUiOverlayStyle>(
      value: SystemUiOverlayStyle(
        statusBarColor: Colors.transparent,
        statusBarIconBrightness: dark ? Brightness.light : Brightness.dark,
        statusBarBrightness: dark ? Brightness.dark : Brightness.light,
      ),
      child: PopScope(
        canPop: wide || !_backToHomeRoute.hasMatch(widget.location),
        onPopInvokedWithResult: (didPop, _) {
          if (!didPop) context.go('/rooms');
        },
        child: scaffold,
      ),
    );
  }
}

/// 左欄：ROOMS 與 BOARDS 兩個分頁。窄版時它就是 `/rooms` 首頁。
///
/// 分頁狀態刻意**不放進路由**。理由是它會跟著你在看什麼自己走：從 Board 頁
/// 切回某間房，左欄本來就該回到 ROOMS；把它寫進 URL 只會多出一個能與畫面
/// 內容互相矛盾的狀態（`/rooms/x?tab=boards` 要顯示什麼？）。
class LeftPane extends ConsumerWidget {
  const LeftPane({super.key, this.selectedRoomId, this.selectedBoardId});

  final String? selectedRoomId;
  final String? selectedBoardId;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final boards = ref.watch(leftPaneBoardsTabProvider);
    void select(bool value) =>
        ref.read(leftPaneBoardsTabProvider.notifier).set(value);
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    Widget tab(String label, bool active, VoidCallback onTap) => Expanded(
          child: UepTap(
            onTap: onTap,
            child: Container(
              padding: const EdgeInsets.symmetric(vertical: 9),
              alignment: Alignment.center,
              decoration: BoxDecoration(
                border: Border(
                  bottom: BorderSide(
                    color: active ? UepColors.gold : Colors.transparent,
                    width: 2,
                  ),
                ),
              ),
              child: Text(
                label,
                style: UepText.mono(
                  size: 10.5,
                  letterSpacing: 2.0,
                  color: active ? s.ink : s.inkMute,
                  weight: active ? FontWeight.w500 : FontWeight.w400),
              ),
            ),
          ),
        );

    return Column(children: [
      Container(
        decoration: BoxDecoration(
          color: s.bgSoft,
          border: Border(bottom: BorderSide(color: s.line)),
        ),
        child: Row(children: [
          tab(l10n.shellTabRooms, !boards, () => select(false)),
          tab(l10n.shellTabBoards, boards, () => select(true)),
        ]),
      ),
      Expanded(
        child: boards
            ? BoardListPane(selectedBoardId: selectedBoardId)
            : RoomListPane(selectedRoomId: selectedRoomId),
      ),
    ]);
  }
}

class _TopIconButton extends StatelessWidget {
  const _TopIconButton({
    this.glyph,
    this.icon,
    required this.onTap,
    required this.tooltip,
  }) : assert(glyph != null || icon != null);

  /// 字符圖示（頂欄原本的做法）。與 [icon] 擇一。
  final String? glyph;
  final IconData? icon;
  final VoidCallback onTap;
  final String tooltip;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    return Tooltip(
      message: tooltip,
      child: UepTap(
        onTap: onTap,
        child: Container(
          width: 28,
          height: 28,
          alignment: Alignment.center,
          decoration: BoxDecoration(border: Border.all(color: s.line)),
          child: glyph != null
              ? Text(glyph!,
                  style: TextStyle(fontSize: 12, color: s.inkSoft))
              : Icon(icon, size: 14, color: s.inkSoft),
        ),
      ),
    );
  }
}

/// 頂欄的通知鈴鐺：未讀數徽章＋點開通知中心。
class NotificationBell extends ConsumerWidget {
  const NotificationBell({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final unread = ref.watch(inboxUnreadProvider);
    final l10n = AppLocalizations.of(context);
    return Stack(
      clipBehavior: Clip.none,
      children: [
        _TopIconButton(
          tooltip: unread == 0
              ? l10n.notificationsTitle
              : l10n.notificationsTitleUnread(unread),
          icon: unread == 0
              ? Icons.notifications_none
              : Icons.notifications_active_outlined,
          onTap: () => context.go('/notices'),
        ),
        if (unread > 0)
          Positioned(
            right: -6,
            top: -6,
            child: IgnorePointer(
              child: Container(
                key: const Key('notificationBadge'),
                constraints: const BoxConstraints(minWidth: 16),
                height: 16,
                padding: const EdgeInsets.symmetric(horizontal: 4),
                alignment: Alignment.center,
                decoration: BoxDecoration(
                  color: UepColors.gold,
                  borderRadius: BorderRadius.circular(8),
                ),
                child: Text(
                  unread > 99 ? '99+' : '$unread',
                  style: UepText.mono(
                      size: 9.5,
                      weight: FontWeight.w600,
                      color: UepColors.goldInkOn),
                ),
              ),
            ),
          ),
      ],
    );
  }
}

/// 桌機模式下 /rooms 的右欄占位。
class NoRoomSelected extends StatelessWidget {
  const NoRoomSelected({super.key});

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    return Center(
      child: Column(mainAxisSize: MainAxisSize.min, children: [
        Container(
          width: 44,
          height: 44,
          alignment: Alignment.center,
          decoration: BoxDecoration(
              border: Border.all(color: UepColors.gold.withValues(alpha: .5))),
          child: Text('U',
              style: UepText.pageTitle(color: UepColors.gold)),
        ),
        const SizedBox(height: 18),
        Text(AppLocalizations.of(context).shellNoRoomSelected,
            style: UepText.serif(size: 15, color: s.inkSoft)),
      ]),
    );
  }
}
