export type BillingStatusFacts = {
  billing_status?: string | null
  has_stripe_customer?: boolean
  in_past_due_grace?: boolean
  past_due_grace_until?: string | null
}

export function billingStatusLabel(account?: BillingStatusFacts): string {
  if (!account?.has_stripe_customer) return "Assigned plan"
  switch (account.billing_status) {
    case "active": return "Active"
    case "trialing": return "Trial"
    case "past_due": return account.in_past_due_grace ? "Past due · grace period" : "Past due · Free access"
    case "incomplete": return "Payment incomplete · Free access"
    case "unpaid": return "Unpaid · Free access"
    case "paused": return "Paused · Free access"
    case "incomplete_expired": return "Expired · Free access"
    case "canceled": return "Canceled"
    case "cancel_at_period_end": return "Cancels at period end"
    default: return "Billing status pending"
  }
}
