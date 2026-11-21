const names = new Intl.DisplayNames(["en"], { type: "region" });

/** "US" -> "United States", in the reader's language where the browser knows it. */
export function countryName(code: string): string {
  try {
    return names.of(code.toUpperCase()) ?? code;
  } catch {
    return code;
  }
}
