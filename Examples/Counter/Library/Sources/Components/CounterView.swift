import Model
import SwiftUI

public struct CounterView: View {
    @State private var count = Count()

    public init() {}

    public var body: some View {
        VStack(spacing: Metrics.gap) {
            Text(title())
            Text(count.value, format: .number)
                .font(.largeTitle.monospacedDigit())
            Button("Add one") { count.addOne() }
                .buttonStyle(.borderedProminent)
        }
    }
}
