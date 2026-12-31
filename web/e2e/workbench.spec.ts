import { expect, test, type Page } from "@playwright/test";

const SAMPLE_COLUMNS = [
  {
    key: "country_code",
    display_name: "国家",
    source_kind: "column",
    lane: "green",
    unit: null,
    metric_code: null,
    table_ref: "ds:db.ads",
    column_name: "country_code",
    is_masked: false,
    has_value_anchors: true,
    value_type: "categorical",
    semantic_role: "dimension",
  },
  {
    key: "cost_usd",
    display_name: "总花费 (USD)",
    source_kind: "metric",
    lane: "green",
    unit: "USD",
    metric_code: "ad_spend",
    table_ref: "ds:db.ads",
    column_name: null,
    is_masked: false,
    additivity: "additive",
    value_type: "numeric",
    semantic_role: "measure",
  },
];

const SAMPLE_ROWS_DATA = {
  session_id: "e2e_sess_1",
  obj_id: "obj_1",
  source: "parquet",
  frozen_at: null,
  columns: SAMPLE_COLUMNS,
  rows: [
    { country_code: "US", cost_usd: 1250 },
    { country_code: "JP", cost_usd: 640 },
  ],
  value_labels: { country_code: { US: "美国", JP: "日本" } },
  total_rows: 2,
  offset: 0,
  limit: 500,
  is_truncated: false,
  lane: "green",
  yellow_reasons: [],
  sql: "SELECT country_code, SUM(cost_micros)/1000000.0 AS cost_usd FROM ads GROUP BY country_code",
};

async function installCommonApiMocks(page: Page) {
  await page.route("**/api/v1/**", async (route) => {
    const url = route.request().url();
    if (url.endsWith("/api/v1/health")) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          code: "OK",
          message: "ok",
          data: {
            status: "ok",
            env: "dev",
            auth_mode: "dev_anonymous",
            patrol_interval_minutes: 0,
          },
        }),
      });
      return;
    }
    if (url.includes("/api/v1/semantic/domains")) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ code: "OK", message: "ok", data: [] }),
      });
      return;
    }
    if (url.includes("/api/v1/agent/sessions?") || url.endsWith("/api/v1/agent/sessions")) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          code: "OK",
          message: "ok",
          data: { items: [], total: 0, limit: 50, offset: 0 },
        }),
      });
      return;
    }
    if (url.includes("/api/v1/agent/reports")) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          code: "OK",
          message: "ok",
          data: { items: [], total: 0, limit: 50, offset: 0 },
        }),
      });
      return;
    }
    if (url.includes("/objects/") && url.includes("/rows")) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ code: "OK", message: "ok", data: SAMPLE_ROWS_DATA }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ code: "OK", message: "ok", data: {} }),
    });
  });
}

test("fast mode renders real ECharts canvas with non-zero size and switches cleanly to data table", async ({
  page,
}) => {
  await installCommonApiMocks(page);

  const chartBlock = {
    block_id: "b_fast_1",
    kind: "chart",
    title: "各国广告花费对比",
    obj_id: "obj_1",
    chart_spec: {
      chart_type: "bar",
      encodings: { x: "country_code", y: ["cost_usd"] },
    },
  };

  await page.route("**/api/v1/agent/ask/stream", async (route) => {
    const body = [
      `event: thinking\ndata: ${JSON.stringify({ step: 1, message: "正在检索语义指标" })}\n\n`,
      `event: report_block\ndata: ${JSON.stringify({ step: 2, block: chartBlock })}\n\n`,
      `event: final\ndata: ${JSON.stringify({
        session_id: "e2e_sess_1",
        answer: "美国花费 $1,250.00，日本花费 $640.00。",
        report_blocks: [chartBlock],
        data_objects: [],
      })}\n\n`,
    ].join("");
    await route.fulfill({
      status: 200,
      headers: { "Content-Type": "text/event-stream; charset=utf-8" },
      body,
    });
  });

  await page.route("**/api/v1/agent/sessions/e2e_sess_1", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        code: "OK",
        message: "ok",
        data: {
          session_id: "e2e_sess_1",
          actor: "default",
          domain_code: "investment_analysis",
          status: "completed",
          version: 1,
          visible_table_refs: [],
          turns: [
            {
              turn_index: 1,
              user_question: "按国家统计昨天广告花费",
              assistant_answer: "美国花费 $1,250.00，日本花费 $640.00。",
              produced_obj_ids: ["obj_1"],
              report_blocks: [chartBlock],
            },
          ],
          data_objects: [],
          pending_ask: null,
        },
      }),
    });
  });

  await page.goto("/workbench");
  await page.getByPlaceholder(/输入业务分析问题/).fill("按国家统计昨天广告花费");
  await page.getByRole("button", { name: "发送" }).click();

  await expect(page.getByRole("heading", { level: 4, name: "各国广告花费对比" })).toBeVisible();
  const canvas = page.locator("canvas").first();
  await expect(canvas).toBeVisible();
  const box = await canvas.boundingBox();
  expect(box).not.toBeNull();
  expect(box!.width).toBeGreaterThan(100);
  expect(box!.height).toBeGreaterThan(100);

  await page.getByRole("button", { name: "明细表" }).click();
  await expect(page.getByRole("cell", { name: "美国" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "$1,250.00" })).toBeVisible();
});

