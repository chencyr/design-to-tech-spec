# design-to-tech-spec

把已經選定的系統設計方案，寫成一份 **Implement Tech Spec Doc**（實作技術規格書）：用 PlantUML 圖講清楚這次實作的全貌與實作時必須注意的地方，附一支檢查腳本，讓文件在整個實作期間都對得上程式碼。

這是一份 [Agent Skills](https://agentskills.io/specification) 格式的 skill：`SKILL.md` 加上參考文件、範本和 Python 腳本。它是 sdlc-build 系列的一員，前一步通常是 [interview-to-design](https://github.com/chencyr/interview-to-design) 與架構分析 skill。

## 兩個入口

| 入口 | 誰用 | 什麼時候 | 做什麼 |
|---|---|---|---|
| 撰寫 | SA | System Design，方案已選定 | 寫出整份文件，跑設計時的檢查，產生審查重點 |
| 檢核 | Developer | Implement 途中與完成後 | 對照程式碼跑實作檢核項，把實作途中改了的設計攤回文件 |

用法：`/design-to-tech-spec 撰寫 <上游文件路徑>`、`/design-to-tech-spec 檢核 <文件目錄>`。

## 文件長什麼樣

文件有兩個目的：

- **概觀**：整個實作範圍的全貌，不能遺漏、只畫到淺層。實作完成後，它就是核對「有沒有漏做」的清單。
- **細節**：只畫「設計重點」，畫到照著做不會做錯的深度。照慣例寫會做錯的一律是設計重點；其餘看讀者只靠概觀圖加上一個名稱推不推得出正確做法，推得出就不畫，套用的 design pattern 只在概觀標名稱。每個處理元件、每個功能編號的判斷結果寫成細節判斷表。

九段依序是：範圍（含範圍清單）、概觀、依賴的既有機制檢查、非功能需求、設計重點、上線與遷移、偏差與未決、自動檢查結果、審查重點。

圖用六種：穩健圖、類別圖、循序圖、活動圖、狀態圖、ER 圖。每個設計重點寫出保證條件，對到測試；需要多面向才看得懂的重點，先畫一張破題圖。

完整範例在 [`examples/library-holds/`](examples/library-holds/index.md)（虛構的圖書館預約候補）。

## 自動檢查

`scripts/check.py` 有 22 項檢查，例如：

- 範圍清單的每一項，至少出現在一張概觀圖。
- 循序圖的訊息，在類別圖上找得到對應方法。
- 類別圖用程式裡的名稱，每個類別、模組寫出職責；程式不是以類別組織時也要畫。
- 每個處理元件、每個功能編號，在細節判斷表上都有結論。
- 概觀圖的元素數量、每張圖縮到頁寬後的字級，都在上限內。
- 實作後：類別、方法、程式錨點都存在；新增、修改、刪除的標記對得上基準版（變更分支和目標分支的分岔點）；保證條件的測試存在；程式碼新增的類別都在範圍清單上。

檢查分兩層：讀圖和文件的核心換語言也能用；讀程式碼的語言轉接層目前只有 PHP。其他語言由 agent 照清單人工核對。需要判斷力的部分不靠腳本，而是展開成文件最後的「審查重點」，交給另一個 session 的設計審查。

## 需要

- Python 3.9 以上
- [PlantUML](https://plantuml.com/)（含 Graphviz）
- [pandoc](https://pandoc.org/)：產生 `index.html` 用，沒有也可以
- 中文字型：圖預設用 PingFang TC（macOS），其他系統改 `assets/_style.iuml` 的字型

```bash
python3 scripts/build.py examples/library-holds     # 產生 SVG、跑檢查、產生 HTML
```

## 安裝

以符號連結指向本機 repo，修改後立即生效：

```bash
ln -s <repo 路徑> ~/.claude/skills/design-to-tech-spec
```

## 目錄

```
SKILL.md              兩個入口的流程
references/           設計重點、圖、文件結構、檢查、用語
assets/               文件骨架 template.md、共用樣式 _style.iuml
scripts/              build.py、check.py、adapters/（語言轉接層）
examples/             虛構範例
```

## 授權

MIT
