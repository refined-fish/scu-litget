use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::sync::OnceLock;

use crate::models::AppError;

const DEFAULT_MAX_SLICE_LINES: usize = 500;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TocEntry {
    pub index: usize,
    pub level: usize,
    pub title: String,
    pub start_line: usize,
    pub end_line: usize,
    pub subtree_end_line: usize,
    pub char_count: usize,
}

fn heading_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^(#{1,4})\s+(.+?)\s*$").unwrap())
}

fn page_anchor_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)^<!--\s*Page\s+(\d+)\s*-->$").unwrap())
}

/// Reject gate/interstitial/corrupted pages before they can pollute L2 cache.
pub fn validate_clean_markdown(md: &str) -> Result<(), AppError> {
    let trimmed = md.trim();
    if trimmed.len() < 200 {
        return Err(AppError::service(
            "提取到的文章正文内容不足（少于 200 字符），已拒绝返回残缺内容。",
        ));
    }
    let low = trimmed[..trimmed.len().min(4000)].to_lowercase();
    let bad_markers = [
        "just a moment...",
        "checking your browser before accessing",
        "::cloudflare_error_",
        "verify you are human",
        "complete the security check",
    ];
    if trimmed.len() < 3000 && bad_markers.iter().any(|m| low.contains(m)) {
        return Err(AppError::service(
            "页面返回了访问验证门禁而非文章正文，已拒绝写入缓存。",
        ));
    }
    Ok(())
}

pub fn parse_line_range(spec: &str, total_lines: usize) -> Result<(usize, usize), AppError> {
    let raw = spec.trim();
    if raw.is_empty() {
        return Err(AppError::input(
            "`--lines` 不能为空，请使用如 `1:120` 或 `120:260` 的 1-based 行号区间。",
        ));
    }
    static DASH_RE: OnceLock<Regex> = OnceLock::new();
    let re_dash = DASH_RE.get_or_init(|| Regex::new(r"^\d+\s*-\s*\d*$").unwrap());
    let norm = if !raw.contains(':') && re_dash.is_match(raw) {
        raw.replace('-', ":")
    } else {
        raw.to_string()
    };

    let (start, end) = if let Some((s_raw, e_raw)) = norm.split_once(':') {
        let s_str = s_raw.trim();
        let e_str = e_raw.trim();
        let s = if s_str.is_empty() {
            1usize
        } else {
            s_str.parse::<usize>().map_err(|_| {
                AppError::input(format!("无效的 `--lines` 参数 '{spec}'；示例：`1:120`。"))
            })?
        };
        let e = if e_str.is_empty() {
            s.saturating_add(DEFAULT_MAX_SLICE_LINES - 1)
        } else {
            e_str.parse::<usize>().map_err(|_| {
                AppError::input(format!("无效的 `--lines` 参数 '{spec}'；示例：`1:120`。"))
            })?
        };
        (s, e)
    } else {
        let single = norm.parse::<usize>().map_err(|_| {
            AppError::input(format!("无效的 `--lines` 参数 '{spec}'；示例：`1:120`。"))
        })?;
        (single, single)
    };

    if start < 1 || end < 1 {
        return Err(AppError::input(format!(
            "`--lines` 行号必须从 1 开始（收到 '{spec}'）。"
        )));
    }
    if end < start {
        return Err(AppError::input(format!(
            "`--lines` 结束行号不能小于起始行号（收到 '{spec}'）。"
        )));
    }
    if total_lines == 0 {
        return Ok((1, 1));
    }
    Ok((start.min(total_lines), end.min(total_lines)))
}

