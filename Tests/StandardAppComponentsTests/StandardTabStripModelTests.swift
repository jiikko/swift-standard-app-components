@testable import StandardAppComponents
import SwiftUI
import XCTest

/// `StandardTabStripModel` の判断のうち、描かずに確かめられるもの (選んだタブを送るか・タブが外れた知らせ)
@MainActor
final class StandardTabStripModelTests: XCTestCase {
    private struct Tab: Identifiable {
        let id: Int
    }

    // MARK: - 選んだタブを送るか

    func test_全部見えているタブには送らない() {
        let model = StandardTabStripModel<Tab>()
        model.viewportWidth = 300
        model.recordScrollRow(CGRect(x: 0, y: 0, width: 600, height: 30))
        model.recordTabSpan(10...90, for: 1)
        XCTAssertFalse(model.needsScroll(to: 1))
    }

    func test_端が切れているタブ_隠れているタブには送る() {
        let model = StandardTabStripModel<Tab>()
        model.viewportWidth = 300
        model.recordScrollRow(CGRect(x: 0, y: 0, width: 600, height: 30))
        model.recordTabSpan(-20...60, for: 1)
        model.recordTabSpan(250...330, for: 2)
        model.recordTabSpan(400...480, for: 3)
        XCTAssertTrue(model.needsScroll(to: 1))
        XCTAssertTrue(model.needsScroll(to: 2))
        XCTAssertTrue(model.needsScroll(to: 3))
    }

    func test_まだ測っていないタブ_見えている所の幅が分からないときは送る() {
        let model = StandardTabStripModel<Tab>()
        XCTAssertTrue(model.needsScroll(to: 1))
        model.recordTabSpan(10...90, for: 1)
        XCTAssertTrue(model.needsScroll(to: 1))
    }

    func testScrollingDoesNotRequireAnotherGeometryCallbackFromAnOffscreenTab() {
        let model = StandardTabStripModel<Tab>()
        model.viewportWidth = 300
        model.recordTabSpan(8...108, for: 0)
        model.recordScrollRow(CGRect(x: 0, y: 0, width: 1200, height: 30))
        XCTAssertFalse(model.needsScroll(to: 0))
        model.recordScrollRow(CGRect(x: -800, y: 0, width: 1200, height: 30))
        XCTAssertTrue(model.needsScroll(to: 0))
    }

    func testOnlyTheLatestQueuedRevealMayScroll() async throws {
        let model = StandardTabStripModel<Tab>()
        var calls: [Int] = []
        model.reveal(11) { calls.append($0) }
        model.reveal(0) { calls.append($0) }
        try await waitUntil("latest request did not execute") { calls.contains(0) }
        XCTAssertEqual(calls, [0])
    }

    func testInFlightRevealConsidersBothCurrentAndDestinationViewports() async throws {
        let instant = ContinuousClock.now
        let model = StandardTabStripModel<Tab>(now: { instant })
        model.viewportWidth = 412
        model.recordScrollRow(CGRect(x: 0, y: 0, width: 1216, height: 30))
        model.recordTabSpan(1108...1208, for: 11)
        model.recordTabSpan(108...208, for: 1)
        var calls: [Int] = []
        model.reveal(11) { calls.append($0) }
        try await waitUntil("first reveal did not start") { calls == [11] }
        model.recordScrollRow(CGRect(x: -100, y: 0, width: 1216, height: 30))
        XCTAssertFalse(model.needsScroll(to: 1))
        model.reveal(1) { calls.append($0) }
        try await waitUntil("new selection was left behind") { calls == [11, 1] }
    }

    func testUnmeasuredDestinationCanStillDisplaceAVisibleSelection() async throws {
        let instant = ContinuousClock.now
        let model = StandardTabStripModel<Tab>(now: { instant })
        model.viewportWidth = 412
        model.recordScrollRow(CGRect(x: 0, y: 0, width: 1216, height: 30))
        model.recordTabSpan(8...108, for: 0)
        var calls: [Int] = []
        model.reveal(11) { calls.append($0) }
        try await waitUntil("unmeasured tab never requested") { calls == [11] }
        model.reveal(0) { calls.append($0) }
        try await waitUntil("did not supersede the unmeasured destination") { calls == [11, 0] }
    }

    func testInterruptedMotionDoesNotRecenterVisibleTabsAfterItsLifetime() async throws {
        var instant = ContinuousClock.now
        let model = StandardTabStripModel<Tab>(now: { instant })
        model.viewportWidth = 412
        model.recordScrollRow(CGRect(x: 0, y: 0, width: 1216, height: 30))
        model.recordTabSpan(1108...1208, for: 11)
        model.recordTabSpan(108...208, for: 1)
        var called = false
        model.reveal(11) { _ in called = true }
        try await waitUntil("first reveal did not start") { called }
        model.recordScrollRow(CGRect(x: -100, y: 0, width: 1216, height: 30))
        XCTAssertTrue(model.needsReveal(to: 1))
        instant = instant.advanced(by: .seconds(1))
        XCTAssertFalse(model.needsReveal(to: 1))
    }

