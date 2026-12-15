# 圖書館預約候補｜Implement Tech Spec Doc

> 這是 design-to-tech-spec 的虛構範例：題目、類別、資料表、錯誤碼都是編的，示範撰寫完成、還沒進入 Implement 時的樣子。

- **狀態**：待審閱草稿。還有 1 項未決（Q-01），還沒到設計定案。
- **上游文件**：
  - Implement Feature Spec Doc：`docs/feature-spec/2026-12-01-library-holds.md`（編號 H01 到 H06）
  - System Design Consensus Doc：`sdd/analyses/design/2026-11-28-library-holds-design.md`（定了目的與範圍；方案留給技術規格比較，見第 2 節方案選擇）
- **原始檔**：`index.md`、`diagrams/*.puml`。`out/*.svg`、`index.html` 和第 8 節由 `scripts/build.py` 產生。

## 1. 範圍

### 1.1 範圍清單

每一項至少要出現在一張概觀圖裡。程式錨點是預定的名稱，實作後由自動檢查核對。

| 類型 | 項目 | 程式錨點 | 主場圖 |
|---|---|---|---|
| feature | H01 | | O-02 |
| feature | H02 | | O-06 |
| feature | H03 | | O-02 |
| feature | H04 | | O-03 |
| feature | H05 | | O-02 |
| feature | H06 | | O-03 |
| 觸發來源 | 讀者（網站、App） | | O-02 |
| 觸發來源 | 館員（櫃台系統） | | O-02 |
| 觸發來源 | Scheduler | | O-03 |
| 執行單元 | 預約 API | `HoldController` | O-02 |
| 執行單元 | 櫃台 API | `DeskController` | O-02 |
| 執行單元 | expire_holds | `ExpireHoldsJob` | O-03 |
| 執行單元 | 通知佇列 | `SendHoldNotificationJob` | O-03 |
| 處理元件 | 建立預約 | `HoldService::place` | O-02 |
| 處理元件 | 取消預約 | `HoldService::cancel` | O-02 |
| 處理元件 | 歸還 | `CirculationService::returnCopy` | O-02 |
| 處理元件 | 取書借出 | `CirculationService::checkout`、`HoldService::fulfill` | O-02 |
| 處理元件 | 指派下一位 | `HoldAllocator::assignNext` | O-02 |
| 處理元件 | 逾期收回 | `ExpireHoldsJob::handle` | O-03 |
| 處理元件 | 發送通知（worker） | `SendHoldNotificationJob::handle` | O-03 |
| 處理元件 | 通知管道 | `NotificationChannel`、`EmailChannel`、`SmsChannel` | O-03 |
| 類別 | HoldController、HoldService、HoldAllocator、HoldRepository、ExpireHoldsJob、SendHoldNotificationJob、Hold | | O-04 |
| 類別 | ChannelRegistry、NotificationChannel、EmailChannel、SmsChannel | | O-04 |
| 類別 | CirculationService | | O-04 |
| 資料表 | holds、hold_notifications、copies、loans、readers | | O-05 |
| 有生命週期的資料 | holds | | D2-2 |
| 有生命週期的資料 | hold_notifications | | D3-2 |

這次不做：
- App 推播（H06 寫明下一版才做）。D3 的擴充點就是為它預留的。
- 預約的排隊順位查詢 API。Implement Feature Spec Doc 沒有要求。

### 1.2 引用的 Implement Feature Spec Doc 編號

技術規格只引用編號，不重寫規則。

| 編號 | 內容（摘要） |
|---|---|
| H01 | 所有複本都借出的書可以預約候補；每人最多 5 筆有效預約 |
| H02 | 複本歸還時，若有人候補，直接保留給排第一位的讀者 48 小時，並通知讀者 |
| H03 | 讀者在保留期內到櫃台取書，完成借閱 |
| H04 | 保留逾期未取，改給下一位；沒有下一位就上架 |
| H05 | 讀者可以取消預約；保留中取消，也改給下一位 |
| H06 | 依讀者設定用 Email、簡訊通知；下一版加 App 推播 |

### 1.3 架構需求

六個維度都觸發了（寫法見 design-to-tech-spec 的 `references/architecture.md` 第 2 節）。

