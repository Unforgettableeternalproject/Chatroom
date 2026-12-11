import 'package:flutter/material.dart';

import '../../core/theme/uep_theme.dart';
import '../../core/theme/uep_tokens.dart';
import '../../l10n/l10n.dart';
import '../../widgets/uep_button.dart';
import 'board_dependency_picker.dart';
import '../../widgets/uep_tap.dart';

/// 建立 Objective / Checklist / Task 的對話框（設計稿 artboard 04）。
///
/// 三層共用同一個表單，差別只在標題文字與「要不要問優先度」——三個各寫一份
/// 的話，改一次欄位就要記得改三個地方，而漏掉的那個不會有任何地方報錯。
class BoardCreateResult {
  const BoardCreateResult({
    required this.title,
    this.description = '',
    this.priority = 'normal',
    this.dependsOn,
    this.affects,
  });

  final String title;
  final String description;
  final String priority;

  /// 建立時設定的依賴／影響（task id）；沒設定為 null（不送）。
  final List<String>? dependsOn;
  final List<String>? affects;
}

Future<BoardCreateResult?> showBoardCreateDialog(
  BuildContext context, {
  required String kind,
  String? parentTitle,
  String? initialTitle,
  DependencyEditSpec? dependencies,
}) =>
    showDialog<BoardCreateResult>(
      context: context,
      builder: (_) => _BoardCreateDialog(
          kind: kind,
          parentTitle: parentTitle,
          initialTitle: initialTitle,
          dependencies: dependencies),
    );

class _BoardCreateDialog extends StatefulWidget {
  const _BoardCreateDialog(
      {required this.kind,
      this.parentTitle,
      this.initialTitle,
      this.dependencies});

  /// 只有建立卡片時給：多出「依賴」「影響」兩欄。
  final DependencyEditSpec? dependencies;

  /// objective / checklist / task
  final String kind;

  /// 它會被放進哪裡（「Board 功能上線 › Hub 端」）。三層樹裡「這張卡會長在
  /// 哪」是最容易搞錯的一件事，所以寫在標題底下而不是讓人自己記。
  final String? parentTitle;

  /// 預先填好的標題。從一則訊息建卡時就是那句話——**還是可以改**，
  /// 訊息本身多半不是一個好的任務名，但要人從空白開始打會讓這條路徑
  /// 變得比複製貼上還麻煩。
  final String? initialTitle;

  @override
  State<_BoardCreateDialog> createState() => _BoardCreateDialogState();
}

class _BoardCreateDialogState extends State<_BoardCreateDialog> {
  late final _title = TextEditingController(text: widget.initialTitle ?? '');
  final _description = TextEditingController();
  String _priority = 'normal';
  List<String> _dependsOn = [];
  List<String> _affects = [];

  @override
  void dispose() {
    _title.dispose();
    _description.dispose();
    super.dispose();
  }

  void _submit() {
    final title = _title.text.trim();
    if (title.isEmpty) return;
    Navigator.of(context).pop(BoardCreateResult(
      title: title,
      description: _description.text.trim(),
      priority: _priority,
      dependsOn: _dependsOn.isEmpty ? null : _dependsOn,
      affects: _affects.isEmpty ? null : _affects,
    ));
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final heading = switch (widget.kind) {
      'objective' => l10n.boardCreateObjectiveTitle,
      'checklist' => l10n.boardCreateChecklistTitle,
      _ => l10n.boardCreateTaskTitle,
    };

    return AlertDialog(
      title: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(heading, style: UepText.pageTitle(color: s.inkTitle)),
          if (widget.parentTitle != null) ...[
            const SizedBox(height: 4),
            Text(widget.parentTitle!,
                style: UepText.mono(size: 10.5, color: s.inkMute)),
          ],
        ],
      ),
      content: SizedBox(
        width: 420,
        child: SingleChildScrollView(
          child: Column(mainAxisSize: MainAxisSize.min, children: [
            _field(l10n.commonTitleField, _title),
            const SizedBox(height: 14),
            _field(l10n.boardCreateDescriptionField, _description, lines: 3),
            if (widget.kind == 'task') ...[
              const SizedBox(height: 14),
              Align(
                alignment: Alignment.centerLeft,
                child: Text(l10n.boardCreatePriority,
                    style: UepText.fieldLabel(color: s.inkSoft)),
              ),
              const SizedBox(height: 7),
              Row(
                children: [
                  for (final p in [
                    ('low', l10n.boardPriorityLow),
                    ('normal', l10n.boardPriorityNormal),
                    ('high', l10n.boardPriorityHigh),
                  ]) ...[
                    _PriorityChip(
                      label: p.$2,
                      selected: _priority == p.$1,
                      onTap: () => setState(() => _priority = p.$1),
                    ),
                    const SizedBox(width: 8),
                  ],
                ],
              ),
              if (widget.dependencies != null) ...[
                const SizedBox(height: 14),
                DependencyField(
                  label: l10n.boardDependsOnLabel,
                  selected: _dependsOn,
                  spec: widget.dependencies!,
                  excluded: _affects,
                  onChanged: (v) => setState(() => _dependsOn = v),
                ),
                const SizedBox(height: 12),
                DependencyField(
                  label: l10n.boardAffectsLabel,
                  selected: _affects,
                  spec: widget.dependencies!,
                  excluded: _dependsOn,
                  onChanged: (v) => setState(() => _affects = v),
                ),
              ],
            ],
          ]),
        ),
      ),
      actions: [
        UepButton(
          label: l10n.commonCancel,
          variant: UepButtonVariant.outline,
          onPressed: () => Navigator.of(context).pop(),
        ),
        UepButton(label: l10n.commonCreate, onPressed: _submit),
      ],
    );
  }

  Widget _field(String label, TextEditingController controller,
      {String? hint, int lines = 1}) {
    final s = context.uep;
    return Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
      Text(label,
          style: UepText.fieldLabel(color: s.inkSoft)),
      const SizedBox(height: 7),
      Container(
        decoration: BoxDecoration(
          color: s.bgSunken,
          border: Border.all(color: s.hairlineStrong),
          borderRadius: BorderRadius.circular(8),
        ),
        padding: const EdgeInsets.symmetric(horizontal: 12),
        child: TextField(
          controller: controller,
          maxLines: lines,
          autofocus: lines == 1,
          onSubmitted: lines == 1 ? (_) => _submit() : null,
          style: UepText.serif(size: 14, color: s.ink, height: 1.6),
          decoration: InputDecoration(
            isDense: true,
            border: InputBorder.none,
            hintText: hint,
            hintStyle: UepText.serif(size: 13, color: s.inkMute),
            contentPadding: const EdgeInsets.symmetric(vertical: 12),
          ),
        ),
      ),
    ]);
  }
}

class _PriorityChip extends StatelessWidget {
  const _PriorityChip({
    required this.label,
    required this.selected,
    required this.onTap,
  });

  final String label;
  final bool selected;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    return UepTap(
      onTap: onTap,
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 6),
        decoration: BoxDecoration(
          color: selected ? UepColors.gold.withValues(alpha: .12) : null,
          border: Border.all(
              color: selected ? UepColors.gold : s.hairlineStrong),
          borderRadius: BorderRadius.circular(3),
        ),
        child: Text(label,
            style: UepText.mono(
                size: 11.5, color: selected ? UepColors.gold : s.ink)),
      ),
    );
  }
}
