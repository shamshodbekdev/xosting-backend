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

const signature = "\n\nHurmat bilan,\nxosting.net jamoasi\nhttps://xosting.net · Yordam: https://my.xosting.net/dashboard/support"

var specs = map[string]Spec{
	"user.email_verification_requested": {
		Subject: "{{p . \"code\"}} — xosting.net tasdiqlash kodi",
		Email: "Assalomu alaykum, {{name .}}!\n\nxosting.net hisobingizdagi email manzilni tasdiqlash kodi:\n\n" +
			"{{p . \"code\"}}\n\n" +
			"Kodni ro'yxatdan o'tish sahifasiga yoki shaxsiy kabinetga kiriting. U {{p . \"valid_minutes\"}} daqiqa amal qiladi.\n\n" +
			"xosting.net xodimlari bu kodni hech qachon so'ramaydi — uni hech kimga bermang. " +
			"Agar xosting.net'da ro'yxatdan o'tmagan bo'lsangiz, xatni e'tiborsiz qoldiring." + signature,
	},
	"user.email_verification_reminder": {
		Subject: "xosting.net: email manzilingizni tasdiqlang",
		Email: "Assalomu alaykum, {{name .}}!\n\nSiz xosting.net'da ro'yxatdan o'tgansiz, lekin email manzilingiz hali tasdiqlanmagan. " +
			"Avvalroq tasdiqlash xatlarimiz texnik sabab bilan yetib bormagan bo'lishi mumkin — buning uchun uzr so'raymiz, muammo bartaraf etildi.\n\n" +
			"Tasdiqlash 1 daqiqa oladi:\n" +
			"1. Shu sahifani oching: https://auth.xosting.net/verify-email\n" +
			"2. Hisobingizga kiring (agar so'ralsa).\n" +
			"3. Emailingizga kelgan 6 xonali kodni kiriting.\n\n" +
			"Tasdiqlangandan keyin birinchi hostingingizni 24 soat bepul sinab ko'rishingiz mumkin.\n\n" +
			"Parolingizni eslay olmasangiz: https://auth.xosting.net/forgot-password" + signature,
	},
	"user.email_verified": {
		Subject: "xosting.net'ga xush kelibsiz!",
		Email: "Assalomu alaykum, {{name .}}!\n\nEmail manzilingiz tasdiqlandi — hisobingiz to'liq tayyor.\n\n" +
			"Nimadan boshlash mumkin:\n" +
			"• Birinchi hostingingizni 24 soat bepul sinab ko'ring: https://my.xosting.net/dashboard/plans\n" +
			"• Domen tanlang va ro'yxatdan o'tkazing: https://my.xosting.net/dashboard/domains\n" +
			"• Qo'llanmalar (sayt ochish, PHP, Python, pochta): https://docs.xosting.net\n\n" +
			"Savol bo'lsa, kabinetdagi \"Yordam\" bo'limi orqali yozing — tez javob beramiz." + signature,
	},
	"user.password_changed": {
		Subject: "Parolingiz o'zgartirildi",
		Email: "Assalomu alaykum, {{name .}}!\n\nxosting.net hisobingiz paroli hozirgina o'zgartirildi va boshqa barcha qurilmalardagi seanslar yopildi.\n\n" +
			"Agar buni siz qilmagan bo'lsangiz, darhol parolni tiklang: https://auth.xosting.net/forgot-password " +
			"va bizga kabinetdagi \"Yordam\" bo'limi orqali yozing." + signature,
		Telegram: "🔐 xosting.net parolingiz o'zgartirildi. Bu siz bo'lmasangiz, darhol parolni tiklang va yordamga yozing.",
	},
	"user.password_reset_requested": {
		Subject: "xosting.net: parolni tiklash",
		Email: "Assalomu alaykum, {{name .}}!\n\nxosting.net hisobingiz parolini tiklash so'raldi. Yangi parol " +
			"o'rnatish uchun havolani oching ({{p . \"valid_minutes\"}} daqiqa amal qiladi):\n\n{{p . \"reset_url\"}}\n\n" +
			"Agar buni siz so'ramagan bo'lsangiz, xatni e'tiborsiz qoldiring — parolingiz o'zgarmaydi." + signature,
	},
	"invoice.created": {
		Subject: "Yangi hisob-faktura {{p . \"number\"}} — {{money .}}",
		Email: "Assalomu alaykum, {{name .}}!\n\n{{p . \"number\"}} raqamli hisob-faktura yozildi.\n\n" +
			"Summa: {{money .}}\nTo'lov muddati: {{date (p . \"due_at\")}}\n\n" +
			"To'lash: https://my.xosting.net/dashboard/billing (bank kartasi yoki balans orqali)." + signature,
		Telegram: "🧾 Hisob-faktura {{p . \"number\"}}: {{money .}}, muddati {{date (p . \"due_at\")}}. To'lash: https://my.xosting.net/dashboard/billing",
	},
	"invoice.paid": {
		Subject: "To'lov qabul qilindi — {{p . \"number\"}}",
		Email: "Assalomu alaykum, {{name .}}!\n\n{{p . \"number\"}} hisob-fakturasi bo'yicha {{money .}} to'lovingiz qabul qilindi. Rahmat!\n\n" +
			"To'lovlar tarixi: https://my.xosting.net/dashboard/billing" + signature,
		Telegram: "✅ {{p . \"number\"}} hisob-fakturasi to'landi ({{money .}}). Rahmat!",
	},
	"invoice.overdue": {
		Subject: "{{p . \"number\"}} hisob-fakturasi muddati o'tdi",
		Email: "Assalomu alaykum, {{name .}}!\n\n{{p . \"number\"}} hisob-fakturasi ({{money .}}) muddatida to'lanmadi. " +
			"Xizmat to'xtatilmasligi uchun uni imkon qadar tezroq to'lang: https://my.xosting.net/dashboard/billing" + signature,
		Telegram: "⚠️ {{p . \"number\"}} hisob-fakturasi ({{money .}}) muddati o'tdi. Xizmat to'xtatilmasligi uchun to'lang: https://my.xosting.net/dashboard/billing",
	},
	"subscription.suspended": {
		Subject: "{{if trial .}}Sinov muddati tugadi — hosting to'xtatildi{{else}}Xizmat to'lanmagani sababli to'xtatildi{{end}}",
		Email: "{{if trial .}}Assalomu alaykum, {{name .}}!\n\n" +
			"{{p . \"plan_name\"}} tarifidagi bepul sinov muddatingiz tugadi va hosting ({{p . \"resource_ref\"}}) to'xtatildi. Fayllaringiz va bazalaringiz saqlanib turibdi.\n\n" +
			"Davom ettirish uchun:\n" +
			"1) {{p . \"number\"}} hisob-fakturasini ({{money .}}) to'lang — hosting shu zahoti qayta yoqiladi va to'lov kunidan boshlab 1 oy ishlaydi;\n" +
			"2) yoki shaxsiy kabinetda boshqa tarifni tanlang.\n\n" +
			"Kabinet: https://my.xosting.net\nQo'llanmalar: https://docs.xosting.net{{else}}" +
			"Assalomu alaykum, {{name .}}!\n\nHisob-faktura to'lanmagani sababli xizmatlaringizdan biri to'xtatildi. Fayllaringiz saqlanib turibdi. " +
			"Hisob-fakturani to'lashingiz bilan xizmat avtomatik qayta yoqiladi: https://my.xosting.net/dashboard/billing{{end}}" + signature,
		Telegram: "{{if trial .}}⏰ Sinov muddati tugadi: {{p . \"resource_ref\"}} hostingi to'xtatildi. Davom ettirish uchun {{p . \"number\"}} hisob-fakturasini ({{money .}}) to'lang yoki kabinetda boshqa tarifni tanlang: https://my.xosting.net" +
			"{{else}}⛔ Hisob-faktura to'lanmagani sababli xizmat to'xtatildi. To'lasangiz, avtomatik qayta yoqiladi: https://my.xosting.net/dashboard/billing{{end}}",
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
		Subject: "Hostingingiz tayyor: {{p . \"domain\"}}",
		Email: "Assalomu alaykum, {{name .}}!\n\n{{p . \"domain\"}} uchun hosting ishga tushdi.\n\n" +
			"Boshqaruv paneli: {{p . \"panel_url\"}}\nLogin: {{p . \"panel_username\"}}\nServer: {{p . \"server\"}}\n\n" +
			"Panelga kabinetdagi \"Xizmatlarim\" bo'limidan bir tugma bilan kirishingiz mumkin: https://my.xosting.net/dashboard/services\n" +
			"Saytni joylash bo'yicha qo'llanma: https://docs.xosting.net" + signature,
		Telegram: "🚀 {{p . \"domain\"}} hostingi tayyor. Panel: {{p . \"panel_url\"}} (login {{p . \"panel_username\"}}).",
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
		Subject: "Murojaatingizga javob: {{p . \"subject\"}}",
		Email: "Assalomu alaykum, {{name .}}!\n\nYordam xizmati \"{{p . \"subject\"}}\" murojaatingizga javob yozdi:\n\n{{p . \"preview\"}}\n\n" +
			"Suhbatni davom ettirish: https://my.xosting.net/dashboard/support" + signature,
		Telegram: "💬 Yordam xizmati \"{{p . \"subject\"}}\" murojaatingizga javob berdi:\n{{p . \"preview\"}}",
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
		return "hurmatli mijoz"
	},
	"money": func(d Data) string {
		amount, _ := d.Payload["total"].(string)
		currency, _ := d.Payload["currency"].(string)
		return formatMoney(amount, currency)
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

// formatMoney writes "59000.00", "UZS" as "59 000 so'm" (other currencies keep their code).
func formatMoney(amount, currency string) string {
	whole, frac, _ := strings.Cut(strings.TrimSpace(amount), ".")
	if strings.Trim(frac, "0") != "" {
		whole = whole + "," + strings.TrimRight(frac, "0")
	}
	var out []byte
	digits := strings.TrimPrefix(whole, "-")
	intPart, rest, _ := strings.Cut(digits, ",")
	for i := range len(intPart) {
		if i > 0 && (len(intPart)-i)%3 == 0 {
			out = append(out, ' ')
		}
		out = append(out, intPart[i])
	}
	text := string(out)
	if rest != "" {
		text += "," + rest
	}
	if strings.HasPrefix(whole, "-") {
		text = "-" + text
	}
	switch strings.ToUpper(currency) {
	case "UZS", "":
		return strings.TrimSpace(text + " so'm")
	default:
		return text + " " + currency
	}
}
