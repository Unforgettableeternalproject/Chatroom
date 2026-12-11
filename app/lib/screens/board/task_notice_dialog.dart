import 'package:flutter/material.dart';

import '../../core/errors/api_exception.dart';
import '../../core/theme/uep_theme.dart';
import '../../core/theme/uep_tokens.dart';
import '../../l10n/l10n.dart';
import '../../models/board.dart';
import '../../widgets/uep_button.dart';

/// 「通知相關人」對話框：輸入內容、可選指定對象（預設該卡的相關人）。
/// 取消回 null。
Future<({String text, String targetActorKey})?> showTaskNoticeDialog(
  BuildContext context, {
  required BoardTask task,
  required BoardSnapshot snap,
}) =>
    showDialog<({String text, String targetActorKey})>(
      context: context,
      builder: (_) => _TaskNoticeDialog(task: task, snap: snap),
    );

/// 通知失敗的短文案。先看 code，沒有對應的才退回 server 的訊息。
String taskNoticeErrorText(AppLocalizations l10n, ApiException e) {
  if (e is RoomArchivedException || e.code == 'room_archived') {
    return l10n.boardDirectiveRoomArchived;
  }
  return switch (e.code) {
    'not_board_supervisor' => l10n.boardTaskNotifyNotSupervisor,
    'task_not_found' || 'not_found' => l10n.boardTaskNotifyTaskGone,
    'validation_error' || 'text_empty' => l10n.boardTaskNotifyEmpty,
    _ => e.message,
  };
}

class _TaskNoticeDialog extends StatefulWidget {
  const _TaskNoticeDialog({required this.task, required this.snap});

  final BoardTask task;
  final BoardSnapshot snap;

  @override
  State<_TaskNoticeDialog> createState() => _TaskNoticeDialogState();
}

class _TaskNoticeDialogState extends State<_TaskNoticeDialog> {
  final _text = TextEditingController();
  String _target = '';

  @override
  void dispose() {
    _text.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final members = widget.snap.members.values.toList();
    final canSend = _text.text.trim().isNotEmpty;
    return AlertDialog(
      title: Text(widget.task.title,
          maxLines: 2,
          overflow: TextOverflow.ellipsis,
          style: UepText.pageTitle(color: s.inkTitle)),
      content: SizedBox(
        width: 380,
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          DropdownButtonFormField<String>(
            initialValue: _target,
            isExpanded: true,
            decoration: const InputDecoration(
                isDense: true, border: OutlineInputBorder()),
            style: UepText.sans(size: 13, color: s.ink),
            onChanged: (v) => setState(() => _target = v ?? ''),
            items: [
              DropdownMenuItem(
                value: '',
                child: Text(l10n.boardTaskNotifyTargetDefault,
                    overflow: TextOverflow.ellipsis),
              ),
              for (final m in members)
                DropdownMenuItem(
                  value: m.actorKey,
                  child: Text(m.displayName, overflow: TextOverflow.ellipsis),
                ),
            ],
          ),
          const SizedBox(height: 10),
          TextField(
            controller: _text,
            autofocus: true,
            maxLines: 4,
            maxLength: 4096,
            onChanged: (_) => setState(() {}),
            style: UepText.sans(size: 13.5, color: s.ink),
            decoration: InputDecoration(
              hintText: l10n.boardTaskNotifyHint,
              border: const OutlineInputBorder(),
              isDense: true,
            ),
          ),
        ]),
      ),
      actions: [
        UepButton(
          label: l10n.commonCancel,
          variant: UepButtonVariant.outline,
          small: true,
          onPressed: () => Navigator.of(context).pop(),
        ),
        UepButton(
          label: l10n.boardTaskNotifySend,
          small: true,
          onPressed: canSend
              ? () => Navigator.of(context)
                  .pop((text: _text.text.trim(), targetActorKey: _target))
              : null,
        ),
      ],
    );
  }
}
