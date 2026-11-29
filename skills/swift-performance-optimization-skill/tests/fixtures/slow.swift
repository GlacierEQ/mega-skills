import Foundation

final class SlowModel {
    var name = "x"

    func start() {
        DispatchQueue.main.async {
            print(self.name)
        }
    }

    func build() -> String {
        var out = ""
        for i in 0..<10 {
            out += "item \(i)"
        }
        return out
    }

    var image = UIImage(contentsOfFile: "/tmp/big.png")

    func inserts() -> [Int] {
        var values = [Int]()
        for i in 0..<10 {
            values.insert(i, at: 0)
        }
        return values
    }
}