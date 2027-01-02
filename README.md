# android-av-stream

Android 端末の画面を [scrcpy](https://github.com/Genymobile/scrcpy) の端末側プログラムで取り込み、圧縮し直さずに配信する小さなサービスです。中では、コマごとに端末が付けた撮影の時刻を保っています。その時刻のまま、画面と端末の音を 1 本にして RTSP で送れます。

> **認証について**: 映像・スクリーンショット・入れ替え・RTSP への送信の口には認証がありません。閉じたネットワークの中だけで動かし、ブラウザには認可済みのサーバーから中継してください。ブラウザからの直接の接続（`Origin` の付いた接続）は断ります。

## 動かす

`adb` のサーバーと端末が要ります。

```bash
docker build -t android-av-stream .
docker run --rm -p 127.0.0.1:8000:8000 \
  -e ADB_SERVER_SOCKET=tcp:host.docker.internal:5037 \
  -e SCRCPY_CONNECT_HOST=host.docker.internal \
  android-av-stream
```

adb のサーバーは、コンテナから届くように起動しておきます。Docker Desktop や Colima では、ふつうに起動した adb のサーバーに `host.docker.internal` で届きます。Linux では、`adb -a` での起動と、`docker run` への `--add-host host.docker.internal:host-gateway` の追加が要ります。

> `adb -a` は、adb のサーバーをすべてのネットワークに開きます。認証が無いので、届く人は誰でも端末を操作できます。開くのは 5037 番だけではありません。映像と操作に使う `adb forward` のポートも開き、番号は毎回変わります。ファイアウォールでは、コンテナからはすべてのポートに届くようにし、ほかからは塞いでください。

| 環境変数 | 既定 | 意味 |
|---|---|---|
| `ADB_SERVER_SOCKET` | — | adb サーバーの場所（adb の標準の変数） |
| `SCRCPY_CONNECT_HOST` | `localhost` | adb サーバーが動いているホスト |
| `CONTROL_TOKEN` | 空 | 操作の口の共有トークン。空なら操作の口は使えない |
| `CONTROL_IDLE_TIMEOUT` | `600` | 操作の入力が無いまま接続を保つ秒数 |
| `STREAM_IDLE_TIMEOUT_SEC` | `5` | 受け手がいなくなってから取り込みを止めるまでの秒数 |
| `LOG_LEVEL` | `INFO` | ログの詳しさ |

## 口

`{serial}` は `adb devices` に出る名前です。

### `WS /api/ws/stream/{serial}`

H.264（Annex-B）を送ります。1 メッセージが 1 つの NAL です。途中から見始めた人には、最後のキーフレームから送ります。追いつけない受け手には、溜まった分を捨てて、最後のキーフレームから送り直します。

### `WS /api/ws/capture/{serial}`

`{"type": "capture", "quality": 80, "wait_for_new_frame": false}` を送ると、`capture_result`（`width`、`height`、`bytes`、`captured_at` など）と、JPEG のバイト列を順に返します。`captured_at` は、このサービスが絵を返した時刻です。

- `quality` は 1〜100 です。
- `wait_for_new_frame` が `true` なら、次の絵を最大 5 秒待ちます。画面が止まっていて来なければ、今の絵を返します。
- 失敗は `{"type": "error", "code": ..., "message": ...}` で返します。`code` は `CAPTURE_TIMEOUT`（まだ絵が無い。やり直せる）、`BAD_REQUEST`、`UNSUPPORTED_FORMAT` です。

映像が 60 秒以上来ていないときは、撮影を頼まれた時に `scrcpy-server` を入れ替えます（次の節）。入れ替えた後の絵が届くまでは、`CAPTURE_TIMEOUT` を返します。

### `WS /api/ws/publish/{serial}`

端末の画面と音を、RTSP の中継（[MediaMTX](https://github.com/bluenviron/mediamtx) など）へ送ります。接続したら 5 秒以内に送り先を渡します。接続している間だけ送り、切れたら止めます。1 端末につき同時に 1 接続です。

```json
{"url": "rtsp://relay:8554/device", "audio": true}
```

`audio` は省くと `true` です。状態が変わるたびに、次の形で知らせます。

```json
{"type": "status", "state": "publishing", "reason": null, "audio": "on", "audio_reason": null}
```

| 項目 | 値 |
|---|---|
| `state` | `connecting`（送り先につないでいる。切れたときは、つなぎ直しを続ける）、`publishing` |
| `reason` | 送り先につながらない理由。URL は含まない |
| `audio` | `off`（頼まれていない）、`starting`（取ろうとしている）、`on`、`unavailable`（あきらめた） |
| `audio_reason` | 音が取れない理由 |

- 映像は H.264、音は Opus（48 kHz、ステレオ）です。圧縮し直しません。
- 映像と音の時刻は、どちらも端末が付けたものです。届くまでの遅れの違いは、時刻に入りません。中継が時刻を付け直さない設定（MediaMTX では `useAbsoluteTimestamp: yes`）にしてください。受け手は、つないだ直後の 1 秒を使わないでください。中継が時刻を通知する前に届くので、時刻が合いません。
- 音は端末のスピーカーからも鳴り続けます。Android 13 以降が要ります。録音を断るアプリの音は、無音になります。
- 音が取れなくても、途中で止まっても、映像は送り続けます。音は、3 回続けて失敗するまで取り直します（途中で止まったのも 1 回に数えます）。
- 画面が動かない間は、今の画面を約 1 秒ごとに送り直します。
- 音なしで始めた後に音が取れるようになったときは、1 回送り直します。受け手はつなぎ直してください。

### `POST /api/sessions/{serial}/restart`

その端末の `scrcpy-server` を入れ替えます。映像とスクリーンショットの受け手は切断しません。映像は数秒止まり、新しいキーフレームから続きます。

| 応答 | 意味 |
|---|---|
| `200` `{"serial": ..., "status": "restarted"}` | 新しい映像が届いた |
| `404` | その端末の配信が無い（受け手がいなくなり、取り込みを止めた後など） |
| `502` | 10 秒以内に新しい映像が届かなかった。起動し直しは続く。続けて 5 回失敗すると、受け手を `1011` で切断する |
| `403` | ブラウザからの直接の要求（`Origin` 付き） |

`scrcpy-server` が動いたまま映像だけが来なくなることがあります。画面が動かない間も映像は来ないので、この 2 つは見分けられません。60 秒以上映像が来ていない配信は、次に受け手がつないだ時か、撮影を頼まれた時に、自動で入れ替えます。RTSP で送っている間は、映像の更新を頼んでも応えないときにも入れ替えます。待たずに直したいときに、この口を使います。

### `WS /api/ws/control/{serial}`

端末を操作します。接続したら 5 秒以内に `{"type": "auth", "token": "<CONTROL_TOKEN>"}` を送り、`{"type": "ready"}` を待ちます。メッセージの形は [control.py](src/android_av_stream/control.py) の先頭にあります。1 端末につき同時に 1 接続です。

### 閉じるときのコード

| コード | 意味 |
|---|---|
| `4004` | 端末が無いか、使える状態でない |
| `4403` | 認証に失敗した |
| `4000` | `publish` に渡した内容が正しくない |
| `4009` | ほかの人が操作している。または、もう RTSP へ送っている |
| `1011` | 映像や操作を続けられない。または、受け手が映像や画像を 10 秒間読まなかった。理由が付く |

## 開発

配布版の PyAV は GPL の部品を含むので使いません。テストは、製品と同じ LGPL の FFmpeg を使ってコンテナの中で動かします。

```bash
docker build --target test .
```

## ライセンス

同梱する他者のソフトウェアは [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) にまとめています。
