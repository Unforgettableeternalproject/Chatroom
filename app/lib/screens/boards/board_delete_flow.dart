import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../core/errors/api_exception.dart';
import '../../core/host_reason.dart';
import '../../core/theme/uep_theme.dart';
import '../../core/theme/uep_tokens.dart';
import '../../l10n/l10n.dart';
import '../../state/app_providers.dart';
import '../../state/board_providers.dart';
import '../../widgets/host_reason.dart';
import '../../widgets/uep_button.dart';

/// 永久刪除一塊板的確認與呼叫，板列表與板頁的「放棄」共用。
///
/// [abandon] ＝ 從沒掛過房的板（Hub `outcome_block_reason == never_attached`）：
/// 它宣告不了結局，所以直接刪、不列入已收尾。其餘情況 Hub 只放行已收尾的板。
///
/// 回 true ＝ 已刪除；取消或失敗回 false（失敗已用 SnackBar 說明）。
Future<bool> confirmAndDeleteBoard(
  BuildContext context,
  WidgetRef ref, {
  required String boardId,
  required String boardName,
  bool abandon = false,
}) async {
  final s = context.uep;
  final l10n = AppLocalizations.of(context);
  final messenger = ScaffoldMessenger.of(context);
  final reasonCtl = ref.read(hostViewProvider) ? TextEditingController() : null;
  final ok = await showDialog<bool>(
    context: context,
    builder: (context) => AlertDialog(
      title: Text(abandon ? l10n.boardAbandonTitle : l10n.boardDeleteTitle,
          style: UepText.pageTitle(color: s.inkTitle)),
      content: Column(mainAxisSize: MainAxisSize.min, children: [
        Align(
          alignment: Alignment.centerLeft,
          child: Text(
              abandon
                  ? l10n.boardAbandonBody(boardName)
                  : l10n.boardDeleteBody(boardName),
              style: UepText.serif(size: 14.5, color: s.inkSoft, height: 1.6)),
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
          label: abandon ? l10n.boardAbandonAction : l10n.boardDeleteAction,
          variant: UepButtonVariant.danger,
          small: true,
          onPressed: () => Navigator.of(context).pop(true),
        ),
      ],
    ),
  );
  if (ok != true) return false;
  try {
    await runWithHostReason(
      reasonCtl?.text,
      () => ref.read(boardsApiProvider).delete(boardId,
          sessionKey: ref.read(appConfigProvider).deviceKey),
    );
    for (final v in ['active', 'settled']) {
      ref.invalidate(boardLibraryProvider(v));
    }
    messenger.showSnackBar(
        SnackBar(content: Text(l10n.boardDeletedDone(boardName))));
    return true;
  } on ApiException catch (e) {
    messenger.showSnackBar(SnackBar(content: Text(e.message)));
    return false;
  }
}
