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

## 8. Qt 多平台發布（4.1.0 起）

Windows 不再執行舊的 publish_pttstar.bat（該流程仍編譯 MFC、關閉執行中的程式並清除 Release）。
先完成 Qt Release 驗證、以現行 package/deploy 流程取得乾淨獨立 package，將 Qt 執行檔命名為
PTTStar.exe，保留 Qt runtime、plugins、編碼表與 data/。Qt stage 自動補齊 tracked 的五個 IP 資料檔
（geo_ip.bin、proxy_ip.bin、vpn_ip.bin、geoname_translation.txt、taiwan_ip_detail.txt）；
若 package 中已有同名異內容則拒絕。原 package 不會被修改。符號 PDB 從已驗建置保留於本機，
不放進下載包。

在 source repo 根目錄執行（先用真實 package，目錄必須是全新的）：

```powershell
$commit = (git rev-parse HEAD).Trim()
python publish/publish_pttstar.py --stage-qt-release v4.1.0-beta.1 --release-dir <clean-package> --stage-dir <new-temp-dir> --source-commit $commit --windows-only --notes-file <approved-release-notes.md> --dry-run
```

--notes-file 使用已審核的 Markdown 清單產生 #NOTE；未指定時才使用 Git 草稿，正式 Publisher 仍以人工審核的 GitHub Release body 為準。
本機 dry-run 不需 tag、不讀 .env、不上傳，仍核對 Qt CMake/EXE 版本、HEAD 與公開現行 version.txt；
若列出 DELETED，除非明確確認為刻意移除，務必回答 N。Dry-run 故意產出
SHA256SUMS-dryrun.txt（而非 Publisher 需要的 SHA256SUMS.txt），禁止作為 Release 附件。
正式 staging 需乾淨 tracked 工作樹、tag 指向 HEAD、package 來源 commit 一致；移除 --dry-run 並
使用另外全新 stage 目錄。必須保留原 Windows 四個附件，另加 release-artifacts.json。
正式發布仍由本人在 private Publisher repo 中先 Dry Run 審核再確認，不由本機 stage 自動觸發。

若 macOS/Linux 已有從同一 commit 建置且獨立驗證的真實 package，以一個或多個
--platform-artifact <metadata.json> 替代 --windows-only；metadata 與 package 同目錄，
欄位為 platform、version、commit、filename、size（bytes）、sha256（64 小寫 hex）、format。
例如 platform=macos-arm64、version=4.1.0 Beta 1、filename=PTTStar-4.1.0-beta.1-macos-arm64.zip。
Linux 支援 linux-x64/linux-arm64 的 .tar.gz 或 .zip，macOS 支援 macos-arm64/macos-x64
的 .zip 或 .dmg。缺件、錯版本、錯 commit、重複平台、錯路徑或雜湊不一致皆拒絕，
不造假檔或下載連結。Windows-only 必須明示，其他尚未交付的真實 package 不在 index 列出。

Publisher template 需同步 publish.py **及 platform_artifacts.py** 至獨立私有 Publisher repo
並由本人先執行該 repo 的 dry-run。新 Publisher 仍相容舊四附件的 Release；新 index 會在
R2 寫入前核對 tag commit、所有 package 的 SHA/size、檔名/格式與 SHA256SUMS，
下載平台包只放既有 download bucket 的版本化檔名，release-artifacts.json 只作手動下載索引，
**不作 macOS/Linux 自動更新 manifest**。平台包完成後才上傳索引，接著仍最後發布 Windows version.txt。
若重新發布沒有 index 的舊版，不會刪除先前平台索引；網站應以 index 自有 version 欄顯示其版本，
不可假稱舊版/目前版本具有該平台。沒有同步新 Publisher 前，絕不可宣稱遠端已支援新平台附件。

## 9. 官網與 Qt 一次發布（7 附件）

