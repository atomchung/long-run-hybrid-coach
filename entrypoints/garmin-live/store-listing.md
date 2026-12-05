# Connect IQ Store listing

The English and Traditional Chinese descriptions below are for PacePal Run.
The Connect IQ developer dashboard showed the following fields and limits after the
beta package validated on 2026-11-28.

- **Title:** PacePal Run (PacePal Run Beta for the beta package). Each language had a
  50-character title limit and a 4,000-character description limit.
- **Developer display name:** the beta used `paceandstaystrong.com`. The dashboard
  required a unique name without spaces and allowed changes under Settings.
- **Category:** Running, with no subcategories. The beta selected the running activity
  types: run, treadmill, street, trail, track, indoor, virtual, obstacle and ultra.
- **Collects user data:** yes. **Privacy policy:** https://paceandstaystrong.com/privacy.html#watch-field
- **ANT+ profiles:** none. **Region restrictions:** none. **Requires payment:** no.
- **Public support email:** the address on https://paceandstaystrong.com/support.html
- **Website:** https://paceandstaystrong.com
- **Cover image:** required, 500 × 500, JPG, GIF or PNG under 300 KB.
- **Screenshots:** at least one, each under 150 KB. Use the running screen from the simulator
  (`build.py --demo`). The November beta upload used the cover image as a placeholder.
- **Optional media:** 1440 × 720 hero image under 2048 KB, 128 × 128 on-device store
  icons with a reduced palette, and a YouTube or Vimeo preview video.
- **Beta upload choices:** review notifications on, automatic support for new compatible
  devices off.

The watch launcher is `resources/drawables/launcher.png` (70 × 70; the resource compiler
scales it for smaller launcher sizes).

## Description (English)

Ask your AI coach about the run the moment you stop the watch.

PacePal Run is a running data field. While you run it sends your run to Long Run Hybrid Coach, so the
coach in your AI chat can recap it as soon as you stop, without waiting for the activity to sync.

On the watch:
- your heart-rate zone as an arc, from your own Garmin zones
- heart rate, pace, time and distance
- a one-eyed mascot that runs along a trail at your speed, walks when you walk, cheers at every
  kilometre or mile, and shows a gold check when you finish today's Coach workout

What you need:
- Long Run Hybrid Coach in your AI chat, either the full connector or the ChatGPT Plugin.
  Sign in with your Intervals.icu account. Setup: paceandstaystrong.com.
- The Garmin Connect app on your phone during the run. Without it nothing is sent, and the run
  reaches the coach the usual way, through Intervals.icu.

Pairing: add PacePal Run as a data screen in Run. Tell the coach "connect my watch": it gives you a
code to paste into PacePal Run's settings in the Connect IQ app. The watch sends runs to that
coach. To switch coaches or accounts, paste a fresh code from the new coach and open Run before
your next activity. A failed switch keeps your existing pairing. For the full connector you can also
turn on "Show pairing code on the watch" in those settings, open Run and tell the coach the
8-character code the field shows. Until you pair, the field shows no code, so it also works as a
plain running screen.

What is sent: about every five seconds while the timer runs, heart rate, cadence, speed, time,
distance, altitude, ascent, descent, power and completed workout steps. No location. The service
keeps only your latest run, for 24 hours. Privacy: paceandstaystrong.com/privacy.html

The original full Coach upload was tested on Forerunner 570. Not a medical device. Long Run Hybrid Coach is an independent project
and is not affiliated with Garmin.

Support: paceandstaystrong.com/support.html

## 說明（繁體中文）

停錶那一刻，就能問 AI 教練這一趟跑得怎麼樣。

PacePal Run 是跑步用的資料欄位。跑步時它把這一趟送到 Long Run Hybrid Coach，停錶後在 AI 對話裡就能請教練回顧，
不用等活動同步。

手錶上會看到：
- 心率區間圓弧，依你自己在 Garmin 設定的區間
- 心率、配速、時間與距離
- 一隻獨眼小怪照你的速度在山徑上跑：你走它就走，每公里（或每英里）為你歡呼，完成今天的 Coach 課表時亮出金色勾勾

需要準備：
- 在 AI 對話裡使用 Long Run Hybrid Coach 完整版連接器或 ChatGPT Plugin，並用 Intervals.icu 帳號登入。
  設定步驟：paceandstaystrong.com。
- 跑步時手機上要有 Garmin Connect App。沒有手機就不會送出，這一趟照原本的方式經 Intervals.icu 到教練那裡。

配對：在「跑步」加一頁 PacePal Run 資料欄位。在對話裡跟教練說「連接我的手錶」，教練會給你一組代碼，貼到 Connect IQ App 裡
PacePal Run 的設定，跑步資料會送到發碼的教練。要換教練或帳號，貼上新教練給的代碼，在下一趟活動前開啟「跑步」。
換碼失敗會保留原配對。完整版也可以在同一個設定打開「在錶上顯示配對代碼」，開啟跑步，把欄位顯示的 8 碼代碼告訴教練。
沒配對時欄位不顯示代碼，單純當跑步畫面用也可以。

送出什麼：計時進行中約每五秒一筆，心率、步頻、速度、時間、距離、海拔、爬升、下降、功率與完成的課表步驟數。
不送位置。服務只保留你最近的一趟，24 小時。隱私說明：paceandstaystrong.com/zh/privacy.html

完整版原有的跑步上傳功能已在 Forerunner 570 實測。非醫療器材。Long Run Hybrid Coach 是獨立專案，與 Garmin 沒有隸屬關係。

客服：paceandstaystrong.com/zh/support.html
