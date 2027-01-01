# 同梱するソフトウェア

イメージの `/licenses` にも同じ文書と、FFmpeg のライセンス文・ビルドの設定があります。

| ソフトウェア | ライセンス | 使い方 |
|---|---|---|
| [FFmpeg 9.1](https://ffmpeg.org/releases/ffmpeg-9.1.tar.xz) | LGPL v2.1 以降 | `/opt/ffmpeg/lib` に共有ライブラリとして置く。変更していない。設定は `Dockerfile` と `/licenses/ffmpeg/configure.txt` |
| [PyAV 19.2.0](https://github.com/PyAV-Org/PyAV) | BSD-3-Clause | 上の FFmpeg に合わせてソースからビルドする |
| [scrcpy-server 3.3.4](https://github.com/Genymobile/scrcpy) | Apache-2.0 | 端末に送って動かす。変更していない |
| adb（Debian の `adb` パッケージ） | Apache-2.0 ほか | コマンドとして使う。詳細はイメージの `/usr/share/doc/adb/copyright` |

- FFmpeg は、`/opt/ffmpeg/lib` のファイルを置き換えて差し替えられます。GPL・LGPL v3・再配布できない部品は含みません。ビルド時に検査しています。
- FFmpeg の JPEG の処理には、Independent JPEG Group のソフトウェアを元にした部分があります。This software is based in part on the work of the Independent JPEG Group.
- ほかの Python のパッケージは `uv.lock` にあります。