| 維度 | 推論 | 證據 | 落點 |
|---|---|---|---|
| 持久化 | 新增 holds、hold_notifications 兩張表，都歸 Holds；copies 加狀態值 on_hold_shelf 與欄位 held_for_hold_id；readers 加 notify_channels | H01–H04、H06；依賴的既有機制檢查（`copies.status` 現有的值） | 範圍清單、模組與依賴、上線與遷移、D2 |
| 非同步與事件 | 通知經佇列送出、逾期由排程收回，兩者都跨執行單元；佇列可能重送 | H02、H04、H06；依賴的既有機制檢查（佇列至少送達一次） | 範圍清單、D1、D3 |
| 外部整合 | 呼叫 Email 與簡訊服務；簡訊服務收到相同的冪等鍵會不會重發，還沒確認 | H06；依賴的既有機制檢查 | D3、A-01 |
| 規模 | 熱門書可能 500 人候補同一本，指派只能讀第一位，不能整串讀出來 | 使用者表示（館方估的候補人數上限） | 非功能需求、D1 |
| 安全與資料敏感度 | 通知要用讀者的 Email、電話：通知列與日誌只存 reader_id，送出時才讀 | H06 | 非功能需求 |
| 多處寫入一致性 | 歸還的交易和通知入列要一致：交易回滾時，不能已經通知 | 依賴的既有機制檢查（交易提交後才入列） | 依賴的既有機制、D1 |

## 2. 概觀

### 方案選擇

System Design Consensus Doc 只定了目的與範圍。兩條路差在「什麼時候指派」：

| 方案 | 做法摘要 | 圖 | 結果 |
|---|---|---|---|
| A | 歸還時只把複本放回書架，由排程每 5 分鐘掃描、指派、通知 | P-01 | 放棄：歸還到下一輪掃描之間，複本在書架上，可能先被別人借走，做不到 H02 的「直接保留」 |
| B | 歸還的交易裡直接指派下一位，通知寫成資料列，交易提交後才入列 | P-02 | 選定（2026-11-30，SA） |

推薦 B：H02 要求歸還時直接保留給第一位，只有 B 做得到。
- **A**：改動集中在一支排程，歸還的交易不用動；非同步與事件、多處寫入一致性兩維都比 B 簡單。代價是最多晚 5 分鐘，熱門書在這段時間一定會被借走。
- **B**：歸還的交易變長，兩個複本同時歸還時要防止搶到同一位；通知要等交易提交才入列，交易回滾才不會已經通知。

![P-01 粗版穩健圖](out/p-01-robustness.svg)

![P-02 粗版穩健圖](out/p-02-robustness.svg)

### O-01 總覽穩健圖

O-01 從選定的 P-02 長出來，是整份文件的破題。全部元件畫在一張會超過 15 個節點，所以 O-01 把「預約與取消」「歸還與取書」各合成一個節點，拆開的樣子在 O-02、O-03。

![O-01 穩健圖](out/o-01-robustness.svg)

### O-02 預約、取消、歸還、取書

![O-02 穩健圖](out/o-02-robustness-desk.svg)

### O-03 逾期與通知

![O-03 穩健圖](out/o-03-robustness-expire-notify.svg)

### O-04 類別

![O-04 類別圖](out/o-04-class.svg)

### O-05 資料

![O-05 ER 圖](out/o-05-er.svg)

### O-06 端到端流程

![O-06 活動圖](out/o-06-activity.svg)

### 模組與依賴

依賴方向唯一的來源：類別圖（第 24 項）和程式碼（第 25 項）都拿這張表比對。

| 模組 | 程式位置 | 職責 | 可以依賴 |
|---|---|---|---|
| Holds | `app/Holds`、`App\Holds` | 預約：建立、取消、依順位指派、逾期收回、送出預約通知 | Notifications、Readers |
| Notifications | `app/Notifications`、`App\Notifications` | 通知管道：依讀者設定挑管道、送出 | Readers |
| Circulation | `app/Circulation`、`App\Circulation` | 借書、還書的流程 | Holds、Readers |
| Readers | `app/Readers`、`App\Readers` | 讀者資料與通知設定（既有） | 無 |

