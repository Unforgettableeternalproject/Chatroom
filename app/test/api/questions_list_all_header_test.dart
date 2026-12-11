import 'dart:typed_data';

import 'package:chatroom_app/api/questions_api.dart';
import 'package:dio/dio.dart';
import 'package:flutter_test/flutter_test.dart';

/// 依有沒有 X-Participant-Id 回應，模擬 Hub 的 `_member_or_403`：
/// 沒帶就 401 participant_header_required。
class _HubLike implements HttpClientAdapter {
  final List<RequestOptions> seen = [];

  @override
  Future<ResponseBody> fetch(
      RequestOptions options, Stream<Uint8List>? _, Future<void>? _) async {
    seen.add(options);
    if (options.headers['X-Participant-Id'] == null) {
      return ResponseBody.fromString(
          '{"detail":{"code":"participant_header_required","message":"x"}}',
          401,
          headers: {
            Headers.contentTypeHeader: [Headers.jsonContentType],
          });
    }
    return ResponseBody.fromString(
        '{"questions":[{"id":"q1","room_id":"r1","prompt":"p",'
        '"status":"expired","target_id":"h1","target_name":"Bernie"}]}',
        200,
        headers: {
          Headers.contentTypeHeader: [Headers.jsonContentType],
        });
  }

  @override
  void close({bool force = false}) {}
}

void main() {
  test('listAllForRoom 帶 X-Participant-Id 與 status=all——漏帶 Hub 回 401', () async {
    final hub = _HubLike();
    final dio = Dio(BaseOptions(baseUrl: 'http://test'))
      ..httpClientAdapter = hub;
    final qs = await QuestionsApi(dio).listAllForRoom('r1', participantId: 'p1');
    expect(qs.single.status, 'expired');
    expect(hub.seen.single.headers['X-Participant-Id'], 'p1');
    expect(hub.seen.single.queryParameters['status'], 'all');
  });
}
