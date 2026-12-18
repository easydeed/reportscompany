/**
 * The Home Value Page offers a text only while the agent has SMS credits
 * (Jerry, 2026-12-11). Without credits the visitor sees email only. If the API
 * says the credits ran out after the page loaded (409 `sms_unavailable`), the
 * page switches to email and asks for an address; nothing is texted for free.
 */
import { act, fireEvent, render, screen } from "@testing-library/react";
import { CmaExperience } from "@/app/cma/[code]/cma-client";

jest.mock("@/hooks/useGooglePlaces", () => ({ ensureGooglePlaces: jest.fn(async () => {}) }));

beforeAll(() => {
  global.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
});
afterEach(() => { jest.useRealTimers(); });

const HOME = {
  apn: "1234-567", fips: "06059", address: "14 Cartwheel", city: "Irvine", state: "CA", zip: "92618",
  bedrooms: 4, bathrooms: 2.5, sqft: 2100, year_built: 1998, latitude: 33.68, longitude: -117.82,
  property_type: "Single Family",
};

const json = (status: number, body: unknown) =>
  ({ ok: status < 400, status, json: async () => body } as Response);

async function reachContactStep(smsAvailable: boolean) {
  jest.useFakeTimers();
  jest.mocked(fetch).mockResolvedValueOnce(json(200, [HOME]));
  render(<CmaExperience code="e2ecma1" isDemo={false} initialAddress="14 Cartwheel, Irvine, CA"
    source={{ name: "Dana Ortiz", company_name: null, license_number: null, phone: null,
      photo_url: null, theme_color: "#123456", sms_available: smsAvailable }} />);
  fireEvent.click(screen.getByRole("button", { name: /find my home/i }));
  await act(async () => { await jest.advanceTimersByTimeAsync(3100); });
  fireEvent.click(screen.getByRole("button", { name: "Yes, that's it" }));
  expect(screen.getByRole("heading", { name: "Where should it go?" })).toBeVisible();
}

function tickConsent() {
  fireEvent.click(screen.getByText(/^I agree to receive my report/));
}

it("offers no text when the agent has no SMS credits: email only", async () => {
  await reachContactStep(false);
  expect(screen.queryByRole("radio", { name: "Text me" })).toBeNull();
  expect(screen.queryByLabelText("Mobile number")).toBeNull();
  expect(screen.getByLabelText("Email address")).toBeVisible();

  fireEvent.change(screen.getByLabelText("Email address"), { target: { value: "visitor@example.com" } });
  tickConsent();
  jest.mocked(fetch).mockResolvedValueOnce(json(200, { success: true }));
  fireEvent.click(screen.getByRole("button", { name: "Email me my report" }));
  await act(async () => { await jest.advanceTimersByTimeAsync(5000); });
  const [, init] = jest.mocked(fetch).mock.calls.at(-1)!;
  const sent = JSON.parse(String((init as RequestInit).body));
  expect(sent.delivery_method).toBe("email");
  expect(sent.email).toBe("visitor@example.com");
  expect(sent.phone ?? null).toBeNull();
});

it("offers a text while the agent has credits", async () => {
  await reachContactStep(true);
  expect(screen.getByRole("radio", { name: "Text me" })).toBeVisible();
  expect(screen.getByLabelText("Mobile number")).toBeVisible();
});

it("switches to email when the credits ran out after the page loaded (409 sms_unavailable)", async () => {
  await reachContactStep(true);
  fireEvent.change(screen.getByLabelText("Mobile number"), { target: { value: "2135550188" } });
  tickConsent();
  const message = "Texting isn't available right now. Enter your email and we'll send your report there.";
  jest.mocked(fetch).mockResolvedValueOnce(json(409, { detail: { code: "sms_unavailable", message } }));
  fireEvent.click(screen.getByRole("button", { name: "Text me my report" }));
  await act(async () => { await jest.advanceTimersByTimeAsync(5000); });

  expect(screen.getByRole("alert")).toHaveTextContent(message);
  expect(screen.queryByRole("radio", { name: "Text me" })).toBeNull();
  expect(screen.getByLabelText("Email address")).toHaveValue("");

  fireEvent.change(screen.getByLabelText("Email address"), { target: { value: "visitor@example.com" } });
  jest.mocked(fetch).mockResolvedValueOnce(json(200, { success: true }));
  fireEvent.click(screen.getByRole("button", { name: "Email me my report" }));
  await act(async () => { await jest.advanceTimersByTimeAsync(5000); });
  const [, init] = jest.mocked(fetch).mock.calls.at(-1)!;
  expect(JSON.parse(String((init as RequestInit).body)).delivery_method).toBe("email");
});
