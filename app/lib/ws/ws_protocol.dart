import 'dart:convert';

import '../models/message.dart';
import '../models/question.dart';
import '../models/reaction.dart';
import '../models/ws_event.dart';

/// WS 協定的唯一定義處。server 的 /ws 是純 JSON text frame：
/// 指令 subscribe / unsubscribe / ping，事件 messages / pong。
class WsProtocol {
  WsProtocol._();

  /// ``participantId`` 帶了才會收到 questions 事件——提問是定向的，
  /// server 只推給被問的那個人。
  static String subscribe(String roomId, int afterSeq, {String? participantId}) =>
      jsonEncode({
        'type': 'subscribe',
        'room_id': roomId,
        'after_seq': afterSeq,
        if (participantId != null && participantId.isNotEmpty)
          'participant_id': participantId,
      });

  static String unsubscribe(String roomId) =>
      jsonEncode({'type': 'unsubscribe', 'room_id': roomId});

  static String ping() => jsonEncode({'type': 'ping'});

  static WsEvent decode(String raw) {
    final data = jsonDecode(raw);
    if (data is! Map<String, dynamic>) return const WsUnknownEvent('?');
    switch (data['type']) {
      case 'messages':
        return WsMessagesEvent(
          roomId: data['room_id'] as String,
          roomStatus: data['room_status'] as String?,
          messages: ((data['messages'] as List?) ?? const [])
              .map((e) => Message.fromJson(e as Map<String, dynamic>))
              .toList(),
        );
      case 'questions':
        return WsQuestionsEvent(
          roomId: data['room_id'] as String,
          questions: ((data['questions'] as List?) ?? const [])
              .map((e) => Question.fromJson(e as Map<String, dynamic>))
              .toList(),
        );
      case 'questions_changed':
        return WsQuestionsChangedEvent(
            roomId: (data['room_id'] as String?) ?? '');
      case 'error':
        // Hub 拒絕這個房的訂閱。原本沒有這個 case，於是它掉進 unknown 被
        // 安靜忽略——被踢的人畫面上什麼事都沒發生，內容照樣看得到，
        // 只是從此不再有新訊息（Hub 那半有做，App 這半沒接）。
        return WsErrorEvent(
          roomId: (data['room_id'] as String?) ?? '',
          code: (data['code'] as String?) ?? '',
          message: (data['message'] as String?) ?? '',
        );
      case 'board':
        return WsBoardEvent(
          roomId: (data['room_id'] as String?) ?? '',
          boardSeq: (data['board_seq'] as int?) ?? 0,
        );
      case 'reaction':
        return WsReactionEvent(
          roomId: (data['room_id'] as String?) ?? '',
          messageId: (data['message_id'] as String?) ?? '',
          reactions: ReactionSummary.listFromJson(data['reactions']),
        );
      case 'pong':
        return const WsPongEvent();
      default:
        return WsUnknownEvent('${data['type']}');
    }
  }

  /// http(s) base URL → ws(s) /ws URL（token 走 query string，
  /// ⚠️ 這條 URL 絕不可進 log——redacting_logger 會遮，但別依賴它）。
  static Uri wsUri(String baseUrl, String? token,
      {bool hostView = false, String path = '/ws', String? sessionKey}) {
    final base = Uri.parse(baseUrl);
    return base.replace(
      scheme: base.scheme == 'https' ? 'wss' : 'ws',
      path: path,
      queryParameters: {
        if (token != null && token.isNotEmpty) 'token': token,
        // 主持人視角要跟著走 WS——這是主要的讀取通道，REST 那半開了而
        // 這裡沒開，主持人打開別人的房會看到歷史但收不到任何新訊息，
        // 那比看不到更難查
        if (hostView) 'host_view': '1',
        // /ws/inbox 必須帶：沒有 session_key 且非主持人會被關 4400
        if (sessionKey != null && sessionKey.isNotEmpty)
          'session_key': sessionKey,
      },
    );
  }
}
