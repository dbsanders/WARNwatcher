// Use the same rendering for historical matches and the notice browser.
function renderFiling(item, showIdentifiers = false) {
  const article = document.createElement("article");
  article.className = "filing";
  const title = document.createElement("h3");
  title.textContent = [item.company, item.state].filter(Boolean).join(" · ");
  article.append(title);
  const withdrawn = item.status === "withdrawn";
  if (item.notice_label) {
    const label = document.createElement("span");
    label.className = "notice-label";
    if (withdrawn) label.classList.add("withdrawn");
    else if (item.notice_label.endsWith("closure")) label.classList.add("closure");
    label.textContent = (withdrawn ? "Withdrawn · " : "") + item.notice_label;
    article.append(label);
  }
  const meta = document.createElement("p");
  meta.textContent = [
    withdrawn && !item.notice_label && "Withdrawn",
    !item.notice_label && item.notice_type,
    item.source_notice_number && `Notice #${item.source_notice_number}`,
    item.revision && `Revision ${item.revision}`,
  ].filter(Boolean).join(" · ");
  if (meta.textContent) article.append(meta);

  const facts = document.createElement("dl");
  for (const [label, value] of [
    [item.count_scope === "company" ? "Company total" : "Employees affected", item.employees_affected],
    ["Notice date", item.notice_date],
    ["Received", item.received_date],
    ["Effective", item.effective_date],
  ]) {
    const term = document.createElement("dt");
    term.textContent = label;
    const detail = document.createElement("dd");
    detail.textContent = value == null || value === "" ? "Unknown" : value;
    const group = document.createElement("div");
    group.append(term, detail);
    facts.append(group);
  }
  article.append(facts);

  const sites = document.createElement("ul");
  const worksites = item.worksites?.length ? item.worksites : [item];
  for (const site of worksites) {
    const row = document.createElement("li");
    const county = site.county && !/\bcounty$/i.test(site.county) ? `${site.county} County` : site.county;
    const location = [site.address, site.city, county].filter(Boolean).join(", ");
    const parts = [location || site.reported_location || "Location unavailable"];
    if (worksites.length > 1 && item.count_scope !== "company") {
      parts.push(site.employees_affected == null ? "Unknown count" : `${site.employees_affected} affected`);
    }
    if (site.effective_date && site.effective_date !== item.effective_date) parts.push(`effective ${site.effective_date}`);
    row.textContent = parts.join(" · ");
    sites.append(row);
  }
  article.append(sites);

  for (const [field, change] of Object.entries(item.changed_fields || {})) {
    const line = document.createElement("p");
    const name = field.replaceAll("_", " ");
    line.textContent = field === "worksites"
      ? "Worksite details updated"
      : `Updated ${name} · ${change.before ?? "Unknown"} → ${change.after ?? "Unknown"}`;
    article.append(line);
  }

  const link = officialLink(item.source_url, "Official source", item.state);
  if (link) article.append(link);
  if (showIdentifiers) {
    const more = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = "Record identifiers";
    more.append(summary, [item.source_id, item.notice_id].filter(Boolean).join(" · "));
    article.append(more);
  }
  return article;
}
