# Local graphics assets

- **donapt logos:** the dark PNG is used on light surfaces and in the PDF. The light PNG is used on dark surfaces. The favicon uses the two-color letter "o" from the dark logo.

- **Inter 4.1 (Regular, Medium and SemiBold)** unmodified static TTF files from the [official Inter release](https://github.com/rsms/inter/releases/tag/v4.1). See [Inter-LICENSE.txt](Inter-LICENSE.txt).
- **Plus Jakarta Sans (SemiBold):** unmodified static TTF from the [official Tokotype repository](https://github.com/tokotype/PlusJakartaSans/blob/master/fonts/ttf/PlusJakartaSans-SemiBold.ttf). SHA-256: `65dbcedb6596a41c30869729eb31cb57d1f5edfe365684314bba8a1994eaa4cb`. See [PlusJakartaSans-LICENSE.txt](PlusJakartaSans-LICENSE.txt).
- **Lucide 0.468.0:** unmodified SVGs from the [official Lucide repository](https://github.com/lucide-icons/lucide/tree/0.468.0/icons), with [Lucide-LICENSE.txt](Lucide-LICENSE.txt) and the [Feather MIT license](Feather-LICENSE.txt) for inherited icons. The PDF maps the status colors onto these outlines at render time and reads other document icons from the same package.

The PDF reads `Inter-Regular.ttf`, `Inter-SemiBold.ttf`, and `PlusJakartaSans-SemiBold.ttf` directly from this directory. Rendering does not extract files or use the network.
