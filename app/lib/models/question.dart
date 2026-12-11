import 'package:flutter/foundation.dart';

import '../core/util/relative_time.dart';

/// agent 向人類提出的問題選項。
@immutable
class QuestionOption {
  const QuestionOption({required this.label, this.description = ''});

  final String label;
  final String description;

  factory QuestionOption.fromJson(Map<String, dynamic> json) => QuestionOption(
        label: (json['label'] as String?) ?? '',
        description: (json['description'] as String?) ?? '',
      );
}

/// agent 向指定人類提出的問題。
///
/// 刻意不在訊息流裡——它是定向的，只會出現在被問的那個人的畫面上。
/// 房內其他 agent 查得到（避免重複發問），但 UI 不顯示不是問自己的題目。
@immutable
class Question {
  const Question({
    required this.id,
    required this.roomId,
    required this.prompt,
    required this.status,
    required this.createdAt,
    this.options = const [],
    this.allowFreeText = true,
    this.multiSelect = false,
    this.askerName,
    this.answer,
    this.answerKind,
    this.targetId,
    this.targetName,
    this.answeredBy,
    this.answeredByName,
    this.isProxy = false,
    this.expiresAt,
  });

  final String id;
  final String roomId;
  final String prompt;

  /// pending / answered / skipped
  final String status;
  final String createdAt;
  final List<QuestionOption> options;

  /// false 時只能從 options 選，不能自己打字。
  final bool allowFreeText;

  /// true 時可以複選。舊版 Hub 不回這個欄位，那時一律當單選——那是這個
  /// 設定存在之前的行為。
  final bool multiSelect;
  final String? askerName;
  final String? answer;

  /// option / free_text
  final String? answerKind;

  /// 被問的人（participant id）。空＝沒指定對象。
  final String? targetId;

  /// Hub 若直接帶對象名字就用它；否則由 UI 回成員表查 [targetId]。
  final String? targetName;

  /// 實際回答的人。舊版 Hub 不回這幾個欄位，缺值時一律當沒有。
  final String? answeredBy;
  final String? answeredByName;

  /// 回答的人不是被問的人（代答）。
  final bool isProxy;

  /// 到期時間（ISO）。空＝不會過期。
  final String? expiresAt;

  /// 還在等回答。**過期但還沒落庫的不算**——server 的 sweeper 有空窗，
  /// 狀態仍是 pending 時畫面不該讓人展開去答一個已經不收的題目。
  bool get isPending {
    if (status != 'pending') return false;
    final until = parseIso(expiresAt);
    return until == null || until.isAfter(DateTime.now());
  }

  factory Question.fromJson(Map<String, dynamic> json) => Question(
        id: json['id'] as String,
        roomId: (json['room_id'] as String?) ?? '',
        prompt: (json['prompt'] as String?) ?? '',
        status: (json['status'] as String?) ?? 'pending',
        createdAt: (json['created_at'] as String?) ?? '',
        multiSelect: (json['multi_select'] as bool?) ?? false,
        options: ((json['options'] as List?) ?? const [])
            .map((e) => QuestionOption.fromJson(e as Map<String, dynamic>))
            .toList(),
        allowFreeText: (json['allow_free_text'] as bool?) ?? true,
        askerName: json['asker_name'] as String?,
        answer: json['answer'] as String?,
        answerKind: json['answer_kind'] as String?,
        targetId: _nonEmpty(json['target_id']),
        targetName: _nonEmpty(json['target_name']),
        answeredBy: _nonEmpty(json['answered_by']),
        answeredByName: _nonEmpty(json['answered_by_name']),
        isProxy: (json['is_proxy'] as bool?) ?? false,
        expiresAt: _nonEmpty(json['expires_at']),
      );

  static String? _nonEmpty(Object? v) =>
      v is String && v.isNotEmpty ? v : null;
}
