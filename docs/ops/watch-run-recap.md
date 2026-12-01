# 跑完回顧：手錶直送 Coach

在原生「跑步」加上 Connect IQ 資料欄位 **Coach**（商店名稱 Long Run Hybrid Coach）並配對後，計時進行中錶約每五秒經手機的 Garmin Connect 送一筆樣本到 hybrid Coach gateway。停錶後問 Coach，`startCoachSession` 與 `getCoachState` 的結果多一個 `watch_run`：開始時間、計時與移動時間、距離、平均配速、平均與最高心率、平均步頻、累積爬升與下降、前三分之一對後三分之一、停下或走路的段落、每 10 分鐘一列，以及錶記到完成的課表步驟數。不用等 Intervals.icu 同步。

## 配對

不經過 Intervals.icu，也不用設定任何環境變數；每個帳號自己配對自己的錶。

1. 錶上的欄位沒有憑證時，用自己產生的密鑰向 `POST /v1/watch/pairings` 要一組 8 碼代碼並顯示出來。代碼 10 分鐘內有效、只能用一次。
2. 運動員在 Coach 對話裡講出代碼，模型呼叫 `connectWatch`，代碼綁到這條連線的帳號。帳號標籤是 Intervals 個人資料裡的 email，遮罩後才存（`t***@gmail.com`）；回覆裡的 `account_email` 是當下讀到的完整 email，不存，讓運動員在對話裡確認帳號。讀不到 email 就沒有標籤也沒有完整 email，配對照樣成立。
3. 錶每 5 秒用代碼加密鑰輪詢 `POST /v1/watch/pairings/poll`，拿到 `issued` 時收下只能上傳樣本的憑證，存進 `Application.Storage`。之後每次開跑前，欄位在配速、時間、距離那一列分兩行顯示帳號的遮罩 email（拿不到 email 時在步道旁顯示連線圖示）。
4. 一個帳號一支錶：配對另一支錶，舊錶的憑證就失效，舊錶上傳收到 `401`，下次跑步前回到顯示代碼。已配對的欄位不會再顯示代碼，所以同一支錶要換帳號，先解除安裝欄位再重裝。

另一個方向得到同一張憑證：運動員說「連接我的手錶」但沒給代碼時，模型不帶 `code` 呼叫 `connectWatch`，拿到一組 8 碼代碼，貼到 Connect IQ app 裡欄位的設定「Pairing code／配對代碼」。

- 代碼一開始就綁在這條連線的帳號，從第一次發出算 24 小時內有效、只能兌換一次。還沒兌換前再問一次，回的是同一組、到期時間不變（由帳號與發出時間推導，登錄表只存指紋）；兌換或過期後再問才是新的一組。發代碼時順手清掉過期超過一天的配對紀錄，和錶上要代碼那條路一樣。它的指紋和錶上顯示的代碼分屬不同領域，所以拿去對話裡講（`connectWatch` 帶 `code`）會是 `code_not_accepted`，錶上的代碼也兌換不了它。
- 錶的背景服務讀設定，用 `POST /v1/watch/pairings/redeem`（只帶 `code`）兌換；`issued` 時把憑證與遮罩 email 存在和錶上代碼一樣的位置。
- 手機改設定不會叫醒沒在跑的欄位，所以背景服務靠計時器去看：欄位安裝或更新、或看到一組新代碼之後的一小時內每 5 分鐘一次，之後到一週為止每 30 分鐘一次；沒配對時打開跑步只多一小時的每 5 分鐘，不延長那一週；配對後停止。不是代碼格式的值（例如探針 beta 留下的 `TEST1234`）不送出；伺服器回過的代碼不再送。
- 沒配對且設定裡有代碼時，起跑前那一列第一行是貼上代碼的前四碼，後四碼遮住（`M2N3 ****`：這組代碼單獨就能換到憑證，而回報問題的方式是拍這一列）；第二行是背景服務第一次看到它的時間、最後一次兌換的時間與結果（`no` 是被拒，數字是請求狀態，例如 `-104` 是連不到手機，`404` 是伺服器還沒有這條路由，`429` 是伺服器的全體上限、下次照常再試）；還沒看到時是 `--:--`。被拒後第一行換回錶自己的代碼，貼上的代碼旁標 `no`：回對話重新拿一組代碼再貼。伺服器已換發但回應沒送到錶時，重試也會是 `no`，處理方式相同。

沒有憑證就能打的三條配對路由和上傳路由都按來源位址限速（Railway 邊緣代理設定的 `X-Real-IP`，IPv6 以 /64 算一個來源）；要代碼另有一個全體共用的上限（每 10 分鐘 120 組），因為每次要代碼都會寫一筆登錄表；兌換也有全體共用的上限（每 10 分鐘 120 次），因為按來源計數靠的是邊緣會覆寫 `X-Real-IP`，而這件事沒有文件依據；上傳另外按帳號限速。超過回 `429` 加 `Retry-After`。一個帳號講代碼也有次數上限。配對與裝置認證失敗寫進安全事件，見 [security-events.md](security-events.md)。

## 邊界

