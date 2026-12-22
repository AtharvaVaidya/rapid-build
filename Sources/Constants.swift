// Accept only stored constants whose initializer type is explicit. The compiler
// still type-checks and emits the original file as a separate primary.
import Foundation
import SwiftParser
import SwiftSyntax

private struct Literal: Encodable {
    let start: Int
    let end: Int
    let type: String
}

private func words(_ modifiers: DeclModifierListSyntax, allowed: Set<String>) -> Bool {
    modifiers.allSatisfy { $0.detail == nil && allowed.contains($0.name.text) }
}

private func inspect(_ source: String) -> [Literal]? {
    let tree = Parser.parse(source: source)
    guard !tree.hasError, !tree.hasWarning else { return nil }
    var literals: [Literal] = []
    for item in tree.statements {
        if let decl = item.item.as(ImportDeclSyntax.self) {
            guard decl.attributes.isEmpty, decl.modifiers.isEmpty, decl.importKindSpecifier == nil,
                  ["Foundation", "SwiftUI", "CoreGraphics", "Swift"].contains(decl.path.trimmedDescription)
            else { return nil }
            continue
        }
        let members: MemberBlockItemListSyntax
        if let ext = item.item.as(ExtensionDeclSyntax.self) {
            guard ext.attributes.isEmpty, ext.inheritanceClause == nil, ext.genericWhereClause == nil,
                  words(ext.modifiers, allowed: ["public", "nonisolated"]),
                  ["Double", "CGFloat"].contains(ext.extendedType.trimmedDescription)
            else { return nil }
            members = ext.memberBlock.members
        } else if let decl = item.item.as(EnumDeclSyntax.self) {
            guard decl.attributes.isEmpty, decl.inheritanceClause == nil, decl.genericWhereClause == nil,
                  decl.genericParameterClause == nil, words(decl.modifiers, allowed: ["public", "nonisolated"])
            else { return nil }
            members = decl.memberBlock.members
        } else {
            return nil
        }
        for member in members {
            guard let property = member.decl.as(VariableDeclSyntax.self),
                  property.bindingSpecifier.text == "let", property.attributes.isEmpty,
                  words(property.modifiers, allowed: ["public", "static", "nonisolated"]),
                  property.modifiers.contains(where: { $0.name.text == "static" }),
                  property.bindings.count == 1, let binding = property.bindings.first,
                  binding.pattern.is(IdentifierPatternSyntax.self), binding.accessorBlock == nil,
                  let type = binding.typeAnnotation?.type.trimmedDescription,
                  type == "CGFloat" || type == "Double",
                  let value = binding.initializer?.value.as(IntegerLiteralExprSyntax.self)?.literal,
                  (1...9).contains(value.text.utf8.count),
                  value.text.utf8.allSatisfy({ 48...57 ~= $0 })
            else { return nil }
            literals.append(Literal(start: value.positionAfterSkippingLeadingTrivia.utf8Offset,
                                    end: value.endPositionBeforeTrailingTrivia.utf8Offset, type: type))
        }
    }
    return literals
}

@main
private enum Constants {
    static func main() throws {
        let data = FileHandle.standardInput.readDataToEndOfFile()
        let slots = String(data: data, encoding: .utf8).flatMap(inspect) ?? []
        FileHandle.standardOutput.write(try JSONEncoder().encode(slots))
    }
}
