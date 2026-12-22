import ScarecrowShared
import SwiftUI

/// Hosts a detail-page section that draws nothing until its first load finishes.
///
/// SwiftUI never starts a `.task` attached to a view that resolves to nothing, so
/// a section that waits for its own data would wait forever. The stack here always
/// exists, and it takes no space while the section is empty: place these sections
/// in a parent stack with no spacing, because each one adds its own bottom gap.
struct ScarecrowLoadingSection<Content: View>: View {
    let context: String
    let load: () async -> Void
    @ViewBuilder let content: Content

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            content.padding(.bottom, ScarecrowDesign.Spacing.m)
        }
        .task(id: context) { await load() }
    }
}
