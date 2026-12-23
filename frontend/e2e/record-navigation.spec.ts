import { type Page, type Route, expect, test } from "@playwright/test";

import {
  E2E_PATIENT_ID,
  populatedHealth,
  populatedTimeline,
} from "./_fixtures/care_timeline_responses";
import { POWERS } from "./_fixtures/powers";

/**
 * Moving about a record: the tabs stay in reach however far down the page is,
 * and the memo gives its room back once read. Before, the memo stayed pinned
 * and slid over the tabs. Seen failing on 4.4.125: the tests that look for the
 * button, the one that asks whether anything lies over the tabs, and the one
 * of the memo shown whole. The low window and the phone memo passed there too:
 * they hold what must not change.
 */

const ME = {
  subject_id: "00000000-0000-0000-0000-0000000000bb",
  email: "rosa@bv.test",
  display_name: "Rosa Prova",
  is_admin: false,
  email_verified: true,
};
const MEMO = [
  "**Diabete tipo 2** dal 2014, in terapia con metformina 1000 mg due volte al giorno.",
  "Allergia alla penicillina (shock nel 1998).",
  "- Bypass coronarico nel 2019\n- Portatrice di pacemaker: **niente risonanza** senza verifica",
  "Medico curante dott.ssa Bianchi, visita di controllo ogni sei mesi.",
  "Intolleranza al mezzo di contrasto iodato: premedicazione prima di ogni TC.",
].join("\n\n");
const LAPTOP = { width: 1440, height: 740 };
const PHONE = { width: 390, height: 760 };
const TREE = {
  folder_id: null,
  path: "/",
  parent_path: null,
  nodes: Array.from({ length: 40 }, (_, i) => ({
    id: `folder-${i}`,
    type: "folder",
    target_id: `00000000-0000-0000-0000-0000000001${String(i).padStart(2, "0")}`,
    name: `Cartella ${i + 1}`,
    path: `/cartella-${i + 1}`,
    updated_at: "2026-04-13T00:00:00Z",
  })),
};

function json(r: Route, body: unknown) {
  return r.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
}

async function openRecord(
  page: Page,
  size: { width: number; height: number },
  { notes = MEMO as string | null, query = "" } = {},
) {
  await page.setViewportSize(size);
  await page
    .context()
    .addCookies([{ name: "BVP_LOCALE", value: "it", domain: "localhost", path: "/" }]);
  await page.route(/\/api\/.*/, (r) => json(r, []));
  await page.route("**/api/auth/me", (r) => json(r, ME));
  await page.route(/\/api\/jobs(\?.*)?$/, (r) => json(r, { items: [] }));
  await page.route(/\/api\/document-catalog.*/, (r) =>
    json(r, { kinds: [], provenances: [], authorities: [] }),
  );
  await page.route(/\/api\/patients\/[^/]+\/tree.*/, (r) => json(r, TREE));
  await page.route(/\/api\/patients\/[^/]+\/folders.*/, (r) => json(r, { folders: [] }));
  await page.route(/\/care-timeline(\?.*)?$/, (r) => json(r, populatedTimeline));
  await page.route(/\/care-timeline\/health/, (r) => json(r, populatedHealth));
  await page.route(`**/api/patients/${E2E_PATIENT_ID}`, (r) =>
    json(r, {
      id: E2E_PATIENT_ID,
      display_name: "Rosa Prova",
      birth_date: "1951-03-02",
      sex: "F",
      notes,
      notes_updated_at: notes && "2026-01-10T10:00:00Z",
      notes_updated_by_display_name: notes && "Rosa Prova",
      contacts: [],
      managed_by_subject_id: ME.subject_id,
      self_user_subject_id: null,
      origin: "mine",
      my_permissions: POWERS.holder,
      created_at: "2025-01-01T00:00:00Z",
      etag: "e1",
    }),
  );
  await page.goto(`/patients/${E2E_PATIENT_ID}${query}`);
  await expect(page.getByRole("heading", { level: 1, name: "Rosa Prova" })).toBeVisible();
  await expect(page.getByText("Cartella 40").first()).toBeAttached();
}

const tab = (page: Page, name: string) => page.getByRole("tab", { name, exact: true });
const recall = (page: Page) =>
  page.getByRole("main").getByRole("button", { name: "Da ricordare", exact: true });

/** The whole of the tab answers to the pointer: nothing lies over it. */
async function uncovered(page: Page, name: string) {
  return tab(page, name).evaluate((el) => {
    const r = el.getBoundingClientRect();
    return [0.2, 0.5, 0.8].every((f) =>
      el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height * f)),
    );
  });
}

