public struct Count {
    public private(set) var value = 0

    public init() {}

    public mutating func addOne() {
        value += 1
    }
}