準備獨立於 package／stage 的核准官網資料夾，提供 `index.html`、`download.html`。
在原 Qt stage 指令加上 `--website-dir <approved-website-dir>` 及 `--notes-file <approved-release-notes.md>`；
只會加入兩個固定 HTML 檔，並納入同一 SHA256SUMS.txt。Windows-only 合併 stage 共 7 個附件。
由同一個 `Publish` workflow 發布，不新增另一個 flow。全部附件驗證後，先檢查既有 `pttstar-website` 兩個物件是否可讀，
仍使用原 production Environment R2／Cloudflare 設定；讀取檢查不代表有寫入權限，若權限不足由管理者處理，不自動擴權。
上傳程式與 ZIP/index，再上傳 `pttstar-website` 的 `index.html`、`download.html`（text/html; charset=utf-8、no-store），
最後上傳 version.txt，再一併 purge 官網 `/`、`/index.html`、`/download.html` 與原發布網址。
網站上傳失敗不會上傳新版 version.txt，但已成功寫入的第一個 HTML 不會回滾；修復失敗原因後，以同一核准 tag／附件重跑。
7 附件的 #NOTE 維持 stage 原始核准內容，不會以 Release body 重建。
核准的 GitHub Release 附件及 SHA256SUMS.txt 為信任來源；Publisher 驗證完整性與附件名單，不是獨立簽章或另外固定 checksum 清單的雜湊。
舊四／五附件 Release 仍維持原行為，`--publish-qt-stage` 不適用官網合併 stage。

使用 7 附件前，先將更新後的 `publish.py`、`platform_artifacts.py` 同步到私人 Publisher repo 根目錄並完成審查；`publish.yml` 不變。

## V2 compatible base (offline Phase B+)

Use the exact release directory produced by `scripts/package-portable.ps1 -IncludeInternalUpdater`,
not a user's running installation. In Python, import `publisher.v2_base.build_base`
with `publish/` on the module search path. Pass the staged package directory,
a dedicated existing output directory, canonical version, positive catalog serial,
a trusted Ed25519 signing callback `sign(payload)->64 bytes` and matching
`verify(payload,signature)->bool` callback. No private key is stored or read by
the assembler. The publicly known test key is used only by offline fixtures.

The generated ZIP includes the exact 35 managed files, fixed helper and license,
plus `_pttstar-update-v2.json` with the signed base catalog/manifest and empty pin.
Only the managed files enter the version manifest. Immutable local objects are
`v2/blobs/<raw SHA-256>.gz` and `v2/manifests/<canonical-version>.json`.
Unchanged valid gzip objects are reused; corrupt or conflicting immutable
objects fail closed. No user profile, test executables, or extra entries accepted.

Supply the previous verified base ZIP for subsequent versions. A new complete
ZIP is generated only when the actual per-path compressed download bytes exceed
50% of the previous base ZIP size, or `compatibility_or_security=True` is
explicitly supplied. Otherwise only missing immutable blobs/manifest are assembled.
Do not bypass the existing base input to force a refresh. A helper/license change
requires the explicit compatibility/security reason. The ZIP name is immutable,
not a rolling latest ZIP; the base is not periodically rebuilt by this module.

Run `python -m unittest discover -s publish/tests -p test_v2_base.py` with the
existing local fixture dependency Python cryptography. The Qt native fixture
also verifies the generated signed installed state through actual app/helper
discovery and apply, using only the public test key and local synthetic roots.
Without a prior signed catalog, the base contains the initial catalog. For a
subsequent release, pass the exact previous signed catalog; the new base embeds
the exact rolling envelope that will become the public latest pointer. It must
not use a different payload with the same serial. Nothing in the base assembler
contacts R2, GitHub or the official site.

## One-time V1 compatibility bridge (offline Phase C)

The existing V1 updater accepts a normal SHA-256 version.txt and relative
scatter paths. Use `publisher.v2_bridge.build_bridge` with the same 37-file
staged package, a separate dedicated existing output directory, the frozen
bridge version, and the previous verified V1 version.txt. It assembles a
frozen version.txt plus exact raw files under raw/. Unchanged bytes retain
their previous per-file version stamps; the new helper/license and EXE receive
the bridge version. The legacy EXE entry is last. Only the two historical
dwebp.exe/webpmux.exe tombstones are permitted; no profile path or installed
V2 state is ever included. Existing parsers accept the two fixed files only
with explicit bridge=True, and the ordinary V1 publishing path is unchanged.

A V1 bridge update intentionally does NOT scatter _pttstar-update-v2.json:
the historical updater leaves its timestamp transaction for next startup,
which must be handled as legacy recovery before V2 state exists. The new
signed-capable app acquires the root lease, validates known V1 transaction
paths and cleans up only owned product backups, preserving unrelated .old
files. The first successful signed update creates verified installed state.
The B+ fresh base ZIP still contains the signed state. Keep the bridge's raw
objects and version.txt frozen after activation; subsequent V2 releases use
the signed catalog and immutable blobs, not new V1 manifests.

