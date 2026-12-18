import 'package:chatroom_app/api/tokens_api.dart';
import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/core/window/window_tray.dart';
import 'package:chatroom_app/l10n/app_localizations.dart';
import 'package:chatroom_app/notifications/notification_sound.dart';
import 'package:chatroom_app/screens/settings/settings_screen.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/assignments_providers.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:go_router/go_router.dart';
import 'package:google_fonts/google_fonts.dart';
import 'package:shared_preferences/shared_preferences.dart';

class _FakeSound implements NotificationSound {
  int plays = 0;
  @override
  Future<void> play() async => plays++;
}

Widget _host(SettingsRepository settings, NotificationSound sound) {
  final router = GoRouter(
    initialLocation: '/settings',
    routes: [
      GoRoute(
        path: '/settings',
        builder: (context, state) => const SettingsScreen(),
      ),
    ],
  );
  return ProviderScope(
    overrides: [
      settingsRepoProvider.overrideWithValue(settings),
      notificationSoundProvider.overrideWithValue(sound),
      closeToTraySupportedProvider.overrideWithValue(false),
      accessTokensProvider.overrideWith((ref) async => const <AccessToken>[]),
      initialConfigProvider.overrideWithValue(
        AppConfig.fromSettings(settings, token: '', deviceKey: 'dev-1'),
      ),
    ],
    child: MaterialApp.router(
      theme: buildUepTheme(Brightness.dark),
      routerConfig: router,
      locale: const Locale('zh', 'TW'),
      localizationsDelegates: AppLocalizations.localizationsDelegates,
      supportedLocales: AppLocalizations.supportedLocales,
    ),
  );
}

void main() {
  setUpAll(() => GoogleFonts.config.allowRuntimeFetching = false);

  late SettingsRepository settings;
  final realSupported = WindowTray.supportedOverride;

  setUp(() async {
    WindowTray.supportedOverride = false;
    SharedPreferences.setMockInitialValues({});
    settings = SettingsRepository(await SharedPreferences.getInstance());
    UepText.family = FontFamilyPref.standard;
  });

  tearDown(() {
    WindowTray.supportedOverride = realSupported;
    UepText.family = FontFamilyPref.standard;
  });

  Future<void> open(WidgetTester tester, _FakeSound sound) async {
    await tester.pumpWidget(_host(settings, sound));
    await tester.pump();
    await tester.tap(find.text('個人化').first);
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 400));
    await tester.dragUntilVisible(
        find.text('通知音效'), find.byType(ListView), const Offset(0, -80));
    await tester.pump();
  }

  Finder row() =>
      find.ancestor(of: find.text('通知音效'), matching: find.byType(Row)).first;

  testWidgets('通知音效開關預設開；關掉會落盤', (tester) async {
    await open(tester, _FakeSound());
    final toggle = find.descendant(of: row(), matching: find.byType(Switch));
    expect(tester.widget<Switch>(toggle).value, isTrue);

    await tester.tap(toggle);
    await tester.pump();

    expect(settings.notifySound, isFalse);
    expect(tester.widget<Switch>(toggle).value, isFalse);
  });

  testWidgets('試聽按鈕播一次音效，開關關著也能試聽', (tester) async {
    final sound = _FakeSound();
    await open(tester, sound);
    await tester.tap(find.descendant(of: row(), matching: find.byType(Switch)));
    await tester.pump();

    await tester.tap(find.text('試聽'));
    await tester.pump();

    expect(sound.plays, 1);
  });
}
