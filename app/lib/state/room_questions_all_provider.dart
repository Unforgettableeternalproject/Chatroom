import 'dart:async';

import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../models/question.dart';
import 'app_providers.dart';
import 'messages_providers.dart';

/// 本房所有問題（含已結束的），給右側欄「問題」窗格用。
///
/// 重抓時機：Hub 的 `questions_changed` 事件，加上固定間隔兜底。
final roomAllQuestionsProvider = FutureProvider.autoDispose
    .family<List<Question>, String>((ref, roomId) async {
  // Hub 推 questions_changed（含別人答掉、過期、取消）就重抓；
  // 我自己的待答集合變動也算一次（兜底，舊 Hub 沒有這個事件）
  ref.watch(roomQuestionsProvider(roomId).select(
      (v) => v.value?.map((q) => q.id).join(',') ?? ''));
  final sub = ref
      .watch(realtimeServiceProvider)
      .questionsChanged
      .where((id) => id == roomId)
      .listen((_) => ref.invalidateSelf());
  ref.onDispose(sub.cancel);
  final timer = Timer(const Duration(seconds: 90), ref.invalidateSelf);
  ref.onDispose(timer.cancel);
  // watch：join 完才拿得到身分，之後要能自動重抓
  final pid = ref.watch(identityProvider(roomId)).value?.participantId ??
      ref.read(settingsRepoProvider).participantId(roomId);
  if (pid == null) {
    // 身分取不到是錯誤，不是「沒有問題」；還在 join 中則先回空，join 完會重抓
    final err = ref.watch(identityProvider(roomId)).error;
    if (err != null) throw err;
    return const [];
  }
  return ref
      .read(questionsApiProvider)
      .listAllForRoom(roomId, participantId: pid);
});
