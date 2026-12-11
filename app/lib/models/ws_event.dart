import 'package:flutter/foundation.dart';

import 'message.dart';
import 'question.dart';
import 'reaction.dart';

/// WS 伺服器事件。協定唯一定義處在 ws/ws_protocol.dart，
/// 這裡只放解碼後的資料形。
sealed class WsEvent {
  const WsEvent();
}

/// {"type": "messages", "room_id", "room_status", "messages": [...]}
/// 新訊息與既有訊息的狀態變更（釘選/刪除）共用此事件——
/// server 推的是完整快照，client 以 seq upsert 覆寫即可。
@immutable
class WsMessagesEvent extends WsEvent {
  const WsMessagesEvent({
    required this.roomId,
    required this.roomStatus,
    required this.messages,
  });

  final String roomId;
  final String? roomStatus;
  final List<Message> messages;
}

/// {"type": "questions", "room_id", "questions": [...]}
/// 只會推給被問的那個人（subscribe 時帶 participant_id 才會收到）。
/// server 推的是該人目前所有待答問題的完整快照，client 直接覆蓋。
@immutable
class WsQuestionsEvent extends WsEvent {
  const WsQuestionsEvent({required this.roomId, required this.questions});

  final String roomId;
  final List<Question> questions;
}

/// {"type": "questions_changed", "room_id"}
///
/// 房內問題集合（含 24 小時內已結束的）變動了。**只通知不帶內容**，
/// 收到後重抓列表；只推給人類訂閱者，訂閱當下不送。
@immutable
class WsQuestionsChangedEvent extends WsEvent {
  const WsQuestionsChangedEvent({required this.roomId});

  final String roomId;
}

/// {"type": "board", "room_id", "board_seq"}
///
/// 這個房掛著的任務板動了。**只帶水位，不帶內容**——內容照樣走
/// `GET /board` 的增量拉取，與 agent 那側同一個形狀。
///
/// ⚠️ **必須是獨立事件，不能夾在 `messages` 那包裡**：board 最常見的變動
/// （建卡、認領、改狀態）**一則訊息都不發**（設計文件 §4.3），夾帶的話
/// 水位只有在「剛好同時有人講話」時才捎得出去——而那是最不需要它的時候。
/// 同一個坑 `/updates` 踩過一次，退化量測是 1.3 秒 → 12 秒。
@immutable
class WsBoardEvent extends WsEvent {
  const WsBoardEvent({required this.roomId, required this.boardSeq});

  final String roomId;
  final int boardSeq;
}

/// {"type": "reaction", "room_id", "message_id", "reactions": [...]}
///
/// 某則訊息的表情回應變了。**不是訊息、不帶 seq**——不能推進任何 cursor，
/// 所以走獨立事件而不是夾在 `messages` 裡。`reactions` 是 Hub 以這條連線的
/// 身分算好的完整彙總（含 mine），直接覆蓋該則的表情。
@immutable
class WsReactionEvent extends WsEvent {
  const WsReactionEvent({
    required this.roomId,
    required this.messageId,
    required this.reactions,
  });

  final String roomId;
  final String messageId;
  final List<ReactionSummary> reactions;
}

/// {"type": "pong"}
class WsPongEvent extends WsEvent {
  const WsPongEvent();
}

/// 未知事件型別（向前相容：忽略但保留 raw type 供 log）。
class WsUnknownEvent extends WsEvent {
  const WsUnknownEvent(this.type);
  final String type;
}

/// {"type": "error", "room_id", "code", "message"}
///
/// Hub 拒絕這個房的訂閱。**必須看 `code` 而不是有沒有錯**——
/// `participant_kicked` 是「不要再看到這裡」的人為決定，該退場；
/// `participant_header_required` 只是「還不知道你是誰」，清掉本機身分
/// 會把版本／時序問題偽裝成身分問題（2026-08-29 踩過）。
@immutable
class WsErrorEvent extends WsEvent {
  const WsErrorEvent({
    required this.roomId,
    required this.code,
    required this.message,
  });

  final String roomId;
  final String code;
  final String message;

  /// 管理員把這個身分移出了房間——本機該跟著退場。
  bool get isKicked => code == 'participant_kicked';
}