The actual offline probe tests/update_helper/LegacyBridgeProbe.cpp is built
against tagged historical Core/Update/AutoUpdater.cpp and Base/Utils.cpp,
with the corresponding native Win32 adapter for Beta15/16 and Beta4, or the
tagged Shell/Qt/Platform.cpp and QtCore for Beta5. Its local HTTP stub serves
only the staged version.txt and raw directory. The driver
tests/update_helper/run_legacy_bridge.py applies the bridge using those
historical probes and the local immutable Beta4/5 ZIPs, then runs the
separate Qt fixture6/7 and native fixture helper. Beta15/16 use synthetic
older-file baselines if no actual historical package exists; that is a Core
compatibility test, not an old MFC GUI test. No keys or profiles from the
real installation are accessed. Production public key/minimum version, actual bridge activation and deployment
of the existing private Publisher are still separate release decisions.


## Opt-in signed V2 release (offline integration, Phase E)

`publish.py::publish_v2_release` uses the existing R2 client/buckets and targeted
`purge_cloudflare_cache` callback; it is not a new workflow or service. Its
`sign`/`verify` callbacks must use the approved Ed25519 key that matches the
public key built into both the product and internal updater. No production
signing key is included. The existing V1 CLI remains the default and rejects publication if either the signed latest pointer or frozen
bridge version.txt is present. The direct local legacy fallback has the same
write guard. Normal pre-bridge V1 uploads remain unchanged.

Inputs are the exact approved 37-file product directory and dedicated local V2
staging directory. First activation requires the separately assembled legacy
bridge and byte-exact approved previous V1 version.txt. Subsequent releases
require the exact approved **current** base ZIP cached locally (its signed
manifest, catalog membership and remote object identity are verified). Do not
pass an older archived ZIP to force a refresh. No rolling latest.zip is written.
The prior signed catalog is read from origin, verified, and retained history is
unchanged; a new version advances serial and latest. The exact signed rolling
catalog is embedded in any new base ZIP. Fixed helper/license changes require
an explicit compatibility/security refresh; a new base alone does not replace
an existing installation's fixed helper. Verify updater protocol compatibility
before selecting a bridge/base version or allowing older versions in production.

All target blobs and the version manifest are validated before upload. Existing
immutable keys are checked for exact lengths and SHA-256 metadata (actual bytes
when legacy metadata is absent), never rewritten. Missing objects use
conditional create; mutable writes use the observed ETag. The base ZIP is sent
only when necessary under the existing >50% threshold or explicit reason.
The first activation uploads legacy raw differences and freezes version.txt;
future signed releases never write those root keys. The existing website pair
is optional but must be individually checksum-approved; only differing pages
are uploaded, and the signed latest pointer is written last. A real release
must update the approved download page to link to the selected immutable base
rather than the frozen V1 latest.zip. The download history may keep existing
historical ZIP links; no new complete ZIP is promised for every V2 version.

The final callback purges only relevant mutable URLs. If publication stops after
legacy version.txt but before signed latest, the bridge's signed update entry
fails closed until a successful retry; its ordinary app and legacy recovery
remain available. Retry of the same verified release reuses immutable objects
and can repeat the bounded cache purge; no broad purge or deletes. An ETag
conflict or failed write before latest leaves the preceding signed pointer
intact. There is no multi-object transaction over website/legacy files; partial
immutable or approved website writes may remain after an interruption. Retry
the same approved release, not an unrelated V1 publication. If latest was
committed and purge failed, report published/cache incomplete, not rolled back.

Offline tests use a synthetic in-memory S3 store with conditional writes and
public RFC8032 test key. R2's live conditional-put/ETag and cache behavior are
not verified by those tests. No production R2, GitHub, website, key or quota
mutation was made. Before real activation, approve the production key provider
and exact bridge version/floor, build the matching product/helper, stage and
review the bridge and website assets. The existing private Publisher action now
has an opt-in signed route (same concurrency group and production environment).
Sync the reviewed Publisher files and signer dependency to that private repo
only after approval; run the existing workflow's read-only dry-run with the
trusted provider, verify access/conditional operations and publish only on
explicit release approval. Keep the V1 bridge frozen and retain
the current base/artifact cache for subsequent signed releases.


## Single signed workflow dispatch and minimal source upload

Local staging is deliberately public-key-only, using installed Python
`cryptography==48.0.0` (same tested Ed25519 implementation as offline fixtures).
It creates a fresh source asset directory; it does not upload or load any
private key. Invoke from `publish/` using `python -m publisher.v2_stage`:

