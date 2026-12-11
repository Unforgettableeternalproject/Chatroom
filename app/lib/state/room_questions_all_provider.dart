import 'dart:async';

import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../models/question.dart';
import 'app_providers.dart';
import 'messages_providers.dart';

/// 本房所有問題（含已結束的），給右側欄「問題」窗格用。
///
/// 重抓時機：WS 推來的待答集合變了（`roomQuestionsProvider` 的 id 組合），
/// 加上固定間隔——問題被別人答掉或過期時不一定推給我，間隔只是兜底。
final roomAllQuestionsProvider = FutureProvider.autoDispose
    .family<List<Question>, String>((ref, roomId) async {
  ref.watch(roomQuestionsProvider(roomId).select(
      (v) => v.value?.map((q) => q.id).join(',') ?? ''));
  final timer = Timer(const Duration(seconds: 45), ref.invalidateSelf);
  ref.onDispose(timer.cancel);
  final pid = ref.read(settingsRepoProvider).participantId(roomId);
  if (pid == null) return const [];
  return ref
      .read(questionsApiProvider)
      .listAllForRoom(roomId, participantId: pid);
});
