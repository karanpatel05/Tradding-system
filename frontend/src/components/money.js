// Dollars as text, for pure helpers that can't import a component file.
export const usd = (n) => Number(n).toLocaleString("en-US", { style: "currency", currency: "USD" });
