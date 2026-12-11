import 'package:flutter/material.dart';

import '../core/theme/uep_tokens.dart';

/// 可點擊區塊的共用回饋：游標變手指、hover 與按下時蓋一層金色淡色。
///
/// 為什麼不直接用 [InkWell]：app 裡常見「InkWell → Container(底色／選取底)」的
/// 寫法，ink 畫在 Material 上，會被 Container 的底色蓋住，於是有填色的元件
/// （選取中的 chip、卡片、列）hover 與按下都看不到任何變化。這裡把回饋
/// 畫在 child **之上**（foreground），有沒有底色都看得見。
///
/// 介面刻意與 [InkWell] 的常用子集一致（onTap／borderRadius／child），
/// 原本的 InkWell 可直接換名。[onTap] 為 null 視為停用：不變手指、不 hover。
class UepTap extends StatefulWidget {
  const UepTap({
    super.key,
    required this.onTap,
    required this.child,
    this.borderRadius,
  });

  final VoidCallback? onTap;
  final Widget child;
  final BorderRadius? borderRadius;

  @override
  State<UepTap> createState() => _UepTapState();
}

class _UepTapState extends State<UepTap> {
  bool _hover = false;
  bool _pressed = false;

  @override
  Widget build(BuildContext context) {
    final enabled = widget.onTap != null;
    final overlay = !enabled
        ? Colors.transparent
        : _pressed
        ? UepColors.gold.withValues(alpha: .16)
        : _hover
        ? UepColors.gold.withValues(alpha: .09)
        : Colors.transparent;
    return InkWell(
      onTap: widget.onTap,
      borderRadius: widget.borderRadius,
      // 明確指定：InkWell 預設的游標依平台而定，這裡要求桌面一律是手指
      mouseCursor: enabled ? SystemMouseCursors.click : SystemMouseCursors.basic,
      // hover／按下由下面的 foreground 層負責，關掉 InkWell 自己的
      // 避免沒有底色時疊兩層
      hoverColor: Colors.transparent,
      highlightColor: Colors.transparent,
      onHover: (v) {
        if (_hover != v) setState(() => _hover = v);
      },
      onHighlightChanged: (v) {
        if (_pressed != v) setState(() => _pressed = v);
      },
      child: DecoratedBox(
        position: DecorationPosition.foreground,
        decoration: BoxDecoration(
          color: overlay,
          borderRadius: widget.borderRadius,
        ),
        child: widget.child,
      ),
    );
  }
}