test("deep mode handles waiting_user outline confirmation, resume, judge banner, and chart replacement", async ({
  page,
}) => {
  await installCommonApiMocks(page);

  let streamCount = 0;
  const pendingAskPayload = {
    tool_call_id: "ask_e2e_1",
    turn_question: "深度分析各国花费差异",
    question: "请确认是否按以下分析大纲执行？",
    mode: "deep",
    enable_visualization: true,
    outline: ["1. 对比各国核心花费", "2. 复核异常项目过滤口径"],
    options: ["确认并开始分析"],
  };
  const draftBlock = {
    block_id: "b_draft",
    kind: "chart",
    title: "初版各国花费",
    obj_id: "obj_1",
    chart_spec: { chart_type: "bar", encodings: { x: "country_code", y: ["cost_usd"] } },
  };
  const revisedBlock = {
    block_id: "b_revised",
    kind: "chart",
    title: "复核修正后各国花费",
    obj_id: "obj_1",
    chart_spec: { chart_type: "horizontal_bar", encodings: { x: "country_code", y: ["cost_usd"] } },
  };
  const judgeReview = {
    status: "revise",
    model: "judge-e2e",
    issues: [
      {
        category: "filter_omission",
        severity: "high",
        finding: "遗漏测试账号排除条件",
        suggestion: "过滤后重画水平条形图",
      },
    ],
    revised: true,
    revision_steps: 2,
    summary: "已按独立审稿建议修正并替换报告图表",
  };

  await page.route("**/api/v1/agent/ask/stream", async (route) => {
    streamCount += 1;
    if (streamCount === 1) {
      const body = `event: waiting_user\ndata: ${JSON.stringify({
        step: 1,
        message: "请确认分析大纲",
        session_id: "e2e_deep_1",
        pending_ask: pendingAskPayload,
      })}\n\n`;
      await route.fulfill({
        status: 200,
        headers: { "Content-Type": "text/event-stream; charset=utf-8" },
        body,
      });
      return;
    }

    const body = [
      `event: report_block\ndata: ${JSON.stringify({ step: 2, block: draftBlock })}\n\n`,
      `event: judge_start\ndata: ${JSON.stringify({ step: 3, message: "独立裁判复核中" })}\n\n`,
      `event: judge_result\ndata: ${JSON.stringify({ step: 3, message: "已修正", judge_review: judgeReview })}\n\n`,
      `event: report_block\ndata: ${JSON.stringify({
        step: 4,
        block: revisedBlock,
        replace_previous: true,
      })}\n\n`,
      `event: final\ndata: ${JSON.stringify({
        session_id: "e2e_deep_1",
        answer: "修正后美国花费 $1,250.00，日本花费 $640.00。",
        report_blocks: [revisedBlock],
        data_objects: [],
        judge_review: judgeReview,
      })}\n\n`,
    ].join("");
    await route.fulfill({
      status: 200,
      headers: { "Content-Type": "text/event-stream; charset=utf-8" },
      body,
    });
  });

  await page.route("**/api/v1/agent/sessions/e2e_deep_1", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        code: "OK",
        message: "ok",
        data: {
          session_id: "e2e_deep_1",
          actor: "default",
          domain_code: "investment_analysis",
          status: streamCount >= 2 ? "completed" : "waiting_user",
          version: streamCount,
          visible_table_refs: [],
          turns:
            streamCount >= 2
              ? [
                  {
                    turn_index: 1,
                    user_question: "深度分析各国花费差异",
                    assistant_answer: "修正后美国花费 $1,250.00，日本花费 $640.00。",
                    produced_obj_ids: ["obj_1"],
                    report_blocks: [revisedBlock],
                    judge_review: judgeReview,
                  },
                ]
              : [],
          data_objects: [],
          pending_ask: streamCount >= 2 ? null : pendingAskPayload,
        },
      }),
    });
  });

  await page.goto("/workbench");
  await page.getByRole("button", { name: "深度分析" }).click();
  await page.getByPlaceholder(/输入业务分析问题/).fill("深度分析各国花费差异");
  await page.getByRole("button", { name: "发送" }).click();

  await expect(page.getByText(/深度分析大纲确认/)).toBeVisible();
  await page.getByRole("button", { name: "确认并开始分析" }).click();

  await expect(page.getByRole("heading", { level: 4, name: "复核修正后各国花费" })).toBeVisible();
  await expect(page.getByRole("heading", { level: 4, name: "初版各国花费" })).toHaveCount(0);
  await expect(page.getByText(/已按独立审稿修正（2 步）/).first()).toBeVisible();
});
