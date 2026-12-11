import 'package:dio/dio.dart';

import '../models/question.dart';
import 'api_client.dart';

class QuestionsApi {
  QuestionsApi(this._dio);

  final Dio _dio;

  /// 房內問題列表。``pendingOnly`` 為 false 時含已回答與已略過的。
  Future<List<Question>> listForRoom(
    String roomId, {
    bool pendingOnly = true,
    String? targetId,
  }) =>
      unwrap(() async {
        final res = await _dio.get<Map<String, dynamic>>(
          '/api/rooms/$roomId/questions',
          queryParameters: {
            if (pendingOnly) 'status': 'pending',
            'target_id': ?targetId,
          },
        );
        return ((res.data?['questions'] as List?) ?? const [])
            .map((e) => Question.fromJson(e as Map<String, dynamic>))
            .toList();
      });

  /// 房內全部狀態的問題（進行中＋已回答／過期／取消；Hub 只保留結束後
  /// 24 小時內的）。參數名集中在這一處，與 Hub 契約對不上時只改這裡。
  Future<List<Question>> listAllForRoom(String roomId,
          {required String participantId}) =>
      unwrap(() async {
        final res = await _dio.get<Map<String, dynamic>>(
          '/api/rooms/$roomId/questions',
          queryParameters: {'status': 'all'},
          // Hub 的 list_questions 要房內身分；漏帶回 401 participant_header_required
          options: Options(headers: {'X-Participant-Id': participantId}),
        );
        return ((res.data?['questions'] as List?) ?? const [])
            .map((e) => Question.fromJson(e as Map<String, dynamic>))
            .toList();
      });

  /// 回答一題。``kind`` 為 option / free_text / skip。
  ///
  /// skip 是「不在這裡回答」的明確表態，與放著不管（逾時）不同——
  /// agent 收到 skip 會改用它原本的方式問，收到逾時則會繼續等。
  /// [selected] 是複選題選了哪些 label（單選題留空，用 [answer] 就好）。
  /// [attachmentIds] 是隨答案附上的檔案——UI 問題直接給截圖，比打三段字快。
  ///
  /// [extra] 是複選之外自己補的話，**只能與 `kind='option'` 一起送**
  /// （`free_text` 帶它會拿 422 `extra_needs_option`：那時補充本身就是答案，
  /// 兩個欄位都填會讓「哪一份才算數」沒有答案）。
  /// Hub 收下後 `answer_options` 仍只有真選項——結構不變，讀它的 agent
  /// 對「他是從我給的清單裡選的」那份信任不會被稀釋。
  Future<void> answer(
    String questionId, {
    required String kind,
    String answer = '',
    String extra = '',
    List<String> selected = const [],
    List<String> attachmentIds = const [],
    required String participantId,
  }) =>
      unwrap(() async {
        await _dio.post<Map<String, dynamic>>(
          '/api/questions/$questionId/answer',
          data: {
            'kind': kind,
            'answer': answer,
            'extra': extra,
            'selected': selected,
            'attachment_ids': attachmentIds,
          },
          options: Options(headers: {'X-Participant-Id': participantId}),
        );
      });
}
