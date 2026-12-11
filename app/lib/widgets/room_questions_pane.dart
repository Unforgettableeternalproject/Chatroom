import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../api/attachments_api.dart';
import '../core/errors/api_exception.dart';
import '../core/theme/uep_theme.dart';
import '../core/theme/uep_tokens.dart';
import '../l10n/l10n.dart';
import '../models/participant.dart';
import '../models/question.dart';
import '../state/app_providers.dart';
import '../state/room_questions_all_provider.dart';
import 'kind_badge.dart';
import 'question_card.dart';
import 'reveal.dart';

/// 右側欄的「問題」窗格：本房所有 agent 對人類的提問。
///
/// 進行中在前、已結束在後並淡化。任何人類都能點開作答，不是被問的人
/// 作答就是代答（由 Hub 判定並回 `is_proxy`）。
class RoomQuestionsPane extends ConsumerStatefulWidget {
  const RoomQuestionsPane({
    super.key,
    required this.roomId,
    required this.members,
    required this.myId,
    required this.collapsed,
    required this.onToggle,
    this.archived = false,
  });

  /// 收合狀態由外層持有：展開時外層要給它 `Expanded`，那是 Column 的
  /// 直接子節點才能設的，這個 widget 自己換不了。
  final bool collapsed;
  final VoidCallback onToggle;

  final String roomId;
  final List<Participant> members;
  final String? myId;
  final bool archived;

  @override
  ConsumerState<RoomQuestionsPane> createState() => _RoomQuestionsPaneState();
}

class _RoomQuestionsPaneState extends ConsumerState<RoomQuestionsPane> {
  final _open = <String>{};

