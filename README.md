# PTTStar-Publisher

透過 GitHub Actions 將 `starahsu/PTTStar` 的正式 Release 附件安全發布至 Cloudflare R2 並清除 Cloudflare 快取。

---

## 1. 一次性設定

1. **建立 Private Repo**：使用本人瀏覽器於 GitHub 建立 Private Repo `starahsu/PTTStar-Publisher`。
2. **上傳範本**：將本資料夾所有內容複製到 `PTTStar-Publisher` 根目錄，審核後 push 至 `main`。
3. **保護分支**：在 `Settings → Branches` 設定 `main` 分支保護（禁止 force push）。
4. **建立 Environment `production`**：
   - 建議設定 `Required reviewers` 為本人。
   - 設定 `Deployment branches` 僅限 `main`。
5. **設定 Environment Secrets（於 `production` Environment 內）**：
   - `SOURCE_REPO_TOKEN`：Fine-grained PAT，僅選取 `starahsu/PTTStar`，權限僅需 `Contents: Read`（`Metadata: Read` 會自動勾選），並設定到期日。
   - `R2_ACCESS_KEY_ID`、`R2_SECRET_ACCESS_KEY`、`R2_ENDPOINT_URL`：建議使用僅授權 `pttstar-update` 與 `pttstar-download` 兩個 bucket 的 Object Read & Write 權限之 R2 Token。
   - `CF_ZONE_ID`、`CF_API_TOKEN`：CF API Token 僅授權該 Zone 的 `Cache Purge` 權限。

---

## 2. AI 憑證隔離

為確保 AI 無法讀取或觸發 Publisher Repo 與正式發布金鑰：

1. 建立專供 AI 使用的 Fine-grained PAT：
   - 僅選取 `starahsu/PTTStar`。
   - 權限僅給 `Contents: Read and write`；**不要**給 `Actions`、`Workflows` 或 `Administration`。
2. 本機切換憑證：
   - 執行 `gh auth logout`，再執行 `gh auth login --with-token` 貼入該 PAT。
   - 於 Windows 認證管理員 / Git Credential Manager 移除舊的 `git:https://github.com` 憑證，之後 `git push` 改用該 PAT。
   - 本人管理 `PTTStar-Publisher` 僅透過瀏覽器操作。
3. **驗證隔離是否成功**：
   - `gh api repos/starahsu/PTTStar-Publisher` 應回傳 `404`。
   - `gh workflow run -R starahsu/PTTStar-Publisher publish.yml` 應失敗。

---

## 3. Dry Run

- **GitHub Actions**：進入 `Actions → Publish → Run workflow`，填入 `tag`（例如 `v4.0.0-beta.16`），保持勾選 `Dry Run`，執行後檢查 log 中的 `#NOTE` 與發布計畫。
- **本機測試**：設定環境變數 `SOURCE_REPO_TOKEN` 後執行：
  ```bash
  python publish.py --tag <tag> --dry-run
  ```

---

## 4. 日常發布

1. 要求 AI 準備發布並產生 Draft Release。
2. 開啟 Draft Release 網址，審核並修改 Release Note（**只有 `- ` 或 `* ` 清單項目會進入更新器的 `#NOTE`**）。
3. 確認 Release 具備 4 個必要附件：`PTTStar-{fv}.zip`、`PTTStar-latest.zip`、`version.txt`、`SHA256SUMS.txt`。
4. 點擊 **Publish release** 公開該 Release。
5. 前往 `PTTStar-Publisher` 的 Actions → `Publish`：
   - 建議先執行一次 **Dry Run** 確認計畫無誤。
   - 再取消勾選 **Dry Run** 正式執行，完成後檢視 Job Summary。

---

## 5. 失敗處理

- 先檢視 Actions log，依據印出的已完成 key 判斷進度。
- **`version.txt` 上傳前失敗**：使用者端尚未看到新版，修正問題後以同一個 `tag` 重跑即可（會冪等覆寫同一批 key）。
- **Purge 失敗（exit code `2`）**：檔案與 `version.txt` 皆已上傳，可直接重跑同 `tag` 或至 Cloudflare 後台手動 purge。
- **需要撤回**：若舊 Release 仍在，可用舊 `tag` 重新執行 Publisher；或使用本機舊流程備援。

---

## 6. 金鑰輪替

新流程驗證完成後，建議立即輪替金鑰：
1. 於 Cloudflare 重新產生 R2 Token 與 API Token。
2. 更新 `PTTStar-Publisher` 的 `production` Environment Secrets。
3. 撤銷舊 Cloudflare Token，並刪除本機的 `publish/.env`。

---

## 7. 安全說明

- Workflow **不會** checkout `starahsu/PTTStar`，也**不會**執行任何下載的附件內容。
- R2 bucket 名稱與網域皆寫死於 `publish.py`，不接受 Release 外部輸入覆蓋。
