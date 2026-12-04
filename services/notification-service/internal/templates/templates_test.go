package templates

import (
	"strings"
	"testing"
)

func TestAllTemplatesParseAndRender(t *testing.T) {
	reg, err := NewRegistry()
	if err != nil {
		t.Fatal(err)
	}
	for eventType := range specs {
		if _, err := reg.Render(eventType, Data{Payload: map[string]any{}}); err != nil {
			t.Errorf("%s: %v", eventType, err)
		}
	}
}

func TestInvoiceTemplate(t *testing.T) {
	reg, _ := NewRegistry()
	out, err := reg.Render("invoice.created", Data{
		FirstName: "Aziz",
		Payload: map[string]any{
			"number": "INV-2026-000042", "total": "59000.00", "currency": "UZS",
			"due_at": "2026-12-01T10:00:00+05:00",
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	if out.Subject != "New invoice INV-2026-000042" {
		t.Errorf("subject = %q", out.Subject)
	}
	for _, want := range []string{"Hi Aziz", "59000.00 UZS", "2026-12-01"} {
		if !strings.Contains(out.Email, want) {
			t.Errorf("email body missing %q:\n%s", want, out.Email)
		}
	}
	if out.Audience != Customer {
		t.Error("invoice notifications target the customer")
	}
}

func TestStaffAudienceAndUnknownEvents(t *testing.T) {
	reg, _ := NewRegistry()
	out, _ := reg.Render("support.ticket.created", Data{Payload: map[string]any{"subject": "Down"}})
	if out.Audience != Staff || !strings.Contains(out.Telegram, "Down") {
		t.Fatalf("unexpected render %+v", out)
	}
	if reg.Supports("billing.something.unknown") {
		t.Fatal("unknown events must not be supported")
	}
}

func TestTrialTemplates(t *testing.T) {
	reg, _ := NewRegistry()
	started, err := reg.Render("subscription.trial_started", Data{
		FirstName: "Abdulaziz",
		Payload: map[string]any{
			"plan_name": "Start", "hours": float64(24),
			"trial_ends_at": "2026-12-05T15:40:00.123456+00:00",
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{"Abdulaziz", "Start tarifida 24 soatlik", "05.12.2026 20:40 (Toshkent vaqti)"} {
		if !strings.Contains(started.Email, want) {
			t.Errorf("trial start email missing %q:\n%s", want, started.Email)
		}
	}

	ended, err := reg.Render("subscription.suspended", Data{
		FirstName: "Abdulaziz",
		Payload: map[string]any{
			"reason": "trial_ended", "plan_name": "Start", "resource_ref": "xs3.xosting.net",
			"number": "INV-2026-000050", "total": "12000.00", "currency": "UZS",
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(ended.Subject, "Sinov muddati tugadi") {
		t.Errorf("subject = %q", ended.Subject)
	}
	for _, want := range []string{"xs3.xosting.net", "INV-2026-000050", "12000.00 UZS", "boshqa tarifni", "my.xosting.net"} {
		if !strings.Contains(ended.Email, want) || !strings.Contains(ended.Telegram, strings.Split(want, " ")[0]) {
			t.Errorf("trial end message missing %q:\n%s\n%s", want, ended.Email, ended.Telegram)
		}
	}

	unpaid, _ := reg.Render("subscription.suspended", Data{Payload: map[string]any{}})
	if unpaid.Subject != "Service suspended due to non-payment" || strings.Contains(unpaid.Email, "Sinov") {
		t.Errorf("an unpaid suspension must keep its own text: %+v", unpaid)
	}
}

func TestDomainTemplates(t *testing.T) {
	reg, _ := NewRegistry()
	out, err := reg.Render("domain.registered", Data{FirstName: "Ali", Payload: map[string]any{
		"domain": "misol.com", "expires_at": "2027-12-04T10:00:00+00:00",
	}})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out.Subject, "misol.com") || !strings.Contains(out.Email, "04.12.2027") {
		t.Errorf("registered: %+v", out)
	}
	for _, reason := range []string{"manual", "held", "failed"} {
		staff, err := reg.Render("domain.action_required", Data{Payload: map[string]any{
			"domain": "misol.uz", "op": "register", "reason": reason, "error": "boom",
		}})
		if err != nil || staff.Audience != Staff || !strings.Contains(staff.Telegram, "misol.uz") {
			t.Errorf("%s: %+v %v", reason, staff, err)
		}
	}
	for _, text := range []string{out.Email, out.Telegram} {
		if strings.Contains(strings.ToLower(text), "registrar") {
			t.Errorf("customer text must not mention the upstream registrar: %s", text)
		}
	}
}
