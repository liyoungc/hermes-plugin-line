# 獨立連接器（不需要 Hermes）

同一個 LINE 官方帳號進多個群組，每個群組有自己的知識庫、記憶、成員名單，
並且可以各自選擇由誰回答：直接呼叫模型（`llm`），或交給 Muse（`muse`）。

```
LINE ──webhook──▶ 連接器 ──▶ 訊息落地（SQLite）──▶ 身分核准 ──▶ 要不要回？
                                                                  │
                                              llm：呼叫 Claude ◀──┤
                                              muse：排進佇列 ◀────┘
Muse ──本機 API（127.0.0.1:18792）──▶ 讀歷史／領問題／送回覆
```

## 為什麼這樣設計

- **先落地再處理**：每則訊息在任何判斷之前先寫進資料庫。摘要、檢索都從這份紀錄算出來，重啟不會遺失。
- **身分只認 userId**：LINE 顯示名稱任何人都能改，所以只當「提示」顯示給管理者，不會成為身分。
- **群組嚴格隔離**：查詢、摘要、成員名單都以群組為界；A 群的提示詞裡不會出現 B 群的任何內容。
- **對外只開 webhook**：公開的通道只接受有 LINE 簽章的請求。Muse 用的介面只聽本機，另外要帶 token。
- **reply-first**：一分鐘內用 reply token 回覆不計費；逾時或被拒才改用計費的 Push。

## 安裝與啟動

```bash
python3 -m venv ~/line-connector/venv
~/line-connector/venv/bin/pip install "hermes-plugin-line[standalone] @ git+https://github.com/liyoungc/hermes-plugin-line"
cp examples/config.example.yaml ~/line-connector/config.yaml && chmod 600 ~/line-connector/config.yaml
```

`~/line-connector/.env`（權限 600，金鑰只放這裡）：

```
LINE_CHANNEL_ACCESS_TOKEN=
LINE_CHANNEL_SECRET=
ANTHROPIC_API_KEY=
LINE_CONNECTOR_API_TOKEN=     # 自己產生：openssl rand -hex 32
```

第一次設定時還不知道管理者的 LINE userId：先啟動服務，用自己的 LINE 加機器人好友並傳一句話，再執行
`python -m line_platform.standalone --config ~/line-connector/config.yaml --seen`，
列出的 `dm  U...` 就是你的 userId。填進 `admins` 後重啟。

systemd 範例見 `examples/line-connector.service`。資料庫在 `$LINE_CONNECTOR_HOME/line_platform.db`（權限 600）。

## LINE 後台檢查清單

- Messaging API 已啟用；Webhook URL 指到 `https://<你的網域>/webhook/line`，按 Verify 顯示成功
- Use webhook：開
- Allow bot to join group chats：開
- Auto-reply messages：關
- Greeting messages：關

## 把巧可加進新群組

1. 在 LINE 把官方帳號邀進群組。
2. 巧可私訊管理者一組設定碼（不含任何群組訊息內容）。
3. 管理者私訊回覆其中一種：
   - `/group add <設定碼> family`：接 LLM，用預設模型
   - `/group add <設定碼> family llm opus`：接 LLM 並指定模型
   - `/group add <設定碼> family muse <Side Chat 代號>`：接 Muse，並綁定一個 Side Chat
4. 成員第一次發言時，巧可私訊管理者核准身分。

設定前，該群組的訊息不會被記錄，巧可也不會回話。

## 管理指令（只在管理者與巧可的私訊有效）

| 指令 | 作用 |
|---|---|
| `/member pending` | 列出待核准成員 |
| `/member approve <碼> <姓名> \| <角色> \| <關係>` | 核准新成員 |
| `/member approve <碼>` | 此人已在別群登記過，沿用身分 |
| `/member deny <碼>` | 拒絕 |
| `/group list` | 各群組的模式、回答來源、人數 |
| `/group add <設定碼> <標籤> [llm [模型] \| muse [Side Chat]]` | 設定新群組 |
| `/group backend <標籤> llm\|muse` | 切換回答來源，立即生效 |
| `/group model <標籤> sonnet\|opus\|haiku\|<模型 ID>` | 指定這個群組用的模型 |
| `/group muse <標籤> <Side Chat 代號>` | 綁定 Muse Side Chat |
| `/group mode <標籤> shadow\|quiet\|active` | 只記錄／只回 @／正常回答 |
| `/group summary [標籤]` | 看目前的滾動摘要 |
| `/kb reload` | 重新載入知識庫與定案事實 |
| `/journal stats` | 各群組收發則數、尚未設定的群組 ID |

## 知識庫與定案事實

每個群組一個資料夾：`$LINE_CONNECTOR_HOME/groups/<帳號>/<標籤>/`

- `kb.md`：知識庫。開頭可寫 `kb_version`。檔案一改就會自動重讀。
- `pinned.md`：手動維護的定案事實。自動摘要不會覆寫它。

知識庫沒有的答案，巧可會說不知道並請對方問管理者。金額、訂位編號、證件號碼、聯絡方式不要放進知識庫；歷史對話裡出現的這類內容，在送進模型前會先被遮蔽。

## Muse 本機 API

全部要帶 `Authorization: Bearer <LINE_CONNECTOR_API_TOKEN>`。