- Readers 沒有畫成 package：本變更只讀 `Reader`，在 readers 表加一個欄位，類別本身不變。但通知管道的方法參數用到 `Reader`，所以它要在表上。
- 依賴是單向的 Holds → Notifications。通知管道原本收 `Hold`，會讓 Notifications 反過來依賴 Holds；改成只收讀者、內容和冪等鍵，內容由 Holds 組好（D3）。

## 3. 依賴的既有機制檢查

本變更依賴的既有機制，逐項確認是否支援 Implement Feature Spec Doc 的要求。這一節只寫文字，不畫細節圖。

| 既有機制 | 本變更用它做什麼 | 支援嗎 | 結果 |
|---|---|---|---|
| `CirculationService::returnCopy` 在一個交易裡結束借閱 | 在同一個交易裡指派下一位 | 支援 | 指派放進同一個交易（D1） |
| 佇列的「交易提交後才入列」 | 通知列提交後才入列 | 支援 | 直接用 |
| 佇列至少送達一次 | 通知 worker | 部分：可能重送 | 用冪等鍵避免重發（D3） |
| Scheduler（系統排程） | 每 5 分鐘跑 expire_holds | 部分：上一輪跑超過 5 分鐘時會重疊 | 結束預約用條件式更新，重疊時也只有一方寫得進去（D2） |
| `copies.status` 只有 on_shelf、on_loan | 標示「在保留架上」 | 不支援 | 新增值 on_hold_shelf 與 `held_for_hold_id`（O-05） |
| 資料庫的 `SKIP LOCKED` | 取第一位等待中的預約 | 支援（MySQL 8.0.1 起） | 直接用；版本列在第 6 節的前置條件 |
| 簡訊服務的冪等鍵 | 重送時不重發 | 未確認 | 假設 A-01 |

## 4. 非功能需求

會改變設計的那幾條，同時列為設計重點，用保證條件對到測試。

| 項目 | 目標值 | 驗證方式 | 對應設計重點 |
|---|---|---|---|
| 通知延遲 | 歸還後 1 分鐘內送出（p95） | staging 量測佇列延遲 | 無；佇列既有能力 |
| 熱門書的候補人數 | 同一本書 500 人候補時，指派只讀第一位 | 查詢計畫確認用到 `(book_id, status, queued_at)` 索引 | D1 |
| 逾期收回的延遲 | 保留 48 小時，最多晚 5 分鐘收回 | 排程頻率決定，不另測 | 無；偏離見第 7.1 節 |
| 外部服務失敗 | 簡訊服務逾時 10 秒；失敗不影響預約狀態 | D3-G3 | D3 |
| 個資 | 通知列與日誌只存 reader_id，送出時才讀 Email、電話 | 審查 hold_notifications 的欄位與日誌欄位 | 無；沿用既有讀者資料的存取 |

## 5. 設計重點

細節判斷表：每個處理元件、每個功能編號，判斷讀者只看概觀圖推不推得出正確做法（寫法見 design-to-tech-spec 的 `references/design-points.md` 第 1 節）。

| 項目 | 結論 | 依據 |
|---|---|---|
| 建立預約、H01 | 概觀推得出 | O-04：`HoldService.place` 先用 `countActive` 檢查每人 5 筆再寫入。同一人同時送出兩筆的情況，列在審查重點第 1 題 |
| 歸還、指派下一位、H02 | D1 | 概觀推不出：指派要和歸還在同一個交易，通知要等提交後才入列；兩個複本同時歸還時不能都給第一位 |
| 取書借出、逾期收回、取消預約、H03、H04、H05 | D2 | 照慣例會錯：先查狀態再更新，取書、逾期、取消同時發生時，兩邊都以為自己成功 |
| 發送通知（worker）、H06 | D3 | 概觀推不出：重試最多 3 次、沿用同一個冪等鍵，第 3 次失敗後預約仍是保留中 |
| 通知管道 | 標名稱：Strategy；D3 | 標在 O-04。概觀推不出：新增一種管道除了實作類別，還要在 `ChannelRegistry` 和 `readers.notify_channels` 登記 |

### D1 歸還時指派下一位

