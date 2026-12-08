package channels

import (
	"html"
	"regexp"
	"strings"
)

var (
	urlPattern  = regexp.MustCompile(`https?://[^\s<>"']+[^\s<>"'.,;:!?)]`)
	codePattern = regexp.MustCompile(`^\d{6}$`)
)

// RenderHTML turns a plain-text notification into a simple branded HTML e-mail.
// Paragraphs are separated by blank lines; links become clickable; a line that is
// only a 6-digit code is shown large. The plain text stays the source of truth.
func RenderHTML(subject, body string) string {
	var content strings.Builder
	for _, para := range strings.Split(strings.ReplaceAll(body, "\r\n", "\n"), "\n\n") {
		para = strings.TrimSpace(para)
		if para == "" {
			continue
		}
		if codePattern.MatchString(para) {
			content.WriteString(`<p style="margin:24px 0;text-align:center"><span style="display:inline-block;padding:14px 28px;` +
				`border-radius:12px;background:#eef4ff;border:1px solid #c7d7fe;color:#1e3a8a;` +
				`font:700 32px/1.2 'SFMono-Regular',Consolas,'Liberation Mono',monospace;letter-spacing:8px">` +
				para + `</span></p>`)
			continue
		}
		lines := strings.Split(para, "\n")
		for i, line := range lines {
			lines[i] = linkify(line)
		}
		content.WriteString(`<p style="margin:0 0 16px">` + strings.Join(lines, "<br>") + `</p>`)
	}
	return `<!DOCTYPE html><html lang="uz"><head><meta charset="utf-8">` +
		`<meta name="viewport" content="width=device-width,initial-scale=1">` +
		`<title>` + html.EscapeString(subject) + `</title></head>` +
		`<body style="margin:0;padding:0;background:#f3f5f9">` +
		`<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f5f9;padding:24px 12px"><tr><td align="center">` +
		`<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px">` +
		`<tr><td style="padding:8px 4px 16px;font:700 22px/1.2 -apple-system,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a">` +
		`<span style="color:#2563eb">x</span>osting<span style="color:#2563eb">.net</span></td></tr>` +
		`<tr><td style="background:#ffffff;border:1px solid #e5e7eb;border-radius:16px;padding:28px 28px 12px;` +
		`font:15px/1.6 -apple-system,'Segoe UI',Roboto,Arial,sans-serif;color:#1f2937">` + content.String() + `</td></tr>` +
		`<tr><td style="padding:16px 4px;font:12px/1.5 -apple-system,'Segoe UI',Roboto,Arial,sans-serif;color:#6b7280;text-align:center">` +
		`Bu xat xosting.net hisobingiz bo'yicha avtomatik yuborildi. Javob yozmang — savollar uchun ` +
		`<a href="https://my.xosting.net/dashboard/support" style="color:#2563eb">Yordam</a> bo'limi.` +
		`</td></tr></table></td></tr></table></body></html>`
}

func linkify(line string) string {
	var b strings.Builder
	last := 0
	for _, m := range urlPattern.FindAllStringIndex(line, -1) {
		b.WriteString(html.EscapeString(line[last:m[0]]))
		u := html.EscapeString(line[m[0]:m[1]])
		b.WriteString(`<a href="` + u + `" style="color:#2563eb;word-break:break-all">` + u + `</a>`)
		last = m[1]
	}
	b.WriteString(html.EscapeString(line[last:]))
	return b.String()
}
