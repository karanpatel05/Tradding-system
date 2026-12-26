# KESHA Capitals logo

The name is always written **KESHA Capitals**.

| File | Use |
|---|---|
| `logo-stacked-on-dark.svg`, `logo-stacked-on-light.svg` | Two lines, where there is room |
| `logo-line-on-dark.svg`, `logo-line-on-light.svg` | One line: the sidebar and login |
| `mark.svg` | The mark alone, 24 px and larger. It takes the surrounding text colour |
| `mark-small.svg` | 16 and 32 px only: shorter rows, so it reads as a K and not an E |

Colours: the mark is `#8fc1d4` on dark and `#1f5f78` on light. It is separate from the app's
accent colour. The mark also works in one colour.

The icons are in `frontend/public/`. The app draws the one-line logo from
`frontend/src/components/brand.js`, and a test keeps it the same as the SVGs here.

The lettering is Archivo SemiBold (SIL Open Font License 1.1), converted to outlines, so no
font is needed.