- **問題**：複本歸還時要立刻保留給排第一位的讀者。同一本書的兩個複本同時歸還，不能都給第一位，也不能有一本被上架；交易回滾時，不能已經通知讀者。
- **為什麼要畫**：概觀推不出：類別圖只看得出 `returnCopy` 呼叫 `assignNext`，看不出兩者要在同一個交易、通知要等提交後才入列，也看不出兩個複本同時歸還時怎麼不搶到同一位。
- **做法**：在歸還的交易裡，用 `FOR UPDATE SKIP LOCKED` 取第一位等待中的預約，寫入保留中、把複本放上保留架，並在同一個交易裡寫通知列；交易提交後才入列。
- **放棄的做法**（「歸還後由排程掃描指派」是大方向，在第 2 節方案選擇比較過，這裡只寫方案 B 之內的取捨）：
  - 不加 `SKIP LOCKED`：第二個交易等第一個提交後重讀，那一位已不是等待中，查詢回空，複本被上架，但其實還有人在等。
  - 交易內直接呼叫通知服務：交易回滾時讀者已經收到「書到了」。
- **feature**：H02。**情況**：(1) 交易與鎖、(3) 跨執行單元交接。
- **圖**：只有一張展開圖，不畫破題圖。

| 編號 | 保證條件 | 測試 |
|---|---|---|
| D1-G1 | 歸還時有人等待，複本在同一個交易裡保留給 `queued_at` 最早的那一位 | `ReturnAllocatesHoldTest::testReturnedCopyGoesToEarliestWaitingHold` |
| D1-G2 | 同一本書兩個複本同時歸還，分別保留給前兩位，不會有一本被上架 | `ConcurrentReturnTest::testTwoCopiesReturnedTogetherGoToFirstTwoHolds`（兩條連線交錯執行） |
| D1-G3 | 歸還的交易回滾時，不會送出任何通知 | `ReturnAllocatesHoldTest::testRollbackSendsNoNotification` |
| D1-G4 | 沒有人等待時，複本上架 | `ReturnAllocatesHoldTest::testNoWaitingHoldPutsCopyOnShelf` |

![D1-1 循序圖](out/d1-1-sequence.svg)

### D2 保留中的預約怎麼結束

- **問題**：取書、逾期、取消三條路都可能結束同一筆保留中的預約。結束後的副作用（建立借閱、改派下一位）只能做一次；兩方都以為自己贏了，複本會被處理兩次。
- **為什麼要畫**：照慣例會錯：慣例是先讀出預約、檢查狀態、再更新，三條路同時發生時都會通過檢查。
- **做法**：三條路都用條件式更新 `closeIfReady`，只在狀態還是保留中時寫得進去。只有寫進去的一方做副作用；寫不進去的一方重讀狀態，回錯誤碼或略過。
- **放棄的做法**：
  - 先查狀態再更新：查與寫之間另一方寫入，兩方都以為自己贏了。
  - 逾期排程用一句 `UPDATE` 批次寫入：只拿得到總筆數，不知道哪幾筆是自己寫進去的，改派時無從判斷。
  - 用分散式鎖鎖住預約：鎖逾時和程序當掉時的釋放時機不可靠；資料庫的條件式更新已經足夠。
- **feature**：H03、H04、H05。**情況**：(2) 狀態競爭、(5) 冪等。
- **圖**：牽涉三個執行單元，展開圖兩張，先畫破題圖。

| 編號 | 保證條件 | 測試 |
|---|---|---|
| D2-G1 | 逾期和取書同時發生時只有一方生效；取書輸了回 HOLD_EXPIRED，不建立借閱 | `HoldRaceTest::testCheckoutAfterExpiryIsRejected` |
| D2-G2 | 取消和逾期同時發生時，下一位只被指派一次 | `HoldRaceTest::testCancelAndExpiryAssignNextOnlyOnce` |
| D2-G3 | 已經結束的預約，逾期排程再掃到也不做任何事 | `ExpireHoldsJobTest::testClosedHoldIsSkipped` |
| D2-G4 | 逾期排程處理到一半失敗，下一輪重跑不會重複改派 | `ExpireHoldsJobTest::testRerunAfterPartialFailureDoesNotReassignTwice` |

![D2-1 破題圖](out/d2-1-frame.svg)

![D2-2 狀態圖](out/d2-2-state.svg)

![D2-3 循序圖](out/d2-3-sequence.svg)

### D3 通知管道的擴充點