pub fn build_markdown_toc(full_md: &str) -> Vec<TocEntry> {
    let lines: Vec<&str> = full_md.lines().collect();
    let total_lines = lines.len();
    if total_lines == 0 {
        return Vec::new();
    }

    let mut raw_headings: Vec<(usize, String, usize)> = Vec::new();
    for (idx0, line) in lines.iter().enumerate() {
        if let Some(cap) = heading_re().captures(line) {
            raw_headings.push((cap[1].len(), cap[2].trim().to_string(), idx0 + 1));
        }
    }

    let non_h1: Vec<(usize, String, usize)> = raw_headings
        .iter()
        .filter(|(lvl, _, _)| *lvl >= 2)
        .cloned()
        .collect();
    let mut headings = if !non_h1.is_empty() {
        non_h1
    } else {
        raw_headings
    };

    if headings.is_empty() {
        for (idx0, line) in lines.iter().enumerate() {
            if let Some(cap) = page_anchor_re().captures(line.trim()) {
                headings.push((2, format!("Page {}", &cap[1]), idx0 + 1));
            }
        }
    }

    if headings.is_empty() {
        return vec![TocEntry {
            index: 1,
            level: 2,
            title: "Full Text".to_string(),
            start_line: 1,
            end_line: total_lines,
            subtree_end_line: total_lines,
            char_count: full_md.chars().count(),
        }];
    }

    let mut toc = Vec::new();
    let first_start = headings[0].2;
    if first_start > 1 {
        let pre_lines = &lines[..first_start - 1];
        let meaningful_chars: usize = pre_lines
            .iter()
            .filter(|ln| {
                let t = ln.trim();
                !t.is_empty() && !t.starts_with("# ")
            })
            .map(|ln| ln.chars().count())
            .sum();
        if meaningful_chars >= 40 {
            let pre_text = pre_lines.join("\n");
            toc.push(TocEntry {
                index: toc.len() + 1,
                level: 2,
                title: "Document Start".to_string(),
                start_line: 1,
                end_line: first_start - 1,
                subtree_end_line: first_start - 1,
                char_count: pre_text.trim().chars().count(),
            });
        }
    }

    for (i, (lvl, title, start_ln)) in headings.iter().enumerate() {
        let own_end = if i + 1 < headings.len() {
            headings[i + 1].2.saturating_sub(1)
        } else {
            total_lines
        };
        let mut sub_end = total_lines;
        for (next_lvl, _, next_start) in headings.iter().skip(i + 1) {
            if next_lvl <= lvl {
                sub_end = next_start.saturating_sub(1);
                break;
            }
        }
        let body_slice = if *start_ln < sub_end && sub_end <= total_lines {
            lines[*start_ln..sub_end].join("\n")
        } else {
            String::new()
        };
        toc.push(TocEntry {
            index: toc.len() + 1,
            level: *lvl,
            title: title.clone(),
            start_line: *start_ln,
            end_line: own_end.max(*start_ln),
            subtree_end_line: sub_end.max(*start_ln),
            char_count: body_slice.trim().chars().count(),
        });
    }
    toc
}

fn section_matches_terms(title: &str, terms: &[String]) -> bool {
    let low_t = title.to_lowercase();
    if terms.iter().any(|term| low_t.contains(term)) {
        return true;
    }
    if low_t == "main"
        && terms
            .iter()
            .any(|term| term.contains("intro") || term == "main")
    {
        return true;
    }
    if terms.iter().any(|term| term.contains("method") || term == "protocol")
        && (low_t.contains("experimental section")
            || low_t.contains("experimental procedure")
            || low_t.contains("experimental model")
            || low_t.contains("materials and"))
    {
        return true;
    }
    if terms.iter().any(|term| term == "code" || term.contains("code avail"))
        && (low_t.contains("code availability")
            || low_t.contains("data and code")
            || low_t.contains("software"))
    {
        return true;
    }
    false
}

fn truncate_chars(s: &str, max_chars: Option<usize>) -> (String, bool) {
    let Some(limit) = max_chars else {
        return (s.to_string(), false);
    };
    let count = s.chars().count();
    if count <= limit {
        return (s.to_string(), false);
    }
    let taken: String = s.chars().take(limit).collect();
    (format!("{}\n\n...[truncated]", taken.trim_end()), true)
}

