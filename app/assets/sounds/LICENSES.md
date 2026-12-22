# 內建音效授權

## notify.wav

- 用途：OS 通知送出時的提示音（`lib/notifications/notification_sound.dart`）
- 來源：自製合成。用 Python 標準庫（`wave`、`math`）產生的兩個正弦音
  （E5 659.25 Hz → A5 880 Hz，含二倍頻、淡入與指數衰減，約 0.34 秒、單聲道
  44.1 kHz 16-bit）
- 授權：無第三方授權，專案內自由使用