    /// 帯が 804 で止まっていて、続けて選んだ先頭のタブへの最初の scrollTo が無視された、という場面を作る
    private func makeModelWithIgnoredScroll(
        elapsed: Duration, settled: @escaping @MainActor () -> Void = {}
    ) async throws -> (model: StandardTabStripModel<Tab>, calls: () -> Int) {
        var instant = ContinuousClock.now
        let model = StandardTabStripModel<Tab>(now: { instant }, settle: { settled() })
        model.viewportWidth = 412
        model.recordScrollRow(CGRect(x: 0, y: 0, width: 1216, height: 30))
        model.recordTabSpan(1108...1208, for: 11)
        model.recordTabSpan(8...108, for: 0)
        var first = false
        model.reveal(11) { _ in first = true }
        try await waitUntil("first reveal did not start") { first }
        model.recordScrollRow(CGRect(x: -804, y: 0, width: 1216, height: 30))
        instant = instant.advanced(by: elapsed)
        var calls = 0
        model.reveal(0) { _ in
            calls += 1
            if calls == 2 { model.recordScrollRow(CGRect(x: 0, y: 0, width: 1216, height: 30)) }
        }
        try await waitUntil("second reveal did not start") { calls > 0 }
        return (model, { calls })
    }

    func test_続けて選んだタブへの送りが無視されたら_見えるまで送り直す() async throws {
        let (model, calls) = try await makeModelWithIgnoredScroll(elapsed: .milliseconds(260))
        try await waitUntil("ignored scroll was not retried") { calls() == 2 }
        XCTAssertFalse(model.needsScroll(to: 0))
        for _ in 0..<20 { await Task.yield() }
        XCTAssertEqual(calls(), 2)
    }

    func test_前の送りから時間がたった選択は_利用者のスクロールを引き戻さない() async throws {
        var settles = 0
        let (_, calls) = try await makeModelWithIgnoredScroll(elapsed: .seconds(1)) { settles += 1 }
        for _ in 0..<20 { await Task.yield() }
        XCTAssertEqual(calls(), 1)
        XCTAssertEqual(settles, 0)
    }

    func test_帯の位置に応じて見えているタブが変わる() {
        let model = StandardTabStripModel<Tab>()
        model.viewportWidth = 300
        model.recordTabSpan(850...950, for: 1)
        model.recordScrollRow(CGRect(x: -800, y: 0, width: 1200, height: 30))
        XCTAssertFalse(model.needsScroll(to: 1))
    }

    // MARK: - 足したタブ

    func test_閉じたタブを縮めている途中に足したタブも足したと見る() {
        // 見分けは consumer の一覧 (縮めている途中のタブを含まない) で比べる。縮めている途中のタブを含む並びと比べると、
        // 閉じたタブが今の一覧に無いので置き換えと見て、足したタブが動かない
        let model = StandardTabStripModel<Tab>()
        model.start(with: [Tab(id: 1), Tab(id: 2)])
        model.itemsDidChange(
            [Tab(id: 1)], displayed: [1, 2], collapses: true, fallbackWidth: 72, animation: .default, onTabRemoved: nil
        )
        XCTAssertEqual(model.openedIDs(for: [Tab(id: 1), Tab(id: 3)]), [3])
    }

    func test_足したタブは出す動きが終わるまで出している途中と覚える() {
        // 足した直後の描画の後 (renderedIDs を書き換えた後) の描き直しでも、足したタブの transition を保つため
        let model = StandardTabStripModel<Tab>()
        model.start(with: [Tab(id: 1)])
        model.itemsDidChange(
            [Tab(id: 1), Tab(id: 2)], displayed: [1], collapses: true, opens: true, fallbackWidth: 72, animation: .default,
            onTabRemoved: nil
        )
        XCTAssertEqual(model.appearingIDs, [2])
        model.finishAppearing([2])
        XCTAssertEqual(model.appearingIDs, [])
    }

    // MARK: - タブが外れた知らせ

    func test_縮めずに外れたタブはすぐ知らせる() {
        let model = StandardTabStripModel<Tab>()
        var removed: [Int] = []
        model.start(with: [Tab(id: 1), Tab(id: 2)])
        // 置き換え (知らないタブが混ざるので閉じたと見ない) は縮めないので、外れた 2 つをすぐ知らせる
        model.itemsDidChange(
            [Tab(id: 3)], displayed: [1, 2], collapses: true, fallbackWidth: 72, animation: .default,
            onTabRemoved: { removed.append($0) }
        )
        XCTAssertEqual(removed, [1, 2])
    }

    func test_縮めない設定で閉じたタブはすぐ知らせる() {
        let model = StandardTabStripModel<Tab>()
        var removed: [Int] = []
        model.start(with: [Tab(id: 1), Tab(id: 2)])
        model.itemsDidChange(
            [Tab(id: 1)], displayed: [1, 2], collapses: false, fallbackWidth: 72, animation: .default,
            onTabRemoved: { removed.append($0) }
        )
        XCTAssertEqual(removed, [2])
    }

    func test_縮めるタブは縮めきるまで知らせない() {
        let model = StandardTabStripModel<Tab>()
        var removed: [Int] = []
        model.start(with: [Tab(id: 1), Tab(id: 2)])
        model.itemsDidChange(
            [Tab(id: 1)], displayed: [1, 2], collapses: true, fallbackWidth: 72, animation: .default,
            onTabRemoved: { removed.append($0) }
        )
        XCTAssertEqual(removed, [])
        XCTAssertNotNil(model.closingTabs[2])
    }
}
