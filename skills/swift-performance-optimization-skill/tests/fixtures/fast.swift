import Foundation

@MainActor
final class FastModel {
    private var name = "x"
    private lazy var image = UIImage(contentsOfFile: "/tmp/big.png")
    private var values: [Int] = []

    func start() {
        Task { [weak self] in
            guard let self else { return }
            print(self.name)
        }
    }

    func build() -> String {
        var parts: [String] = []
        for i in 0..<10 {
            parts.append("item \(i)")
        }
        return parts.joined()
    }

    func appendAll() {
        for i in 0..<10 {
            values.append(i)
        }
    }

    func decodeOffMain() async {
        let data = await Task.detached { Data(count: 16) }.value
        _ = data
    }
}