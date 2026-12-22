import Observation
import SwiftUI

/// `StandardTabStrip` の状態: hover・ドラッグ・タブの幅、閉じたタブを縮めている間の並びと値。
///
/// view の struct に持たせると、縮めきったときの後始末 (`withAnimation` の completion) が古い struct の `items` を見る。
/// class に置き、いつ読んでも最新の並びを見るようにする
@MainActor
@Observable
final class StandardTabStripModel<Item: Identifiable> {
    struct ClosingTab {
        let item: Item
        let width: CGFloat
        var isCollapsed: Bool
    }

    var hoveredID: Item.ID?
    var draggingID: Item.ID?
    var lastMove: StandardTabMoveKey<Item.ID>?
    /// 足したタブの動きが終わった回数。選んだタブを送り直す合図
    private(set) var settledOpenCount = 0
    /// 足して、出す動きがまだ終わっていないタブ。足した直後の描画の後 (`renderedIDs` を書き換えた後) の描き直しでも、
    /// そのタブの transition を足したときのものに保つ (途中で identity に替えると、出す動きが切れるおそれがある)。
    /// transition は入る時点にしか効かないので、描き直しのたびに読む必要は無い (観測しない)
    @ObservationIgnored private(set) var appearingIDs: Set<Item.ID> = []

    private(set) var widths: [Item.ID: CGFloat] = [:]
    private(set) var closingTabs: [Item.ID: ClosingTab] = [:]
    /// 前に描いた consumer のタブの id の並び。次の描画でタブが閉じられた (抜けた) かを見分ける
    private var renderedIDs: [Item.ID] = []
    /// 前に描いた並び (縮めている途中の閉じたタブを含む)。閉じたタブをどこに残すかを決める
    private var displayedIDs: [Item.ID] = []
    /// 前に描いた consumer のタブ。閉じた直後 (consumer の一覧から抜けた後) も、縮めている間はこれで描く
    @ObservationIgnored private var renderedItems: [Item.ID: Item] = [:]
    // タブの位置は行の座標で保持する。スクロールで変わるのは行の表示位置だけ。
    @ObservationIgnored private var tabSpans: [Item.ID: ClosedRange<CGFloat>] = [:]
    @ObservationIgnored private var scrollRow: CGRect?
    @ObservationIgnored var viewportWidth: CGFloat = 0
    @ObservationIgnored private var revealDestination: (id: Item.ID, expires: ContinuousClock.Instant)?
    @ObservationIgnored private var revealRequest: UInt = 0

    /// 動きがまだ残っているかもしれない送り
    @ObservationIgnored private var recentReveals: [(id: Item.ID, start: ContinuousClock.Instant)] = []

    private let now: () -> ContinuousClock.Instant
    private let settle: @MainActor () async -> Void

    /// - Parameter settle: 前のスクロールが止まるまでの待ち
    init(
        now: @escaping () -> ContinuousClock.Instant = { .now },
        settle: @escaping @MainActor () async -> Void = { try? await Task.sleep(for: .milliseconds(300)) }
    ) {
        self.now = now
        self.settle = settle
    }

    /// 描く並び。閉じた直後の描画ではまだ `closingTabs` に入っていない (onChange は描画の後) ので、同じ見分けでここでも残す
    func entries(for items: [Item], collapses: Bool) -> [StandardTabClosing.Entry<Item.ID>] {
        let ids = items.map(\.id)
        let justClosedIDs = collapses ? StandardTabClosing.closedIDs(from: renderedIDs, to: ids) : []
        return StandardTabClosing.entries(
            live: ids,
            closing: Set(closingTabs.keys).union(justClosedIDs),
            previousOrder: displayedIDs
        )
    }

    /// 足したタブ (足した直後の描画で、まだ `itemsDidChange` が前の並びを書き換える前に見分ける)
    func openedIDs(for items: [Item]) -> [Item.ID] {
        StandardTabOpening.openedIDs(from: renderedIDs, to: items.map(\.id))
    }

