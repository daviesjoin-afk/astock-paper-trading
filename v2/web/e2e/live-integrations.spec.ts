import { AxeBuilder } from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

const READY = "#live-module .live-status[data-state=ready]";
const ROUND = "2026-12-03T10:03:00+08:00";
const mainForce = (page: Page) => page.getByRole("region", { name: "主力行为全景" });
const arena = (page: Page) => page.getByRole("region", { name: "自主进化 · 影子策略竞技场" });

test.beforeEach(async ({ page }) => {
  // Exercise the built page with no unsafe-inline, data:, or external origins.
  await page.route((url) => url.pathname === "/", async (route) => {
    const response = await route.fetch();
    await route.fulfill({
      response,
      headers: { ...response.headers(), "content-security-policy": "default-src 'self'" },
    });
  });
  await page.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", (event) => {
      document.documentElement.dataset.cspViolation = event.violatedDirective;
    });
  });
});

test.afterEach(async ({ page }) => {
  await expect(page.locator("html[data-csp-violation]")).toHaveCount(0);
});

const holding = (slot: string, symbol: string) => ({
  slot, symbol, name: "测试标的", quantity: 100, sellable_quantity: 0,
  avg_cost_cents: 1000, last_price_cents: 1100, market_value_cents: 110000,
});

async function mockHoldings(page: Page): Promise<void> {
  await page.route("**/v2/live/account", (route) => route.fulfill({ json: {
    initial_cash_cents: 1_000_000, equity_cents: 1_030_000, slots: [],
    positions: [holding("steady", "600000.SH"), holding("aggressive", "600000.SH"), holding("steady", "000001.SZ")],
  } }));
}

test("dashboard draws the actual five-part mix and joins holdings by slot and symbol", async ({ page }) => {
  await mockHoldings(page);
  await page.route("**/v2/live/main-force", (route) => route.fulfill({ json: {
    round_id: ROUND, counts: { markup: 2, accumulation: 4, washout: 1, distribution: 0, neutral: 3 },
    holdings: [
      { ...holding("aggressive", "600000.SH"), main_force_state: "distribution", vwap_distance_bps: -160, pulse_volume_ratio_bps: 20000 },
      { ...holding("steady", "600000.SH"), main_force_state: "markup", vwap_distance_bps: 437, pulse_volume_ratio_bps: 14300 },
    ],
  } }));

  await page.goto("/#/live/dashboard");
  await expect(mainForce(page).getByText(ROUND)).toBeVisible();
  await expect(mainForce(page)).toContainText(/已分类\s+10\s+只/);
  await expect(mainForce(page).getByRole("listitem").filter({ hasText: "缩量洗盘" })).toContainText(/1\s*10%/);
  const widths = await mainForce(page).locator(".force-bar").evaluate((bar) =>
    Array.from(bar.children, (part) => part.getBoundingClientRect().width / bar.clientWidth));
  expect(widths).toHaveLength(5);
  [0.2, 0.4, 0.1, 0, 0.3].forEach((share, i) => expect(widths[i]).toBeCloseTo(share, 2));

  const scroller = page.getByRole("region", { name: "持仓明细，可横向滚动" });
  const rows = scroller.locator("tbody tr");
  await expect(rows.nth(0).getByRole("cell").nth(8)).toHaveText("主升锁仓");
  await expect(rows.nth(0)).toContainText("+4.37%");
  await expect(rows.nth(0)).toContainText("1.43x");
  await expect(rows.nth(1)).toContainText("拉高派发");
  await expect(rows.nth(1)).toContainText("-1.60%");
  await expect(rows.nth(1)).toContainText("2.00x");
  expect((await rows.nth(2).getByRole("cell").allTextContents()).slice(-3)).toEqual(["—", "—", "—"]);
  await expect(rows.nth(0).getByRole("cell").nth(9)).toHaveCSS("font-variant-numeric", "tabular-nums");
  await page.setViewportSize({ width: 320, height: 720 });
  const offset = await scroller.evaluate((el) => {
    el.scrollLeft = el.scrollWidth;
    return el.scrollLeft;
  });
  expect(offset).toBeGreaterThan(0);
  await page.getByTestId("refresh").click();
  await expect(page.locator(READY)).toBeVisible();
  await expect.poll(() => scroller.evaluate((el) => el.scrollLeft)).toBe(offset);
});

