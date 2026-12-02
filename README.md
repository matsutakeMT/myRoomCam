# camerabot — Discord Bot 兼 監視カメラ

USBカメラ(複数台)の映像を5秒ごとに保存し、1時間ごとにmp4化、日ごとに1ファイルへ結合してNASに保管する。
Discordから現在の映像やタイムラプスを取り出せる。

## 機能

| コマンド | 内容 | 使えるサーバー |
|---|---|---|
| `/snap camera:` | 現在の映像(時刻焼き込み済みJPEG) | Admin用・閲覧用 |
| `/timelapse camera: [minutes:]` | 直近最大60分のタイムラプス(720p, 10MB以内に自動調整) | Admin用・閲覧用 |
| `/status` | カメラ・NASの状態(実行者だけに表示) | Admin用のみ |

- コマンドは `ADMIN_GUILD_ID`(Admin用)と `VIEWER_GUILD_IDS`(閲覧用、カンマ区切りで複数可)のサーバーにだけ登録される。それ以外のサーバーやDMでは使えない
- `/snap` と `/timelapse` の結果はコマンドを打ったチャンネルに投稿される。使えるチャンネルやロールを絞りたい場合は、各サーバーの「サーバー設定 > 連携サービス > camerabot」で設定する

`ADMIN_CHANNEL_ID` に届く通知: 起動 / カメラ切断・復帰 / NAS書き込み不可・復帰 / NAS空き容量低下 / 日次結合失敗

## データの流れ

```
カメラ ─(常時キャプチャ)→ 最新フレーム(メモリ) ─→ /snap
                              │ 5秒ごと(時刻焼き込み)
                              ▼
  /var/lib/camerabot/buffer/<cam>/<日付>/<時>/<cam>_<YYYYmmdd_HHMMSS>.jpg ─→ /timelapse
                              │ 1時間ごとに mp4化(10fps → 1時間=72秒)
                              ▼
  /var/lib/camerabot/outbox/<cam>/<cam>_<日付>_<時>.mp4   (NAS停止中はここに溜まる)
                              │ NASへ転送
                              ▼
  /mnt/nas/camera/<cam>/_hourly/<cam>_<日付>_<時>.mp4
                              │ 翌日 00:05 以降に再エンコードなしで連結
                              ▼
  /mnt/nas/camera/<cam>/<YYYY-MM>/<cam>_<日付>.mp4
```

ローカルのJPEGはmp4化後も `local_keep_hours`(既定2時間)残して `/timelapse` に使い、その後削除する。

---

## セットアップ

### 1. Proxmox: カメラをVMに渡す(ポート指定)

ホスト側でカメラを挿した状態で確認する。

```bash
lsusb -t        # カメラの行が 480M なら USB2。USB3ハブは2つのハブとして見えるので、カメラがぶら下がっている側のバスを使う
```

例: Bus 01 → Port 2(ハブ)→ Port 1 / Port 2 にカメラ

```bash
qm set <VMID> -usb0 host=1-2.1,usb3=1
qm set <VMID> -usb1 host=1-2.2,usb3=1
```

- ハブを挿すミニPC側のポートと、ハブ側でどのカメラをどこに挿すかは固定しておく(変えるとパスが変わる)
- `usb3=1` は仮想xHCIコントローラに接続する指定(USB2のカメラでも使える)

### 2. VM: パッケージとタイムゾーン

```bash
sudo timedatectl set-timezone Asia/Tokyo
sudo apt install -y python3-venv ffmpeg fonts-noto-cjk v4l-utils cifs-utils
```

カメラの確認(VM内):

```bash
ls -l /dev/v4l/by-path/                       # *-video-index0 を config.yaml の device に書く
v4l2-ctl -d /dev/v4l/by-path/...-video-index0 --list-formats-ext   # MJPG 1920x1080 があるか
```

### 3. ユーザーと配置

```bash
sudo useradd -r -s /usr/sbin/nologin -G video camerabot
sudo mkdir -p /opt/camerabot /etc/camerabot /mnt/nas
sudo cp -r camerabot requirements.txt /opt/camerabot/
sudo python3 -m venv /opt/camerabot/.venv
sudo /opt/camerabot/.venv/bin/pip install -r /opt/camerabot/requirements.txt

sudo cp config.example.yaml /etc/camerabot/config.yaml      # カメラの device と name を編集
sudo cp .env.example /etc/camerabot/camerabot.env           # トークンとチャンネルIDを編集
sudo chown -R camerabot:camerabot /etc/camerabot
sudo chmod 600 /etc/camerabot/camerabot.env
```

### 4. NAS(LS220D)のマウント

LS220D の管理画面で以下を設定する。

- 共有フォルダ `camera` を作り、ユーザー `camerabot` に読み書き権限を付ける
- **その共有フォルダの「ごみ箱」を無効にする**(有効だと保存期間で消したファイルが trashbox に残って容量が空かない)

`deploy/fstab.example` の1行を `/etc/fstab` に追記し、`/etc/camerabot/nas.cred` を作る。

```bash
sudo chmod 600 /etc/camerabot/nas.cred
sudo systemctl daemon-reload
ls /mnt/nas            # アクセスするとマウントされる
```

`vers=3.0` でつながらない場合は `vers=2.1` → `vers=2.0` の順に試す。`vers=1.0` しか通らない場合は NAS のファームウェア更新を先に検討する。

### 5. Discord

1. Developer Portal でアプリを作り、Bot のトークンを取得する(特権インテントは不要)
2. OAuth2 URL Generator で scopes に `bot` と `applications.commands`、権限に `View Channels` / `Send Messages` / `Attach Files` を付けてサーバーに招待する
3. Admin用・閲覧用の各サーバーに招待する。閲覧用サーバーでは `applications.commands` だけでも動く(結果はコマンドの応答として投稿するため)
4. 開発者モードでサーバーID(`ADMIN_GUILD_ID` / `VIEWER_GUILD_IDS`)と通知用チャンネルID(`ADMIN_CHANNEL_ID`)をコピーして `camerabot.env` に書く。閲覧用サーバーを増減したら Bot を再起動する

### 6. 起動

```bash
sudo cp deploy/camerabot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now camerabot
journalctl -u camerabot -f
```

起動ログに `opened ... 1920x1080 @5.0fps fourcc=MJPG` と出ればOK。

---

## 設定の主な項目(config.yaml)

| 項目 | 既定 | 内容 |
|---|---|---|
| `capture.interval_sec` | 5 | 保存間隔 |
| `capture.offline_after_sec` | 15 | この秒数映像が取れなければ切断として通知 |
| `capture.local_keep_hours` | 2 | mp4化後にローカルJPEGを残す時間(1以上にする) |
| `archive.retention_days` | 0 | NAS上の日ごとファイルの保存日数(0=無期限) |
| `archive.nas_min_free_percent` | 10 | 空き容量がこれを下回ったら通知 |
| `timelapse.max_minutes` | 60 | `/timelapse` の最大分数 |

## 容量の目安(1080p×2台)

保存されるmp4は 2台で約0.5〜2GB/日(夜間はノイズで増える)。2TB(RAID1)なら無期限でも数年もつ。

## 既知の制限

- 停電後の自動復帰は未対応(BIOSの通電時自動起動 + Proxmox の VM 自動起動で対応予定)
- NASが長時間止まると `outbox` にmp4が溜まり続ける(1日あたり約1GB)
- NAS停止などで前日分の結合後に遅れて届いた時間帯は `<cam>_<日付>_part2.mp4` として別ファイルになる
