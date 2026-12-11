import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/core/theme/uep_tokens.dart';
import 'package:chatroom_app/widgets/uep_tap.dart';
import 'package:flutter/gestures.dart';
import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter_test/flutter_test.dart';

/// UepTap：hover／按下的回饋畫在 child 之上（有底色也看得見）、
/// 游標變手指、停用時不回饋。
void main() {
  Widget host({VoidCallback? onTap}) => MaterialApp(
        theme: buildUepTheme(Brightness.dark),
        home: Scaffold(
          body: Center(
            child: UepTap(
              onTap: onTap,
              // 故意用不透明底色：ink 會被它蓋住，foreground 層不會
              child: Container(
                key: const Key('body'),
                width: 80,
                height: 40,
                color: const Color(0xFF222222),
              ),
            ),
          ),
        ),
      );

  Color overlayColor(WidgetTester tester) {
    final box = tester.widget<DecoratedBox>(find.descendant(
      of: find.byType(UepTap),
      matching: find.byWidgetPredicate(
          (w) => w is DecoratedBox && w.position == DecorationPosition.foreground),
    ));
    return (box.decoration as BoxDecoration).color!;
  }

  testWidgets('hover 時出現金色淡層、移開後消失，並顯示手指游標', (tester) async {
    await tester.pumpWidget(host(onTap: () {}));
    expect(overlayColor(tester), Colors.transparent);

    final mouse = await tester.createGesture(kind: PointerDeviceKind.mouse, pointer: 1);
    await mouse.addPointer(location: Offset.zero);
    addTearDown(mouse.removePointer);
    await mouse.moveTo(tester.getCenter(find.byKey(const Key('body'))));
    await tester.pump();

    expect(overlayColor(tester), UepColors.gold.withValues(alpha: .09));
    expect(
      RendererBinding.instance.mouseTracker
          .debugDeviceActiveCursor(1),
      SystemMouseCursors.click,
    );

    await mouse.moveTo(const Offset(2, 2));
    await tester.pump();
    expect(overlayColor(tester), Colors.transparent);
  });

  testWidgets('按下時加深、點擊會觸發 onTap', (tester) async {
    var taps = 0;
    await tester.pumpWidget(host(onTap: () => taps++));

    final g = await tester
        .startGesture(tester.getCenter(find.byKey(const Key('body'))));
    await tester.pump(const Duration(milliseconds: 150));
    expect(overlayColor(tester), UepColors.gold.withValues(alpha: .16));
    await g.up();
    await tester.pump();
    expect(taps, 1);
    expect(overlayColor(tester), Colors.transparent);
  });

  testWidgets('停用（onTap 為 null）時 hover 不變色、游標不是手指', (tester) async {
    await tester.pumpWidget(host());
    final mouse = await tester.createGesture(kind: PointerDeviceKind.mouse, pointer: 1);
    await mouse.addPointer(location: Offset.zero);
    addTearDown(mouse.removePointer);
    await mouse.moveTo(tester.getCenter(find.byKey(const Key('body'))));
    await tester.pump();

    expect(overlayColor(tester), Colors.transparent);
    expect(
      RendererBinding.instance.mouseTracker
          .debugDeviceActiveCursor(1),
      isNot(SystemMouseCursors.click),
    );
  });
}