test("dashboard stays ready while main-force is slow, fails, and refreshes with a partial map", async ({ page }) => {
  await mockHoldings(page);
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  let requests = 0;
  await page.route("**/v2/live/main-force", async (route) => {
    if (++requests === 1) {
      await pending;
      await route.fulfill({ status: 503 });
    } else {
      await route.fulfill({ json: {
        round_id: ROUND, counts: { markup: 2, accumulation: 0, washout: null, distribution: 1 }, holdings: [],
      } });
    }
  });
  try {
    await page.goto("/#/live/dashboard");
    await expect(page.locator(READY)).toBeVisible();
    await expect(page.getByText("¥10,300.00")).toBeVisible();
  } finally {
    release();
  }
  await expect(mainForce(page)).toContainText("暂时读不到主力分类");
  await expect(mainForce(page)).toContainText(/已分类\s+—/);
  await page.getByTestId("refresh").click();
  await expect(mainForce(page)).toContainText("本轮分类计数不完整");
  await expect(mainForce(page)).not.toContainText("%");
  await expect(mainForce(page).getByRole("listitem").filter({ hasText: "吸筹承接" })).toContainText("0");
});

test("arena loads only on its view and renders actual allocations and readable states in both themes", async ({ page }) => {
  const stages = ["live", "canary", "shadow", "rolled_back", "retired"];
  const allocations = [10000, 2000, 0, 0, null];
  const id = (stage: string) => `candidate-20261203-${stage}`;
  let requests = 0;
  await page.route("**/v2/live/arena", (route) => {
    requests += 1;
    return route.fulfill({ json: {
      status: "ok", day: "2026-12-03",
      counts: { live: 1, canary: 1, shadow: 1, rolled_back: 1, retired: 1 },
      candidates: stages.map((status, i) => ({
        candidate_id: id(status), policy: { kind: "weak_entry_buffer", points: 5 },
        status, status_since: "2026-12-01", days: 8, cum_excess_bps: i < 2 ? 175 : -35,
        win_rate: 0.625, max_dd_bps: 122, max_dd_worsening_bps: 17,
        trailing_3_excess_bps: null, latest_day: i === 4 ? null : "2026-12-03", allocation_bps: allocations[i],
      })),
    } });
  });

  await page.goto("/#/live/dashboard");
  await expect(page.locator(READY)).toBeVisible();
  expect(requests).toBe(0);
  await page.getByRole("tab", { name: "进化提案" }).click();
  await expect(arena(page).getByRole("listitem")).toHaveCount(5);
  const rows = arena(page).locator("tbody tr");
  await expect(rows).toHaveCount(5);
  await expect(arena(page).getByRole("listitem").filter({ hasText: "灰度 Canary (20%)" }).locator("strong")).toHaveText("1");
  await expect(rows.nth(0).getByTitle(id("live"))).not.toHaveText(id("live"));
  await expect(rows.nth(0)).toContainText("weak_entry_buffer (5)");
  await expect(rows.nth(0)).toContainText("+175 bps");
  await expect(rows.nth(0)).toContainText("62.5%");
  await expect(rows.nth(0)).toContainText("122 bps");
  await expect(rows.nth(0)).toContainText("+17 bps");
  await expect(rows.nth(2)).toContainText("-35 bps");
  for (const [i, allocation] of ["100%", "20%", "0%", "0%", "—"].entries()) {
    await expect(rows.nth(i).getByRole("cell").nth(3)).toHaveText(allocation);
  }
  await expect(rows.nth(1).locator("meter")).toHaveAttribute("value", "2000");
  await expect(rows.nth(4).getByRole("cell").last()).toHaveText("—");
  await expect(page.getByRole("heading", { name: "进化提案", exact: true })).toBeVisible();

  await page.setViewportSize({ width: 320, height: 720 });
  for (const theme of ["light", "dark"]) {
    if (theme === "dark") await page.getByTestId("theme-toggle").click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    expect(overflow).toBeLessThanOrEqual(1);
    const { violations } = await new AxeBuilder({ page }).analyze();
    expect(violations.filter(({ impact }) => impact === "critical" || impact === "serious")).toEqual([]);
  }

  await page.getByRole("tab", { name: "实时总览" }).click();
  await page.getByTestId("refresh").click();
  await expect(page.locator(READY)).toBeVisible();
  expect(requests).toBe(1);
});

test("empty arena shows an explicit empty state and a later 503 leaves the historical log visible", async ({ page }) => {
  await page.goto("/#/live/evolution");
  await expect(arena(page).getByText("暂无竞技场候选")).toBeVisible();
  await expect(arena(page).getByRole("listitem").filter({ hasText: "实盘 Live" })).toContainText("0");
  await page.route("**/v2/live/arena", (route) => route.fulfill({ status: 503 }));
  await page.getByTestId("refresh").click();
  await expect(arena(page).getByText("竞技场暂不可用 · —")).toBeVisible();
  await expect(arena(page).getByRole("listitem").filter({ hasText: "实盘 Live" })).toContainText("—");
  await expect(page.getByText("还没有进化提案。收盘后才会生成供人工评审的提案。")).toBeVisible();
});
