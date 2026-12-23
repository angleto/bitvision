import { type Page, type Route, expect, test } from "@playwright/test";

import { POWERS } from "./_fixtures/powers";

/**
 * A record offers what the server says the caller may do on it, and nothing
 * else: a button that ends in a refusal is a broken promise. The screens used
 * to compare subject ids, so somebody made a manager was shown a reader's page.
 */

const PATIENT_ID = "11111111-1111-1111-1111-111111111111";
const ME = {
  subject_id: "00000000-0000-0000-0000-0000000000bb",
  email: "relative@bv.test",
  display_name: "A Relative",
  is_admin: false,
  email_verified: true,
};
const PATIENT_SUBJECT = "00000000-0000-0000-0000-0000000000cc";
const CONTACT = {
  id: "22222222-2222-2222-2222-222222222222",
  label: "Rosa Prova",
  relationship: "madre",
  email: "rosa@bv.test",
  phone: null,
  delegation_share_link_id: "33333333-3333-3333-3333-333333333333",
  delegation_subject_id: PATIENT_SUBJECT,
  delegation_level: "viewer",
};

function json(r: Route, body: unknown, status = 200) {
  return r.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}

async function openRecord(page: Page, level: keyof typeof POWERS, patientAccount = false) {
  const state = { holder: patientAccount };
  await page.route(/\/api\/.*/, (r) => json(r, []));
  await page.route("**/api/auth/me", (r) => json(r, ME));
  await page.route(/\/api\/jobs(\?.*)?$/, (r) => json(r, { items: [] }));
  await page.route(/\/api\/document-catalog.*/, (r) =>
    json(r, { kinds: [], provenances: [], authorities: [] }),
  );
  await page.route(/\/api\/patients\/[^/]+\/tree.*/, (r) =>
    json(r, { folder_id: null, path: "/", parent_path: null, nodes: [] }),
  );
  await page.route(/\/api\/patients\/[^/]+\/folders.*/, (r) => json(r, { folders: [] }));
  await page.route(`**/api/patients/${PATIENT_ID}`, (r) =>
    json(r, {
      id: PATIENT_ID,
      display_name: "Rosa Prova",
      contacts: [CONTACT],
      managed_by_subject_id: "00000000-0000-0000-0000-0000000000aa",
      self_user_subject_id: state.holder ? PATIENT_SUBJECT : null,
      origin: "shared",
      my_permissions: POWERS[level],
      created_at: "2025-01-01T00:00:00Z",
      etag: "e1",
    }),
  );
  await page.route(`**/api/patients/${PATIENT_ID}/contacts/${CONTACT.id}/holder`, (r) => {
    state.holder = true;
    return r.fulfill({ status: 204 });
  });
  await page.route(`**/api/patients/${PATIENT_ID}/holder`, (r) => {
    state.holder = false;
    return r.fulfill({ status: 204 });
  });
  await page.goto(`/patients/${PATIENT_ID}`);
  await expect(page.getByRole("heading", { level: 1, name: "Rosa Prova" })).toBeVisible();
}

const SHARE = /^Condividi$|^Share$/;
const FOLDER = /Nuova cartella|New folder/;
const PERSON = /Gestisci.*Rosa Prova|Manage.*Rosa Prova/;
const EDIT = /Modifica.*(anagrafica|dati|profilo)|Edit.*(profile|details)/i;

/** Who can open the record, and what they may do, is a tab of its own. */
async function openPeople(page: Page) {
  await page.getByRole("tab", { name: /^Persone e accessi$|^People and access$/ }).click();
  await expect(
    page.getByRole("heading", { name: /Persone che possono|People who can/ }),
  ).toBeVisible();
}

async function openMore(page: Page) {
  await page
    .getByRole("main")
    .getByRole("button", { name: /^Altro$|^More$/ })
    .click();
}

for (const [level, sees] of [
  ["viewer", { write: false, manage: false }],
  ["editor", { write: true, manage: false }],
  ["manager", { write: true, manage: true }],
  ["holder", { write: true, manage: true }],
] as const) {
  test(`${level}: the record offers what this access does`, async ({ page }) => {
    await openRecord(page, level);
    await expect(page.getByRole("button", { name: FOLDER })).toHaveCount(sees.write ? 1 : 0);
    await expect(page.getByRole("button", { name: SHARE })).toHaveCount(sees.manage ? 1 : 0);
    await openMore(page);
    await expect(page.getByRole("button", { name: EDIT })).toHaveCount(sees.write ? 1 : 0);
    await page.keyboard.press("Escape");
    await openPeople(page);
    await expect(page.getByRole("button", { name: PERSON })).toHaveCount(sees.manage ? 1 : 0);
  });
}

test("only a holder says who the patient is, and can take it back", async ({ page }) => {
  await openRecord(page, "holder");
  await openPeople(page);
  await page.getByRole("button", { name: PERSON }).click();
  await page.getByRole("button", { name: /^È il paziente$|^This is the patient$/ }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText(/Rosa Prova/);
  await dialog.getByRole("button", { name: /è il paziente|is the patient/i }).click();
  await expect(page.getByText(/^Paziente$|^Patient$/)).toBeVisible();

  await page.getByRole("button", { name: PERSON }).click();
  await page.getByRole("button", { name: /Non è il paziente|This is not the patient/ }).click();
  await expect(page.getByText(/^Paziente$|^Patient$/)).toHaveCount(0);
});

test("a manager is not offered to name the patient", async ({ page }) => {
  await openRecord(page, "manager");
  await openPeople(page);
  await page.getByRole("button", { name: PERSON }).click();
  await expect(page.getByRole("button", { name: /il paziente|the patient/ })).toHaveCount(0);
  // Every entry can be reached: the memo below used to cover the menu.
  const entries = page.locator(".header-menu__panel").getByRole("button");
  for (const entry of await entries.all()) await entry.click({ trial: true });
});

/**
 * The panel used to close from a native listener below React's own, so the
 * button was gone before its click reached it: nothing in a menu worked with a
 * real pointer. Observed failing here with that listener in place.
 */
test("an action in a menu runs, and the menu closes behind it", async ({ page }) => {
  await openRecord(page, "editor");
  await openMore(page);
  await page.getByRole("button", { name: EDIT }).click();
  await expect(page.getByRole("textbox", { name: /^Nome|^Name/ })).toBeVisible();
  await expect(page.getByRole("button", { name: EDIT })).toHaveCount(0);
});
