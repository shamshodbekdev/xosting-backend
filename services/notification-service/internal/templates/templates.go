// Package templates maps domain events to rendered notifications.
package templates

import (
	"bytes"
	"fmt"
	"strings"
	"text/template"
	"time"
)

var tashkent = time.FixedZone("UZT", 5*60*60)

// Audience decides who receives a notification.
type Audience int

const (
	// Customer notifications go to the user the event is about.
	Customer Audience = iota
	// Staff notifications go to the operations Telegram chat.
	Staff
)

// Spec describes how one event type is rendered.
type Spec struct {
	Audience Audience
	Subject  string // email subject (customer only)
	Email    string // email body (customer only)
	Telegram string // Telegram text
}

// Data is passed to every template.
type Data struct {
	EventID   string
	EventType string
	FirstName string
	Payload   map[string]any
}

// Rendered is the output of Render.
type Rendered struct {
	Audience Audience
	Subject  string
	Email    string
	Telegram string
}

const signature = "\n\n— xosting.net team\nhttps://xosting.net"

var specs = map[string]Spec{
	"user.registered": {
		Subject: "Welcome to xosting.net",
		Email: "Hi {{name .}},\n\nyour xosting.net account is ready. You can now order hosting, " +
			"register domains and open support tickets from your dashboard." + signature,
	},
	"user.password_changed": {
		Subject: "Your password was changed",
		Email: "Hi {{name .}},\n\nthe password of your xosting.net account was just changed and all " +
			"other sessions were signed out. If this was not you, contact support immediately." + signature,
		Telegram: "🔐 Your xosting.net password was changed. Not you? Contact support immediately.",
	},
	"user.password_reset_requested": {
		Subject: "Parolni tiklash / Reset your password",
		Email: "Assalomu alaykum, {{name .}}!\n\nxosting.net hisobingiz parolini tiklash so'raldi. Yangi parol " +
			"o'rnatish uchun havolani oching ({{p . \"valid_minutes\"}} daqiqa amal qiladi):\n\n{{p . \"reset_url\"}}\n\n" +
			"Agar buni siz so'ramagan bo'lsangiz, xatni e'tiborsiz qoldiring — parolingiz o'zgarmaydi.\n\n---\n\n" +
			"Hi {{name .}},\n\nsomeone asked to reset the password of your xosting.net account. Open the link " +
			"above within {{p . \"valid_minutes\"}} minutes to set a new one. If it was not you, ignore this email." + signature,
	},
	"invoice.created": {
		Subject:  "New invoice {{p . \"number\"}}",
		Email:    "Hi {{name .}},\n\ninvoice {{p . \"number\"}} for {{money .}} has been issued and is due on {{date (p . \"due_at\")}}." + signature,
		Telegram: "🧾 Invoice {{p . \"number\"}}: {{money .}}, due {{date (p . \"due_at\")}}.",
	},
	"invoice.paid": {
		Subject:  "Payment received — {{p . \"number\"}}",
		Email:    "Hi {{name .}},\n\nwe received your payment of {{money .}} for invoice {{p . \"number\"}}. Thank you!" + signature,
		Telegram: "✅ Payment received for invoice {{p . \"number\"}} ({{money .}}). Thank you!",
	},
	"invoice.overdue": {
		Subject:  "Invoice {{p . \"number\"}} is overdue",
		Email:    "Hi {{name .}},\n\ninvoice {{p . \"number\"}} ({{money .}}) is overdue. Please pay it to avoid service suspension." + signature,
		Telegram: "⚠️ Invoice {{p . \"number\"}} ({{money .}}) is overdue. Pay now to avoid suspension.",
	},
	"subscription.suspended": {
		Subject: "{{if trial .}}Sinov muddati tugadi — hosting to'xtatildi{{else}}Service suspended due to non-payment{{end}}",
		Email: "{{if trial .}}Assalomu alaykum, {{name .}}!\n\n" +
			"{{p . \"plan_name\"}} tarifidagi bepul sinov muddatingiz tugadi va hosting ({{p . \"resource_ref\"}}) to'xtatildi. Fayllaringiz va bazalaringiz saqlanib turibdi.\n\n" +
			"Davom ettirish uchun:\n" +
			"1) {{p . \"number\"}} hisob-fakturasini ({{money .}}) to'lang — hosting shu zahoti qayta yoqiladi va to'lov kunidan boshlab 1 oy ishlaydi;\n" +
			"2) yoki shaxsiy kabinetda boshqa tarifni tanlang.\n\n" +
			"Kabinet: https://my.xosting.net\nQo'llanmalar: https://docs.xosting.net{{else}}" +
			"Hi {{name .}},\n\none of your services was suspended because an invoice remained unpaid. Pay the outstanding invoice to restore it automatically.{{end}}" + signature,
		Telegram: "{{if trial .}}⏰ Sinov muddati tugadi: {{p . \"resource_ref\"}} hostingi to'xtatildi. Davom ettirish uchun {{p . \"number\"}} hisob-fakturasini ({{money .}}) to'lang yoki kabinetda boshqa tarifni tanlang: https://my.xosting.net" +
			"{{else}}⛔ A service was suspended due to an unpaid invoice. Pay it to restore service.{{end}}",
	},
	"subscription.trial_started": {
		Subject: "{{p . \"plan_name\"}} tarifi: {{p . \"hours\"}} soatlik bepul sinov",
		Email: "Assalomu alaykum, {{name .}}!\n\n" +
			"Sizga {{p . \"plan_name\"}} tarifida {{p . \"hours\"}} soatlik bepul sinov hostingi berildi. Hosting tayyor bo'lgach alohida xat keladi.\n\n" +
			"Sinov muddati {{datetime (p . \"trial_ends_at\")}} da tugaydi. Shundan keyin hosting to'xtatiladi; davom ettirish uchun hisob-fakturani to'lashingiz yoki boshqa tarifni tanlashingiz mumkin.\n\n" +
			"Kabinet: https://my.xosting.net\nQo'llanmalar: https://docs.xosting.net" + signature,
		Telegram: "🎁 {{p . \"plan_name\"}} tarifida {{p . \"hours\"}} soatlik bepul sinov hostingi berildi. Tugash vaqti: {{datetime (p . \"trial_ends_at\")}}.",
	},
	"hosting.account.provisioned": {
		Subject: "Your hosting for {{p . \"domain\"}} is ready",
		Email: "Hi {{name .}},\n\nhosting for {{p . \"domain\"}} is active.\n\n" +
			"Control panel: {{p . \"panel_url\"}}\nUsername: {{p . \"panel_username\"}}\nServer: {{p . \"server\"}}\n\n" +
			"Use the password shown when the account was created, or reset it from your dashboard." + signature,
		Telegram: "🚀 Hosting for {{p . \"domain\"}} is ready. Panel: {{p . \"panel_url\"}} (user {{p . \"panel_username\"}}).",
	},
	"domain.registered": {
		Subject: "{{p . \"domain\"}} domeningiz ro'yxatdan o'tdi",
		Email: "Assalomu alaykum, {{name .}}!\n\n{{p . \"domain\"}} domeni sizning nomingizga ro'yxatdan o'tkazildi va {{datetime (p . \"expires_at\")}} gacha amal qiladi.\n\n" +
			"Domen xosting.net DNS serverlariga (ns1.xosting.net, ns2.xosting.net) ulangan. Uni hostingdagi saytingizga ulash: https://docs.xosting.net/domenlar/domen-ulash/\n\n" +
			"Kabinet: https://my.xosting.net/domains" + signature,
		Telegram: "🌐 {{p . \"domain\"}} ro'yxatdan o'tdi ({{datetime (p . \"expires_at\")}} gacha).",
	},
	"domain.transferred": {
		Subject: "{{p . \"domain\"}} xosting.net'ga ko'chirildi",
		Email: "Assalomu alaykum, {{name .}}!\n\n{{p . \"domain\"}} domeni xosting.net'ga muvaffaqiyatli ko'chirildi va {{datetime (p . \"expires_at\")}} gacha amal qiladi.\n\n" +
			"Kabinet: https://my.xosting.net/domains" + signature,
		Telegram: "🔁 {{p . \"domain\"}} xosting.net'ga ko'chirildi ({{datetime (p . \"expires_at\")}} gacha).",
	},
	"domain.renewed": {
		Subject:  "{{p . \"domain\"}} muddati uzaytirildi",
		Email:    "Assalomu alaykum, {{name .}}!\n\n{{p . \"domain\"}} domeningiz muddati uzaytirildi. Yangi tugash sanasi: {{datetime (p . \"expires_at\")}}." + signature,
		Telegram: "✅ {{p . \"domain\"}} uzaytirildi ({{datetime (p . \"expires_at\")}} gacha).",
	},
	"domain.action_required": {
		Audience: Staff,
		Telegram: "⚠️ Domen: {{p . \"domain\"}} ({{p . \"op\"}}) — " +
			"{{if eq (p . \"reason\") \"manual\"}}qo'lda ro'yxatdan o'tkazish kerak (to'langan){{else if eq (p . \"reason\") \"held\"}}to'xtab turibdi: {{p . \"error\"}}{{else}}xato: {{p . \"error\"}}{{end}}" +
			"\nadmin.xosting.net → Domenlar",
	},
	"domain.registration_requested": {
		Audience: Staff,
		Telegram: "📝 Domen buyurtmasi ({{p . \"action\"}}): {{p . \"domain\"}}, {{p . \"years\"}} yil, {{p . \"amount\"}} {{p . \"currency\"}} (to'lov kutilmoqda).",
	},
	"support.ticket.replied": {
		Subject:  "New reply on your ticket: {{p . \"subject\"}}",
		Email:    "Hi {{name .}},\n\nour support team replied to \"{{p . \"subject\"}}\":\n\n{{p . \"preview\"}}\n\nOpen your dashboard to continue the conversation." + signature,
		Telegram: "💬 Support replied to \"{{p . \"subject\"}}\":\n{{p . \"preview\"}}",
	},
	"support.ticket.created": {
		Audience: Staff,
		Telegram: "🆕 Ticket [{{p . \"priority\"}}/{{p . \"department\"}}]: {{p . \"subject\"}}\nID: {{p . \"ticket_id\"}}",
	},
	"hosting.account.failed": {
		Audience: Staff,
		Telegram: "🔥 Provisioning FAILED for {{p . \"domain\"}} (account {{p . \"account_id\"}}). Check hosting-service logs.",
	},
}

