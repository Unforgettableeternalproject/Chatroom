import 'dart:convert';
import 'dart:typed_data';

import 'package:chatroom_app/api/board_api.dart';
import 'package:dio/dio.dart';
import 'package:flutter_test/flutter_test.dart';

/// 檔案庫三支 API 的請求形狀。
///
/// 🔴 PATCH 只送有給的欄位：Hub 把 `null` 當成非法並回 422
/// `board_file_patch_empty`，沒要改的欄位送 null 會讓整次改動被拒。
class _Stub implements HttpClientAdapter {
  _Stub(this.body);

  final Map<String, dynamic> body;
  final List<RequestOptions> seen = [];

  @override
  Future<ResponseBody> fetch(
      RequestOptions options, Stream<Uint8List>? _, Future<void>? _) async {
    seen.add(options);
    return ResponseBody.fromString(jsonEncode(body), 200, headers: {
      Headers.contentTypeHeader: [Headers.jsonContentType],
    });
  }

  @override
  void close({bool force = false}) {}
}

BoardsApi _api(_Stub stub) =>
    BoardsApi(Dio(BaseOptions(baseUrl: 'http://test'))..httpClientAdapter = stub);

Map<String, dynamic> _file() => {
      'attachment_id': 'a1',
      'filename': 'run.log',
      'mime': 'text/plain',
      'size': 1,
    };

void main() {
  test('清單：GET /files，include_hidden=1，身分只帶有給的那一個', () async {
    final stub = _Stub({'board_id': 'b1', 'files': [_file()]});
    final files = await _api(stub)
        .boardFiles('b1', includeHidden: true, sessionKey: 'sk');
    final req = stub.seen.single;
    expect(req.method, 'GET');
    expect(req.path, '/api/boards/b1/files');
    expect(req.queryParameters, {'include_hidden': 1});
    expect(req.headers['X-Session-Key'], 'sk');
    expect(req.headers.containsKey('X-Participant-Id'), isFalse);
    expect(files.single.attachmentId, 'a1');
  });

  test('清單：不要隱藏的就不帶 include_hidden；房軸帶 participant', () async {
    final stub = _Stub({'files': []});
    await _api(stub).boardFiles('b1', participantId: 'p1');
    final req = stub.seen.single;
    expect(req.queryParameters, isEmpty);
    expect(req.headers['X-Participant-Id'], 'p1');
    expect(req.headers.containsKey('X-Session-Key'), isFalse);
  });

  test('登記：POST /files，body 只有 attachment_id', () async {
    final stub = _Stub({'file': _file(), 'created': true, 'board_seq': 5});
    final r = await _api(stub)
        .registerBoardFile('b1', attachmentId: 'a1', participantId: 'p1');
    final req = stub.seen.single;
    expect(req.method, 'POST');
    expect(req.path, '/api/boards/b1/files');
    expect((req.data as Map), {'attachment_id': 'a1'});
    expect(req.headers['X-Participant-Id'], 'p1');
    expect(r.created, isTrue);
    expect(r.boardSeq, 5);
  });

  test('改動：PATCH /files/{attachment_id}，只送有給的欄位', () async {
    final stub = _Stub({'file': _file(), 'changed': true, 'board_seq': 6});
    await _api(stub)
        .updateBoardFile('b1', 'a1', hidden: true, sessionKey: 'sk');
    final req = stub.seen.single;
    expect(req.method, 'PATCH');
    expect(req.path, '/api/boards/b1/files/a1');
    expect((req.data as Map), {'hidden': true});
  });

  test('改動：空字串是有意義的值（清掉顯示名），照送', () async {
    final stub = _Stub({'file': _file(), 'changed': true});
    await _api(stub).updateBoardFile('b1', 'a1',
        displayName: '', note: '新備註', sessionKey: 'sk');
    expect((stub.seen.single.data as Map),
        {'display_name': '', 'note': '新備註'});
  });
}
