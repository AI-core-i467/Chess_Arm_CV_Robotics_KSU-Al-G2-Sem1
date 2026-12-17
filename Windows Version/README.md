# Chess Arm — Windows version

نسخة سطح المكتب الكاملة لـWindows، بواجهة اللعب وVision والذراع الطرفية، وباتصال الكاميرا والذراع من خلال لوحة Game Control ESP32.

## التشغيل

شغّل `run.bat`. إذا كانت بيئة Python غير موجودة أو تحتاج إلى إعادة إعداد:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

يفتح `Arm Control\Run Arm Control.bat` تطبيق التحكم اليدوي المنفصل.

## الإعدادات والعتاد

ملفات `config\arm.json` و`config\vision.json` في هذه النسخة تحتفظ بمعايرة الذراع والكاميرا الحالية. اختر منفذ Game Control ESP32 في صفحة Vision settings؛ سرعة المنفذ 460800. لا توصل الكاميرا والذراع كمنفذين منفصلين في النظام الممرر عبر لوحة Game Control.

ملفات الفيرموير في `firmware\`، ومخططات التوصيل في `wiring\`، وأدلة التشغيل في `docs\`. المحرك المرفق لهذه النسخة في `engines\stockfish\windows-x86_64\`. نسخة الراسبيري الطرفية مستقلة في المجلد المجاور `Raspberry Pi Version`.

## المجلدات

- `ui\` و`vision\`: واجهة البرنامج ومعالجة الكاميرا.
- `Arm Control\`: تطبيق الذراع اليدوي ومعايرته.
- `config\`: الإعدادات والقوالب.
- `firmware\` و`wiring\`: ملفات اللوحات ومخططات التوصيل.
- `models\`: رسومات رقعة الشطرنج والقطع.
- `tools\`: أدوات تجهيز الرسومات وجلب Stockfish.