  Future<void> _respond(String id, String kind, String answer,
      [List<String> selected = const [],
      List<String> attachmentIds = const [],
      String extra = '']) async {
    final myId = widget.myId;
    if (myId == null) return;
    try {
      await ref.read(questionsApiProvider).answer(
            id,
            kind: kind,
            answer: answer,
            extra: extra,
            selected: selected,
            attachmentIds: attachmentIds,
            participantId: myId,
          );
    } on ApiException catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
            content: Text(AppLocalizations.of(context).chatAnswerFailed(e.message))));
      }
    } finally {
      // 失敗也要重抓：409 已被別人答掉時，列表要跟上
      ref.invalidate(roomAllQuestionsProvider(widget.roomId));
    }
  }

  Future<List<UploadedAttachment>> _pickFiles() async {
    final myId = widget.myId;
    if (myId == null) return const [];
    final files = await FilePicker.pickFiles();
    final api = ref.read(attachmentsApiProvider);
    final out = <UploadedAttachment>[];
    for (final f in files) {
      final path = f.path;
      if (path == null) continue;
      try {
        out.add(await api.uploadPath(widget.roomId,
            participantId: myId, path: path, filename: f.name));
      } on ApiException catch (e) {
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(SnackBar(
              content: Text(
                  AppLocalizations.of(context).chatUploadFailedNamed(f.name, e.message))));
        }
      }
    }
    return out;
  }

  String _nameOf(String? id, String? given, String fallback) {
    if (given != null) return given;
    if (id != null) {
      for (final p in widget.members) {
        if (p.id == id) return p.displayName;
      }
    }
    return fallback;
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final all =
        ref.watch(roomAllQuestionsProvider(widget.roomId)).value ?? const [];
    final pending = all.where((q) => q.isPending).toList();
    final ended = all.where((q) => !q.isPending).toList();
    final canAnswer = widget.myId != null && !widget.archived;

    final header = InkWell(
      onTap: widget.onToggle,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(14, 10, 10, 10),
        child: Row(children: [
          Flexible(
            child: MonoLabel(l10n.qPanelTitle,
                size: 9, color: UepColors.gold, letterSpacing: 1.6),
          ),
          if (pending.isNotEmpty) ...[
            const SizedBox(width: 8),
            Container(
              padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 1),
              decoration: BoxDecoration(
                color: UepColors.gold.withValues(alpha: .16),
                borderRadius: BorderRadius.circular(8),
              ),
              child: Text(l10n.qPanelOpenCount(pending.length),
                  style: UepText.mono(size: 10, color: UepColors.gold)),
            ),
          ],
          const Spacer(),
          Icon(widget.collapsed ? Icons.expand_less : Icons.expand_more,
              size: 15, color: s.inkMute),
        ]),
      ),
    );

    final list = all.isEmpty
        ? Center(
            child: Text(l10n.qPanelEmpty,
                style: UepText.mono(size: 10, color: s.inkMute)))
        : ListView(
            padding: const EdgeInsets.fromLTRB(8, 0, 8, 8),
            children: [
              for (final q in pending) _row(q, canAnswer, faded: false),
              for (final q in ended) _row(q, canAnswer, faded: true),
            ],
          );

    return Container(
      decoration: BoxDecoration(border: Border(top: BorderSide(color: s.line))),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          header,
          if (!widget.collapsed) Expanded(child: list),
        ],
      ),
    );
  }

  Widget _row(Question q, bool canAnswer, {required bool faded}) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final asker = q.askerName ?? '?';
    final target = _nameOf(q.targetId, q.targetName, l10n.qTargetAnyone);
    final (statusLabel, statusColor) = switch (q.status) {
      'pending' => (l10n.qStatusPending, UepColors.gold),
      'answered' => (l10n.qStatusAnswered, UepColors.success),
      'skipped' => (l10n.qStatusSkipped, s.inkMute),
      'expired' => (l10n.qStatusExpired, s.inkMute),
      'cancelled' => (l10n.qStatusCancelled, s.inkMute),
      _ => (q.status, s.inkMute),
    };
    final answerer = q.answeredByName ??
        (q.answeredBy == null ? null : _nameOf(q.answeredBy, null, ''));
    final opened = _open.contains(q.id);
    final tappable = q.isPending && canAnswer;

    final body = Container(
      margin: const EdgeInsets.only(top: 6),
      decoration: BoxDecoration(
        color: s.bgCard,
        borderRadius: BorderRadius.circular(8),
        border: Border.all(color: s.line),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          InkWell(
            borderRadius: BorderRadius.circular(8),
            onTap: tappable
                ? () => setState(() {
                      if (!_open.remove(q.id)) _open.add(q.id);
                    })
                : null,
            child: Padding(
              padding: const EdgeInsets.all(10),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(children: [
                    Expanded(
                      child: Text(l10n.qAskerToTarget(asker, target),
                          overflow: TextOverflow.ellipsis,
                          style: UepText.mono(
                              size: 10, color: s.inkMute, letterSpacing: 1.0)),
                    ),
                    const SizedBox(width: 6),
                    Text(statusLabel,
                        style: UepText.mono(size: 10, color: statusColor)),
                  ]),
                  const SizedBox(height: 5),
                  Text(q.prompt,
                      maxLines: opened ? null : 3,
                      overflow: opened ? null : TextOverflow.ellipsis,
                      style: UepText.sans(size: 13, color: s.ink)),
                  if (q.status == 'answered' && answerer != null) ...[
                    const SizedBox(height: 5),
                    Text(
                      q.isProxy
                          ? l10n.qProxyAnsweredBy(answerer)
                          : l10n.qAnsweredBy(answerer),
                      overflow: TextOverflow.ellipsis,
                      style: UepText.mono(
                          size: 10,
                          color: q.isProxy ? UepColors.gold : s.inkMute),
                    ),
                  ],
                ],
              ),
            ),
          ),
          if (tappable)
            UepExpand(
              expanded: opened,
              child: opened
                  ? QuestionCard(
                      question: q,
                      showAsker: false,
                      onAnswer: (kind, answer, selected, files, extra) =>
                          _respond(q.id, kind, answer, selected, files, extra),
                      onSkip: () => _respond(q.id, 'skip', ''),
                      onPickFiles: _pickFiles,
                    )
                  : const SizedBox(width: double.infinity),
            ),
        ],
      ),
    );
    return faded ? Opacity(opacity: .5, child: body) : body;
  }
}
