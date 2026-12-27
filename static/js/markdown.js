// 轻量且安全的 Markdown 渲染器（先转义再格式化，禁止危险协议）

const ESCAPE_MAP = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
};

export function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ESCAPE_MAP[ch]);
}

function renderInline(text) {
  const codeTokens = [];
  let source = String(text ?? "");
  source = source.replace(/`([^`\n]+)`/g, (_m, code) => {
    codeTokens.push(`<code>${escapeHtml(code)}</code>`);
    return `\u0000CODE${codeTokens.length - 1}\u0000`;
  });

  source = escapeHtml(source);
  source = source.replace(
    /\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
    (_m, label, url) =>
      `<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`
  );
  source = source.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  source = source.replace(/__([^_]+)__/g, "<strong>$1</strong>");
  source = source.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
  source = source.replace(/\u0000CODE(\d+)\u0000/g, (_m, idx) => codeTokens[Number(idx)]);
  return source;
}

function splitTableRow(line) {
  let row = line.trim();
  if (row.startsWith("|")) row = row.slice(1);
  if (row.endsWith("|")) row = row.slice(0, -1);
  return row.split("|").map((cell) => cell.trim());
}

function isTableDivider(line) {
  return /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(line);
}

const RE_FENCE = /^\s*```/;
const RE_HEADING = /^(#{1,4})\s+(.+?)\s*#*\s*$/;
const RE_HR = /^\s*([-*_])(\s*\1){2,}\s*$/;
const RE_UL = /^\s*[-*+]\s+(.*)$/;
const RE_OL = /^\s*\d+[.)]\s+(.*)$/;
const RE_QUOTE = /^\s*>\s?(.*)$/;

export function renderMarkdown(input) {
  const lines = String(input ?? "").replace(/\r\n?/g, "\n").split("\n");
  const html = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    if (!line.trim()) {
      i += 1;
      continue;
    }

    if (RE_FENCE.test(line)) {
      const code = [];
      i += 1;
      while (i < lines.length && !RE_FENCE.test(lines[i])) {
        code.push(lines[i]);
        i += 1;
      }
      i += 1;
      html.push(`<pre><code>${escapeHtml(code.join("\n"))}</code></pre>`);
      continue;
    }

    const heading = line.match(RE_HEADING);
    if (heading) {
      const level = heading[1].length;
      html.push(`<h${level}>${renderInline(heading[2])}</h${level}>`);
      i += 1;
      continue;
    }

    if (RE_HR.test(line)) {
      html.push("<hr>");
      i += 1;
      continue;
    }

    if (line.includes("|") && i + 1 < lines.length && isTableDivider(lines[i + 1])) {
      const headers = splitTableRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        rows.push(splitTableRow(lines[i]));
        i += 1;
      }
      const headHtml = headers.map((cell) => `<th>${renderInline(cell)}</th>`).join("");
      const bodyHtml = rows
        .map(
          (cells) =>
            `<tr>${headers
              .map((_h, idx) => `<td>${renderInline(cells[idx] ?? "")}</td>`)
              .join("")}</tr>`
        )
        .join("");
      html.push(
        `<div class="table-wrap"><table><thead><tr>${headHtml}</tr></thead><tbody>${bodyHtml}</tbody></table></div>`
      );
      continue;
    }

    if (RE_QUOTE.test(line)) {
      const quote = [];
      while (i < lines.length && RE_QUOTE.test(lines[i])) {
        quote.push(lines[i].match(RE_QUOTE)[1]);
        i += 1;
      }
      html.push(`<blockquote><p>${quote.map(renderInline).join("<br>")}</p></blockquote>`);
      continue;
    }

    if (RE_UL.test(line) || RE_OL.test(line)) {
      const ordered = !RE_UL.test(line);
      const pattern = ordered ? RE_OL : RE_UL;
      const items = [];
      while (i < lines.length && pattern.test(lines[i])) {
        let content = lines[i].match(pattern)[1];
        i += 1;
        // 合并列表项的缩进续行
        while (
          i < lines.length &&
          lines[i].trim() &&
          /^\s{2,}/.test(lines[i]) &&
          !RE_UL.test(lines[i]) &&
          !RE_OL.test(lines[i]) &&
          !RE_FENCE.test(lines[i])
        ) {
          content += ` ${lines[i].trim()}`;
          i += 1;
        }
        items.push(`<li>${renderInline(content)}</li>`);
      }
      const tag = ordered ? "ol" : "ul";
      html.push(`<${tag}>${items.join("")}</${tag}>`);
      continue;
    }

    const paragraph = [];
    while (i < lines.length) {
      const current = lines[i];
      if (
        !current.trim() ||
        RE_FENCE.test(current) ||
        RE_HEADING.test(current) ||
        RE_HR.test(current) ||
        RE_QUOTE.test(current) ||
        RE_UL.test(current) ||
        RE_OL.test(current) ||
        (current.includes("|") && i + 1 < lines.length && isTableDivider(lines[i + 1]))
      ) {
        break;
      }
      paragraph.push(renderInline(current));
      i += 1;
    }
    if (paragraph.length) html.push(`<p>${paragraph.join("<br>")}</p>`);
  }

  return html.join("\n");
}
