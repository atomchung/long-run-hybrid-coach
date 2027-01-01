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
- **Pictures:** in `store/`, drawn by `python3 entrypoints/garmin-live/store/pictures.py` from the
  field's own screens. Cover `cover_500.png` (500 × 500, under 300 KB), hero `hero_1440x720.png`
  and `hero_zht_1440x720.png` for Traditional Chinese (under 2048 KB), five screenshots `shot_1` to
  `shot_5` in that order (each under 150 KB). The screens have to match the live version.
- **Optional media:** 128 × 128 on-device store icons with a reduced palette, and a YouTube or
  Vimeo preview video.
- **Beta upload choices:** review notifications on, automatic support for new compatible
  devices off.

The watch launcher is `resources/drawables/launcher.png` (70 × 70; the resource compiler
scales it for smaller launcher sizes).

## Description (English)

```text
Your whole run on one screen, with a tiny monster running beside you.

Big numbers you can read mid-stride, and a one-eyed monster that keeps your pace. Walk and it walks. Every kilometer or mile takes it somewhere new: a scooter through town, a cardboard car on the road, a cape among the stars. In an interval workout, it gears up when you do. Press stop for a summary, even after a short run.

- Heart rate, pace, time and distance on one page
- Your heart-rate zone as a colored arc, from your own Garmin zones
- In a workout, the arc shows the heart-rate or pace range of the step
- A flag and a cheer at every kilometer or mile
- During timed or distance steps, look for the countdown and, when available, the next step’s length
- After an outdoor run, a short recap, such as "Started too fast" or "Even reps", and one thing to try next time when the numbers support it
- Works on its own. No account and no phone needed
- Optional: let your own AI coach see the run as soon as you stop
- English and Traditional Chinese

HOW TO ADD IT
This is a data field, not a watch face. In the Run activity on your watch, add a data screen with one field and choose PacePal Run from the Connect IQ fields.
For treadmill runs, add the same page separately in Treadmill. Pace and distance are watch estimates and can change when you calibrate at save. Stop for time, distance, average pace, heart rate and cadence. Indoor runs show the numbers without coaching advice.

ASK YOUR AI COACH (OPTIONAL)
Pair it with Long Run Hybrid Coach and you can ask about the run right after you stop, before it reaches Intervals.icu. You need an Intervals.icu account, and Garmin Connect on your phone during the run.
1. In ChatGPT, install the Long Run Hybrid Coach Plugin. Or add the full connector to an AI chat app such as Claude or ChatGPT: https://mcp.paceandstaystrong.com/mcp
2. Tell your coach "connect my watch" and paste the code it gives you into this field's settings in the Connect IQ app.
Setup guide: https://paceandstaystrong.com

PRIVACY
Without pairing, nothing is sent. When paired, the field sends heart rate, cadence, speed, time, distance, altitude, ascent, descent, power and completed workout steps about every five seconds while the timer runs. It never sends your location. The service keeps only your latest run, for up to 24 hours. https://paceandstaystrong.com/privacy.html#watch-field

Free. Tested on a Forerunner 570. The recap needs a run long enough to compare its two halves. Not a medical device. Long Run Hybrid Coach is an independent project, not affiliated with Garmin.
Support: https://paceandstaystrong.com/support.html
```

## 說明（繁體中文）

```text
一整趟跑步都在同一個畫面，旁邊還有一隻小怪陪你跑。

數字夠大，邊跑也看得清楚。獨眼小怪跟著你的配速：你走牠就走。每跑完一公里（或一英里）就換一個場景：踩滑板車穿過街道、坐紙箱車上路、披上披風飛進星空。跑間歇課表時，你加速牠才換裝備。即使只跑幾分鐘，停錶也能看總覽。

- 心率、配速、時間、距離都在同一頁
- 上方彩色圓弧是你的心率區間，用你自己在 Garmin 設定的區間
- 跑課表時，圓弧改成這一段要求的心率或配速範圍
- 每公里（或每英里）有一面旗子，小怪為你歡呼
- 課表有指定時間或距離時，可看本段倒數。資料和空間足夠時，也會顯示下一段長度。
- 戶外跑停錶後有簡短復盤，例如「前半偏快」；數據足夠時，附一個下次可以做的調整
- 單獨就能用，不用帳號，也不用帶手機
- 選配：一停錶，你自己的 AI 教練就能看到這一趟
- 支援繁體中文和英文

怎麼加進手錶
這是跑步用的資料欄位，不是錶面。在手錶的「跑步」活動新增一個單欄的資料頁，從 Connect IQ 欄位選 PacePal Run。
跑步機請在「跑步機」活動另外加一次。配速和距離由手錶估算，儲存時校正後可能改變。停錶後可看時間、距離、平均配速、平均心率和平均步頻。跑步機和室內跑只顯示數據，不給訓練建議。

問你的 AI 教練（選配）
配對 Long Run Hybrid Coach 後，一停錶就能問教練這一趟，不用等活動同步到 Intervals.icu。需要 Intervals.icu 帳號，跑步時手機要連著手錶並使用 Garmin Connect。
1. 在 ChatGPT 安裝 Long Run Hybrid Coach Plugin，或在 Claude、ChatGPT 等 AI 對話 App 加入完整版連接器：https://mcp.paceandstaystrong.com/mcp
2. 跟教練說「連接我的手錶」，把拿到的代碼貼到 Connect IQ App 裡這個欄位的設定。
設定教學：https://paceandstaystrong.com

隱私
沒有配對，就不會傳送任何資料。配對後，計時進行中約每五秒傳送心率、步頻、速度、時間、距離、海拔、爬升、下降、功率和完成的課表步驟數，不傳送位置。服務只保留最近一趟，最多 24 小時。https://paceandstaystrong.com/privacy.html#watch-field

免費。已在 Forerunner 570 實測。復盤需要夠長的一趟，才能比較前後兩半。非醫療器材。Long Run Hybrid Coach 是獨立專案，與 Garmin 無關。
客服：https://paceandstaystrong.com/zh/support.html
```