- 只有 hybrid 且開著健康資料的部署會配對。其他部署（training 也就是 Plugin 版，不管健康資料開或關）沒有 `connectWatch`，四條手錶路由都回 404，讀取永遠不帶 `watch_run`。
- 配對過錶的帳號，讀取一定帶 `watch_run`，沒有跑步時是 `null`；沒配對過的帳號沒有這個欄位，讀取和以前一樣。和 Intervals 授權了哪些權限無關。
- 只在記憶體：最後一筆樣本後 24 小時清除，下一趟取代上一趟，服務重啟或重新部署也清除。不寫進 store，也不在 owner 匯出裡。錶送樣本與 Coach 讀取必須落在同一個程序，所以服務只能有一個副本、一個程序。
- `watch_run` 放在回答旁邊，不在 context 裡：週量、課表對實際、送達都只讀 Intervals。它排在回答的第一個欄位，欄位定義在 [`contracts/watch-run.schema.json`](../../contracts/watch-run.schema.json)。
- 同一趟只給模型一個來源（`live_run.hand_off`）。`startCoachSession` 拿這次讀取剛建好的 context 比對：運動員當地同一天、`recent_actuals` 裡有移動時間差 3 分鐘或一成內、距離差 0.3 公里或 5% 內的跑步，就是同一趟。
  - Intervals 已有：`watch_run` 縮成 `source`、`started_at`、`in_intervals`（那筆的 `activity_id`）與 `note`，模型去實際紀錄讀。
  - Intervals 還沒有：完整給，最前面多一句 `latest_run`，寫開始時間、只有手錶有、Intervals 最近一筆是哪天，以及課表要等 Intervals 列出才會對上；`in_intervals` 是 `not_yet`。
  - 判斷不了：完整給、`in_intervals` 是 `unknown`、沒有 `latest_run`。包括 `getCoachState`（不建 context）、沒有計畫的帳號、活動讀取不是 `fresh`、同一天有兩筆都像。
  - 配對只看產品讀到的跑步。Intervals 把這趟標成別的運動類型時，會讀成「還沒有」。
- 計時中超過 30 秒沒有新樣本，`state` 讀成 `no_new_samples`，不寫 `running`。停錶後馬上儲存時，錶上的暫停那一筆可能被取消而送不到，這時 `last_sample_at` 就是這份紀錄涵蓋到的最後一刻。
- 身分登錄表存的是代碼、錶密鑰、裝置憑證的金鑰指紋，加上遮罩 email、配對時間與最後上傳時間（每 10 分鐘最多更新一次）。owner 匯出列出配對筆數；刪除帳號一起刪掉，刪除預覽用固定字樣 `watch_pairing_removed` 說明而不計數，因為過期的配對紀錄會被下一支來要代碼的錶清掉。
- 停下：計時暫停（手動或 Auto Pause），或計時中速度低於 0.3 m/s。走路：步頻低於這趟移動中步頻中位數的八成，所以慢跑配速或用跑步步頻爬坡都不算。段落至少 10 秒才列出。
- 上傳回條：被接受且 `state` 為 `running` 的樣本，回條多一個 `planned_steps`（整數或 `null`），是運動員當地今天、唯一一筆已送到 Intervals（`delivery_state` 為 `intervals_accepted`）且有結構化內容的跑步課表的步驟數，錶用它對照 `steps_done` 顯示「課表完成」。重複步驟算「次數 × 內含步驟數」（算法集中在 `live_run.watch_step_count`；Garmin 是否對重複內每個子步驟各觸發一次，要在真機驗證）。今天沒有、不只一筆、尚未送達、沒有結構化內容、讀不到計畫或任何錯誤都是 `null`，上傳不受影響。每個 `session_id` 只讀一次計畫並沿用，新的 `session_id` 重算。只讀計畫、不寫任何東西、不記錄；重送同一筆跑步樣本得到的 `duplicate` 回條也帶同一個 `planned_steps`，第一張回條遺失時錶不必再等下一筆；暫停、結束、`ignored` 的回條不變。錶在暫停（停錶）那一筆也送出當下的計時、距離、爬降與完成步數，結束那一筆沿用它們；跑後回顧的總計取跑步樣本與這一筆中較晚的那個，所以不會少掉停錶前最後幾秒或那幾秒完成的一步。
- 步頻換算成每分鐘步數：錶回傳的原始值不超過 100 時視為單腳而加倍。

## 上線前

- 舊的單人設定（`GARMIN_COACH_LOOP_LIVE_RUN_OWNER_ID`、`GARMIN_COACH_LOOP_LIVE_RUN_TOKEN_SHA256`、`GARMIN_COACH_LOOP_PILOT_ATHLETE_SHA256`）已經不讀了；服務上若還設著，部署前刪掉。
- 用舊建置（把金鑰編進 PRG 的版本）的錶，部署後上傳都會收到 401。換裝新建置，在對話裡講一次代碼。

## 真機驗收

1. 裝上新建置，在「跑步」的資料頁加上 **Coach** 欄位，開啟「跑步」但先不要按開始。
2. 欄位在配速、時間、距離那一列顯示大字代碼。在 Coach 對話裡說「連接我的手錶 <代碼>」，確認回覆說出完整 email，也說了欄位送哪些數值、保留 24 小時、怎麼停止。
3. 幾秒內那一列改成兩行的遮罩 email（拿不到 email 時是步道旁的連線圖示）。
4. 跑一趟，停錶並儲存，然後問 Coach「回顧剛剛這趟」。
   - `watch_run` 是回答的第一個欄位。Intervals 還沒列出這趟時以 `latest_run` 開頭、`in_intervals` 是 `not_yet`。
   - `watch_run.state` 是 `ended`（停錶後馬上儲存則可能是 `no_new_samples`），`started_at` 對得上錶上的開始時間，`distance_km` 與 `timer_minutes` 和錶上的總結一致。
   - 錶上總結的平均步頻和 `average_steps_per_minute` 接近；後者只算移動中的樣本。差到一倍表示錶回傳原始步頻的方式和 `live_run._steps_per_minute` 假設的不同，要回頭改它。
5. 等 Intervals 同步後再問一次：`watch_run` 只剩四個欄位，`in_intervals` 是實際紀錄裡那筆的 `activity_id`，模型沒有加總兩次。
