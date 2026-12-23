// Run with node --test scripts/test_company_list.cjs. No browser or AWS clients.
const assert = require("node:assert/strict");
const test = require("node:test");
const {companyKey, parse, match} = require("../frontend/company-list.js");

const csv = text => parse(text, {csv: true});

test("employer keys match the reviewed alias and legal suffix rules", () => {
  for (const variant of ["Lowe’s", "lowes", "LOWE'S COMPANIES, INC.", "Ｌｏｗｅｓ　Companies LLC"]) {
    assert.equal(companyKey(variant), "lowes companies");
  }
  assert.equal(companyKey("Acme_ABC-1, L.L.C. Ltd."), "acme abc 1");
  assert.equal(companyKey("Inc"), "inc");
  assert.equal(companyKey("Straße ς ı"), "strasse σ ı");
  assert.equal(companyKey("München 東京"), "münchen 東京");
  assert.equal(companyKey("Family Dollar Stores"), "family dollar stores");
  assert.equal(companyKey(null), "");
});

test("plain paste retains commas, first spelling, and order while skipping blank lines", () => {
  const names = "\uFEFF  Lowe’s Companies, Inc. \r\n \nFamily Dollar\rLowes\nFAMILY DOLLAR, LLP\n";
  assert.deepEqual(parse(names), {
    companies: [
      {name: "Lowe’s Companies, Inc.", key: "lowes companies"},
      {name: "Family Dollar", key: "family dollar"},
    ],
    duplicates: 2,
  });
});

test("multi-column CSV selects only the recognized company column", () => {
  const names = '\uFEFFContact,"Company Name",Notes\r\n"Jane, Doe","Acme, Inc.","line 1\r\nline 2"\r\n' +
    'Private,"Acme ""Precision""\nTools",\r\nPrivate,ACME LLC,private';
  assert.deepEqual(csv(names), {
    companies: [
      {name: "Acme, Inc.", key: "acme"},
      {name: 'Acme "Precision" Tools', key: "acme precision tools"},
    ],
    duplicates: 1,
  });
});

test("single-column CSV can omit the header", () => {
  assert.deepEqual(csv('"Acme, Inc."\rOther\r'), parse("Acme, Inc.\nOther"));
  for (const header of ["Company", "company name", " employer ", "EMPLOYER_NAME"]) {
    assert.deepEqual(csv(header + "\nAcme\n"), parse("Acme"));
  }
});

test("reject missing or ambiguous columns, invalid names, and malformed quotes without leaking input", () => {
  const privateValue = "ConfidentialABC";
  const invalid = [
    "Contact,Notes\nJane,ConfidentialABC",
    "Company,Employer\nConfidentialABC,Joe",
    "Company;Contact\nConfidentialABC;Jane",
    "Company\tContact\nConfidentialABC\tJane",
    "Company,City\nConfidentialABC",
    "Company,City\n,ConfidentialABC",
    "Company\nConfidentialABC, LLC",
    'Company\n"ConfidentialABC',
    'Company\n"Secret"ConfidentialABC',
    'Company\nConfidentialABC"x"',
    'Company\n""\nConfidentialABC',
    "Company\nConfidentialABC\n---",
    "ConfidentialABC\u0000",
  ];
  for (const content of invalid) {
    assert.throws(() => csv(content), e => Boolean(e.message && !e.message.includes(privateValue)));
  }
  for (const content of ["", "\n \r\n", "...\n", "One\tTwo", "Controls\u0001here", "\uFFFD", "One\ud800"]) {
    assert.throws(() => parse(content));
  }
  assert.throws(() => csv("Company\n"));
});

test("limits apply in bytes, data rows before deduplication, and Unicode code points", () => {
  const oneMiB = "é".repeat(512 * 1024);
  assert.throws(() => csv(oneMiB + "a"), /1 MiB/);
  assert.throws(() => csv(oneMiB), /200/);
  const rows = "Company\n" + "One\n".repeat(1000);
  assert.equal(csv(rows).duplicates, 999);
  assert.throws(() => csv(rows + "One"), /1,000/);
  const astralLetters = "𠮷".repeat(200);
  assert.equal(parse(astralLetters).companies[0].key, astralLetters);
  assert.throws(() => parse(astralLetters + "a"), /200/);
});

test("match only complete employer names and retain nonmatches in input order", () => {
  const {companies} = parse("Lowe's\nCharlotte\nLowe\nUnrelated\nFamily Dollar");
  const filing = {
    company: "Lowe’s Companies, Inc.", state: "NC", notice_id: "14", notice_date: "2026-02-13",
    employees_affected: 227, worksites: [{city: "Charlotte"}, {city: "Mooresville"}],
  };
  const results = match(companies, [filing, {...filing, notice_id: "15", company: "Family Dollar Stores"}]);
  assert.deepEqual(results, companies.map((company, i) => ({...company, notices: i === 0 ? [filing] : []})));
});

test("resolve withdrawals and employer corrections before matching, separately by state", () => {
  const {companies} = parse("Original\nUpdated");
  const prior = {company: "Original", state: "CA", notice_id: "1", notice_date: "2026-03-01"};
  const corrected = {...prior, company: "Updated", revision: 2};
  const other = {...prior, state: "NC", notice_date: null};
  const withdrawn = {...prior, notice_id: "2", revision: 3, status: "withdrawn"};
  const older = {...withdrawn, revision: 2, status: "filed"};
  const newer = {...prior, notice_id: "3", notice_date: "2026-05-01"};
  const records = [corrected, prior, other, withdrawn, older, newer, newer];
  for (const notices of [records, [...records].reverse()]) {
    const results = match(companies, notices);
    assert.deepEqual(results[0].notices, [newer, other]);
    assert.deepEqual(results[1].notices, [corrected]);
  }
});
