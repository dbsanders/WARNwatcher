// Pure browser-side checks. Only the separate watch import may send selected names.
const CompanyList = (() => {
  const suffixes = new Set(["inc", "incorporated", "corp", "corporation", "llc", "ltd", "limited", "llp", "plc"]);
  const headers = new Set(["company", "company name", "employer", "employer name"]);
  const maxBytes = 1024 * 1024;
  const maxNameLength = 200;

  // Mirror monitoring.company_key. JS has no casefold(), so fold non-ASCII
  // letters individually, including sharp S, final sigma and dotless I.
  function companyKey(name) {
    const folded = (name || "").normalize("NFKC").toLowerCase().replace(/[^\x00-\x7f]/gu, letter => {
      if (letter === "ı") return letter;
      if (/\p{Script=Cherokee}/u.test(letter)) return letter.toUpperCase();
      return letter.toUpperCase().toLowerCase();
    });
    const words = folded.replace(/[’'.]/g, "").match(/[\p{L}\p{N}]+/gu) || [];
    while (words.length > 1 && suffixes.has(words.at(-1))) words.pop();
    const key = words.join(" ");
    return key === "lowes" ? "lowes companies" : key;
  }

  // Read one logical CSV record at a time, including newlines inside quotes.
  function* csvRows(text) {
    let cursor = 0;
    while (cursor < text.length) {
      const start = cursor;
      const row = [];
      while (true) {
        const field = cursor;
        if (text[cursor] === '"') {
          cursor++;
          while (true) {
            cursor = text.indexOf('"', cursor);
            if (cursor < 0) throw new Error("Check the CSV for an unclosed quote.");
            if (text[cursor + 1] !== '"') break;
            cursor += 2;
          }
          row.push(text.slice(field + 1, cursor).replaceAll('""', '"'));
          cursor++;
        } else {
          while (cursor < text.length && !/[",\n]/.test(text[cursor])) cursor++;
          row.push(text.slice(field, cursor));
        }
        if (text[cursor] !== ",") break;
        cursor++;
      }
      if (cursor < text.length && text[cursor] !== "\n") {
        throw new Error("Check the CSV for misplaced quotes or separators.");
      }
      if (text.slice(start, cursor).trim()) yield row;
      cursor++;
    }
  }

  function* companyNames(text, csv) {
    if (!csv) {
      for (const line of text.split("\n")) {
        if (!line.trim()) continue;
        if (line.includes("\t")) throw new Error("Paste only the company column, or choose a CSV file.");
        yield line;
      }
      return;
    }
    let width;
    let column = 0;
    for (const row of csvRows(text)) {
      if (width === undefined) {
        width = row.length;
        const columns = [];
        row.forEach((cell, index) => {
          if (headers.has(cell.trim().toLowerCase().replace(/[_\s]+/g, " "))) columns.push(index);
        });
        if (columns.length === 1) {
          column = columns[0];
          continue;
        }
        if (width > 1) throw new Error("Use a single column or label exactly one column Company or Employer.");
        if (/[;\t]/.test(row[0])) throw new Error("Use a comma-separated CSV file with a Company column.");
      }
      if (row.length !== width) throw new Error("Check the CSV column count and quote names that contain commas.");
      yield row[column].replace(/[\n\t]+/g, " ");
    }
  }

  function parse(text, {csv = false} = {}) {
    if (typeof text !== "string" || /[\u0000\ufffd\p{Cs}]/u.test(text)) {
      throw new Error("Paste plain text or choose a UTF-8 CSV file.");
    }
    if (text.length > maxBytes || new TextEncoder().encode(text).length > maxBytes) {
      throw new Error("Choose a company list of 1 MiB or less.");
    }
    const names = new Map();
    let count = 0;
    const lines = text.replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n");
    for (const value of companyNames(lines, csv)) {
      if (++count > 1000) throw new Error("Check up to 1,000 companies at a time.");
      const name = value.trim();
      // Each Unicode code point occupies at most two JS code units.
      if (name.length > 2 * maxNameLength || [...name].length > maxNameLength) {
        throw new Error("Limit each company name to 200 characters.");
      }
      if (/[\p{Cc}\p{Zl}\p{Zp}]/u.test(name)) throw new Error("Remove control characters from company names.");
      const key = companyKey(name);
      if (!key) throw new Error("Each company name must include a letter or number.");
      if (!names.has(key)) names.set(key, {name, key});
    }
    if (!names.size) throw new Error("Include at least one company name.");
    return {companies: [...names.values()], duplicates: count - names.size};
  }

  function match(companies, notices) {
    // Resolve revisions before checking employers so corrections can move a
    // filing between companies and withdrawals suppress all older revisions.
    const latest = new Map();
    for (const notice of notices) {
      if (!notice.state || !notice.notice_id) continue;
      const id = notice.state + ":" + notice.notice_id;
      const prior = latest.get(id);
      const delta = Number(notice.revision || 1) - Number(prior?.revision || 1);
      if (!prior || delta > 0 || (delta === 0 && notice.status === "withdrawn")) latest.set(id, notice);
    }
    const results = companies.map(({name, key}) => ({name, key, notices: []}));
    const byKey = new Map(results.map(result => [result.key, result]));
    for (const notice of latest.values()) {
      if (notice.status !== "withdrawn") byKey.get(companyKey(notice.company))?.notices.push(notice);
    }
    for (const result of results) {
      result.notices.sort((a, b) => (b.notice_date || "").localeCompare(a.notice_date || "") ||
        String(b.notice_id).localeCompare(String(a.notice_id)));
    }
    return results;
  }

  return {companyKey, parse, match};
})();

if (typeof module !== "undefined") module.exports = CompanyList;
