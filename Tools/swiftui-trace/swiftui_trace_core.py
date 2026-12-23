"""swiftui_trace_core — Instruments の SwiftUI instrument での記録・集計・比較のうち、アプリを知らない部分。

アプリごとの操作は、これを import するアプリの bin/swiftui-trace に書く。アプリの側は App を 1 つ作って main に渡し、
connect が返す Session を実装する。取り込み方と例は docs/swiftui-trace.md。

なぜ 0 行を失敗にするか: Xcode 27.2 で、録画が rc 0 で終わったのに SwiftUI の表が空になる報告がある。「更新が無かった」と読むと、
  変更の後だけ録れていない比較が「更新が 0 回に減った」に見える。
なぜ合否を出さないか: 値の揺れを実機で測っていない。compare は範囲が重ならない行に印を付けるだけで、しきい値を持たない。
なぜ終わりを --time-limit に任せるか: 途中で止めると窓の長さが回ごとに変わり、操作の後に続く更新の数を比べられない。
なぜ view の名前が無い行を description で数えるか: 記録の前に作られた view は名前が `[unknown view: …]` になる報告がある。
  1 つにまとめると、起動中のアプリに attach する記録では大半の行が見分けられない。
なぜ同時に 1 本か: 2 本目の xctrace は「could not lock kperf」で空の trace を残す報告がある。
検出しない形: 記録の途中で人がほかの window を前に出したこと。xctrace の表の列の意味が Xcode のバージョンで変わったこと (名前が変われば落ちる)。
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime
import fcntl
import itertools
import json
import os
import select
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import BinaryIO, Callable

SCHEMA = "swiftui-updates"
REQUIRED = ("duration", "update-type", "module", "view-name", "description")
STEP_INTERVAL = 0.2
START_TIMEOUT = 60
SAVE_TIMEOUT = 300
ATTACH_TIMEOUT = 120
EXPORT_STALL = 300    # export から何も届かないと諦める秒数。全体の長さは更新の数で何倍にもなるので、上限を置かない
TOP_CAUSES = 10       # 表示する数
SAVED_CAUSES = 100    # run ごとに残す数
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
SORTS = {"ms": "totalNs", "count": "count"}
MANUAL = "manual"  # 決まった操作の無いもの。人か別の端末が操作する
CONDITIONS = ("scenario", "operation", "seconds", "stepInterval", "configuration", "view", "xcode", "macos", "model")


class Failure(Exception):
    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


class Session:
    """つないだアプリ。pid は記録する相手、build は動いているビルドを見分ける値、configuration は測るビルドの種類 (違えば比べない)。"""

    pid: int
    build: str
    configuration: str
    commit: str | None = None  # ビルドが commit を覚えているなら入れる (dirty も一緒に)。無ければ checkout の今の commit を使う
    dirty: bool = False

    def prepare(self, scenario: str) -> str:
        """記録の外で 1 度だけ呼ぶ。アプリの状態を変えるのはここから (connect の失敗では close を呼ばない) (MANUAL のときも。前面に出すだけで、画面の状態は変えない)。画面の条件 (変わると値を比べられないもの) を 1 行で返す"""
        raise NotImplementedError

    def run(self, scenario: str) -> str:
        """記録のたびに、同じ状態から始まり同じ状態に戻る操作。何を何回したかを返す (count が多いかを決める基準として表示する)"""
        raise NotImplementedError

    def close(self) -> None:
        """失敗したときも最後に呼ぶ"""


@dataclasses.dataclass(frozen=True)
class App:
    root: Path
    script: Path            # 使い方の正本 (先頭のコメントの `# ---` まで)
    notify_prefix: str
    scenarios: tuple
    connect: Callable[[argparse.Namespace], Session]  # 引数は record の引数 (add_record_arguments で足したものを含む)
    issue: str
    doc: str
    add_record_arguments: Callable[[argparse.ArgumentParser], None] = lambda parser: None


def note(message: str) -> None:
    print(f"swiftui-trace: {message}", file=sys.stderr, flush=True)


def wait_until(what: str, check: Callable[[], bool], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise Failure(f"{what} did not happen within {timeout:g}s")
        time.sleep(0.1)


@contextlib.contextmanager
def uninterrupted():
    """後始末の途中で 2 度目の Ctrl-C などを受けて、残りを飛ばさないようにする"""
    before = {name: signal.signal(name, signal.SIG_IGN) for name in STOP_SIGNALS}
    try:
        yield
    finally:
        for name, handler in before.items():
            signal.signal(name, handler)


# --- export の XML の集計 ---

class WithoutEventLists:
    """export の XML から、cause-set (downstream-events の列) の中身を捨てて読む。

    その更新が起こした更新の番号が 1 行に数万件並び、XML の大半を占める (2026-12-22 の実測で 6.35 GB のうち約 5.6 GB)。集計には使わず、
    xctrace には列を選ぶ引数が無い。タグは残す (後の行が ref で指す)。
    """

    OPEN, CLOSE = b"<cause-set", b"</cause-set>"

    def __init__(self, source: Callable[[], bytes]):
        self.source = source  # 終わりにだけ空を返す
        self.rest = b""
        self.skipping = self.ended = False

    def read(self, _size: int = -1) -> bytes:
        while not self.ended:
            data = self.source()
            self.ended = not data
            text, at, kept = self.rest + data, 0, []
            while True:
                if self.skipping:
                    close = text.find(self.CLOSE, at)
                    if close < 0:  # 終わりのタグが切れ目にまたがりうる分だけ残す
                        at = max(at, len(text) - len(self.CLOSE))
                        break
                    at, self.skipping = close, False
                start = text.find(self.OPEN, at)
                end = text.find(b">", start) if start >= 0 else -1
                if end < 0:
                    to = start if start >= 0 else len(text) if self.ended else max(at, len(text) - len(self.OPEN))
                    kept.append(text[at:to])
                    at = to
                    break
                kept.append(text[at:end + 1])
                at, self.skipping = end + 1, text[end - 1:end] != b"/"
            self.rest = text[at:]
            if any(kept):
                return b"".join(kept)
        return b""


def summarize_xml(source: WithoutEventLists, path: Path) -> dict:
    """swiftui-updates の export を、(種類・module・view) ごとの回数と時間 (ns) にする。path は失敗の説明に使う。

    xctrace の XML は、同じ値を 2 度目から `<x ref="ID"/>` で書く。行を捨てても参照先の値は残しておく。
    """
    ids: dict[str, tuple[str, str]] = {}
    columns: list[str] = []
    node = None
    rows = 0
    updates: dict[tuple[str, str, str], list[int]] = {}
    causes: dict[str, int] = {}
    try:
        for event, el in ET.iterparse(source, events=("start", "end")):
            if event == "start":
                if el.tag == "node":
                    node, columns = el, []
                continue
            if el.tag == "schema":
                if el.get("name") != SCHEMA:
                    raise Failure(f"{path}: expected the table {SCHEMA}, got {el.get('name')}")
                columns = [(c.findtext("mnemonic") or "").strip() for c in el.findall("col")]
                missing = [c for c in REQUIRED if c not in columns]
                if missing:
                    raise Failure(f"{path}: {SCHEMA} has no column {', '.join(missing)}. Columns: {', '.join(columns)}")
            elif el.tag == "row":
                if not columns:
                    raise Failure(f"{path}: a row before the schema")
                for item in el.iter():
                    if item.get("id") is not None:
                        ids[item.get("id")] = ((item.text or "").strip(), item.get("fmt") or "")
                cells = list(el)
                if len(cells) != len(columns):
                    raise Failure(f"{path}: a row has {len(cells)} cells for {len(columns)} columns")
                values = {}
                for name, cell in zip(columns, cells):
                    ref = cell.get("ref")
                    if ref is not None and ref not in ids:
                        raise Failure(f"{path}: unresolved ref {ref} in {name}")
                    values[name] = ids[ref] if ref is not None else ((cell.text or "").strip(), cell.get("fmt") or "")
                rows += 1
                add_row(values, updates, causes, path)
                if node is not None:
                    node.remove(el)
    except ET.ParseError as error:
        raise Failure(f"{path}: not readable as XML ({error})") from error
    return {
        "rows": rows,
        "updates": [
            {"type": k[0], "module": k[1], "view": k[2], "count": v[0], "totalNs": v[1], "maxNs": v[2]}
            for k, v in sorted(updates.items())
        ],
        # 原因の組は 1 回の記録で 1 万種類、合わせて 70 MB になりうるので、上位だけを残す
        "causes": dict(top_causes(causes, SAVED_CAUSES)),
        "causeKinds": len(causes),
    }


def top_causes(causes: dict, limit: int) -> list:
    return sorted(causes.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]


def shorten(cause: str) -> str:
    """同じ要素の続きを ×N に畳む。長い組は、先頭が同じでも見分けられるように末尾も残す"""
    parts = [(part, len(list(same))) for part, same in itertools.groupby(cause.split(", "))]
    text = ", ".join(part if n == 1 else f"{part} ×{n}" for part, n in parts)
    return text if len(text) <= 300 else f"{text[:150]} … {text[-150:]}"


def add_row(values: dict, updates: dict, causes: dict, path: Path) -> None:
    def text(name: str) -> str:
        raw, fmt = values.get(name, ("", ""))
        return fmt or raw

    raw = values["duration"][0]
    if not raw.isdigit():
        raise Failure(f"{path}: duration is not an integer in ns: {raw!r}")
    view = text("view-name")
    if not view or view.startswith("[unknown view"):
        view = text("description") or "(no name)"
    entry = updates.setdefault((text("update-type"), text("module"), view), [0, 0, 0])
    entry[0] += 1
    entry[1] += int(raw)
    entry[2] = max(entry[2], int(raw))
    cause = text("root-causes")
    if cause:
        causes[cause] = causes.get(cause, 0) + 1


# --- 集計の表示 ---

def by_key(run: dict) -> dict:
    return {(u["type"], u["module"], u["view"]): u for u in run["updates"]}


def spread(runs: list[dict]) -> dict:
    """run ごとの値を (中央値, 最小, 最大) にする。ある run に出なかった view はその run では 0"""
    tables = [by_key(r) for r in runs]
    result = {}
    for key in {k for t in tables for k in t}:
        result[key] = {
            field: (statistics.median(vals), min(vals), max(vals))
            for field in ("count", "totalNs", "maxNs")
            for vals in [[t.get(key, {}).get(field, 0) for t in tables]]
        }
    return result


def count_cell(v: tuple) -> str:
    return f"{v[0]:g} [{v[1]:g}–{v[2]:g}]"


def ms_cell(v: tuple) -> str:
    return "{:.2f} [{:.2f}–{:.2f}]".format(*(x / 1e6 for x in v))


def label(key: tuple) -> str:
    # Markdown の表に貼るので、型名の | で列が割れないようにする
    return " | ".join(part.replace("|", "\\|") for part in key)


def print_conditions(meta: dict) -> None:
    commit = str(meta["commit"])[:12] + ("+dirty" if meta["dirty"] else "")
    print(f"条件: {meta['scenario']} (1 回の記録: {meta['operation']}) / {len(meta['runs'])} 回 × {meta['seconds']} 秒 / {meta['configuration']} / {meta['view']}"
          f" / checkout {commit} / ビルド {meta['build']} / {meta['xcode']} / macOS {meta['macos']} / {meta['model']}")


def print_summary(meta: dict, top: int, sort: str) -> None:
    print_conditions(meta)
    print("更新の行数: " + ", ".join(str(r["rows"]) for r in meta["runs"]))
    table = spread(meta["runs"])
    order = sorted(table, key=lambda k: (-table[k][SORTS[sort]][0], k))
    print("\n| type | module | view | count | total ms | max ms |\n|---|---|---|---|---|---|")
    for key in order[:top]:
        v = table[key]
        print(f"| {label(key)} | {count_cell(v['count'])} | {ms_cell(v['totalNs'])} | {ms_cell(v['maxNs'])} |")
    if len(order) > top:
        print(f"\n(ほか {len(order) - top} 行。--top で増やし、--sort count で回数の順にする)")
    runs = [run["causes"] for run in meta["runs"]]
    causes: dict[str, int] = {}
    for run in runs:
        for cause, n in run.items():
            causes[cause] = causes.get(cause, 0) + n
    if causes:
        print(f"\n更新の原因 (root-causes) の多い順。行数は全 run の合計。原因の種類は run ごとに {', '.join(str(r['causeKinds']) for r in meta['runs'])}、"
              f"数えたのは各 run の上位 {SAVED_CAUSES} 種類だけ:")
        for cause, n in top_causes(causes, TOP_CAUSES):
            print(f"- {n} ({sum(cause in run for run in runs)}/{len(runs)} run): {shorten(cause)}")


def load(directory: str) -> dict:
    path = Path(directory) / "summary.json"
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise Failure(f"could not read {path}: {error}", 2) from error
    missing = [k for k in (*CONDITIONS, "build", "commit", "dirty", "runs") if k not in meta]
    missing += sorted({k for run in meta.get("runs", []) for k in ("rows", "updates", "causes", "causeKinds") if k not in run})
    if missing:
        raise Failure(f"{path} has no {', '.join(missing)} (recorded by another version of this tool). Record it again", 2)
    return meta


def cmd_compare(args) -> None:
    before, after = load(args.before), load(args.after)
    differs = [f"{k}: {before[k]} / {after[k]}" for k in CONDITIONS if before[k] != after[k]]
    if differs:
        raise Failure("the conditions differ, so the numbers are not comparable (" + "; ".join(differs) + ")", 2)
    print("前", end=" ")
    print_conditions(before)
    print("後", end=" ")
    print_conditions(after)
    if before["build"] == after["build"]:
        print("注意: 前と後が同じビルド。値の揺れを見る比較で、変更の効果ではない")
    if before["scenario"] == MANUAL:
        print("注意: manual は、前と後で同じ操作を同じ回数したかを道具が確かめられない")
    if min(len(before["runs"]), len(after["runs"])) < 5:
        # 差が無くても範囲が重ならない確率は、3 回ずつで 10%、5 回ずつで 0.8% (各 run が独立なとき)
        print("注意: 記録が 5 回より少なく、`*` は揺れだけでも付きやすい。変更の効果の根拠にしない")
    zero = {f: (0, 0, 0) for f in ("count", "totalNs", "maxNs")}
    a, b = spread(before["runs"]), spread(after["runs"])
    field = SORTS[args.sort]
    keys = sorted(set(a) | set(b), key=lambda k: (-abs(b.get(k, zero)[field][0] - a.get(k, zero)[field][0]), k))

    def apart(x: tuple, y: tuple) -> str:
        return " *" if x[2] < y[1] or y[2] < x[1] else ""

    print("\n`*` は前後の [最小–最大] が重ならない値 (合否ではない)")
    print("\n| type | module | view | count 前 | count 後 | total ms 前 | total ms 後 |\n|---|---|---|---|---|---|---|")
    for key in keys[:args.top]:
        x, y = a.get(key, zero), b.get(key, zero)
        print(f"| {label(key)} | {count_cell(x['count'])} | {count_cell(y['count'])}{apart(x['count'], y['count'])}"
              f" | {ms_cell(x['totalNs'])} | {ms_cell(y['totalNs'])}{apart(x['totalNs'], y['totalNs'])} |")


# --- 記録 ---

def output(command: list, what: str, env: dict | None = None, timeout: float = 60) -> str:
    try:
        done = subprocess.run([str(c) for c in command], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Failure(f"{what}: {error}") from error
    if done.returncode != 0:
        raise Failure(f"{what} (rc {done.returncode}): {(done.stderr or done.stdout).strip()}")
    return done.stdout.strip()


def stop_child(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def refuse_a_second_xctrace() -> None:
    if subprocess.run(["pgrep", "-x", "xctrace"], stdout=subprocess.DEVNULL).returncode == 0:
        raise Failure("another xctrace is running. Only one recording can run at a time", 2)


def measured(session: Session, scenario: str, seconds: int) -> str:
    """記録の外で操作し、時間内に収まるかを見る。初回だけの view の生成で遅いことがあるので、超えたらもう 1 度だけ試す"""
    for _ in range(2):
        began = time.monotonic()
        operation = session.run(scenario)
        took = time.monotonic() - began
        if took < seconds:
            return operation
    raise Failure(f"the operations took {took:.1f}s, which does not fit in {seconds}s. "
                  "Raise --seconds (compare needs the same value in both records)", 2)


def start_recorder(pid: int, seconds: int, trace: Path, *options: str) -> subprocess.Popen:
    """xctrace の出力は、trace の隣の .log に書く"""
    try:
        with trace.with_suffix(".log").open("w", encoding="utf-8") as out:
            return subprocess.Popen(
                ["xcrun", "xctrace", "record", "--template", "SwiftUI", "--attach", str(pid), "--no-prompt",
                 "--time-limit", f"{seconds}s", *options, "--output", str(trace)],
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
    except OSError as error:
        raise Failure(f"xctrace record: {error}") from error


def attach_once(pid: int) -> None:
    """1 秒だけ記録して捨てる。Session の prepare で、記録する view を作る前 (素材を開く前) に呼ぶ。

    アプリを起動してから最初につなぐより前に作られた view は、名前の代わりに SwiftUI の内部の説明で出るので、
    起動して最初の記録と 2 本目以降の記録で行の名前が食い違う (2026-12-23 に SnapTrim で実測)。
    """
    failure = throwaway_recording(pid)
    if failure:
        # 途中で止めた記録の後は、次の 1 回だけ「Failed stopping ktrace session」で失敗し、その次は通る (同じ日に実測)
        note(f"the first attach to the app failed. Trying once more ({failure})")
        failure = throwaway_recording(pid)
    if failure:
        raise Failure(f"the first attach to the app failed twice ({failure})")


def throwaway_recording(pid: int) -> str:
    """xctrace が失敗で終わったら理由を返す"""
    refuse_a_second_xctrace()
    with tempfile.TemporaryDirectory(prefix="swiftui-trace-first.") as directory:
        trace = Path(directory) / "first.trace"
        # この行と try の間で止められると、xctrace は片付けられずに残る。1 秒の記録で自分で終わるので、塞いでいない。
        # 残った xctrace が次の記録を妨げる例が出たら、起動の間だけ signal を保留する
        recorder = start_recorder(pid, 1, trace)
        try:
            recorder.wait(ATTACH_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Failure(f"the first attach to the app did not finish within {ATTACH_TIMEOUT:g}s: {tail(trace.with_suffix('.log'))}") from None
        finally:
            with uninterrupted():
                stop_child(recorder)
        return "" if recorder.returncode == 0 else f"rc {recorder.returncode}: {tail(trace.with_suffix('.log'))}"


def record_once(app: App, session: Session, scenario: str, trace: Path, seconds: int) -> dict:
    refuse_a_second_xctrace()
    name = f"{app.notify_prefix}.swiftui-trace.{os.getpid()}.{trace.stem}"
    log = trace.with_suffix(".log")
    children: list[subprocess.Popen] = []
    try:
        waiter = subprocess.Popen(["notifyutil", "-1", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        children.append(waiter)
        time.sleep(0.5)  # notifyutil が通知を登録するまでの間。間に合わなければ下の START_TIMEOUT で失敗になる
        recorder = start_recorder(session.pid, seconds, trace, "--notify-tracing-started", name)
        children.append(recorder)
        deadline = time.monotonic() + START_TIMEOUT
        while waiter.poll() is None:
            if recorder.poll() is not None:
                raise Failure(f"xctrace ended before the recording started (rc {recorder.returncode}): {tail(log)}")
            if time.monotonic() > deadline:
                raise Failure(f"xctrace did not start recording within {START_TIMEOUT}s. See {log}")
            time.sleep(0.1)
        if waiter.returncode != 0:
            raise Failure(f"notifyutil failed (rc {waiter.returncode}), so the start of the recording is unknown")
        began = time.monotonic()
        if scenario == MANUAL:
            note(f"recording for {seconds}s. Do the operation now, the same number of times in every run")
        else:
            session.run(scenario)
        if time.monotonic() - began >= seconds or recorder.poll() is not None:
            raise Failure(f"the operations did not fit in {seconds}s. Raise --seconds (compare needs the same value in both records)", 2)
        try:
            recorder.wait(seconds + SAVE_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Failure(f"xctrace did not finish saving within {SAVE_TIMEOUT}s. See {log}") from None
        if recorder.returncode != 0:
            raise Failure(f"xctrace record failed (rc {recorder.returncode}): {tail(log)}")
    finally:
        with uninterrupted():
            for child in children:
                stop_child(child)
    result = summarize_trace(trace)
    if result["rows"] == 0:
        raise Failure(f"no SwiftUI updates were recorded in {trace} (what to try next: {app.issue}): {tail(log)}", 3)
    return result


def arriving(pipe: BinaryIO):
    """pipe に届いた分を順に返す。長くかかるので、1 分ごとに量を知らせる"""
    total, told = 0, time.monotonic()
    while True:
        if not select.select([pipe], [], [], EXPORT_STALL)[0]:
            raise Failure(f"xctrace export sent nothing for {EXPORT_STALL}s")
        data = os.read(pipe.fileno(), 1 << 20)
        if not data:
            return
        total += len(data)
        if time.monotonic() - told >= 60:
            told = time.monotonic()
            note(f"still exporting ({total / 1e9:.1f} GB so far). A recording with many updates can take 10 minutes")
        yield data


def check_export(exporter: subprocess.Popen, errors: BinaryIO) -> None:
    try:
        exporter.wait(EXPORT_STALL)
    except subprocess.TimeoutExpired:
        raise Failure(f"xctrace export did not exit within {EXPORT_STALL}s after its output ended") from None
    if exporter.returncode != 0:
        errors.seek(0)
        raise Failure(f"xctrace export (rc {exporter.returncode}): {errors.read().decode(errors='replace').strip()}")


def summarize_trace(trace: Path) -> dict:
    """export を、ファイルに置かずに届いた分から集計する"""
    children: list[subprocess.Popen] = []
    try:
        with tempfile.TemporaryFile() as errors:
            exporter = subprocess.Popen(
                ["xcrun", "xctrace", "export", "--input", str(trace), "--xpath", f'/trace-toc/run[@number="1"]/data/table[@schema="{SCHEMA}"]'],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
            children.append(exporter)
            data = arriving(exporter.stdout)
            source = WithoutEventLists(lambda: next(data, b""))
            try:
                result = summarize_xml(source, trace)
            except Failure:
                if source.ended:  # 途中で落ちた export は、切れた XML としても見える。元の理由があればそちらを出す
                    check_export(exporter, errors)
                raise
            check_export(exporter, errors)
            return result
    except OSError as error:
        raise Failure(f"xctrace export: {error}") from error
    finally:
        with uninterrupted():
            for child in children:
                stop_child(child)
                child.stdout.close()


def tail(log: Path) -> str:
    return " / ".join(log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-5:])


def cmd_record(app: App, args) -> None:
    if args.runs < 1 or args.seconds < 1:
        raise Failure("--runs and --seconds must be 1 or more", 2)
    os.umask(0o077)  # trace には環境変数が入りうる
    with open(Path(tempfile.gettempdir()) / "swiftui-trace.lock", "w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Failure("another swiftui-trace is recording", 2) from None
        refuse_a_second_xctrace()
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        directory = Path(args.out) if args.out else app.root / "tmp" / "swiftui-trace" / f"{stamp}-{args.scenario}"
        if directory.exists():
            left = "" if (directory / "summary.json").exists() else " (left by a recording that did not finish)"
            raise Failure(f"{directory} already exists{left}. Remove it or pass another --out", 2)
        git = ["git", "-C", app.root]
        meta = {
            "scenario": args.scenario, "seconds": args.seconds, "stepInterval": STEP_INTERVAL,
            "commit": output([*git, "rev-parse", "HEAD"], "git rev-parse"),
            "dirty": bool(output([*git, "status", "--porcelain"], "git status")),
            "xcode": " ".join(output(["xcodebuild", "-version"], "xcodebuild -version").split()),
            "macos": output(["sw_vers", "-productVersion"], "sw_vers"),
            "model": output(["sysctl", "-n", "hw.model"], "sysctl hw.model"),
            "runs": [],
        }
        session = app.connect(args)
        try:
            meta["build"], meta["configuration"] = session.build, session.configuration
            meta["view"] = session.prepare(args.scenario)
            if session.commit is not None:
                meta["commit"], meta["dirty"] = session.commit, session.dirty
            # 初回だけの view の生成を 1 回目の記録に混ぜない
            meta["operation"] = "手の操作" if args.scenario == MANUAL else measured(session, args.scenario, args.seconds)
            try:
                directory.mkdir(parents=True)
            except OSError as error:
                raise Failure(f"could not create {directory}: {error}", 2) from error
            for i in range(1, args.runs + 1):
                note(f"recording {i}/{args.runs}")
                meta["runs"].append(record_once(app, session, args.scenario, directory / f"run-{i}.trace", args.seconds))
            (directory / "summary.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        finally:
            with uninterrupted():
                session.close()
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # 片付けるものはもう無い
    print_summary(meta, args.top, args.sort)
    note(f"saved in {directory}. How to read it: {app.doc}")


def cmd_summarize(args) -> None:
    try:
        with open(args.xml, "rb") as file:
            result = summarize_xml(WithoutEventLists(lambda: file.read(1 << 20)), Path(args.xml))
    except OSError as error:
        raise Failure(f"could not read {args.xml}: {error}", 2) from error
    if result["rows"] == 0:
        raise Failure(f"{args.xml} has no SwiftUI updates", 3)
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    print()


def main(app: App) -> int:
    header = app.script.read_text(encoding="utf-8").split("\n# ---\n")[0].splitlines()[1:]
    parser = argparse.ArgumentParser(prog="swiftui-trace", formatter_class=argparse.RawDescriptionHelpFormatter,
                                     description="\n".join(line[2:] for line in header).replace("%", "%%"))
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record")
    record.add_argument("scenario", choices=(*app.scenarios, MANUAL))
    record.add_argument("--runs", type=int, default=5)
    record.add_argument("--seconds", type=int, default=20)
    record.add_argument("--out")
    app.add_record_arguments(record)
    record.set_defaults(run=lambda a: cmd_record(app, a))
    show = commands.add_parser("show")
    show.add_argument("directory")
    show.set_defaults(run=lambda a: print_summary(load(a.directory), a.top, a.sort))
    compare = commands.add_parser("compare")
    compare.add_argument("before")
    compare.add_argument("after")
    compare.set_defaults(run=cmd_compare)
    for command in (record, show, compare):
        command.add_argument("--top", type=int, default=25)
        command.add_argument("--sort", choices=SORTS, default="ms")
    summarize = commands.add_parser("summarize")
    summarize.add_argument("xml")
    summarize.set_defaults(run=cmd_summarize)
    args = parser.parse_args()
    if args.command != "record":  # 記録の途中で即死すると、起動した xctrace が残る
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # `show … | head` で traceback を出さない
    # 止められたときも例外で抜け、起動した xctrace と notifyutil を片付ける
    for name in STOP_SIGNALS:
        if signal.getsignal(name) != signal.SIG_IGN:  # nohup で起動したときは、端末を閉じても続ける
            signal.signal(name, signal.default_int_handler)
    try:
        args.run(args)
    except Failure as failure:
        note(str(failure))
        return failure.code
    except KeyboardInterrupt:
        note("interrupted")
        return 1
    return 0