    /// 縮めている途中のタブ (閉じた直後で `closingTabs` にまだ入っていなければ、前に描いた値から作る)
    func closingTab(id: Item.ID, fallbackWidth: CGFloat) -> ClosingTab? {
        closingTabs[id] ?? renderedItems[id].map { ClosingTab(item: $0, width: widths[id] ?? fallbackWidth, isCollapsed: false) }
    }

    func width(for id: Item.ID, fallback: CGFloat) -> CGFloat {
        widths[id] ?? fallback
    }

    func start(with items: [Item]) {
        renderedIDs = items.map(\.id)
        displayedIDs = renderedIDs
        renderedItems = Self.byID(items)
    }

    func recordWidth(_ width: CGFloat, for id: Item.ID) {
        // 0 幅 (初回・レイアウトの途中) は持たない。持つと、ドラッグの前後が hover の位置によらず前に倒れる
        if width > 0, widths[id] != width {
            widths[id] = width
        }
    }

    func recordTabSpan(_ span: ClosedRange<CGFloat>, for id: Item.ID) {
        tabSpans[id] = span
    }

    func recordScrollRow(_ frame: CGRect) {
        scrollRow = frame
        if let destination = revealDestination, isAt(destinationOf: destination.id) {
            revealDestination = nil
        }
    }

    private func isAt(destinationOf id: Item.ID) -> Bool {
        guard let scrollRow, let end = destinationOffset(for: id) else { return false }
        return abs(end + scrollRow.minX) <= 0.5
    }

    private func destinationOffset(for id: Item.ID) -> CGFloat? {
        guard let scrollRow, let span = tabSpans[id], viewportWidth > 0 else { return nil }
        // scrollTo(anchor: .center) は行の両端で止まる。
        let centered = (span.lowerBound + span.upperBound - viewportWidth) / 2
        return min(max(0, centered), max(0, scrollRow.width - viewportWidth))
    }

    func reveal(_ id: Item.ID?, scroll: @escaping @MainActor (Item.ID) -> Void) {
        revealRequest &+= 1
        let request = revealRequest
        guard let id else { return }
        Task { @MainActor in
            guard self.revealRequest == request else { return }
            // macOS 15 の SwiftUI は、動いている途中のスクロールに出した scrollTo を無視することがあり、帯は前の送り先で止まる
            // (0.2 秒の動きに対し、0.26 秒後に出したものも無視された)。別のタブへの送りから間もないときだけ、止まった頃に見直して送り直す。
            // 隠れているだけで送り直すと、利用者が自分でスクロールした帯を引き戻すので、前の送り先で止まっていることも確かめる。
            let started = self.now()
            self.recentReveals.removeAll { started >= $0.start.advanced(by: .milliseconds(500)) }
            let previousIDs = self.recentReveals.map(\.id).filter { $0 != id }
            if self.needsReveal(to: id) { self.startReveal(to: id, scroll: scroll) }
            guard !previousIDs.isEmpty else { return }
            for _ in 0..<3 {
                await self.settle()
                guard self.revealRequest == request, self.needsScroll(to: id) else { return }
                if previousIDs.contains(where: self.isAt(destinationOf:)) { self.startReveal(to: id, scroll: scroll) }
            }
        }
    }

    private func startReveal(to id: Item.ID, scroll: (Item.ID) -> Void) {
        let duration = 0.2
        let start = now()
        recentReveals.append((id, start))
        revealDestination = (id, start.advanced(by: .seconds(duration)))
        withAnimation(.easeOut(duration: duration)) {
            scroll(id)
        }
    }

    func needsReveal(to id: Item.ID) -> Bool {
        if needsScroll(to: id) { return true }
        // 利用者のスクロール等で予想の終点に着かない場合、以降のクリックを古い要求で動かさない。
        guard let previous = revealDestination, previous.id != id, now() < previous.expires else { return false }
        // 今見えていても、前のスクロールの終点で隠れる (または終点が未計測) なら向け直す。
        return destinationOffset(for: previous.id).map { needsScroll(to: id, at: $0) } ?? true
    }

