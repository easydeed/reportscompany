import React from "react"
import { render, screen, fireEvent, waitFor } from "@testing-library/react"

let mockStatus: string | null = null
let mockCustomer = false
let mockSearch = ""
const mockPush = jest.fn()
const mockReplace = jest.fn()
const mockToast = jest.fn()
jest.mock("@/hooks/use-api", () => ({ usePlanUsage: () => ({ isLoading: false, data: {
  account: { id: "fixture", name: "Agent", account_type: "REGULAR", plan_slug: "free",
    checkout_available: true, has_stripe_customer: mockCustomer, billing_status: mockStatus },
  plan: { plan_slug: "free", plan_name: "Free" },
} }) }))
jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockPush, replace: mockReplace }),
  useSearchParams: () => new URLSearchParams(mockSearch),
}))
jest.mock("@/components/ui/use-toast", () => ({ useToast: () => ({ toast: mockToast }) }))
import BillingPage from "@/app/app/settings/billing/page"

beforeEach(() => {
  jest.clearAllMocks()
  mockStatus = null
  mockCustomer = false
  mockSearch = ""
  global.fetch = jest.fn().mockResolvedValue({ ok: true,
    json: async () => ({ url: "https://billing.stripe.com/fixture" }) })
})

it("routes an existing subscription's plan buttons to management", async () => {
  mockCustomer = true
  mockStatus = "past_due"
  render(<BillingPage />)
  fireEvent.click(screen.getAllByRole("button", { name: "Manage plan" })[0])
  await waitFor(() => expect(global.fetch).toHaveBeenCalledWith(
    "/api/proxy/v1/billing/portal", { method: "GET" }))
})

it("a customer without a subscription can resume its durable checkout", async () => {
  mockCustomer = true
  render(<BillingPage />)
  fireEvent.click(screen.getAllByRole("button", { name: "Upgrade" })[0])
  await waitFor(() => expect(global.fetch).toHaveBeenCalledWith(
    "/api/proxy/v1/billing/checkout", expect.objectContaining({ method: "POST" })))
})

it("does not claim activation from a checkout-success redirect", () => {
  mockSearch = "checkout=success"
  render(<BillingPage />)
  expect(mockToast).toHaveBeenCalledWith(expect.objectContaining({ title: "Checkout returned" }))
  expect(mockToast).not.toHaveBeenCalledWith(expect.objectContaining({ title: "Subscription activated" }))
})

it("lets an unreadable result retry the same server-side purchase", async () => {
  ;(global.fetch as jest.Mock).mockRejectedValueOnce(new Error("response lost"))
  render(<BillingPage />)
  fireEvent.click(screen.getAllByRole("button", { name: "Upgrade" })[0])
  await waitFor(() => expect(mockToast).toHaveBeenCalledWith(expect.objectContaining({
    description: "We could not confirm the result. Try again to recover the same checkout.",
  })))
  fireEvent.click(screen.getAllByRole("button", { name: "Upgrade" })[0])
  await waitFor(() => expect(global.fetch).toHaveBeenCalledTimes(2))
  expect((global.fetch as jest.Mock).mock.calls[0]).toEqual((global.fetch as jest.Mock).mock.calls[1])
})
