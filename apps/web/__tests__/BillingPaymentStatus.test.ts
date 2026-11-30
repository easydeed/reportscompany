import { billingStatusLabel } from "@/lib/billing-status"

describe("payment status labels", () => {
  it.each(["paused", "incomplete_expired", "incomplete", "unpaid"])(
    "%s explicitly shows Free access", (billing_status) => {
      expect(billingStatusLabel({ has_stripe_customer: true, billing_status })).toContain("Free access")
    },
  )

  it("uses the server's grace decision", () => {
    expect(billingStatusLabel({ has_stripe_customer: true, billing_status: "past_due", in_past_due_grace: true })).toBe("Past due · grace period")
    expect(billingStatusLabel({ has_stripe_customer: true, billing_status: "past_due", in_past_due_grace: false })).toBe("Past due · Free access")
  })

  it("does not label an assigned plan as unpaid", () => {
    expect(billingStatusLabel({ billing_status: "paused", has_stripe_customer: false })).toBe("Assigned plan")
  })
})