    /// 帯が `offset` (省くと今の位置) にあるとき、タブが隠れているか。全部見えていれば送らない (押したタブの下で帯が動くと、
    /// ダブルクリックの 2 回目が隣のタブに当たる)。まだ測っていない (足した直後) ときも true にして送る
    func needsScroll(to id: Item.ID, at offset: CGFloat? = nil) -> Bool {
        guard let span = tabSpans[id], let scrollRow, viewportWidth > 0 else { return true }
        let left = offset ?? -scrollRow.minX
        return span.lowerBound < left - 0.5 || span.upperBound > left + viewportWidth + 0.5
    }

    /// 足したタブの出す動きが終わった
    func finishAppearing(_ ids: [Item.ID]) {
        appearingIDs.subtract(ids)
        settledOpenCount += 1
    }

    func resetDrag() {
        draggingID = nil
        lastMove = nil
    }

    /// consumer のタブの一覧が変わった。閉じたタブを縮める支度をし、消えたタブの hover・ドラッグを片付ける
    func itemsDidChange(
        _ items: [Item],
        displayed: [Item.ID],
        collapses: Bool,
        opens: Bool = false,
        fallbackWidth: CGFloat,
        animation: Animation,
        onTabRemoved: (@MainActor (Item.ID) -> Void)?
    ) {
        let ids = items.map(\.id)
        if opens {
            appearingIDs.formUnion(StandardTabOpening.openedIDs(from: renderedIDs, to: ids))
        }
        let closedIDs = collapses ? StandardTabClosing.closedIDs(from: renderedIDs, to: ids) : []
        // 縮めずに一覧から外れたタブ (縮めない設定・置き換え・総入れ替え)。すぐ外れたと知らせる (縮めるタブは縮めきってから)
        let liveIDSet = Set(ids)
        let removedNowIDs = renderedIDs.filter { !liveIDSet.contains($0) && !closedIDs.contains($0) }
        displayedIDs = displayed
        for id in closedIDs {
            closingTabs[id] = closingTab(id: id, fallbackWidth: fallbackWidth)
        }
        renderedIDs = ids
        // 縮めている途中のタブの値は残す (それ以外の閉じた値は持たない)
        var nextItems = Self.byID(items)
        for id in closingTabs.keys where nextItems[id] == nil {
            nextItems[id] = renderedItems[id]
        }
        renderedItems = nextItems
        widths = widths.filter { liveIDSet.contains($0.key) || closingTabs[$0.key] != nil }
        tabSpans = tabSpans.filter { liveIDSet.contains($0.key) }
        if let revealDestination, !liveIDSet.contains(revealDestination.id) { self.revealDestination = nil }
        appearingIDs = appearingIDs.filter { liveIDSet.contains($0) }
        if let draggingID, !liveIDSet.contains(draggingID) {
            resetDrag()
        }
        if let hoveredID, !liveIDSet.contains(hoveredID) {
            self.hoveredID = nil
        }
        for id in removedNowIDs {
            onTabRemoved?(id)
        }
        startCollapsing(closedIDs, animation: animation, onTabRemoved: onTabRemoved)
    }

    /// 閉じたタブを元の幅で 1 回描いてから幅を 0 まで縮め、縮めきったら外す
    private func startCollapsing(
        _ closedIDs: [Item.ID],
        animation: Animation,
        onTabRemoved: (@MainActor (Item.ID) -> Void)?
    ) {
        guard !closedIDs.isEmpty else { return }
        Task { @MainActor in
            withAnimation(animation) {
                for id in closedIDs {
                    closingTabs[id]?.isCollapsed = true
                }
            } completion: { [self] in
                finishCollapsing(closedIDs, onTabRemoved: onTabRemoved)
            }
        }
    }

    private func finishCollapsing(_ closedIDs: [Item.ID], onTabRemoved: (@MainActor (Item.ID) -> Void)?) {
        // 縮めている途中に同じ id を足し直した (consumer の一覧に戻ってきた) ものは、生きているタブとして残す
        let liveIDs = Set(renderedIDs)
        for id in closedIDs {
            closingTabs[id] = nil
            if !liveIDs.contains(id) {
                renderedItems[id] = nil
                widths[id] = nil
                onTabRemoved?(id)
            }
        }
        displayedIDs.removeAll { closedIDs.contains($0) && !liveIDs.contains($0) }
    }

    private static func byID(_ items: [Item]) -> [Item.ID: Item] {
        Dictionary(items.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
    }
}
