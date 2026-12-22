import AppKit
import SwiftUI
import XCTest
@testable import StandardAppComponents

@MainActor
final class StandardTabStripRevealTests: XCTestCase {
    private struct Tab: Identifiable { let id: Int }

    @Observable
    fileprivate final class Selection {
        var active = 0
    }

    private struct Marker: NSViewRepresentable {
        let id: Int

        func makeNSView(context: Context) -> NSView {
            let view = NSView()
            view.identifier = NSUserInterfaceItemIdentifier("tab-\(id)")
            return view
        }

        func updateNSView(_ nsView: NSView, context: Context) {}
    }

    private func marker(_ id: Int, in root: NSView) -> NSView? {
        if root.identifier?.rawValue == "tab-\(id)", root.enclosingScrollView != nil { return root }
        for child in root.subviews {
            if let match = marker(id, in: child) { return match }
        }
        return nil
    }

    func testOverflowRevealsTheLatestSelectionAndLeavesSettledVisibleTabsStill() async throws {
        let selection = Selection()
        let tabs = (0..<12).map(Tab.init(id:))
        let host = NSHostingView(rootView: Harness(selection: selection, tabs: tabs))
        let window = NSWindow(contentRect: CGRect(x: -9000, y: -9000, width: 440, height: 40),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        window.orderBack(nil)
        defer { window.close() }
        try await waitUntil("actual scroll view is not mounted") { self.marker(0, in: host) != nil }
        let first = try XCTUnwrap(marker(0, in: host))
        let scroll = try XCTUnwrap(first.enclosingScrollView)
        func frame(_ id: Int) -> CGRect? {
            guard let tab = marker(id, in: host) else { return nil }
            return tab.convert(tab.bounds, to: scroll.contentView)
        }
        func visible(_ id: Int) -> Bool {
            guard let rect = frame(id), rect.width > 90 else { return false }
            let viewport = scroll.contentView.bounds
            return rect.minX >= viewport.minX - 0.5 && rect.maxX <= viewport.maxX + 0.5
        }
        let document = try XCTUnwrap(scroll.documentView)
        var settledLastViewport = CGRect.zero
        for id in [11, 0, 11, 0] {
            selection.active = id
            try await waitUntil("selected \(id) did not enter the viewport") { visible(id) }
            if id == 11 {
                try await waitUntil("last tab is not settled") {
                    abs(scroll.contentView.bounds.maxX - document.bounds.maxX) <= 0.5
                }
                settledLastViewport = scroll.contentView.bounds
            }
        }
        try await waitUntil("first tab is not settled") { scroll.contentView.bounds.minX <= 0.5 }
        let before = scroll.contentView.bounds.minX
        selection.active = 2
        try await Task.sleep(for: .milliseconds(350))
        XCTAssertTrue(visible(2))
        XCTAssertEqual(scroll.contentView.bounds.minX, before, accuracy: 0.5)
        // 遅いマシンでは動きの途中を見る前に端へ着くことがあるので、途中を捕まえるまで先頭からやり直す
        var caught: Int?
        for _ in 0..<20 where caught == nil {
            selection.active = 0
            try await waitUntil("strip did not return to the first tab") { scroll.contentView.bounds.minX <= 0.5 }
            // 前の動きと送り直しの見直しが残らないよう、間を空けてから始める
            try await Task.sleep(for: .milliseconds(600))
            selection.active = 11
            try await waitUntil("first reveal did not start") { scroll.contentView.bounds.minX > before }
            caught = (0..<11).first { id in
                guard let tab = frame(id) else { return false }
                return visible(id) && tab.maxX < settledLastViewport.minX
            }
        }
        let interrupted = try XCTUnwrap(caught, "interruption must select a tab that the previous reveal would completely hide")
        selection.active = interrupted
        // The target is visible at the instant of selection even on the broken implementation.
        // Check after the previous 0.2 s reveal, not just when visibility first becomes true.
        try await Task.sleep(for: .milliseconds(450))
        try await waitUntil("earlier animation hid the newly selected tab") { visible(interrupted) }
    }

    private struct Harness: View {
        let selection: Selection
        let tabs: [Tab]

        var body: some View {
            StandardTabStrip(tabs, activeID: selection.active, selectedFill: .gray,
                             configuration: .init(tabWidth: 100...100, addButtonPlacement: .pinnedWhenOverflowing),
                             onSelect: { selection.active = $0 }, onAdd: {},
                             tabOverlay: { tab, _ in AnyView(Marker(id: tab.id)) }) { tab, _ in
                Text("Tab \(tab.id)")
            }
        }
    }
}