var funcs = template.FuncMap{
	"p": func(d Data, key string) string {
		if v, ok := d.Payload[key]; ok && v != nil {
			return fmt.Sprint(v)
		}
		return ""
	},
	"name": func(d Data) string {
		if d.FirstName != "" {
			return d.FirstName
		}
		return "there"
	},
	"money": func(d Data) string {
		amount, _ := d.Payload["total"].(string)
		currency, _ := d.Payload["currency"].(string)
		return strings.TrimSpace(amount + " " + currency)
	},
	"trial": func(d Data) bool {
		return d.Payload["reason"] == "trial_ended"
	},
	// datetime shows an RFC 3339 time in Tashkent time (UTC+5, no DST).
	"datetime": func(iso string) string {
		t, err := time.Parse(time.RFC3339Nano, iso)
		if err != nil {
			return iso
		}
		return t.In(tashkent).Format("02.01.2006 15:04") + " (Toshkent vaqti)"
	},
	"date": func(iso string) string {
		if len(iso) >= 10 {
			return iso[:10]
		}
		return iso
	},
}

type compiled struct {
	spec                     Spec
	subject, email, telegram *template.Template
}

// Registry holds parsed templates.
type Registry struct {
	byType map[string]compiled
}

// NewRegistry parses all templates; it fails fast on syntax errors.
func NewRegistry() (*Registry, error) {
	reg := &Registry{byType: make(map[string]compiled, len(specs))}
	for eventType, spec := range specs {
		c := compiled{spec: spec}
		var err error
		parse := func(name, text string) *template.Template {
			if text == "" || err != nil {
				return nil
			}
			var t *template.Template
			t, err = template.New(eventType + "." + name).Funcs(funcs).Option("missingkey=zero").Parse(text)
			return t
		}
		c.subject = parse("subject", spec.Subject)
		c.email = parse("email", spec.Email)
		c.telegram = parse("telegram", spec.Telegram)
		if err != nil {
			return nil, fmt.Errorf("template %s: %w", eventType, err)
		}
		reg.byType[eventType] = c
	}
	return reg, nil
}

// Supports reports whether eventType produces a notification.
func (r *Registry) Supports(eventType string) bool {
	_, ok := r.byType[eventType]
	return ok
}

// Render renders the notification for an event.
func (r *Registry) Render(eventType string, data Data) (Rendered, error) {
	c, ok := r.byType[eventType]
	if !ok {
		return Rendered{}, fmt.Errorf("no template for %s", eventType)
	}
	out := Rendered{Audience: c.spec.Audience}
	var err error
	exec := func(t *template.Template) string {
		if t == nil || err != nil {
			return ""
		}
		var buf bytes.Buffer
		err = t.Execute(&buf, data)
		return buf.String()
	}
	out.Subject = exec(c.subject)
	out.Email = exec(c.email)
	out.Telegram = exec(c.telegram)
	return out, err
}
