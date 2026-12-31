import 'package:flutter/widgets.dart';
import 'package:flutter_test/flutter_test.dart';

/// 收下期間內所有版面錯誤（takeException 只回第一個，後面的會被蓋掉）。
/// 每一條是「溢位量＠原始碼位置」。
Future<List<String>> collectLayoutErrors(Future<void> Function() body) async {
  final found = <String>[];
  final old = FlutterError.onError;
  FlutterError.onError = (details) {
    final text = details.toString();
    final where =
        RegExp(r'lib/[\w/]+\.dart:\d+').firstMatch(text)?.group(0) ?? '';
    found.add('${details.exceptionAsString().split('\n').first} @$where');
  };
  try {
    await body();
  } finally {
    FlutterError.onError = old;
  }
  return found;
}