#[allow(clippy::too_many_arguments)]
pub fn render_markdown_document_view(
    full_md: &str,
    source: &str,
    doc_title: &str,
    total_pages: usize,
    outline: bool,
    sections_filter: Option<&[String]>,
    lines_spec: Option<&str>,
    max_chars: Option<usize>,
    url: &str,
    cached: bool,
) -> Result<(String, Value), AppError> {
    let clean_md = full_md.trim();
    let lines: Vec<&str> = clean_md.lines().collect();
    let total_lines = lines.len();
    let total_chars = clean_md.chars().count();
    let total_bytes = clean_md.len();
    let toc = build_markdown_toc(clean_md);

    let effective_title = if !doc_title.trim().is_empty() {
        doc_title.trim().to_string()
    } else if let Some(first) = lines.first().and_then(|l| l.strip_prefix("# ")) {
        first.trim().to_string()
    } else {
        String::new()
    };

    let mut base_meta = json!({
        "source": source,
        "coverage": if total_chars > 0 { "full_text" } else { "none" },
        "total_lines": total_lines,
        "total_chars": total_chars,
        "total_bytes": total_bytes,
        "cached": cached,
    });
    if total_pages > 0 {
        base_meta["page_count"] = json!(total_pages);
    }
    if !url.is_empty() {
        base_meta["url"] = json!(url);
    }

    if let Some(spec) = lines_spec {
        let (start_ln, end_ln) = parse_line_range(spec, total_lines)?;
        let raw_slice = if total_lines > 0 {
            lines[start_ln - 1..end_ln].join("\n")
        } else {
            String::new()
        };
        let (sliced, truncated) = truncate_chars(&raw_slice, max_chars);
        let md_out = if sliced.is_empty() {
            String::new()
        } else {
            format!("{sliced}\n")
        };
        base_meta["outline"] = json!(false);
        base_meta["lines"] = json!(format!("{start_ln}:{end_ln}"));
        base_meta["start_line"] = json!(start_ln);
        base_meta["end_line"] = json!(end_ln);
        base_meta["has_more"] = json!(end_ln < total_lines);
        base_meta["section_count"] = json!(toc.len());
        base_meta["truncated"] = json!(truncated);
        base_meta["char_count"] = json!(md_out.chars().count());
        return Ok((md_out, base_meta));
    }

    let terms: Vec<String> = sections_filter
        .unwrap_or(&[])
        .iter()
        .map(|s| s.trim().to_lowercase())
        .filter(|s| !s.is_empty())
        .collect();
    let matched: Vec<&TocEntry> = if terms.is_empty() {
        toc.iter().collect()
    } else {
        toc.iter()
            .filter(|e| section_matches_terms(&e.title, &terms))
            .collect()
    };

    if outline {
        let mut md_lines = Vec::new();
        if !effective_title.is_empty() {
            md_lines.push(format!("# {effective_title}"));
            md_lines.push(String::new());
        }
        let heading = if source.contains("pdf_markdown") && effective_title.is_empty() {
            "## PDF Outline"
        } else {
            "## Outline"
        };
        md_lines.push(heading.to_string());
        md_lines.push(String::new());
        for entry in &matched {
            let indent = "  ".repeat(entry.level.saturating_sub(2));
            md_lines.push(format!(
                "{indent}- [L{}-L{}] {} (~{} chars)",
                entry.start_line, entry.subtree_end_line, entry.title, entry.char_count
            ));
        }
        let md_out = format!("{}\n", md_lines.join("\n").trim());
        let sec_json: Vec<Value> = matched
            .iter()
            .map(|e| {
                json!({
                    "index": e.index,
                    "level": e.level,
                    "title": e.title,
                    "start_line": e.start_line,
                    "end_line": e.subtree_end_line,
                    "char_count": e.char_count,
                })
            })
            .collect();
        base_meta["outline"] = json!(true);
        base_meta["section_count"] = json!(matched.len());
        base_meta["sections"] = json!(sec_json);
        base_meta["truncated"] = json!(false);
        base_meta["char_count"] = json!(md_out.chars().count());
        if !terms.is_empty() && matched.is_empty() {
            base_meta["available_sections"] = json!(toc
                .iter()
                .map(|e| json!({"title": e.title, "lines": format!("{}:{}", e.start_line, e.subtree_end_line)}))
                .collect::<Vec<_>>());
        }
        return Ok((md_out, base_meta));
    }

    let selected_raw = if !terms.is_empty() {
        let mut intervals: Vec<(usize, usize)> = Vec::new();
        for entry in &matched {
            let (s_ln, e_ln) = (entry.start_line, entry.subtree_end_line);
            if let Some(last) = intervals.last_mut() {
                if s_ln <= last.1 + 1 {
                    last.1 = last.1.max(e_ln);
                    continue;
                }
            }
            intervals.push((s_ln, e_ln));
        }
        let mut blocks = Vec::new();
        if !effective_title.is_empty() && !intervals.is_empty() {
            blocks.push(format!("# {effective_title}"));
        }
        for (s_ln, e_ln) in intervals {
            if s_ln >= 1 && e_ln <= total_lines {
                let chunk = lines[s_ln - 1..e_ln].join("\n");
                if !chunk.trim().is_empty() {
                    blocks.push(chunk.trim().to_string());
                }
            }
        }
        blocks.join("\n\n")
    } else {
        clean_md.to_string()
    };

    let (selected, truncated) = truncate_chars(&selected_raw, max_chars);
    let md_out = if selected.is_empty() {
        String::new()
    } else {
        format!("{selected}\n")
    };
    base_meta["outline"] = json!(false);
    base_meta["section_count"] = json!(matched.len());
    base_meta["truncated"] = json!(truncated);
    base_meta["char_count"] = json!(md_out.chars().count());
    if !terms.is_empty() && matched.is_empty() {
        base_meta["available_sections"] = json!(toc
            .iter()
            .map(|e| json!({"title": e.title, "lines": format!("{}:{}", e.start_line, e.subtree_end_line)}))
            .collect::<Vec<_>>());
    }
    Ok((md_out, base_meta))
}
