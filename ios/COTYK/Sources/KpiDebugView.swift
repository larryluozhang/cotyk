import SwiftUI
import UIKit

/// KPI 调试页（对齐 Android DebugActivity 的 KPI 导出）：四时间戳环形缓冲查看/复制
struct KpiDebugView: View {
    @State private var text = ""

    var body: some View {
        ScrollView {
            Text(text)
                .font(.system(.caption2, design: .monospaced))
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding()
        }
        .navigationTitle("KPI 调试")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .navigationBarTrailing) {
                Button("复制") {
                    UIPasteboard.general.string = text
                }
            }
        }
        .onAppear { text = KpiRecorder.exportText() }
    }
}
