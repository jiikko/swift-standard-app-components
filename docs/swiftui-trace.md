# swiftui-trace — SwiftUI の更新を記録して、変更の前後で比べる

Instruments の SwiftUI instrument を `xctrace` で回し、どの view が何回・何 ms 更新されたかを集計・比較する開発用の道具。
本体は [`Tools/swiftui-trace/swiftui_trace_core.py`](../Tools/swiftui-trace/swiftui_trace_core.py) (Python 3.9 以上。標準ライブラリだけ)。アプリには組み込まれない。

| lib が持つもの | consumer が持つもの |
|---|---|
| `record` / `show` / `compare` / `summarize` のコマンドと終了コード | 記録する相手 (開発用に分けて起動したアプリ) の選び方と、違う相手を操作しない確認 |
| 記録の開始の待ち・同時に 1 本の制限・中断したときの片付け | シナリオの操作 (debug API などで、毎回同じ状態から始めて同じ状態に戻す) |
| export の集計、更新 0 行を失敗にする判定、条件の違う記録の比較を断る判定 | 使い方の説明 (`bin/swiftui-trace` の先頭のコメント。`# ---` の行までが `--help` に出る) |

必要なもの: Xcode 26 以上と macOS 26 以上。Xcode 27.2 と macOS 27.2.1 で、本物のアプリの記録・集計ができることを確かめた (2026-12-22)。

## 取り込み方

アプリの repo に `bin/swiftui-trace` を置き、SwiftPM が取ってきた checkout から import する。バージョンはアプリの `Package.resolved` で決まり、写しを持たずに済む。

```python
#!/usr/bin/env python3
# swiftui-trace — <アプリ> を記録し、view ごとの更新の回数と時間を集計する。
#
# 使い方:
#   bin/swiftui-trace record <tabs|manual> [--runs 5] [--seconds 20] [--out <dir>]
#   bin/swiftui-trace show <dir> / compare <前の dir> <後の dir> / summarize <export.xml>
# ---
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 置き場はアプリの -clonedSourcePackagesDirPath か -derivedDataPath で決まる
LIB = ROOT / "build/SourcePackages/checkouts/swift-standard-app-components/Tools/swiftui-trace"
if not LIB.is_dir():
    sys.exit(f"swiftui-trace: {LIB} is missing. Build the app once to resolve the packages. "
             "If it is still missing, update swift-standard-app-components in Package.resolved")
sys.dont_write_bytecode = True  # checkout の中に __pycache__ を作らない
sys.path.insert(0, str(LIB))
import swiftui_trace_core as core  # noqa: E402


class DevApp(core.Session):
    def __init__(self, args):     # ここでの失敗では close が呼ばれないので、アプリの状態は変えない
        self.pid = ...            # 開発用のアプリの pid。人が使っているアプリでないことをここで確かめる
        self.build = ...          # 動いているビルドを見分ける値 (実行ファイルの更新時刻など。commit だけだと、未 commit の変更の前後が同じ値になる)
        self.configuration = "Debug (-Onone)"

    def prepare(self, scenario): ...   # 状態を変えるのはここから。window を前面に出し、前提を確かめる。画面の条件を 1 行で返す
                                       # ここで素材を開くなら、その前に core.attach_once(self.pid) を呼ぶ (下の「読み方と限界」)
    def run(self, scenario): ...       # 操作する。「タブの切り替え 12 回」のように、したことを返す
    def close(self): ...               # 失敗・中断のときも呼ばれる。変えた状態を戻す


if __name__ == "__main__":
    sys.exit(core.main(core.App(
        root=ROOT, script=Path(__file__).resolve(), notify_prefix="com.example.myapp",
        scenarios=("tabs",), connect=DevApp, issue="issue 1", doc="docs/profiling.md")))
```

`record` にアプリだけの引数を足すときは、`App(add_record_arguments=lambda parser: parser.add_argument("--window"))` を渡す。値は `connect` の引数に入る。
ビルドが自分の commit を覚えているなら、`Session` の `commit` と `dirty` に入れる。入れなければ checkout の今の commit を表示する。

## 読み方と限界

- 表の `count` は更新の回数。シナリオの `run` が返す「何を何回したか」と比べて、多すぎるかを判断する
- 最適化していないビルドの時間は、配布するビルドの速さを表さない。同じ条件の前後の比較にだけ使う
- `compare` の `*` は前後の [最小–最大] が重ならない印で、合否ではない。先に何も変えずに 2 回記録して、揺れる行を見ておく。
  記録が 5 回より少ないと、揺れだけでも付きやすい
- `manual` の操作が前後で同じだったかは、道具には分からない。操作と回数を `--out` の名前に書いておく
- 更新の原因は 1 回の記録で 1 万種類になることがあるので、記録ごとに上位 100 種類だけを残す。前後で出入りした原因は、数が近い別の原因に押し出されただけのことがある
- 起動中のアプリに attach するので、記録の前に作られた view は `module` が `<unknown>` になり、名前の代わりに SwiftUI の内部の説明 (`DynamicBody<ViewBodyAccessor<MyView>, …>` など) が出る。
  アプリを起動してから 1 度つないだ後に作られた view には名前が付く (2026-12-23 に SnapTrim で実測)。`prepare` で素材を開くアプリは、開く前に `core.attach_once(self.pid)` を呼ぶ。
  1 秒だけ記録して捨てるので、起動して最初の記録と 2 本目以降の記録で、行の名前が揃う。素材を先に人が開いておくアプリでは、つなぐ前に view ができているので名前は付かない
- 途中で止めた記録の後は、次の 1 回だけ `xctrace` が「Failed stopping ktrace session」で失敗し、その次は通る (同じ日に実測)。`attach_once` は 1 度だけやり直す。呼ばないアプリでは、記録を打ち直す
- 更新の多い操作では、記録の後の書き出し (`xctrace export`) が長い。22 件の一覧を持つタブを 20 回切り替えた記録 (約 39 万行) は、書き出しが 6.35 GB・約 6 分で、ほかの作業でマシンが混んでいるともっと延びる (2026-12-22、Mac16,8 / Xcode 27.2)。
  大半は `downstream-events` の列 (その更新が起こした更新の番号の一覧) で、`xctrace` には列を外す引数が無い。道具は届いた分から捨てて集計し、XML をファイルに置かない。
  全体の時間に上限は無く、300 秒のあいだ何も届かなければ失敗にする。回数を重ねるなら、一覧の件数を減らすと短くなる (1 件どうしなら、記録と書き出しを合わせて 1 回 2 分半)
- `run-N.trace` には記録したプロセスの環境変数とマシン名が入りうるので、共有するのは集計だけにする

自己テストは `Tools/swiftui-trace/swiftui-trace-core-test`。`xctrace` もアプリも偽物なので、Xcode のバージョンを上げたら、本物の記録も 1 回通す。
