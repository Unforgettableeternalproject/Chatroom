import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../models/question.dart';

/// 使用者在問題窗格選了要「代答」的題目，**依房間分開**。
///
/// 窗格只做清單，作答的卡片放在聊天輸入框上方（與本人的待答題同位置），
/// 兩邊不在同一棵 widget 樹，所以選中的題目放在這裡交接。
/// 只在記憶體：它是「這一刻我打算回答這題」，不是偏好。
class ProxyQuestions extends Notifier<Map<String, Map<String, ProxyEntry>>> {
  @override
  Map<String, Map<String, ProxyEntry>> build() => const {};

  Map<String, ProxyEntry> of(String roomId) => state[roomId] ?? const {};

  /// [targetName] 由窗格從成員表查好帶來——輸入框那邊不一定拿得到成員表。
  void add(String roomId, Question q, {String? targetName}) {
    state = {
      ...state,
      roomId: {
        ...of(roomId),
        q.id: (question: q, targetName: targetName),
      },
    };
  }

  void remove(String roomId, String questionId) {
    final cur = of(roomId);
    if (!cur.containsKey(questionId)) return;
    final next = {...cur}..remove(questionId);
    state = {...state}..[roomId] = next;
  }
}

typedef ProxyEntry = ({Question question, String? targetName});

final proxyQuestionsProvider =
    NotifierProvider<ProxyQuestions, Map<String, Map<String, ProxyEntry>>>(
        ProxyQuestions.new);

/// 要求輸入框上方那張卡「看過來」：本人點窗格裡自己的題目時，卡片本來
/// 就在，只需展開並捲到它。[nonce] 讓同一題連點兩次也能再觸發一次。
class QuestionFocusRequest {
  const QuestionFocusRequest(this.roomId, this.questionId, this.nonce);
  final String roomId;
  final String questionId;
  final int nonce;
}

class QuestionFocus extends Notifier<QuestionFocusRequest?> {
  int _n = 0;

  @override
  QuestionFocusRequest? build() => null;

  void request(String roomId, String questionId) =>
      state = QuestionFocusRequest(roomId, questionId, ++_n);
}

final questionFocusProvider =
    NotifierProvider<QuestionFocus, QuestionFocusRequest?>(QuestionFocus.new);
