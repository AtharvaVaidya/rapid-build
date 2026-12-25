//! Resource accessors are compiler inputs. Keep the generated source stable.
use super::*;
use graph::{Language, Node};
pub fn emit(node: &Node, folder: &Path) -> Result<()> {
    let name = label(&node.bundle)?;
    if node.language == Language::Swift {
        return write(
            &folder.join("resource_bundle_accessor.swift"),
            format!(
                r#"import Foundation

private class BundleFinder {{}}

extension Bundle {{
    static nonisolated let module: Bundle = {{
        var search: [URL?] = []
        #if DEBUG
        let variables = ProcessInfo.processInfo.environment
        if let path = variables["PACKAGE_RESOURCE_BUNDLE_PATH"] ?? variables["PACKAGE_RESOURCE_BUNDLE_URL"] {{
            search.append(URL(fileURLWithPath: path))
        }}
        #endif
        search.append(Bundle.main.resourceURL)
        search.append(Bundle(for: BundleFinder.self).resourceURL)
        search.append(Bundle.main.bundleURL)
        for root in search {{
            if let url = root?.appendingPathComponent("{name}.bundle"), let bundle = Bundle(url: url) {{
                return bundle
            }}
        }}
        fatalError("unable to find bundle named {name}")
    }}()
}}
"#
            ),
        );
    }
    let symbol = ident(name) + "_SWIFTPM_MODULE_BUNDLE";
    let finder = symbol.clone() + "R_FINDER";
    write(
        &folder.join("resource_bundle_accessor.h"),
        format!(
            r#"#ifdef __OBJC__
#import <Foundation/Foundation.h>
__BEGIN_DECLS
NSBundle *{symbol}(void);
__END_DECLS
#define SWIFTPM_MODULE_BUNDLE {symbol}()
#endif
"#
        ),
    )?;
    write(
        &folder.join("resource_bundle_accessor.m"),
        format!(
            r#"#import "resource_bundle_accessor.h"
@interface {finder} : NSObject
@end
@implementation {finder}
@end

NSBundle *{symbol}(void) {{
    NSBundle *owner = [NSBundle bundleForClass:[{finder} class]];
    for (NSURL *root in @[NSBundle.mainBundle.resourceURL, owner.resourceURL, NSBundle.mainBundle.bundleURL]) {{
        NSBundle *candidate = [NSBundle bundleWithURL:[root URLByAppendingPathComponent:@"{name}.bundle"]];
        if (candidate) return candidate;
    }}
    @throw [NSException exceptionWithName:@"SwiftPMResourcesAccessor"
                                   reason:@"unable to find bundle named {name}" userInfo:nil];
}}
"#
        ),
    )
}
