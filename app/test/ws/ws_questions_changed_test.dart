import 'package:chatroom_app/models/ws_event.dart';
import 'package:chatroom_app/ws/ws_protocol.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('questions_changed 解成只帶 roomId 的事件', () {
    final e = WsProtocol.decode('{"type":"questions_changed","room_id":"r1"}');
    expect(e, isA<WsQuestionsChangedEvent>());
    expect((e as WsQuestionsChangedEvent).roomId, 'r1');
  });
}
