import 'package:flutter/material.dart';

import '../core/theme/uep_tokens.dart';
import '../core/theme/uep_theme.dart';

/// participant.kind → 色軸顏色（設計稿的訊息左側色條與徽章色）。
Color kindColor(String kind, {required BuildContext context}) {
  switch (kind) {
    case 'claude':
      return UepColors.kindClaude;
    case 'codex':
      return UepColors.kindCodex;
    case 'gemini':
      return UepColors.kindGemini;
    case 'human':
      return UepColors.kindHuman;
    case 'uep':
      return UepColors.kindUep;
    default:
      return UepColors.kindOther;
  }
}

/// mono 小字 uppercase 徽章：CLAUDE / CODEX / HUMAN / OTHER / UEP。
class KindBadge extends StatelessWidget {
  const KindBadge({super.key, required this.kind, this.compact = false});

  final String kind;
  final bool compact;

  @override
  Widget build(BuildContext context) {
    final color = kindColor(kind, context: context);
    final label = kind.toUpperCase();
    if (compact) {
      return Text(label,
          style: UepText.mono(size: 10, color: color, letterSpacing: 1.0));
    }
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 5, vertical: 1),
      decoration: BoxDecoration(
        border: Border.all(color: color.withValues(alpha: .4)),
      ),
      child: Text(label,
          style: UepText.mono(size: 10, color: color, letterSpacing: 1.2)),
    );
  }
}

/// mono uppercase 標籤（設計稿隨處可見的小標）。
class MonoLabel extends StatelessWidget {
  const MonoLabel(this.text,
      {super.key,
      this.size = 10.5,
      this.color,
      this.letterSpacing = 1.6,
      this.maxLines});

  final String text;
  final double size;
  final Color? color;
  final double letterSpacing;

  /// 給了就限行數、超出以刪節號收尾；不給照常換行。
  final int? maxLines;

  @override
  Widget build(BuildContext context) {
    return Text(
      // 不再強制 uppercase：中文小標用不到，保留下來的專有名詞
      // （Hub／Agent／Bridge）也要照原樣顯示
      text,
      maxLines: maxLines,
      overflow: maxLines == null ? null : TextOverflow.ellipsis,
      style: UepText.mono(
        size: size,
        color: color ?? context.uep.inkMute,
        letterSpacing: letterSpacing,
      ),
    );
  }
}
