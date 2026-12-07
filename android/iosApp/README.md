# iOS Cotyk 1.1.3 design system

Source of truth: Mac desktop UI-1.1.3 `Theme.kt` / `Typography.kt`.

`DesignSystem` contains the frozen opaque charcoal tokens, eight typography roles,
selected/hover row treatment, text-backed status dots, quiet/primary controls,
and overlay-only shadows. It deliberately uses solid `Color` surfaces rather than
SwiftUI native materials.

The repository had no existing iOS application, Xcode project, screens, models,
or package manifest at this task's baseline. These files are therefore an
unintegrated design-system layer, **not a completed iOS application port** and not
a new navigation implementation. Add the three source files to the eventual app
target and wrap its root content with `CotykRoot`.

Verification on this Linux host: source review only. Neither `swiftc` nor
`xcodebuild` is installed; no Swift syntax/typecheck or iOS runtime validation
has been performed. The SwiftUI implementation requires macOS/iOS toolchain
validation before integration.

Mac validation command after adding these sources to a target:

```sh
xcodebuild -project <project>.xcodeproj -scheme <scheme> \
  -destination 'platform=iOS Simulator,name=iPhone 16' build
```
