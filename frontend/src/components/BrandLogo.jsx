import { BRAND_NAME, LOGO_VIEWBOX, MARK_PATH, WORDMARK_PATH } from "./brand.js";

// The one-line logo: the mark in the brand's steel blue, the name in the text colour.
export default function BrandLogo({ className = "" }) {
  return (
    <svg className={("brand-logo " + className).trim()} viewBox={LOGO_VIEWBOX} role="img" aria-label={BRAND_NAME}>
      <path className="brand-logo-mark" d={MARK_PATH} />
      <path fill="currentColor" d={WORDMARK_PATH} />
    </svg>
  );
}