- **問題**：通知要支援 Email、簡訊，下一版加 App 推播。每種管道的重試、冪等、失敗處理要一致；外部服務可能逾時，佇列也可能重送。
- **為什麼要畫**：概觀推不出：管道套用 Strategy（標在 O-04），運作方式從名稱推得出，所以不畫；推不出的是新增一種管道還要登記哪幾處，以及重試時怎麼沿用冪等鍵、失敗到第幾次為止。
- **做法**：管道實作 `NotificationChannel`，在 `ChannelRegistry` 登記。管道只收讀者、內容和冪等鍵，不認得預約；內容由 `SendHoldNotificationJob`（屬於 Holds）組好。指派時每個管道寫一列通知，帶一個冪等鍵；worker 一次處理一列，失敗最多重試 3 次，重試沿用同一個冪等鍵。
- **放棄的做法**：
  - 每種管道一個 job 與佇列：重試、冪等、狀態更新要寫好幾份。
  - worker 裡用 switch 分管道：每加一種都要改 worker。
  - 管道直接收 `Hold`、自己組內容：Notifications 會反過來依賴 Holds，兩個模組互相依賴，改預約就得一起看通知管道。
- **feature**：H06。**情況**：(6) 擴充點、(11) 外部系統整合。
- **圖**：只牽涉通知 worker 一個執行單元，不畫破題圖。

| 編號 | 保證條件 | 測試 |
|---|---|---|
| D3-G1 | 新增一種管道時，指派與 worker 的程式不用改 | 無法自動測試：這是程式結構的性質。替代驗證：設計審查時對照 D3-1 的登記清單；實作後看新增管道的 PR 是否只動了那三處 |
| D3-G2 | 佇列重送同一列通知時，簡訊只發一次 | `SendHoldNotificationJobTest::testRedeliveredJobReusesIdempotencyKey`（依賴假設 A-01） |
| D3-G3 | 第 3 次失敗後標成 failed、不再重試，預約仍是保留中 | `SendHoldNotificationJobTest::testThirdFailureMarksFailedAndKeepsHoldReady` |
| D3-G4 | 已經是 sent 的通知列，再被處理時直接略過 | `SendHoldNotificationJobTest::testSentNotificationIsSkipped` |

![D3-1 類別圖](out/d3-1-class.svg)

![D3-2 循序圖](out/d3-2-sequence.svg)

### ADR 候選

拿七個門檻（design-to-tech-spec 的 `references/architecture.md` 第 5 節）對照方案選擇、模組與依賴，以及寫了放棄的做法的設計重點。這裡只是候選，上線後才轉成正式 ADR。

| 決策 | 觸發的門檻 | 出處 |
|---|---|---|
| 歸還的交易裡直接指派下一位，通知提交後才入列（方案 B） | (1) 新增元件：通知 worker、expire_holds 排程；(5) 有兩個以上候選做法 | 方案選擇 |
| 新增 Holds、Notifications 兩個模組，依賴方向 Holds → Notifications | (1) 新增元件 | 模組與依賴 |
| 指派用 `FOR UPDATE SKIP LOCKED` 取第一位等待中的預約 | (5) 有兩個以上候選做法 | D1 |
| 保留中的預約一律用條件式更新結束 | (5) 有兩個以上候選做法 | D2 |
| 通知管道用 Strategy 加登記，內容由 Holds 組好 | (5) 有兩個以上候選做法 | D3 |

## 6. 上線與遷移

| 步驟 | 內容 |
|---|---|
| 前置條件 | MySQL ≥ 8.0.1（D1 用到 `SKIP LOCKED`） |
| 部署方式與順序 | 先跑 migration，再部署程式；`expire_holds` 最後啟用 |
| schema 變更 | 新表 `holds`、`hold_notifications`；`copies` 新增 `held_for_hold_id` 與狀態值 on_hold_shelf；`readers` 新增 `notify_channels`（O-05） |
| 資料回填 | 無；`notify_channels` 由 migration 的預設值 `["email"]` 處理 |
| 新排程與設定 | 排程 `expire_holds` 每 5 分鐘；設定 `holds.ready_hours = 48`、`holds.max_active = 5` |
| 錯誤碼與文件 | 新增 HOLD_LIMIT_REACHED、HOLD_EXPIRED、HOLD_CANCELLED、HOLD_ALREADY_CLOSED、COPY_HELD_FOR_OTHER；更新 API 文件 |
| 開放時機 | 前端的「預約」按鈕由設定 `features.holds` 控制；後端 API 上線即可用 |
| 回滾 | 撤回程式後，保留架上的複本會停在 on_hold_shelf，櫃台無法借出。回滾前先把這些複本改回 on_shelf、清掉 `held_for_hold_id`；`holds` 表留著無害 |

