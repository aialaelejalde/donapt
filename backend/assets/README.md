# Local graphics assets

This directory contains the logos, fonts and icons used by donapt.

## Logos

The dark logo is used on light surfaces and in the PDF, while the light logo is used on dark surfaces. The favicon uses the two-color letter "o" from the dark logo.

## Fonts

The following fonts are stored locally as unmodified static TTF files:

- **Inter 4.1 (Regular, Medium and SemiBold):** from the [official Inter release](https://github.com/rsms/inter/releases/tag/v4.1). See [Inter-LICENSE.txt](Inter-LICENSE.txt).
- **Plus Jakarta Sans (SemiBold):** from the [official Tokotype repository](https://github.com/tokotype/PlusJakartaSans/blob/master/fonts/ttf/PlusJakartaSans-SemiBold.ttf). SHA-256: `65dbcedb6596a41c30869729eb31cb57d1f5edfe365684314bba8a1994eaa4cb`. See [PlusJakartaSans-LICENSE.txt](PlusJakartaSans-LICENSE.txt).

## Icons

The icons are unmodified SVG files from the [official Lucide 0.468.0 repository](https://github.com/lucide-icons/lucide/tree/0.468.0/icons). See [Lucide-LICENSE.txt](Lucide-LICENSE.txt) and [Feather-LICENSE.txt](Feather-LICENSE.txt) for inherited icons.

## PDF rendering

The PDF uses `Inter-Regular.ttf`, `Inter-SemiBold.ttf` and `PlusJakartaSans-SemiBold.ttf` directly from this directory. Status colors are applied to the icon outlines during rendering.

PDF rendering does not extract files or use the network.