for (const [device, size] of [
  ["laptop", LAPTOP],
  ["phone", PHONE],
] as const) {
  test(`${device}: scrolled down, the tabs are in reach and the memo is one press away`, async ({
    page,
  }) => {
    await openRecord(page, size);
    await expect(recall(page)).toHaveCount(0);
    await page.mouse.wheel(0, 900);
    await expect(recall(page)).toBeVisible();
    expect(await uncovered(page, "Documenti ed esami")).toBe(true);
    // The site header and the tabs, and nothing else, stay on the screen.
    const pinned = await page.getByRole("tablist").evaluate((el) => {
      return el.getBoundingClientRect().bottom;
    });
    expect(pinned).toBeLessThanOrEqual(116);

    // Neither pressing nor focusing what is pinned moves the page: a scroll
    // padding on the page did, and was seen failing here.
    const depth = () => page.evaluate(() => window.scrollY);
    const before = await depth();
    await tab(page, "Documenti ed esami").focus();
    await recall(page).click();
    await page.waitForTimeout(300);
    expect(await depth()).toBe(before);
    const text = page.getByRole("region", { name: "Cose da ricordare su questa persona" }).last();
    await expect(text).toContainText("premedicazione prima di ogni TC");
    await expect(text).toContainText("Aggiornata da Rosa Prova");
    const box = await text.boundingBox();
    expect(box && box.x >= 0 && box.x + box.width <= size.width).toBe(true);
    await page.keyboard.press("Escape");
    await expect(recall(page)).toBeFocused();

    await page.mouse.wheel(0, -2000);
    await expect(recall(page)).toHaveCount(0);
  });

  test(`${device}: a tab chosen from far down opens at its beginning`, async ({ page }) => {
    await openRecord(page, size);
    await page.mouse.wheel(0, 900);
    await expect(recall(page)).toBeVisible();
    await tab(page, "Storia clinica").click();
    const caption = page.getByText("Visite, esami e ricoveri in ordine di data.");
    await expect(caption).toBeInViewport();
    const [below, top] = await Promise.all([
      page.getByRole("tablist").evaluate((el) => el.getBoundingClientRect().bottom),
      caption.evaluate((el) => el.getBoundingClientRect().top),
    ]);
    expect(top).toBeGreaterThanOrEqual(below);
    expect(await uncovered(page, "Storia clinica")).toBe(true);
    // The open tab is whole inside a strip that scrolls sideways.
    const inside = await tab(page, "Storia clinica").evaluate((el) => {
      const strip = el.parentElement?.getBoundingClientRect();
      const own = el.getBoundingClientRect();
      return !!strip && own.left >= strip.left - 1 && own.right <= strip.right + 1;
    });
    expect(inside).toBe(true);
  });
}

test("a six-fact memo shows whole on a laptop, with nothing to expand", async ({ page }) => {
  await openRecord(page, LAPTOP);
  const memo = page.getByRole("region", { name: "Cose da ricordare su questa persona" });
  await expect(memo.getByRole("button", { name: "Espandi" })).toHaveCount(0);
  await expect(memo.getByText("premedicazione prima di ogni TC")).toBeInViewport({ ratio: 1 });
});

test("on a phone the compact memo says there is more, and shows it", async ({ page }) => {
  await openRecord(page, PHONE);
  const memo = page.getByRole("region", { name: "Cose da ricordare su questa persona" });
  const height = async () => (await memo.boundingBox())?.height ?? 0;
  const before = await height();
  await memo.getByRole("button", { name: "Espandi" }).click();
  await expect(memo.getByRole("button", { name: "Comprimi" })).toBeVisible();
  expect(await height()).toBeGreaterThan(before);
});

test("no memo, no button in the strip", async ({ page }) => {
  await openRecord(page, LAPTOP, { notes: null });
  await page.mouse.wheel(0, 900);
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(400);
  expect(await uncovered(page, "Documenti ed esami")).toBe(true);
  await expect(recall(page)).toHaveCount(0);
});

test("a low window keeps its room: nothing of the record is pinned", async ({ page }) => {
  await openRecord(page, { width: 760, height: 380 });
  await page.mouse.wheel(0, 900);
  await expect(page.getByRole("tablist")).not.toBeInViewport();
});

test("what the keyboard reaches in the page is never under the tabs", async ({ page }) => {
  await openRecord(page, LAPTOP);
  await page.mouse.wheel(0, 1500);
  await expect(recall(page)).toBeVisible();
  const boxes = page.getByRole("tabpanel").getByRole("checkbox");
  await boxes.nth(2).focus();
  await expect
    .poll(async () => {
      const strip = await page.getByRole("tablist").boundingBox();
      const box = await boxes.nth(2).boundingBox();
      return !!strip && !!box && box.y >= strip.y + strip.height;
    })
    .toBe(true);
});

test("nothing to read on a record is under 14px, on a phone too", async ({ page }) => {
  // On 4.4.125 this was 93% of the text of this page.
  await openRecord(page, PHONE);
  const small = await page.getByRole("main").evaluate((main) => {
    const walk = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
    const found: string[] = [];
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      const text = n.textContent?.trim();
      const size = n.parentElement && getComputedStyle(n.parentElement).fontSize;
      if (text && size && Number.parseFloat(size) < 14) found.push(`${size} ${text}`);
    }
    return found;
  });
  expect(small).toEqual([]);
});

test("the text follows the size chosen in the browser", async ({ page }) => {
  await openRecord(page, LAPTOP);
  const size = () =>
    page.getByRole("tab", { selected: true }).evaluate((e) => getComputedStyle(e).fontSize);
  expect(await size()).toBe("16px");
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Page.enable");
  await cdp.send("Page.setFontSizes", { fontSizes: { standard: 20 } });
  await expect.poll(size).toBe("20px");
});

test("adding documents fits the narrowest phone", async ({ page }) => {
  // Seen 42px too wide: the grid took the width of its longest row.
  await openRecord(page, { width: 320, height: 640 });
  await page.goto("/upload");
  await expect(page.getByRole("button", { name: "Sfoglia" })).toBeVisible();
  const spare = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(spare).toBe(0);
});