## 7. 偏差與未決

### 7.1 偏離 Implement Feature Spec Doc

| Implement Feature Spec Doc | 實作 | 依據 |
|---|---|---|
| H04「保留逾期未取，改給下一位」 | 逾期收回最多晚 5 分鐘（排程頻率） | 第 4 節；PO／PM 已同意（System Design Consensus Doc 第 3 節） |

### 7.2 未決

| 編號 | 問題 | 標在哪裡 | 狀態 |
|---|---|---|---|
| Q-01 | 保留逾期未取要不要記違規點數？Implement Feature Spec Doc 沒有寫。要記的話，D2 的逾期路徑多一個步驟。由 PO／PM 決定 | D2-2 | 未決 |

### 7.3 假設

| 編號 | 假設 | 標在哪裡 | 查證 |
|---|---|---|---|
| A-01 | 簡訊服務收到相同的冪等鍵時不會重發 | O-04、D3-1、D3-2 | 待查證（向簡訊供應商確認 API 文件） |

## 8. 自動檢查結果

<!-- check-results:start -->
<!-- 這一段由 scripts/check.py 產生，不要手改 -->

檢查日期 2026-12-16。只檢查文件（沒有指定程式 repo）。

**執行 14 項，13 項通過，1 項不通過；11 項實作後才跑。** 用了 0 個刻意省略宣告（共 0 個）。

| # | 檢查 | 時機 | 類型 | 結果 |
|---|---|---|---|---|
| 1 | 穩健圖的連線符合規則 | 設計 | 阻擋 | 通過（91 條連線） |
| 2 | 循序圖的訊息，在類別圖上找得到對應方法 | 設計 | 阻擋 | 通過（13 則訊息） |
| 3 | 狀態圖、活動圖提到的方法，在類別圖上找得到 | 設計 | 可宣告 | 通過（3 個方法） |
| 4 | 穩健圖的資料表，在 ER 圖上找得到 | 設計 | 可宣告 | 通過（15 處） |
| 5 | 範圍清單的每一項，至少出現在一張概觀圖 | 設計 | 阻擋 | 通過（39 項） |
| 6 | 細節圖的元素，在概觀圖上找得到 | 設計 | 阻擋 | 通過（39 個元素） |
| 7 | 同一個項目在各圖名稱一致 | 設計 | 阻擋 | 通過（34 個 alias） |
| 8 | SVG 大小在硬邊界內 | 設計 | 阻擋 | 通過（14 張；寬 ≤ 1430px、縮放後高 ≤ 1800px） |
| 9 | 沒有殘留的未決項目 | 設計定案 | 阻擋 | **不通過 1 項** |
| 10 | 類別和方法在程式碼裡存在 | 實作後 | 阻擋 | 未執行：實作後才跑，要加 `--repo` |
| 11 | 類別的新增、修改標記對得上基準版 | 實作後 | 阻擋 | 未執行：實作後才跑，要加 `--repo` |
| 12 | 方法的新增、修改標記對得上基準版 | 實作後 | 阻擋 | 未執行：實作後才跑，要加 `--repo` |
| 13 | 刪除標記對得上基準版 | 實作後 | 阻擋 | 未執行：實作後才跑，要加 `--repo` |
| 14 | 程式錨點在程式碼裡存在 | 實作後 | 阻擋 | 未執行：實作後才跑，要加 `--repo` |
| 15 | 圖內區塊寫到的方法、欄位、錯誤碼在程式碼裡存在 | 實作後 | 阻擋 | 未執行：實作後才跑，要加 `--repo` |
| 16 | 保證條件對應的測試存在 | 實作後 | 阻擋 | 未執行：實作後才跑，要加 `--repo` |
| 17 | 所有假設都已查證 | 實作後 | 阻擋 | 設計時：圖上的假設編號都在假設表（通過）。查證：未執行，1 個待查證，跑實作檢核項前要查完 |
| 18 | 程式碼裡新增的類別和資料表，都在範圍清單上（例外類別除外） | 實作後 | 可宣告 | 未執行：實作後才跑，要加 `--repo` |
| 19 | 新增類別中被其他類別呼叫的方法，都畫在圖上 | 實作後 | 可宣告 | 未執行：實作後才跑，要加 `--repo` |
| 20 | 概觀圖的元素數量在上限內 | 設計 | 阻擋 | 通過（6 張概觀圖） |
| 21 | 類別圖用程式裡的名稱，每個元素寫出職責 | 設計 | 阻擋 | 通過（2 張類別圖、22 個元素） |
| 22 | 每個處理元件、每個功能編號，在細節判斷表上都有結論 | 設計 | 阻擋 | 通過（5 列、14 個要判斷的項目） |
| 23 | 架構需求：觸發了的維度都有推論、證據與落點 | 設計 | 阻擋 | 通過（6 個維度） |
| 24 | 模組與依賴表完整，類別圖的跨模組依賴都在允許範圍內，沒有循環 | 設計 | 阻擋 | 通過（4 個模組、類別圖上 4 條跨模組依賴） |
| 25 | 程式碼裡跨模組的依賴都在允許範圍內 | 實作後 | 可宣告 | 未執行：實作後才跑，要加 `--repo` |

