import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../core/theme/uep_theme.dart';
import '../../core/theme/uep_tokens.dart';
import '../../l10n/l10n.dart';
import '../../state/runs_providers.dart';
import '../../widgets/kind_badge.dart';
import '../../widgets/uep_tap.dart';
import 'ops_dashboard_view.dart';

/// 輸入列上的佇列入口與展開小區塊（只有工作房有）。

/// 給 `MessageComposer.trailingAccessory` 的入口鈕；不是工作房時回 null，
/// 版面與沒有這個功能時一樣。
///
/// **只有圖示、不帶筆數**：收合時不輪詢，帶數字的話它會停在過期的值上。
Widget? composerQueueAccessory({
  required bool isOps,
  required bool expanded,
  required VoidCallback onTap,
}) =>
    isOps ? _QueueToggle(expanded: expanded, onTap: onTap) : null;

class _QueueToggle extends StatelessWidget {
  const _QueueToggle({required this.expanded, required this.onTap});

  final bool expanded;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    return Tooltip(
      message: AppLocalizations.of(context).opsSectionQueue,
      child: UepTap(
        key: const ValueKey('composer-queue-toggle'),
        onTap: onTap,
        borderRadius: BorderRadius.circular(3),
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 1),
          decoration: BoxDecoration(
            border:
                Border.all(color: expanded ? UepColors.gold : s.lineStrong),
            borderRadius: BorderRadius.circular(3),
          ),
          // 圖示只跟著字級縮、不放大：最小字級時輸入框與送出鈕的高度差
          // 很小，固定大小的圖示會把輸入列撐高
          child: Icon(Icons.playlist_play,
              size: MediaQuery.textScalerOf(context).scale(15).clamp(0, 15),
              color: expanded ? UepColors.gold : s.inkMute),
        ),
      ),
    );
  }
}

/// 展開的小區塊：現正執行的派工與排隊筆數。
///
/// 輪詢跟著這個 widget 走——收合後它不存在，定時器也就停了。
class ComposerQueuePanel extends ConsumerStatefulWidget {
  const ComposerQueuePanel(
      {super.key, required this.roomId, this.maxListHeight = 140});

  final String roomId;

  /// 清單高度上限；矮版面時外層會給更小的值。
  final double maxListHeight;

  @override
  ConsumerState<ComposerQueuePanel> createState() => _ComposerQueuePanelState();
}

class _ComposerQueuePanelState extends ConsumerState<ComposerQueuePanel>
    with WidgetsBindingObserver {
  Timer? _poll;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _start();
  }

  void _start() {
    _poll?.cancel();
    // 與儀表板同一個節奏
    _poll = Timer.periodic(const Duration(seconds: 10), (_) => _refresh());
  }

  void _refresh() => ref.invalidate(roomRunnerBoardProvider(widget.roomId));

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    // App 進背景就停
    if (state == AppLifecycleState.resumed) {
      _refresh();
      _start();
    } else {
      _poll?.cancel();
      _poll = null;
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _poll?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final async = ref.watch(roomRunnerBoardProvider(widget.roomId));
    final board = async.value;
    final mute = UepText.mono(size: 10.5, color: s.inkMute);

    final List<Widget> body;
    var queued = 0;
    if (board == null) {
      body = [Text(async.hasError ? l10n.opsQueueLoadFailed : '…', style: mute)];
    } else {
      // 與儀表板同一個分組：上半段逐筆列出、各帶自己的狀態徽章（等 repo 鎖的
      // 那筆徽章是「排隊」），下半段在這裡只報筆數
      final (:running, queued: waiting) = opsSplitRuns(board.activeRuns);
      queued = waiting.length;
      body = [
        if (running.isEmpty) Text(l10n.opsQueueNoneRunning, style: mute),
        for (final run in running)
          Padding(
            padding: const EdgeInsets.only(bottom: 6),
            child: OpsRunBrief(run: run),
          ),
      ];
    }

    return Container(
      width: double.infinity,
      padding: const EdgeInsets.fromLTRB(24, 8, 24, 8),
      decoration: BoxDecoration(
        color: s.bgSoft,
        border: Border(top: BorderSide(color: s.line)),
      ),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(children: [
            Expanded(
              child: MonoLabel(l10n.opsSectionQueue,
                  size: 10.5, letterSpacing: 1.6),
            ),
            if (board != null) Text(l10n.opsQueuedCount(queued), style: mute),
          ]),
          const SizedBox(height: 6),
          // 高度有上限：筆數多時在區塊裡捲，不把訊息區擠掉
          ConstrainedBox(
            constraints: BoxConstraints(maxHeight: widget.maxListHeight),
            child: SingleChildScrollView(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: body,
              ),
            ),
          ),
        ],
      ),
    );
  }
}