- Common: `--package <exact 37-file staged directory> --output <fresh directory>
  --tag <canonical v-tag> --version <display version> --source-commit <40 hex>
  --public-key <approved Ed25519 public key hex> --minimum-version <bridge floor>`.
- First bridge: `--mode bridge --prior-v1 <exact previous version.txt>
  --website-dir <approved HTML pair> --notes-file <approved short notes>`.
  The bridge version must equal the floor. This one-time source payload is the
  full exact package; it is not the public base ZIP, which the runner signs.
- Ordinary release: `--mode delta --previous-catalog <verified latest.json>
  --previous-manifest <verified latest manifest>
  --base-filename <current immutable base ZIP filename>
  --base-sha256 <approved current base ZIP SHA256>`.
  Additional `--previous-manifest` inputs may be supplied from the same verified
  catalog to avoid re-uploading historically reused raw blobs. The latest
  manifest is mandatory. The payload ZIP contains only new compressed raw-SHA
  blobs, never the full package. The exact 37-file raw identity inventory is in
  the small metadata file. An unchanged helper/license is recovered from the
  verified current base. The runner gets existing blobs from origin when needed
  and rebuilds a temporary exact package, not a second service or permanent cache.
- If a fixed helper/license truly changes, explicitly choose
  `--mode compatibility-refresh` with the same prior catalog/base inputs and
  approved website pair. This exception uses the full staged source package;
  routine delta cannot silently fall back to it. A large ordinary delta still
  uses the delta source payload and the existing >50% test creates the public
  base ZIP on the runner only. Any new base requires the approved `download.html`
  to contain its immutable download URL; include the approved pair with
  `--website-dir` when the base or release notes/history change.

The generated private source Release assets are exactly `v2-release.json`,
`PTTStar-v2-payload.zip`, `SHA256SUMS.txt`, `v2-prior-version.txt` for the first
bridge only, and `index.html` / `download.html` together when approved. Upload
only those assets to the private Source Release for the pinned tag; not a second
per-version complete ZIP/latest ZIP. The local staging result prints source
payload bytes, count of new blobs and the SHA256SUMS list digest for approval.
V2 never rewrites the legacy latest.zip. Retain the previous signed catalog and
manifest(s) and exact current base filename/hash in the release handoff; no
private key is needed to stage home uploads. Publisher validates the approved
checksum digest, exact asset set, source tag commit, target raw inventory,
trusted public key/floor, exact prior signed catalog and current base. If the
prior catalog advances before apply, abort rather than publish a different
catalog than approved. An exact already-committed target can retry idempotently.

**Activation checklist (one existing workflow, no alternate release path):**
1. Approve one real bridge version/floor and generate/control the actual
   production Ed25519 signing key using the existing owner-approved procedure.
   Review the exact `ProductionUpdateKey.cpp` source with the intended public
   key and floor, build both Qt product and helper from the pinned commit, and
   prove the signature discovery/helper handshake through the actual binaries
   with that trusted public key before approving metadata. The package checksum
   metadata binds the declared build identity; it is not independent proof that
   a PE actually embeds the declared key. The current unprovisioned source
   deliberately returns no key or floor. Never use the public fixture seed.
2. Approve the source-stage checksum-list digest and website/release notes, then
   sync the reviewed `publish.py`, `v2_stage.py`, `v2_base.py`, `v2_bridge.py`,
   `platform_artifacts.py`, requirements and existing `publish.yml` to the
   private Publisher repo. Keep its existing production approval/concurrency.
   Configure environment variable values `PTTSTAR_V2_PUBLIC_KEY` (public 32-byte
   key hex) and `PTTSTAR_V2_MINIMUM_VERSION` (canonical display version), and
   inject the private 32-byte Ed25519 seed hex through the existing Actions
   secret mechanism as `PTTSTAR_V2_SIGNING_KEY`. It is never passed on the CLI,
   written to artifacts or logged; the derived public key must match the
   approved metadata and trusted configuration. No new secret store.
3. Dispatch the existing `Publish` action with `tag`, `signed_v2=true`,
   `approved_sums_sha256=<approved digest>`, `dry_run=true` first. In signed mode
   the dry run needs existing R2 read credentials to verify origin; it performs
   no R2 puts or cache purge. Verify live conditional-write support separately
   on approved staging before production activation (offline tests use fake S3).
   After approval dispatch the same inputs with `dry_run=false`. Existing
   `signed_v2=false` remains the old V1 route before bridge, blocked afterwards.
   Any partial release retries the exact approved source assets, not a new V1
   publication. No production key, workflow execution or R2 action has been
   performed by these offline tests.
