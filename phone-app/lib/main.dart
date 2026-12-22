import 'package:flutter/material.dart';

import 'home/home_screen.dart';
import 'llm/phone_llm.dart';
import 'net/device_registry.dart';
import 'net/pc_store.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  try {
    await PhoneLlm.instance.init();
  } catch (e, st) {
    debugPrint('PhoneLlm.init failed: $e\n$st');
  }
  await PcStore.instance.load();
  DeviceRegistry.instance.start();
  runApp(const GodGptApp());
}

class GodGptApp extends StatelessWidget {
  const GodGptApp({super.key});

  @override
  Widget build(BuildContext context) {
    const seed = Colors.indigo;
    return MaterialApp(
      title: 'GodGPT',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(colorSchemeSeed: seed, brightness: Brightness.light),
      darkTheme: ThemeData(colorSchemeSeed: seed, brightness: Brightness.dark),
      themeMode: ThemeMode.system,
      home: const HomeScreen(),
    );
  }
}