**第 9 項不通過的內容**

- Q-01：保留逾期未取要不要記違規點數？

**各概觀圖的元素數量**（第 20 項）：O-01 節點 15、連線 19；O-02 節點 14、連線 18；O-03 節點 13、連線 15；O-04 類別 14；O-05 表 5；O-06 動作 8、泳道 3

<!-- check-results:end -->

## 9. 審查重點

把人工審查清單展開成這份文件的具體問題，給設計審查 skill 使用。審查只回報問題，分成必修與建議。

**設計定案前**

| # | 問題 | 清單項目 |
|---|---|---|
| 1 | 細節判斷表把「建立預約」判成概觀推得出：同一人同時送出兩筆，會不會超過每人 5 筆？會的話，這是照慣例會錯的地方，要升成設計重點 | (1) |
| 2 | D1 放棄「不加 SKIP LOCKED」的理由，是 MySQL 鎖等待後重讀的行為。這個行為在專案用的資料庫版本上確認過了嗎？ | (2) |
| 3 | D2 放棄分散式鎖的理由成立嗎？取消和取書都是使用者操作，有沒有必須先鎖、不能事後回錯誤的情境？ | (2) |
| 4 | 只看 D2-1，看得出「三條路搶著結束同一筆預約，只有寫進去的一方能動複本」嗎？ | (4) |
| 5 | D2-2 和 D2-3 有沒有在回答同一個問題？ | (3) |
| 6 | D1-G2 要靠兩條連線交錯執行才測得到。測試環境做得到嗎？做不到的話，要改標「無法自動測試」並寫替代驗證嗎？ | (5) |
| 7 | 第 3 節的「簡訊服務的冪等鍵」導出假設 A-01。A-01 不成立時，D3-G2 怎麼辦，要改成自己記錄已發送嗎？ | (6) |
| 8 | D2-3 的條件式更新片段、D3-1 的 SmsChannel 片段，有幫助理解嗎，還是可以拿掉？ | (7) |
| 9 | 第 7.1 節的偏差標注「PO／PM 已同意」，有對應的紀錄嗎？Q-01 由誰、在什麼時候決定？ | (8) |
| 10 | 找一位沒參與這次設計的人，只看 O-01 到 O-06，說得出這次實作的全貌嗎？ | (9) |
| 11 | 1.3「規模」的證據是「使用者表示」：500 人這個上限有紀錄嗎？候補人數再多一個量級，D1 的做法還成立嗎？ | (11) |
| 12 | 方案 A 放棄的理由是「複本可能先被借走」。如果歸還後先把複本放在歸還車、不上架，A 還有這個問題嗎？這個變形考慮過嗎？ | (12) |
| 13 | 模組表允許 Notifications 依賴 Readers，但 Readers 沒畫成 package：通知管道用到 `Reader` 的哪些欄位，要不要畫出來？ | (13) |