| 方法與路徑 | 用途 |
|---|---|
| `GET /api/v1/groups` | 群組清單、回答來源、綁定的 Side Chat、成員 |
| `POST /api/v1/groups/bind` `{"group": "disney", "muse_chat": "<UUID>"}` | 登記群組綁定的 Side Chat（不會切換回答來源） |
| `GET /api/v1/messages?group=disney&day=2027-02-14` | 某一天的全部訊息 |
| `GET /api/v1/messages?group=disney&q=集合` | 關鍵字搜尋 |
| `GET /api/v1/messages?group=disney&after_seq=120` | 從某則之後增量讀取 |
| `GET /api/v1/summary?group=disney` | 滾動摘要 |
| `GET /api/v1/turns[?muse_chat=<代號>]` | 等 Muse 回答的問題（含提示詞與上下文） |
| `POST /api/v1/turns/{id}/claim` | 領取一題（避免重複回答） |
| `POST /api/v1/turns/{id}/reply` `{"text": "...", "image_url": "https://..."}` | 回覆到原群組；可附一個媒體（欄位同下；turn 紀錄的 `answer_media`，圖片另記 `answer_image`） |
| `POST /api/v1/send` `{"group": "disney", "text": "...", "image_url": "https://...", "preview_url": "https://..."}` | 主動發訊息、圖片、影片、音檔或連結卡片 |

媒體：每次請求最多帶一個媒體欄位，`text` 與媒體至少要有一個；有媒體時先送媒體，`text` 當說明緊接在後。LINE 沒有上傳端點，只會自己去抓**公開 https 網址**，所以檔案要先放到公開位置；網址不是 https 或格式不對回 400，LINE 拒收回 502。

| 種類 | 欄位 | LINE 的限制 |
|---|---|---|
| 圖片 | `image_url`，選填 `preview_url`（省略時用原圖） | JPEG/PNG，原圖 ≤10 MB、預覽 ≤1 MB，網址 ≤2000 字 |
| 影片 | `video_url` ＋必填 `preview_url`（播放前顯示的圖） | mp4 ≤200 MB |
| 音檔 | `audio_url` ＋必填 `duration_ms`（長度，毫秒整數） | m4a/mp3 ≤200 MB |
| 連結卡片 | `link_url` ＋必填 `link_title`，選填 `link_label`（按鈕字，預設「開啟」，≤40 字） | 網址 ≤1000 字 |

`link_label` 超過 40 字回 400。

試跑：`/send` 與 turns reply 都可加 `"dry_run": true`，會做完全部檢查（欄位、網址、群組、turn 狀態），但什麼都不送，回 `{"ok": true, "dry_run": true, "would_send": [...]}`。驗收時請先用它，避免誤推進群組。

LINE 機器人不能送一般檔案（PDF、Word 等），要給檔案就放到公開網址再用連結卡片。`GET /api/v1/messages` 會列出巧可送出的媒體（`type` 為 `image`／`video`／`audio`／`link`，附 `media_url`；圖片另有 `image_url`）。

訊息預設會遮蔽敏感內容；加 `redact=0` 取得原文。
接 Muse 的群組，題目帶的回答規則和 LLM 群組不同：Muse 可以用綁定的 Side Chat 本身的記憶與資料回答，定案事實與知識庫是補充並在衝突時優先；不提供金額、訂位編號、證件號碼、聯絡方式的規則不變。所以綁定的 Side Chat 裡只放適合全群組成員知道的內容。

Muse 通常超過一分鐘才回覆。預設不發「請稍候」之類的佔位訊息（群組覺得吵；LINE 也沒有讓機器人按表情或在群組顯示「輸入中」的 API），答案直接送出：reply token 還有效就用免費的回覆，否則改用計費的 Push。要佔位訊息可設定 `muse.ack_text`。答案會引用（quote）原本的問題，方便在群組裡對上是回哪一句；LINE 若拒絕引用就照常送出不引用的版本。答案一律記在發問者名下，所以排隊期間有別人說話，也不會被誤判成「追問」而叫醒巧可。

## 擬稿與排程送出（Muse 擬稿、管理者按送出）

Muse 可以擬一則訊息（文字、媒體或兩者）並指定送出時間，但**沒有管理者在 LINE 按「送出」就不會送**。

| 端點 | 用途 |
|---|---|
| `POST /api/v1/drafts` `{"group": "disney", "text": "...", "send_at": "2026-12-05T09:00+08:00", "note": "為什麼擬這則"}` | 建立草稿；媒體欄位同 `/api/v1/send`；`send_at` 省略＝按下送出後立刻送；沒有時區就當成台北時間；過去的時間或超過一年回 400；可加 `dry_run` |
| `GET /api/v1/drafts[?status=pending]` | 列出草稿（`pending` 等確認、`approved` 等時間、`sent`、`failed`、`cancelled`） |
| `GET /api/v1/drafts/{id}` | 單一草稿（含 `near_drafts`：同群組前後 30 分鐘內的其他草稿） |
| `PATCH /api/v1/drafts/{id}` | 改內容（`text`／媒體欄位，整則換掉）、`send_at` 或 `note`；改了就回到等確認 |
| `DELETE /api/v1/drafts/{id}` | 取消（已送出的不能取消，回 409） |

確認方式：每建立或修改一次，巧可會私訊每位管理者一張預覽卡（群組、時間、附件、說明、全文），下面有「送出」「取消」兩個按鈕。只有管理者本人在私訊裡按才算。

需要重新確認的情況（不會自己決定）：

- 草稿改過：版本號加一，舊卡片的按鈕失效，要按新卡片。
- 按送出時原定時間已過（超過 2 分鐘）：回一張「現在送出／取消」卡，不會直接晚送。
- 排定時間到了但沒送成（例如 VPS 停機，晚超過 2 分鐘）：改回等確認並私訊「現在送出／取消」，只問一次。
- 同群組前後 30 分鐘內有其他草稿：卡片上標出草稿編號。

送出失敗會私訊管理者。注意：每張預覽卡算一則 Push（按鈕後的回覆用 reply token，不算）。

## 測試

```bash
pip install -e ".[test]" && pytest tests -q
```
